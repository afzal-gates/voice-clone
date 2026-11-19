"""Find where each target letter is spoken, in speech-token positions.

For items from prep.py that contain the given letters, re-reads the audio,
CTC-force-aligns the normalised text with the wav2vec2 Bangla model and stores
a list of (letter, start_token, end_token) spans per item (S3 tokens, 25 Hz).
train_rows.py --focus uses these spans to weight the loss on the speech tokens
that actually carry the letter.

Usage: python tools/banglabox_finetune/align.py ITEMS.pt OUT.pt LETTERS [--max N]
  LETTERS e.g. "ঘঠ" ; --max caps items per letter
"""
import argparse
import glob
import io
import random
import sys
from pathlib import Path

import librosa
import numpy as np
import pyarrow.parquet as pq
import soundfile as sf
import torch
from torchaudio.functional import forced_align

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from app.pipeline.bn_ctc_scorer import canon  # noqa: E402

TOKEN_HZ = 25  # S3 speech tokens
W2V_HZ = 50  # wav2vec2 frame rate (20 ms)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("items")
    ap.add_argument("out")
    ap.add_argument("letters")
    ap.add_argument("--max", type=int, default=3000)
    a = ap.parse_args()
    letters = [canon(c) for c in a.letters]

    snap = next((ROOT / "models/huggingface/hub/models--Banglabox--chatterbox-bangla-tts/snapshots").iterdir())
    sys.path.insert(0, str(snap / "inference"))
    from bn_norm import for_tts as norm
    from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor

    rid = "arijitx/wav2vec2-xls-r-300m-bengali"
    proc = Wav2Vec2Processor.from_pretrained(rid)
    model = Wav2Vec2ForCTC.from_pretrained(rid).half().cuda().eval()
    vocab = proc.tokenizer.get_vocab()
    delim, blank = vocab[proc.tokenizer.word_delimiter_token], proc.tokenizer.pad_token_id

    items = torch.load(a.items)
    random.seed(0)
    chosen = {}
    for c in letters:
        cand = [i for i, it in enumerate(items) if c in canon(it["text"])]
        random.shuffle(cand)
        for i in cand[: a.max]:
            chosen[i] = True
    want_ids = {items[i]["id"]: i for i in chosen}
    print(f"items to align: {len(want_ids)}", flush=True)

    spans = {}
    done = 0
    for f in sorted(glob.glob(str(HERE / "data/data/*.parquet"))):
        pf = pq.ParquetFile(f)
        for rg in range(pf.num_row_groups):
            ids = pf.read_row_group(rg, columns=["id"]).column("id").to_pylist()
            hit = [k for k, x in enumerate(ids) if x in want_ids]
            if not hit:
                continue
            audio = pf.read_row_group(rg, columns=["audio"]).column("audio").to_pylist()
            for k in hit:
                idx = want_ids[ids[k]]
                it = items[idx]
                try:
                    text = canon(norm(it["text"]))
                except Exception:
                    continue
                tgt, pos = [], []  # CTC targets and their char positions in text
                for j, ch in enumerate(text):
                    if ch.isspace():
                        if tgt and tgt[-1] != delim:
                            tgt.append(delim)
                            pos.append(-1)
                    elif ch in vocab:
                        tgt.append(vocab[ch])
                        pos.append(j)
                if not tgt:
                    continue
                wav, sr = sf.read(io.BytesIO(audio[k]["bytes"]), dtype="float32")
                if wav.ndim > 1:
                    wav = wav.mean(1)
                w16 = librosa.resample(wav, orig_sr=sr, target_sr=16000)
                x = proc(w16, sampling_rate=16000, return_tensors="pt").input_values.half().cuda()
                with torch.inference_mode():
                    lp = model(x).logits.float().log_softmax(-1).cpu()
                if lp.shape[1] < len(tgt):
                    continue
                try:
                    path, _ = forced_align(lp, torch.tensor([tgt], dtype=torch.int32), blank=blank)
                except Exception:
                    continue
                path = path[0].tolist()
                # frames per target index: walk the path, a new target starts at a
                # non-blank frame differing from the previous frame (or after blank)
                t_idx, prev, frames = -1, blank, {}
                for fr, tok in enumerate(path):
                    if tok != blank and (tok != prev):
                        t_idx += 1
                    if tok != blank:
                        frames.setdefault(t_idx, []).append(fr)
                    prev = tok
                out = []
                n_tok = len(it["speech_tokens"])
                for ti, (tid, j) in enumerate(zip(tgt, pos)):
                    if j < 0 or text[j] not in letters or ti not in frames:
                        continue
                    f0, f1 = min(frames[ti]), max(frames[ti])
                    s0 = int(f0 * TOKEN_HZ / W2V_HZ)
                    s1 = int(f1 * TOKEN_HZ / W2V_HZ) + 1
                    if s0 < n_tok:
                        out.append((text[j], s0, min(s1, n_tok)))
                if out:
                    spans[it["id"]] = out
                done += 1
                if done % 200 == 0:
                    print(f"aligned {done}/{len(want_ids)}", flush=True)
    torch.save(spans, a.out)
    per = {c: sum(1 for v in spans.values() for s in v if s[0] == c) for c in letters}
    print(f"DONE items {len(spans)} spans {per}", flush=True)


if __name__ == "__main__":
    main()
