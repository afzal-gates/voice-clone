"""Codec ceiling: does a letter survive S3 speech tokens + S3Gen vocoder?

Takes real corpus utterances, encodes them to S3 speech tokens, decodes back
with S3Gen (same clip as voice reference) and scores original vs round-trip
with the wav2vec2 judge. If a letter is lost in the round trip, no T3 (text to
token) training can fix it.

Usage: python tools/banglabox_finetune/codec_ceiling.py [N_PER_LETTER]
"""
import glob
import io
import random
import sys
from pathlib import Path

import librosa
import numpy as np
import soundfile as sf
import torch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))
from judge import canon, load_asr  # noqa: E402

LETTERS = ["ঘ", "ঢ", "ঠ", "খ", "ঝ", "ধ", "ক", "গ"]


def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 12
    import pyarrow.parquet as pq
    from app.pipeline.banglabox_engine import BanglaBoxEngine

    eng = BanglaBoxEngine()
    kit = eng._ensure_loaded()
    s3gen = kit.m.s3gen
    asr = load_asr("w2v")

    rows = []
    for f in sorted(glob.glob(str(HERE / "data/data/gte-00[0-3].parquet"))):
        t = pq.read_table(f, columns=["text", "audio"])
        rows += list(zip(t.column("text").to_pylist(), t.column("audio").to_pylist()))
    random.seed(1)
    for c in LETTERS:
        cand = [r for r in rows if c in canon(r[0])]
        random.shuffle(cand)
        h_orig = h_rt = tot = 0
        for text, au in cand[:n]:
            wav, sr = sf.read(io.BytesIO(au["bytes"]), dtype="float32")
            if wav.ndim > 1:
                wav = wav.mean(1)
            w16 = librosa.resample(wav, orig_sr=sr, target_sr=16000)
            w24 = librosa.resample(wav, orig_sr=sr, target_sr=24000)
            with torch.inference_mode():
                toks, _ = s3gen.tokenizer.forward([w16])
                ref = s3gen.embed_ref(w24[: 10 * 24000], 24000, device=kit.device)
                out, _ = s3gen.inference(speech_tokens=toks[0].to(kit.device), ref_dict=ref)
            rt = librosa.resample(out.squeeze().float().cpu().numpy(), orig_sr=24000, target_sr=16000)
            need = canon(text).count(c)
            h_orig += min(canon(asr(w16)).count(c), need)
            h_rt += min(canon(asr(rt)).count(c), need)
            tot += need
        print(f"{c}: original {h_orig}/{tot}   codec round-trip {h_rt}/{tot}", flush=True)


if __name__ == "__main__":
    main()
