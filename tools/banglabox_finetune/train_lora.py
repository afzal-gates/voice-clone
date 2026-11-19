"""Continue training BanglaBox's LoRA adapter with a letter-focused loss.

Embedding-row training (train_rows.py) fixed ঢ but not ঘ: the ঘ -> খ/ক
devoicing is not in the letter's input row. Here the existing LoRA B matrices
(all layers, r=96) are trainable, anchored to their shipped values by an L2
penalty, and the loss is

    plain speech CE  +  focus_w * CE on tokens where a FOCUS letter is spoken

Half of every batch is FOCUS-letter items, half random items (all letters),
so the rest of the language keeps being trained on too. Validation tracks the
focus loss per letter and the plain loss on a general held-out set; the
checkpoint with the best focus loss whose general loss has not risen by more
than --max_regress is saved (only the changed LoRA tensors).

Usage:
  python tools/banglabox_finetune/train_lora.py ITEMS.pt SPANS.pt OUT.pt --focus_letters ঘ
"""
import argparse
import math
import os
import random
import sys
import time
from pathlib import Path

import torch
import torch.nn.functional as F

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))
import train_rows as tr  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("items")
    ap.add_argument("spans")
    ap.add_argument("out")
    ap.add_argument("--focus_letters", default="ঘ")
    ap.add_argument("--steps", type=int, default=800)
    ap.add_argument("--batch", type=int, default=4)
    ap.add_argument("--accum", type=int, default=4)
    ap.add_argument("--lr", type=float, default=2e-5)
    ap.add_argument("--anchor", type=float, default=1.0, help="L2 to shipped LoRA B, relative")
    ap.add_argument("--focus_w", type=float, default=4.0)
    ap.add_argument("--eval_every", type=int, default=100)
    ap.add_argument("--max_regress", type=float, default=0.01)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()

    os.environ["BANGLABOX_GRAPHEME_ROWS"] = "models/banglabox_ft/grapheme_rows.pt"
    from app.pipeline.banglabox_engine import BanglaBoxEngine

    rng = random.Random(a.seed)
    torch.manual_seed(a.seed)
    letters = list(a.focus_letters)

    pool = torch.load(a.items)
    items = tr.build_prompts(pool)
    spans = torch.load(a.spans)
    for it in items:
        it["focus"] = [x for x in spans.get(it["id"], ()) if x[0] in letters]
    rng.shuffle(items)
    focus_items = [it for it in items if it["focus"]]
    other_items = [it for it in items if not it["focus"]]
    val_focus = focus_items[:60]
    val_general = other_items[:80]
    held = {it["id"] for it in val_focus + val_general}
    train_focus = [it for it in focus_items if it["id"] not in held]
    train_all = [it for it in items if it["id"] not in held]
    print(f"train focus {len(train_focus)}  train all {len(train_all)}  val focus {len(val_focus)}  val general {len(val_general)}", flush=True)
    vrng = random.Random(1)
    for it in val_focus + val_general:
        it["prompt"], it["spk"] = tr.make_prompt(pool, it, vrng)

    eng = BanglaBoxEngine()
    kit = eng._ensure_loaded()
    m = kit.m
    m.s3gen.cpu()
    m.ve.cpu()
    torch.cuda.empty_cache()
    dev = torch.device("cuda")
    peft_t3 = m.t3
    t3 = peft_t3.base_model.model
    hp = t3.hp
    t3.tfmr.config._attn_implementation = "sdpa"
    t3.tfmr.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    t3.tfmr.train()
    for mod in t3.modules():  # no LoRA dropout: deterministic, anchored fine-tune
        if isinstance(mod, torch.nn.Dropout):
            mod.p = 0.0

    params, anchors, names = [], [], []
    for n, p in peft_t3.named_parameters():
        if "lora_B" in n:
            p.requires_grad_(True)
            params.append(p)
            anchors.append(p.detach().clone())
            names.append(n)
        else:
            p.requires_grad_(False)
    anchor_norm2 = sum(x.float().pow(2).sum() for x in anchors)
    print(f"trainable LoRA B tensors {len(params)}  params {sum(p.numel() for p in params) / 1e6:.1f}M", flush=True)

    opt = torch.optim.AdamW(params, lr=a.lr, weight_decay=0.0)
    sched = torch.optim.lr_scheduler.LambdaLR(
        opt, lambda s: min(1.0, (s + 1) / 50) * 0.5 * (1 + math.cos(math.pi * min(s, a.steps) / a.steps))
    )

    def run(batch, mode="train"):
        T, tl, S, sl, P, V, Fm = (x.to(dev) for x in tr.collate(batch, hp))
        cond = sys.modules[type(t3).__module__].T3Cond(
            speaker_emb=V, cond_prompt_speech_tokens=P, emotion_adv=0.5 * torch.ones(len(batch), 1, 1, device=dev)
        )
        with torch.autocast("cuda", dtype=torch.bfloat16):
            out = t3.forward(t3_cond=cond, text_tokens=T, text_token_lens=tl, speech_tokens=S, speech_token_lens=sl, training=True)
        logits = out.speech_logits[:, :-1].float()
        labels = S[:, 1:].clone()
        pad = torch.arange(labels.size(1), device=dev)[None] >= (sl[:, None] - 1)
        labels[pad] = -100
        ce = F.cross_entropy(logits.transpose(1, 2), labels, ignore_index=-100, reduction="none")
        valid = (~pad).float()
        Fm = Fm * valid
        focus = (ce * Fm).sum() / Fm.sum().clamp(min=1)
        plain = (ce * valid).sum() / valid.sum()
        if mode == "focus":
            return focus
        if mode == "plain":
            return plain
        return plain + a.focus_w * focus * (Fm.sum() > 0)

    def evaluate():
        peft_t3.eval()
        with torch.no_grad():
            f = sum(run(val_focus[i : i + 4], "focus").item() * len(val_focus[i : i + 4]) for i in range(0, len(val_focus), 4)) / len(val_focus)
            g = sum(run(val_general[i : i + 4], "plain").item() * len(val_general[i : i + 4]) for i in range(0, len(val_general), 4)) / len(val_general)
        t3.tfmr.train()
        return f, g

    f0, g0 = evaluate()
    print(f"step 0  focus {f0:.4f}  general {g0:.4f}", flush=True)
    best_f, best_step = f0, 0
    t0, step, acc = time.time(), 0, 0.0
    while step < a.steps:
        for _ in range(a.accum):
            half = a.batch // 2
            batch = [rng.choice(train_focus) for _ in range(half)] + [rng.choice(train_all) for _ in range(a.batch - half)]
            for it in batch:
                it["prompt"], it["spk"] = tr.make_prompt(pool, it, rng)
            loss = run(batch) / a.accum
            reg = sum((p.float() - q.float()).pow(2).sum() for p, q in zip(params, anchors)) / anchor_norm2
            loss = loss + a.anchor * reg / a.accum
            loss.backward()
            acc += loss.item()
        torch.nn.utils.clip_grad_norm_(params, 1.0)
        opt.step()
        sched.step()
        opt.zero_grad(set_to_none=True)
        step += 1
        if step % 10 == 0:
            drift = math.sqrt(float(sum((p.float() - q.float()).pow(2).sum() for p, q in zip(params, anchors)) / anchor_norm2))
            print(f"step {step}  loss {acc / 10:.4f}  drift {drift:.4f}  {(time.time() - t0) / step:.2f}s/step  mem {torch.cuda.max_memory_allocated() / 2**30:.1f}G", flush=True)
            acc = 0.0
        if step % a.eval_every == 0 or step == a.steps:
            f, g = evaluate()
            ok = g <= g0 + a.max_regress
            saved = ""
            if f < best_f and ok:
                best_f, best_step = f, step
                torch.save(
                    {"lora_B": {n: p.detach().cpu().clone() for n, p in zip(names, params)}, "focus": f, "general": g,
                     "focus0": f0, "general0": g0, "step": step, "letters": letters},
                    a.out,
                )
                saved = "  SAVED"
            print(f"step {step}  focus {f:.4f}  general {g:.4f}  (start {f0:.4f}/{g0:.4f}){saved}", flush=True)
    print(f"DONE best focus {best_f:.4f} at step {best_step} (start {f0:.4f})", flush=True)


if __name__ == "__main__":
    main()
