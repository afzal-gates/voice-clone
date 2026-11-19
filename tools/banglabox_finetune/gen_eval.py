"""Generate a fixed evaluation set with BanglaBox (paired seeds).

Usage:
  python tools/banglabox_finetune/gen_eval.py OUT_DIR [--rows PATH|none] [--samples N]

Writes OUT_DIR/<case>__<k>__<ref>.wav and OUT_DIR/manifest.json. Same seeds
for every run, so two runs (e.g. base vs fine-tuned rows) differ only by the
model change.
"""
import argparse
import json
import os
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# (target letter, sentence, target word). Letters with their own non-initial
# and utterance-initial examples.
CASES = [
    ("ঢ", "ঢাকা শহরে অনেক মানুষ বাস করে।", "ঢাকা"),
    ("ঢ", "নদীতে বড় বড় ঢেউ উঠছে।", "ঢেউ"),
    ("ঢ", "সে দরজা দিয়ে ঘরে ঢুকল।", "ঢুকল"),
    ("ঢ", "আমরা আগামীকাল ঢাকায় যাব।", "ঢাকায়"),
    ("ঢ়", "আকাশটা গাঢ় নীল রঙের হয়ে গেছে।", "গাঢ়"),
    ("ঢ়", "আষাঢ় মাসে প্রচুর বৃষ্টি হয়।", "আষাঢ়"),
    ("ঢ়", "তার মনোবল খুব দৃঢ়।", "দৃঢ়"),
    ("ঘ", "ঘরের ভেতরে কেউ নেই।", "ঘরের"),
    ("ঘ", "রাতে আমি অনেকক্ষণ ঘুমিয়েছি।", "ঘুমিয়েছি"),
    ("ঘ", "আমার একটা নতুন ঘড়ি আছে।", "ঘড়ি"),
    ("ঘ", "মেঘ করেছে, বৃষ্টি হবে।", "মেঘ"),
    ("ঝ", "ঝড়ের কারণে স্কুল বন্ধ ছিল।", "ঝড়ের"),
    ("ঝ", "আমি তোমার কথা বুঝতে পারছি।", "বুঝতে"),
    ("ঝ", "বাজারে মাছের ঝোল খুব মজার।", "ঝোল"),
    ("ঝ", "পাহাড় থেকে ঝরনা নেমে এসেছে।", "ঝরনা"),
    ("ঠ", "ঠান্ডা পানি খেতে ভালো লাগে।", "ঠান্ডা"),
    ("ঠ", "সে সকালে খুব তাড়াতাড়ি উঠে পড়ে।", "উঠে"),
    ("ঠ", "ছেলেটা মাঠে খেলছে।", "মাঠে"),
    ("খ", "খবরের কাগজ পড়তে ভালো লাগে।", "খবরের"),
    ("খ", "আমি এখন ভাত খাই।", "খাই"),
    ("খ", "পাখিরা গাছে বসে আছে।", "পাখিরা"),
    # controls (letters not trained)
    ("ধ", "ধান কাটার মৌসুম এসে গেছে।", "ধান"),
    ("ধ", "আমাদের বাড়ি নদীর ধারে।", "ধারে"),
    ("ড", "ডাক্তার রোগী দেখছেন।", "ডাক্তার"),
    ("ভ", "ভালো করে পড়াশোনা করো।", "ভালো"),
    ("গ", "গরম ভাত খেতে ভালো লাগে।", "গরম"),
    ("জ", "জানালা খুলে দাও।", "জানালা"),
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--rows", default="none")
    ap.add_argument("--samples", type=int, default=2)
    ap.add_argument("--best_of", type=int, default=1)
    ap.add_argument("--lora", default="none", help="LoRA patch from train_lora.py")
    ap.add_argument("--refs", default="ref_male.wav,ref_female.wav,reference_merged.wav")
    a = ap.parse_args()
    os.environ["BANGLABOX_GRAPHEME_ROWS"] = a.rows if a.rows != "none" else "__none__"
    os.environ["BANGLABOX_BEST_OF"] = str(a.best_of)
    os.environ["BANGLABOX_BEST_OF_HARD"] = str(a.best_of)
    os.environ["BANGLABOX_LORA_PATCH"] = a.lora if a.lora != "none" else "__none__"

    import soundfile as sf
    import torch
    from app.pipeline.banglabox_engine import BanglaBoxEngine

    eng = BanglaBoxEngine()
    kit = eng._ensure_loaded()
    voices = Path(kit.root) / "voices"
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    manifest = []
    for ci, (letter, text, word) in enumerate(CASES):
        for ref in a.refs.split(","):
            for k in range(a.samples):
                torch.manual_seed(1000 * ci + 17 * k + len(ref))
                wav, sr = eng.synthesize(text, str(voices / ref))
                name = f"{ci:02d}__{k}__{Path(ref).stem}.wav"
                sf.write(out / name, wav, sr)
                manifest.append(
                    dict(file=name, letter=unicodedata.normalize("NFC", letter), text=text, word=word, ref=ref)
                )
        print(f"{ci + 1}/{len(CASES)} {letter} {word}", flush=True)
    json.dump(manifest, open(out / "manifest.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
