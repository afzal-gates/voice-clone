"""Fine-tune only the text-embedding rows of weak graphemes in BanglaBox.

Everything in the model (base T3, LoRA adapter, all other embedding rows)
stays frozen. A learned offset is added to the rows of TARGETS, trained with
the speech-token cross-entropy on real recordings, so other graphemes can't
regress. Differences from the upstream recipe:

  * the speech prompt comes from a *different* utterance of the same speaker
    (nearest voice-encoder neighbour), like inference, and the onset is not
    loss-masked - so utterance-initial graphemes get trained too;
  * the prompt is 150 tokens (6 s), as at inference;
  * the speech sequence starts with BOS (start_speech_token), as at inference.

Usage:
  python tools/banglabox_finetune/train_rows.py ITEMS.pt OUT_ROWS.pt [--steps N]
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# ঢ ঢ় ঘ ঝ খ ঠ  (ঢ় precomposed U+09DD, as in the tokenizer vocab)
TARGETS = ["ঢ", "ঢ়", "ঘ", "ঝ", "খ", "ঠ"]
PROMPT_LEN = 150
MAX_SPEECH = 360  # ~14.4 s at 25 Hz
FOCUS_PAD = 2  # tokens (80 ms) around an aligned letter


def build_prompts(items, min_cos=0.80):
    """For each item pick same-speaker prompt tokens from other utterances."""
    ve = F.normalize(torch.stack([it["ve"] for it in items]), dim=-1)
    sim = ve @ ve.T
    sim.fill_diagonal_(-1)
    fam = [it["shard"] for it in items]
    keep = []
    for i, it in enumerate(items):
        order = torch.argsort(sim[i], descending=True)
        donors = []
        for j in order.tolist():
            if sim[i, j] < min_cos:
                break
            if fam[j] != fam[i]:
                continue
            donors.append(j)
            if len(donors) == 6:
                break
        if donors:
            it["donors"] = donors
            keep.append(it)
    return keep


def make_prompt(items_all, it, rng):
    donors = list(it["donors"])
    rng.shuffle(donors)
    toks, ves = [], []
    for j in donors:
        toks.append(items_all[j]["prompt_tokens"].long())
        ves.append(items_all[j]["ve"])
        if sum(len(t) for t in toks) >= PROMPT_LEN:
            break
    p = torch.cat(toks)[:PROMPT_LEN]
    if len(p) < PROMPT_LEN:  # repeat to fill
        p = p.repeat(math.ceil(PROMPT_LEN / len(p)))[:PROMPT_LEN]
    return p, torch.stack(ves).mean(0)


def collate(batch, hp):
    sot, eot = hp.start_text_token, hp.stop_text_token
    bos, eos = hp.start_speech_token, hp.stop_speech_token
    texts = [torch.cat([torch.tensor([sot]), b["text_tokens"].long(), torch.tensor([eot])]) for b in batch]
    speech = [
        torch.cat([torch.tensor([bos]), b["speech_tokens"].long()[:MAX_SPEECH], torch.tensor([eos])])
        for b in batch
    ]
    tl = torch.tensor([len(t) for t in texts])
    sl = torch.tensor([len(s) for s in speech])
    T = torch.full((len(batch), int(tl.max())), eot, dtype=torch.long)
    S = torch.full((len(batch), int(sl.max())), eos, dtype=torch.long)
    for i, (t, s) in enumerate(zip(texts, speech)):
        T[i, : len(t)] = t
        S[i, : len(s)] = s
    P = torch.stack([b["prompt"] for b in batch])
    V = torch.stack([b["spk"] for b in batch])
    # focus mask over label positions (label p = speech token p): tokens where a
    # target letter is spoken (from align.py), widened by FOCUS_PAD each side
    Fm = torch.zeros(len(batch), int(sl.max()) - 1)
    for i, b in enumerate(batch):
        for _c, s0, s1 in b.get("focus", ()):
            Fm[i, max(0, s0 - FOCUS_PAD) : min(int(sl[i]) - 1, s1 + FOCUS_PAD)] = 1.0
    return T, tl, S, sl, P, V, Fm


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("items")
    ap.add_argument("out")
    ap.add_argument("--steps", type=int, default=1500)
    ap.add_argument("--batch", type=int, default=4)
    ap.add_argument("--accum", type=int, default=4)
    ap.add_argument("--lr", type=float, default=2e-3)
    ap.add_argument("--l2", type=float, default=1e-3, help="pull offsets toward 0 (relative to row norm^2)")
    ap.add_argument("--eval_every", type=int, default=100)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--letters", default="".join(TARGETS), help="subset of TARGETS to train")
    ap.add_argument("--focus", default=None, help="spans file from align.py")
    ap.add_argument("--focus_w", type=float, default=0.0, help="loss weight on focus tokens (0 = plain CE)")
    a = ap.parse_args()

    os.environ["BANGLABOX_GRAPHEME_ROWS"] = "__none__"  # start from the shipped/patched rows
    from tokenizers import Tokenizer
    from app.pipeline.banglabox_engine import BanglaBoxEngine

    train_letters = [c for c in TARGETS if c in a.letters]
    rng = random.Random(a.seed)
    torch.manual_seed(a.seed)

    pool = torch.load(a.items)  # donor indices refer to this list; never reorder it
    items = build_prompts(pool)
    if a.focus:
        spans = torch.load(a.focus)
        for it in items:
            it["focus"] = [x for x in spans.get(it["id"], ()) if x[0] in train_letters]
        items = [it for it in items if it["focus"]]
        print(f"items with aligned focus spans: {len(items)}", flush=True)
    print(f"items with same-speaker prompts: {len(items)}", flush=True)

    eng = BanglaBoxEngine()
    kit = eng._ensure_loaded()
    m = kit.m
    m.s3gen.cpu()
    m.ve.cpu()
    torch.cuda.empty_cache()
    dev = torch.device("cuda")

    peft_t3 = m.t3
    t3 = peft_t3.base_model.model  # T3 with LoRA layers injected
    hp = t3.hp
    for p in peft_t3.parameters():
        p.requires_grad_(False)
    t3.tfmr.config._attn_implementation = "sdpa"
    t3.tfmr.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    t3.tfmr.train()

    snap = Path(kit.root)
    vocab = Tokenizer.from_file(str(snap / "pretrained_models" / "tokenizer.json")).get_vocab()
    tids = [vocab[c] for c in TARGETS]
    emb_w = [p for n, p in peft_t3.named_parameters() if "text_emb" in n and "modules_to_save" in n][0]
    base_rows = emb_w[tids].detach().clone().float()
    row_norm2 = base_rows.pow(2).sum(-1).mean()
    lookup = torch.full((emb_w.shape[0],), -1, dtype=torch.long, device=dev)
    lookup[torch.tensor(tids, device=dev)] = torch.arange(len(tids), device=dev)
    delta = torch.zeros_like(base_rows, device=dev, requires_grad=True)

    def hook(_mod, inp, out):
        tok = inp[0]
        k = lookup[tok]
        mask = (k >= 0).unsqueeze(-1)
        add = delta[k.clamp(min=0)].to(out.dtype)
        return out + add * mask

    t3.text_emb.register_forward_hook(hook)

    # Per-letter index; letters are sampled uniformly so rare ঢ / ঢ় are not
    # drowned out by খ. Held-out set: up to 40 items per letter.
    rng.shuffle(items)
    by_letter = {c: [] for c in TARGETS}
    for it in items:
        toks = set(it["text_tokens"].tolist())
        it["letters"] = [c for c, t in zip(TARGETS, tids) if t in toks]
        for c in it["letters"]:
            by_letter[c].append(it)
    val_sets, val_ids = {}, set()
    for c in TARGETS:
        cand = [it for it in by_letter[c] if it["id"] not in val_ids]
        n = min(40, len(cand) // 8)
        val_sets[c] = cand[:n]
        val_ids.update(it["id"] for it in cand[:n])
    train_by = {c: [it for it in by_letter[c] if it["id"] not in val_ids] for c in TARGETS}
    train_by = {c: v for c, v in train_by.items() if v and c in train_letters}
    val_sets = {c: v for c, v in val_sets.items() if c in train_letters}
    print("train per letter", {c: len(v) for c, v in train_by.items()}, flush=True)
    print("val per letter", {c: len(v) for c, v in val_sets.items()}, flush=True)
    vrng = random.Random(1)
    for v in val_sets.values():  # fixed prompts so val loss is comparable across steps
        for it in v:
            it["prompt"], it["spk"] = make_prompt(pool, it, vrng)

    opt = torch.optim.Adam([delta], lr=a.lr)
    sched = torch.optim.lr_scheduler.LambdaLR(
        opt, lambda s: min(1.0, (s + 1) / 50) * 0.5 * (1 + math.cos(math.pi * min(s, a.steps) / a.steps))
    )

    def run(batch, focus_only=False):
        T, tl, S, sl, P, V, Fm = (x.to(dev) for x in collate(batch, hp))
        cond = sys.modules[type(t3).__module__].T3Cond(
            speaker_emb=V,
            cond_prompt_speech_tokens=P,
            emotion_adv=0.5 * torch.ones(len(batch), 1, 1, device=dev),
        )
        with torch.autocast("cuda", dtype=torch.bfloat16):
            out = t3.forward(
                t3_cond=cond, text_tokens=T, text_token_lens=tl, speech_tokens=S, speech_token_lens=sl, training=True
            )
        logits = out.speech_logits[:, :-1].float()
        labels = S[:, 1:].clone()
        pad = torch.arange(labels.size(1), device=dev)[None] >= (sl[:, None] - 1)
        labels[pad] = -100
        ce = F.cross_entropy(logits.transpose(1, 2), labels, ignore_index=-100, reduction="none")
        valid = (~pad).float()
        Fm = Fm * valid
        focus_ce = (ce * Fm).sum() / Fm.sum().clamp(min=1)
        if focus_only:
            return focus_ce
        plain = (ce * valid).sum() / valid.sum()
        return plain + a.focus_w * focus_ce

    def evaluate():
        """Mean val loss per letter, and their average (the selection metric)."""
        res = {}
        with torch.no_grad():
            for c, v in val_sets.items():
                if not v:
                    continue
                tot = 0.0
                for i in range(0, len(v), a.batch):
                    b = v[i : i + a.batch]
                    tot += run(b, focus_only=bool(a.focus)).item() * len(b)
                res[c] = tot / len(v)
        return sum(res.values()) / len(res), res

    def fmt(res):
        return " ".join(f"{c}:{x:.4f}" for c, x in res.items())

    v0, base_res = evaluate()
    print(f"step 0  val {v0:.4f}  {fmt(base_res)}", flush=True)
    best_res, best_step = dict(base_res), {c: 0 for c in base_res}
    best_delta = delta.detach().clone()
    t0, step, accum_loss = time.time(), 0, 0.0
    letters = list(train_by)
    trainable = torch.tensor([c in train_letters for c in TARGETS], device=dev, dtype=torch.float32)[:, None]
    while step < a.steps:
        for _ in range(a.accum):
            batch = []
            for _ in range(a.batch):
                batch.append(rng.choice(train_by[rng.choice(letters)]))
            for it in batch:
                it["prompt"], it["spk"] = make_prompt(pool, it, rng)
            loss = run(batch) / a.accum
            loss = loss + a.l2 * delta.pow(2).sum(-1).mean() / row_norm2 / a.accum
            loss.backward()
            accum_loss += loss.item()
        delta.grad *= trainable  # untrained letters keep zero offset
        opt.step()
        sched.step()
        opt.zero_grad(set_to_none=True)
        step += 1
        if step % 10 == 0:
            el = time.time() - t0
            print(
                f"step {step}  loss {accum_loss / 10:.4f}  |delta|/|row| "
                f"{(delta.norm(dim=-1) / base_rows.norm(dim=-1)).tolist()}  "
                f"{el / step:.2f}s/step  mem {torch.cuda.max_memory_allocated() / 2**30:.1f}G",
                flush=True,
            )
            accum_loss = 0.0
        if step % a.eval_every == 0 or step == a.steps:
            v, res = evaluate()
            improved = []
            for c, x in res.items():
                if x < best_res[c]:
                    i = TARGETS.index(c)
                    best_res[c], best_step[c] = x, step
                    best_delta[i] = delta.detach()[i]
                    improved.append(c)
            if improved:
                save(a.out, base_rows, best_delta, best_res, best_step, base_res)
            print(f"step {step}  val {v:.4f}  {fmt(res)}  improved: {' '.join(improved) or '-'}", flush=True)
    print("DONE base", fmt(base_res), flush=True)
    print("DONE best", fmt(best_res), {c: best_step[c] for c in best_res}, flush=True)


def save(path, base_rows, delta, best_res, best_step, base_res):
    # Only letters whose held-out loss actually improved get a new row.
    rows = {
        c: (base_rows[i] + delta[i].to(base_rows.device)).cpu()
        for i, c in enumerate(TARGETS)
        if c in best_res and best_step[c] > 0
    }
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    torch.save({"rows": rows, "val_loss": best_res, "base_loss": base_res, "step": best_step}, path)


if __name__ == "__main__":
    main()
