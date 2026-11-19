"""Score generated eval sets (gen_eval.py) with a Bangla ASR model.

Usage:
  python tools/banglabox_finetune/judge.py ASR DIR [DIR ...]
  python tools/banglabox_finetune/judge.py ASR --corpus N     # ASR ceiling on real corpus audio

ASR: w2v  = arijitx/wav2vec2-xls-r-300m-bengali (CTC, character level)
     tug  = bengaliAI/tugstugi_bengaliai-asr_whisper-medium
     wl3  = faster-whisper large-v3 (the app's transcriber)

Metric per item: target letter present in the transcript (letter) and target
word present (word). Reported per letter, split by short vs long reference.
"""
import glob
import io
import json
import random
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

import numpy as np
import soundfile as sf
import torch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def canon(s: str) -> str:
    s = unicodedata.normalize("NFC", s)
    for a, b in (("ঢ়", "ঢ়"), ("ড়", "ড়"), ("য়", "য়")):
        s = s.replace(a, b)
    return s


def load_asr(kind: str):
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    if kind == "w2v":
        from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor

        rid = "arijitx/wav2vec2-xls-r-300m-bengali"
        proc = Wav2Vec2Processor.from_pretrained(rid)
        model = Wav2Vec2ForCTC.from_pretrained(rid).to(dev).eval()

        def run(wav16):
            x = proc(wav16, sampling_rate=16000, return_tensors="pt").input_values.to(dev)
            with torch.no_grad():
                ids = model(x).logits.argmax(-1)[0]
            return proc.decode(ids)

        return run
    if kind == "tug":
        # Direct generate(): the transformers ASR pipeline needs torchcodec,
        # whose DLLs fail to load on this machine.
        from transformers import WhisperForConditionalGeneration, WhisperProcessor

        rid = "bengaliAI/tugstugi_bengaliai-asr_whisper-medium"
        proc = WhisperProcessor.from_pretrained(rid)
        dt = torch.float16 if dev == "cuda" else torch.float32
        model = WhisperForConditionalGeneration.from_pretrained(rid, dtype=dt).to(dev).eval()
        tk = proc.tokenizer
        prompt = ["<|startoftranscript|>", "<|bn|>", "<|transcribe|>", "<|notimestamps|>"]
        dec = torch.tensor([[tk.convert_tokens_to_ids(t) for t in prompt]], device=dev)

        def run(wav16):
            f = proc(wav16, sampling_rate=16000, return_tensors="pt").input_features.to(dev, dt)
            with torch.no_grad():
                ids = model.generate(f, decoder_input_ids=dec, max_new_tokens=160)
            return proc.batch_decode(ids, skip_special_tokens=True)[0]

        return run
    if kind == "wl3":
        from app.pipeline.transcriber import SpeechTranscriber

        tr = SpeechTranscriber()
        tr._ensure_model()

        def run(wav16):
            segs, _ = tr._model.transcribe(wav16, language="bn", beam_size=5)
            return " ".join(s.text for s in segs)

        return run
    raise SystemExit(f"unknown ASR {kind}")


def to16k(wav, sr):
    import librosa

    if wav.ndim > 1:
        wav = wav.mean(1)
    if sr != 16000:
        wav = librosa.resample(wav.astype(np.float32), orig_sr=sr, target_sr=16000)
    return wav.astype(np.float32)


def score_dirs(asr, dirs):
    tables = {}
    for d in dirs:
        man = json.load(open(Path(d) / "manifest.json", encoding="utf-8"))
        res = defaultdict(lambda: [0, 0, 0])  # letter_hits, word_hits, n
        rows = []
        for it in man:
            wav, sr = sf.read(Path(d) / it["file"], dtype="float32")
            hyp = canon(asr(to16k(wav, sr)))
            letter, word = canon(it["letter"]), canon(it["word"])
            words = re.sub(r"[।,?!.\s]+", " ", hyp).split()
            grp = "long" if "merged" in it["ref"] else "short"
            r = res[(letter, grp)]
            r[0] += letter in hyp
            r[1] += word in words or word in hyp
            r[2] += 1
            rows.append([it["file"], letter, word, hyp])
        tables[d] = res
        json.dump(rows, open(Path(d) / f"asr_{sys.argv[1]}.json", "w", encoding="utf-8"), ensure_ascii=False, indent=0)
    letters = sorted({k[0] for t in tables.values() for k in t}, key=lambda c: "ঢঢ়ঘঝঠখধডভগজ".find(c))
    print("letter grp  " + "  ".join(f"{Path(d).name:>14}" for d in dirs) + "    (letter-present / word-correct)")
    for c in letters:
        for g in ("short", "long"):
            cells = []
            for d in dirs:
                lh, wh, n = tables[d].get((c, g), [0, 0, 0])
                cells.append(f"{lh:>2}/{n:<2} {wh:>2}/{n:<2}".rjust(14))
            print(f"{c:<6} {g:<5} " + "  ".join(cells))


def corpus_ceiling(asr, n):
    import pyarrow.parquet as pq

    letters = ["ঢ", "ঢ়", "ঘ", "ঝ", "ঠ", "খ", "ধ", "ড"]
    rows = []
    for f in sorted(glob.glob(str(ROOT / "tools/banglabox_finetune/data/data/gte-00[0-3].parquet"))):
        t = pq.read_table(f, columns=["text", "audio"])
        rows += list(zip(t.column("text").to_pylist(), t.column("audio").to_pylist()))
    random.seed(0)
    for c in letters:
        cand = [r for r in rows if c in canon(r[0])]
        random.shuffle(cand)
        hit = tot = 0
        for text, au in cand[:n]:
            wav, sr = sf.read(io.BytesIO(au["bytes"]), dtype="float32")
            hyp = canon(asr(to16k(wav, sr)))
            need = canon(text).count(c)
            hit += min(hyp.count(c), need)
            tot += need
        print(f"{c}: letter kept on REAL audio {hit}/{tot}", flush=True)


def main():
    kind = sys.argv[1]
    asr = load_asr(kind)
    if sys.argv[2] == "--corpus":
        corpus_ceiling(asr, int(sys.argv[3]))
    else:
        score_dirs(asr, sys.argv[2:])


if __name__ == "__main__":
    main()
