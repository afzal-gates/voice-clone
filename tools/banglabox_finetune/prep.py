"""Pre-compute training items for BanglaBox grapheme-row fine-tuning.

Reads Banglabox/bangla-corpus parquet shards, keeps utterances that contain
at least one target grapheme, and stores for each one exactly what inference
feeds T3:

  text_tokens   tokenizer(punc_norm("[bn]" + bn_norm.for_tts(text)))  (no SOT/EOT)
  speech_tokens S3 tokens of the utterance (16 kHz)                  (no BOS/EOS)
  prompt_tokens S3 tokens of the first 6 s (used as *another* item's prompt)
  ve            voice-encoder embedding (256,)
  shard         shard family (speaker grouping hint)

Usage:
  python tools/banglabox_finetune/prep.py OUT.pt shard1.parquet [shard2 ...]
"""
import io
import sys
import unicodedata
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import soundfile as sf
import torch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# ঢ ঢ় ঘ ঝ খ ঠ  (ঢ় precomposed U+09DD, as in the tokenizer vocab)
TARGETS = ["ঢ", "ঢ়", "ঘ", "ঝ", "খ", "ঠ"]
MIN_S, MAX_S = 1.0, 14.0
S3_SR = 16000
PROMPT_S = 6.0


def nfc(text: str) -> str:
    t = unicodedata.normalize("NFC", text)
    # Corpus/tokenizer use precomposed ঢ় (U+09DD) / ড় (U+09DC).
    return t.replace("ঢ়", "ঢ়").replace("ড়", "ড়")


def decode(audio: dict) -> np.ndarray | None:
    import librosa

    raw = audio["bytes"]
    try:
        wav, sr = sf.read(io.BytesIO(raw), dtype="float32", always_2d=True)
    except Exception:
        try:
            wav, sr = librosa.load(io.BytesIO(raw), sr=None, mono=False)
            wav = np.atleast_2d(wav).T
        except Exception:
            return None
    wav = wav.mean(axis=1)
    if sr != S3_SR:
        wav = librosa.resample(wav, orig_sr=sr, target_sr=S3_SR)
    return wav.astype(np.float32)


def main() -> None:
    out_path, shards = Path(sys.argv[1]), sys.argv[2:]
    import os

    os.environ["BANGLABOX_GRAPHEME_ROWS"] = "__none__"
    from app.pipeline.banglabox_engine import BanglaBoxEngine

    kit = BanglaBoxEngine()._ensure_loaded()
    m = kit.m
    m.t3.cpu()  # not needed here; free VRAM
    torch.cuda.empty_cache()
    tts_mod = sys.modules[type(m).__module__]
    from bn_norm import for_tts as norm  # inference dir is on sys.path after load

    items, seen = [], set()
    if out_path.exists():
        items = torch.load(out_path)
        seen = {it["id"] for it in items}
        print(f"resuming: {len(items)} items")
    for shard in shards:
        family = Path(shard).name.split("-")[0]
        pf = pq.ParquetFile(shard)
        kept = 0
        for rg in range(pf.metadata.num_row_groups):
            tab = pf.read_row_group(rg, columns=["id", "text"])
            ids, texts = tab.column("id").to_pylist(), [nfc(t) for t in tab.column("text").to_pylist()]
            want = [i for i, t in enumerate(texts) if ids[i] not in seen and any(c in t for c in TARGETS)]
            if not want:
                continue
            audio = pf.read_row_group(rg, columns=["audio"]).column("audio").to_pylist()
            for i in want:
                wav = decode(audio[i])
                if wav is None or not (MIN_S <= len(wav) / S3_SR <= MAX_S):
                    continue
                text = texts[i]
                try:
                    t = norm(text) if norm else text
                except Exception as exc:  # bnnumerizer fails on some numbers
                    print(f"skip {ids[i]}: normaliser {exc!r}", flush=True)
                    continue
                t = t if t.strip().startswith("[bn]") else "[bn]" + t.strip()
                t = tts_mod.punc_norm(t)
                with torch.no_grad():
                    text_tokens = m.tokenizer.text_to_tokens(t).squeeze(0).cpu()
                    sp, _ = m.s3gen.tokenizer.forward([wav])
                    pr, _ = m.s3gen.tokenizer.forward([wav[: int(PROMPT_S * S3_SR)]], max_len=150)
                    ve = m.ve.embeds_from_wavs([wav], sample_rate=S3_SR)[0]
                items.append(
                    dict(
                        id=ids[i],
                        shard=family,
                        text=text,
                        text_tokens=text_tokens.to(torch.int32),
                        speech_tokens=sp.squeeze().cpu().to(torch.int32),
                        prompt_tokens=pr.squeeze().cpu().to(torch.int32),
                        ve=torch.from_numpy(np.asarray(ve, dtype=np.float32)),
                    )
                )
                seen.add(ids[i])
                kept += 1
        print(f"{Path(shard).name}: kept {kept}, total {len(items)}", flush=True)
        torch.save(items, out_path)
    counts = {c: sum(c in it["text"] for it in items) for c in TARGETS}
    print("DONE", len(items), counts, flush=True)


if __name__ == "__main__":
    main()
