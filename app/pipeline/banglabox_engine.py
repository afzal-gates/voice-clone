"""BanglaBox — Bangla zero-shot voice cloning on a fine-tuned Chatterbox.

Model: ``Banglabox/chatterbox-bangla-tts`` on Hugging Face (MIT).
Paper: "BanglaBox: A Phonetically-Balanced Corpus and Data-Efficient
Foundation-Model Adaptation for Bangla Text-to-Speech with Zero-Shot Voice
Cloning" (arXiv:2610.09211).

The repo ships everything needed for inference:

* ``pretrained_models/``  base Chatterbox weights (T3, S3Gen, voice encoder)
  plus the Bangla-extended ``tokenizer.json`` (vocab 2530).
* ``checkpoint/adapter/`` PEFT LoRA adapter for T3 (r=96) with trained
  ``text_emb`` / ``text_head``.
* ``inference/``          vendored Chatterbox source (``src.chatterbox_``),
  ``infer.py`` (the authors' locked inference pipeline) and ``bn_norm.py``
  (Bangla text normalisation).

Instead of reimplementing the pipeline, this module imports the authors'
``infer.py`` from the downloaded snapshot and reuses its ``BanglaTTS``
class (locked sampling parameters, grapheme repair, text normalisation and
onset trimming).  Only the constructor is replaced, because upstream
expects a flattened folder layout that differs from the HF repo layout.

Output: 24 kHz mono float32.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Optional

import numpy as np
import torch

from app.config import settings

logger = logging.getLogger(__name__)

# Sentences are generated one at a time: Chatterbox caps a single
# generation at 1000 speech tokens (~40 s), and on long input it skips
# words or stops early. Short sentences are packed together up to
# _PACK_CHARS; a single sentence longer than _MAX_CHUNK_CHARS is split at a
# comma / space near its middle.
_MAX_CHUNK_CHARS = 150
_PACK_CHARS = 90
# A take that still misses words is regenerated as two halves, at most this
# many times deep (so a chunk becomes at most 8 pieces).
_MAX_SPLIT_DEPTH = 3
# Extra silence between chunks. BanglaTTS._trim already pads each chunk
# with 80 ms lead + 50 ms tail, giving ~200 ms total (paper's inter-chunk pause).
_CHUNK_GAP_S = 0.07
# Sentence terminators: Bangla danda / double danda, ?, !, newline.
# "." is deliberately excluded (abbreviations like "ড." and decimals).
_SENTENCE_SPLIT = re.compile(r"(?<=[।॥?!])\s+|\n+")
_BENGALI_CHAR = re.compile(r"[ঀ-৿]")
# Grapheme repair re-applied at load. Upstream also maps খ -> ক, which
# destroys the aspirated খ embedding shipped in the adapter (see
# BanglaBoxEngine._patch_graphemes), so it is intentionally left out.
_GRAPHEME_REMAP = {"ঢ": "ধ"}
# The adapter's খ row is ক + aspiration offset. Pushing it 20% further from ক
# (খ = ক + 1.2 * (খ_adapter - ক)) measured best in a Whisper sweep
# (β 0.6 / 0.8 / 1.0 / 1.2): lower values slide back toward ক.
_KHA_ASPIRATION_BOOST = 1.2
# Letters the model still gets wrong most often (ঘ devoiced to খ/ক, ঢ/ঢ়
# blurred toward ধ/র). Sentences containing them get more re-ranked takes.
_HARD_LETTERS = re.compile("[ঘঢঢ়]|ঢ়")


# Re-ranking stops early once a take keeps every watched letter and the
# recogniser's character error rate is at most _EARLY_STOP_CER.
_WATCHED = "ঘঢঢ়খঠঝ"  # ঘ ঢ ঢ় খ ঠ ঝ
_EARLY_STOP_CER = 0.10


def _edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _missing_words(got: str, words: list[str]) -> list[str]:
    """Words of the script the recogniser did not hear at all.

    ``got`` is the transcript's Bangla letters (spaces removed: the recogniser
    often merges or splits words), ``words`` the script's words as Bangla
    letters. Characters are aligned by edit distance; a word counts as missing
    when at least 60% of its letters are deletions (a substituted letter is a
    mispronunciation, not a skip).
    """
    ref = "".join(words)
    owner = [i for i, w in enumerate(words) for _ in w]
    n, m = len(ref), len(got)
    if not n:
        return []
    d = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        d[i][0] = i
    for j in range(m + 1):
        d[0][j] = j
    for i in range(1, n + 1):
        ri, row, up = ref[i - 1], d[i], d[i - 1]
        for j in range(1, m + 1):
            row[j] = min(up[j] + 1, row[j - 1] + 1, up[j - 1] + (ri != got[j - 1]))
    deleted = [0] * len(words)
    i, j = n, m
    while i > 0:
        if j > 0 and d[i][j] == d[i - 1][j - 1] + (ref[i - 1] != got[j - 1]):
            i, j = i - 1, j - 1
        elif d[i][j] == d[i - 1][j] + 1:
            deleted[owner[i - 1]] += 1
            i -= 1
        else:
            j -= 1
    return [w for w, k in zip(words, deleted) if k >= 0.6 * len(w)]


def _good_enough(hyp: str, want: str) -> bool:
    if any(hyp.count(c) < want.count(c) for c in _WATCHED):
        return False
    return _edit_distance(hyp, want) <= _EARLY_STOP_CER * max(1, len(want))


# Sentence-final ল / ত tend to get a released vowel (হাত -> "হাতো",
# কাল -> "কালো") or get clipped; such sentences get the larger take count.
_HARD_FINAL = re.compile(r"[লতৎ][\s।॥?!.,]*$")


# Final sounds that must join their vowel without a pause (no stop closure).
_JOINABLE_FINALS = set("লনমরংণ")  # ল ন ম র ং ণ


def _last_word(text: str) -> str:
    words = re.findall(r"[ঀ-৿]+", text)
    return words[-1] if words else ""


# Pronunciation lexicon: written word -> respelling the model says correctly.
# Words absent from the training corpus get guessed: দাবানল (not in the
# corpus) came out as দাবানলো / দাবান্ড; respelled "দাবা নল" it is right in
# 16/24 single takes vs 7/24. Matched at word start, so inflected forms
# (দাবানলের, দাবানলে) are covered. Extend via BANGLABOX_LEXICON (JSON object).
# নাতনি (one corpus hit) is read with a vowel after ত ("না-তু-নি"); with
# hasanta the vowel is gone in 6/6 takes (the closure is then too long, which
# _shorten_t_closures fixes).
_BUILTIN_LEXICON = {"দাবানল": "দাবা নল", "নাতনি": "নাত্নি", "নাতনী": "নাত্নী"}
_lexicon_cache: tuple[float, dict[str, str]] | None = None


def _lexicon() -> dict[str, str]:
    global _lexicon_cache
    lex = dict(_BUILTIN_LEXICON)
    path = Path(settings.BANGLABOX_LEXICON)
    if path.is_file():
        mtime = path.stat().st_mtime
        if _lexicon_cache is None or _lexicon_cache[0] != mtime:
            try:
                import json  # noqa: WPS433

                user = json.loads(path.read_text(encoding="utf-8"))
                _lexicon_cache = (mtime, {str(k): str(v) for k, v in user.items()})
            except Exception as exc:
                logger.warning("Ignoring BanglaBox lexicon %s: %s", path, exc)
                _lexicon_cache = (mtime, {})
        lex.update(_lexicon_cache[1])
    return lex


def _apply_lexicon(text: str) -> str:
    import unicodedata  # noqa: WPS433

    text = unicodedata.normalize("NFC", text)
    for word, say in sorted(_lexicon().items(), key=lambda kv: -len(kv[0])):
        word = unicodedata.normalize("NFC", word)
        text = re.sub(rf"(?<![ঀ-৿]){re.escape(word)}", say, text)
    return text


def _trim_edges(w: np.ndarray, sr: int) -> np.ndarray:
    """Trim leading / trailing silence (replaces BanglaTTS._trim).

    Upstream cuts the tail at the last 25 ms window above RMS 0.03 plus 60 ms,
    which clips soft word-final consonants: ভয়ংকর came out as "ভয়ংক". Here
    the tail threshold is 0.008 and 150 ms are kept after it.
    """
    w = np.asarray(w, dtype=np.float32)
    n = int(sr * 0.010)
    st = 0
    for i in range(0, max(0, len(w) - 2 * n), n):
        if np.sqrt((w[i : i + 2 * n] ** 2).mean()) > 0.012:
            st = max(0, i - int(sr * 0.03))
            break
    sp = w[st:].copy()
    n2 = int(sr * 0.025)
    end = len(sp)
    for j in range(len(sp) - n2, 3 * n2, -n2):
        if np.sqrt((sp[j : j + n2] ** 2).mean()) > 0.008:
            end = min(len(sp), j + n2 + int(sr * 0.15))
            break
    sp = sp[:end]
    fi = min(len(sp), int(sr * 0.015))
    sp[:fi] *= np.linspace(0, 1, fi, dtype=np.float32) ** 0.5
    fo = min(len(sp), int(sr * 0.03))
    sp[len(sp) - fo :] *= np.linspace(1, 0, fo, dtype=np.float32)
    return np.concatenate([np.zeros(int(sr * 0.08), dtype=np.float32), sp, np.zeros(int(sr * 0.05), dtype=np.float32)])


def _halve(text: str) -> Optional[tuple[str, str]]:
    """Split *text* in two at the comma / semicolon (else space) nearest its
    middle. None when it is a single word."""
    text = text.strip()
    mid = len(text) / 2
    for seps in (",;:", " "):
        cuts = [i for i, ch in enumerate(text) if ch in seps and 0 < i < len(text) - 1]
        if cuts:
            cut = min(cuts, key=lambda i: abs(i - mid))
            head, tail = text[: cut + 1].strip(), text[cut + 1 :].strip()
            if _BENGALI_CHAR.search(head) and _BENGALI_CHAR.search(tail):
                return head, tail
    return None


def _split_long(sentence: str) -> list[str]:
    if len(sentence) <= _MAX_CHUNK_CHARS:
        return [sentence]
    halves = _halve(sentence)
    if halves is None:
        return [sentence]
    return _split_long(halves[0]) + _split_long(halves[1])


def _split_text(text: str) -> list[str]:
    """Split *text* into sentence chunks; every character of *text* except
    whitespace ends up in exactly one chunk, in order."""
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text) if s and s.strip()]
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        for piece in _split_long(sentence):
            if current and len(current) + 1 + len(piece) > _PACK_CHARS:
                chunks.append(current)
                current = piece
            else:
                current = f"{current} {piece}".strip()
    if current:
        chunks.append(current)
    return chunks


# Runs of 7+ digits (phone / account / card numbers). BanglaBox's number
# normaliser (bnnumerizer) raises KeyError on them, so they are read digit
# by digit instead - which is also how such numbers are spoken.
_LONG_DIGIT_RUN = re.compile(r"[0-9০-৯]{7,}")
_BN_DIGIT_WORDS = ["শূন্য", "এক", "দুই", "তিন", "চার", "পাঁচ", "ছয়", "সাত", "আট", "নয়"]


def _spell_long_digit_runs(text: str) -> str:
    def spell(match: re.Match) -> str:
        words = []
        for ch in match.group(0):
            d = ord(ch) - (0x09E6 if "০" <= ch <= "৯" else ord("0"))
            words.append(_BN_DIGIT_WORDS[d])
        # Commas between groups of three give short pauses; an unbroken run
        # of 11 digit words comes out rushed and slurred.
        groups = [" ".join(words[i : i + 3]) for i in range(0, len(words), 3)]
        return ", ".join(groups)

    return _LONG_DIGIT_RUN.sub(spell, text)


def _ffmpeg_exe() -> str:
    """Return a usable ffmpeg binary (bundled imageio-ffmpeg preferred)."""
    try:
        import imageio_ffmpeg  # noqa: WPS433

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return settings.FFMPEG_PATH


class BanglaBoxEngine:
    """Lazy-loading wrapper around the BanglaBox inference kit."""

    def __init__(self) -> None:
        self._kit: object | None = None
        self._kit_module: ModuleType | None = None
        self._load_lock = threading.Lock()
        # Generation is not re-entrant (shared conditionals on the model).
        self._gen_lock = threading.Lock()
        self._device: str = "cuda" if torch.cuda.is_available() else "cpu"

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    @staticmethod
    def _snapshot_dir() -> Path:
        """Locate (or download) the model snapshot."""
        from huggingface_hub import snapshot_download  # noqa: WPS433

        repo_id = settings.BANGLABOX_MODEL
        if Path(repo_id).is_dir():  # explicit local path
            return Path(repo_id)
        offline = os.environ.get("HF_HUB_OFFLINE", "") == "1"
        try:
            path = snapshot_download(
                repo_id,
                token=settings.HF_TOKEN or None,
                local_files_only=offline,
                # Training code is not needed for inference.
                ignore_patterns=["training/*", "training/**"],
            )
        except Exception as exc:
            hint = (
                " Offline mode is on: download it first with "
                "`python scripts/download_models.py --model banglabox`."
                if offline
                else ""
            )
            raise RuntimeError(f"BanglaBox model '{repo_id}' not available: {exc}.{hint}") from exc
        return Path(path)

    @staticmethod
    def _import_infer(inference_dir: Path) -> ModuleType:
        """Import the authors' ``infer.py`` from the snapshot.

        ``infer.py`` puts its own folder on ``sys.path`` and imports the
        vendored Chatterbox as the top-level package ``src``.
        """
        existing = sys.modules.get("src")
        if existing is not None and not str(getattr(existing, "__file__", "") or "").startswith(
            str(inference_dir)
        ):
            raise RuntimeError(
                "Another top-level module named 'src' is already imported; "
                "BanglaBox's vendored code cannot be loaded alongside it."
            )
        spec = importlib.util.spec_from_file_location(
            "banglabox_infer", inference_dir / "infer.py"
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot import {inference_dir / 'infer.py'}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _patch_graphemes(t3: torch.nn.Module, tokenizer_json: Path) -> None:
        """Re-apply the authors' grapheme repair, minus their খ copy.

        Upstream ``infer.py`` copies ক's embedding row over খ at load
        (``REMAP_CHARS = {"ঢ": "ধ", "খ": "ক"}``).  The shipped adapter
        already holds a better খ — ``ক + 1.6 * voiceless_aspiration_vector``
        (see ``checkpoint/adapter/grapheme_remap.json``) — and the copy
        overwrites it, so every খ is spoken as ক.  Only ঢ ← ধ is applied
        here (a no-op safety net: that copy is already baked in).
        """
        from tokenizers import Tokenizer  # noqa: WPS433

        vocab = Tokenizer.from_file(str(tokenizer_json)).get_vocab()
        remap = {vocab[b]: vocab[d] for b, d in _GRAPHEME_REMAP.items() if b in vocab and d in vocab}
        kha, ka = vocab.get("খ"), vocab.get("ক")
        need = max([*remap, *remap.values(), kha or 0, ka or 0]) + 1
        with torch.no_grad():
            for name, param in t3.named_parameters():
                if not (
                    ("text_emb" in name or "text_head" in name)
                    and "modules_to_save" in name
                    and param.dim() == 2
                    and param.shape[0] >= need
                ):
                    continue
                for bad, donor in remap.items():
                    param[bad] = param[donor]
                if "text_emb" in name and kha is not None and ka is not None:
                    param[kha] = param[ka] + _KHA_ASPIRATION_BOOST * (param[kha] - param[ka])

    @staticmethod
    def _load_trained_rows(t3: torch.nn.Module, tokenizer_json: Path) -> None:
        """Override text-embedding rows with fine-tuned ones, if available.

        The file maps grapheme -> embedding row (trained against the frozen
        model by ``tools/banglabox_finetune/train_rows.py``). Rows replace
        whatever ``_patch_graphemes`` set for those graphemes.
        """
        path = Path(settings.BANGLABOX_GRAPHEME_ROWS)
        if not path.is_file():
            return
        from tokenizers import Tokenizer  # noqa: WPS433

        try:
            rows = torch.load(path, map_location="cpu")["rows"]
        except Exception as exc:  # corrupt / incompatible file: keep defaults
            logger.warning("Ignoring BanglaBox grapheme rows %s: %s", path, exc)
            return
        vocab = Tokenizer.from_file(str(tokenizer_json)).get_vocab()
        with torch.no_grad():
            for name, param in t3.named_parameters():
                if "text_emb" in name and "modules_to_save" in name and param.dim() == 2:
                    for char, row in rows.items():
                        if char in vocab and row.shape[-1] == param.shape[1]:
                            param[vocab[char]] = row.to(param.dtype)
        logger.info("BanglaBox: applied fine-tuned rows for %s", " ".join(rows))

    @staticmethod
    def _load_lora_patch(t3: torch.nn.Module) -> None:
        """Replace LoRA B matrices with ones from tools/banglabox_finetune/train_lora.py."""
        path = Path(settings.BANGLABOX_LORA_PATCH)
        if not path.is_file():
            return
        try:
            patch = torch.load(path, map_location="cpu")["lora_B"]
        except Exception as exc:
            logger.warning("Ignoring BanglaBox LoRA patch %s: %s", path, exc)
            return
        params = dict(t3.named_parameters())
        if not all(n in params and params[n].shape == w.shape for n, w in patch.items()):
            logger.warning("Ignoring BanglaBox LoRA patch %s: tensor names/shapes do not match", path)
            return
        with torch.no_grad():
            for n, w in patch.items():
                params[n].copy_(w.to(params[n].dtype))
        logger.info("BanglaBox: applied LoRA patch %s (%d tensors)", path, len(patch))

    def _ensure_loaded(self) -> object:
        if self._kit is not None:
            return self._kit
        with self._load_lock:
            if self._kit is not None:
                return self._kit

            snap = self._snapshot_dir()
            logger.info("Loading BanglaBox from %s on %s", snap, self._device)

            try:
                infer = self._import_infer(snap / "inference")
                self._kit_module = infer
            except ImportError as exc:
                raise RuntimeError(
                    f"BanglaBox dependency missing ({exc}). Run: pip install "
                    "peft diffusers conformer s3tokenizer resemble-perth "
                    "bnnumerizer bnunicodenormalizer pyloudnorm"
                ) from exc
            if infer._stage2_norm is None:
                logger.warning(
                    "BanglaBox text normalisation unavailable "
                    "(pip install bnnumerizer bnunicodenormalizer) — numbers "
                    "and abbreviations will not be expanded."
                )

            mdir = snap / "pretrained_models"
            adapter = snap / "checkpoint" / "adapter"
            vocab = int((snap / "checkpoint" / "NEW_VOCAB_SIZE.txt").read_text().strip())

            # Same steps as infer.BanglaTTS.__init__, with repo paths.
            base = infer.ChatterboxTTS.from_local(str(mdir), device="cpu")
            pretrained_state = base.t3.state_dict()
            cfg = base.t3.hp
            cfg.text_tokens_dict_size = vocab
            if hasattr(cfg, "use_cache"):
                cfg.use_cache = False
            t3 = infer.resize_and_load_t3_weights(infer.T3(hp=cfg), pretrained_state)
            # Chatterbox's AlignmentStreamAnalyzer (EOS / hallucination guard)
            # reads attention maps, which transformers >= 4.48 only returns
            # with eager attention. The vendored config hard-codes "sdpa".
            if getattr(t3.tfmr.config, "_attn_implementation", None) != "eager":
                t3.tfmr.config._attn_implementation = "eager"
            base.t3 = infer.PeftModel.from_pretrained(t3, str(adapter), is_trainable=False)
            self._patch_graphemes(base.t3, mdir / "tokenizer.json")
            self._load_trained_rows(base.t3, mdir / "tokenizer.json")
            self._load_lora_patch(base.t3)
            base.t3.to(self._device).eval()
            base.s3gen.to(self._device).eval()
            base.ve.to(self._device).eval()
            base.device = self._device

            kit = object.__new__(infer.BanglaTTS)
            kit.root = str(snap)
            kit.device = self._device
            kit.m = base
            kit.sr = base.sr
            kit._trim = lambda w, _sr=base.sr: _trim_edges(w, _sr)
            self._kit = kit
            logger.info("BanglaBox loaded (sr=%d, vocab=%d)", kit.sr, vocab)
            return kit

    # ------------------------------------------------------------------
    # Synthesis
    # ------------------------------------------------------------------

    @staticmethod
    def _prepare_reference(ref_audio_path: str) -> str:
        """Convert non-WAV references (mp3/webm/m4a...) to 24 kHz mono WAV."""
        ref = Path(ref_audio_path)
        if ref.suffix.lower() in (".wav", ".flac"):
            return str(ref)
        out = ref.with_name(f"{ref.stem}.banglabox.wav")
        if not out.exists() or out.stat().st_mtime < ref.stat().st_mtime:
            subprocess.run(
                [_ffmpeg_exe(), "-y", "-i", str(ref), "-ac", "1", "-ar", "24000", str(out)],
                check=True,
                capture_output=True,
            )
        return str(out)

    def _take(self, kit: object, chunk: str, ref: str, scorer: object, norm: str) -> Optional[tuple[np.ndarray, int]]:
        """One generation, wrapped in a lead-in and a lead-out word that are
        cut off again at forced-alignment boundaries.

        The model is weakest at utterance edges:
        * start: first consonant swallowed (দাবানল -> "াবানল"); first word
          intact 10/24 without a lead-in, 20/24 with "তো".
        * end: final consonant released into a vowel (হাত -> "হাতো",
          পর্বত -> "পর্বতো") or followed by babble; the same words are clean
          mid-sentence. A lead-out word makes the last real word non-final.
        Returns None when a boundary cannot be located.
        """
        lead = settings.BANGLABOX_LEADIN.strip()
        tail = settings.BANGLABOX_LEADOUT.strip()
        if not lead and not tail:
            return kit.tts(chunk, ref)
        m = re.match(r"^(.*?)([\s।॥?!.,;:]*)$", chunk.strip(), re.S)
        body_text, punct = (m.group(1), m.group(2).strip()) if m else (chunk.strip(), "")
        spoken = " ".join(x for x in (lead, body_text, tail) if x) + (punct or "।")
        wav, sr = kit.tts(spoken, ref)
        wav = np.asarray(wav, dtype=np.float32)
        span = scorer.body_span(wav, sr, lead, norm, tail)
        if span is None:
            return None
        start, end = span
        if end - start < int(0.2 * sr):
            return None
        body = wav[start:end].copy()
        if lead:
            fi = int(0.012 * sr)
            body[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)
        if tail:
            fo = min(len(body), int(0.03 * sr))
            body[len(body) - fo :] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)
        lead_sil = np.zeros(int(0.08 * sr), dtype=np.float32)  # as BanglaTTS._trim
        tail_sil = np.zeros(int(0.05 * sr), dtype=np.float32)
        return np.concatenate([lead_sil if lead else body[:0], body, tail_sil if tail else body[:0]]), sr

    @staticmethod
    def _close_final_gap(wav: np.ndarray, sr: int, scorer: object, norm: str) -> np.ndarray:
        """Shorten a pause the model leaves before a sentence-final sonorant.

        BanglaBox often detaches a final ল (ফল -> "ফ ... ল"): measured 128 ms
        median near-silence before it. Stops (ত, ক ...) need their closure
        silence, so only continuants are joined: the pause is cut to 15 ms
        with 5 ms crossfades.
        """
        try:
            gap = scorer.final_gap(wav, sr, norm)
        except Exception as exc:
            logger.debug("BanglaBox final-gap check failed: %s", exc)
            return wav
        if gap is None or gap[2] not in _JOINABLE_FINALS:
            return wav
        start, end, _ = gap
        keep = int(0.004 * sr)
        if end - start < int(0.012 * sr):
            return wav
        cut0, cut1 = start + keep // 2, end - keep // 2
        xf = int(0.006 * sr)
        if cut0 < xf or cut1 + xf > len(wav):
            return wav
        head, tail = wav[:cut0].copy(), wav[cut1:].copy()
        ramp = np.linspace(0.0, 1.0, xf, dtype=np.float32)
        tail[:xf] = tail[:xf] * ramp + head[-xf:] * (1.0 - ramp)
        return np.concatenate([head[:-xf], tail]).astype(np.float32)

    @staticmethod
    def _shorten_t_closures(wav: np.ndarray, sr: int, scorer: object, norm: str) -> np.ndarray:
        """Shorten over-long silences at word-internal ত + consonant.

        Real speech holds the ত closure in নাতনি / কতটা / গতকাল for ~50-85 ms
        (median ~65 ms, 48 corpus clips); BanglaBox often holds it 130-175 ms,
        so ত sounds detached from the word. Closures longer than 90 ms are cut
        to 65 ms (silence removed from the middle, 4 ms crossfade).
        """
        try:
            runs = scorer.medial_t_pauses(wav, sr, norm)
        except Exception as exc:
            logger.debug("BanglaBox ত-closure check failed: %s", exc)
            return wav
        keep, xf = int(0.065 * sr), int(0.004 * sr)
        wav = np.asarray(wav, dtype=np.float32)
        for start, end in sorted(runs, reverse=True):  # back to front: indices stay valid
            if end - start <= int(0.090 * sr):
                continue
            cut0 = start + keep // 2
            cut1 = end - (keep - keep // 2)
            if cut0 < xf or cut1 + xf > len(wav) or cut1 <= cut0:
                continue
            head, tail = wav[:cut0].copy(), wav[cut1:].copy()
            ramp = np.linspace(0.0, 1.0, xf, dtype=np.float32)
            tail[:xf] = tail[:xf] * ramp + head[-xf:] * (1.0 - ramp)
            wav = np.concatenate([head[:-xf], tail])
            logger.debug("BanglaBox: ত closure %d ms -> %d ms", (end - start) * 1000 // sr, keep * 1000 // sr)
        return wav

    def _best_take(self, kit: object, chunk: str, ref: str) -> tuple[np.ndarray, int, list[str]]:
        """Generate up to BANGLABOX_BEST_OF takes, keep the best one.

        Each take is scored by a Bangla CTC recogniser against the normalised
        text (see bn_ctc_scorer). Takes that skip words always lose to takes
        that say every word. Stops early once a take is complete and good
        enough. Returns (wav, sr, words still missing from the best take).
        """
        n = max(1, int(settings.BANGLABOX_BEST_OF))
        if n > 1 and (_HARD_LETTERS.search(chunk) or _HARD_FINAL.search(chunk.strip())):
            n = max(n, int(settings.BANGLABOX_BEST_OF_HARD))
        try:
            from app.pipeline.bn_ctc_scorer import canon, get_scorer

            scorer = get_scorer()
            norm = self._norm(chunk)
            want = re.sub(r"[^ঀ-৿]", "", canon(norm))
            want_words = [w for w in (re.sub(r"[^ঀ-৿]", "", x) for x in canon(norm).split()) if w]
            want_last = _last_word(canon(norm))
        except Exception as exc:  # scorer unavailable: plain single take
            logger.warning("BanglaBox re-ranking disabled: %s", exc)
            wav, sr = kit.tts(chunk, ref)
            return wav, sr, []

        best: tuple[tuple, np.ndarray, int, list[str]] | None = None
        for k in range(n):
            try:
                take = self._take(kit, chunk, ref, scorer, norm)
                if take is None:
                    logger.debug("BanglaBox take %d/%d: lead-in not found", k + 1, n)
                    continue
                wav, sr = take
                loss, hyp = scorer.score(wav, sr, norm)
            except Exception as exc:
                logger.warning("BanglaBox scoring failed: %s", exc)
                wav, sr = kit.tts(chunk, ref)
                return wav, sr, []
            got = re.sub(r"[^ঀ-৿]", "", canon(hyp))
            missing = _missing_words(got, want_words) if np.isfinite(loss) else list(want_words)
            # Rank by skipped words first, then character errors in the
            # recogniser's transcript (an extra vowel such as দাবানল ->
            # দাবানলো counts fully), then CTC loss. Loss alone hardly
            # notices a one-vowel slip.
            key = (
                len(missing),
                _edit_distance(got, want) if np.isfinite(loss) else 10**9,
                loss,
                -len(wav),
            )
            logger.debug("BanglaBox take %d/%d key=%s hyp=%s", k + 1, n, key[:3], hyp)
            if best is None or key < best[0]:
                best = (key, wav, sr, missing)
            # Early stop also needs the last word exactly right: a one-vowel
            # slip like হাত -> "হাতো" is within the CER tolerance.
            if not missing and _good_enough(got, want) and _last_word(canon(hyp)) == want_last:
                break
        if best is None:  # lead-in never located: plain generation
            wav, sr = kit.tts(chunk, ref)
            return wav, sr, []
        wav = self._close_final_gap(best[1], best[2], scorer, norm)
        wav = self._shorten_t_closures(wav, best[2], scorer, norm)
        return wav, best[2], best[3]

    def _render(self, kit: object, chunk: str, ref: str, depth: int = 0) -> tuple[np.ndarray, int]:
        """Best take of *chunk*; if every take skipped words, say the chunk
        again as two halves (recursively), so no word of the script is lost."""
        wav, sr, missing = self._best_take(kit, chunk, ref)
        if not missing or depth >= _MAX_SPLIT_DEPTH:
            if missing:
                logger.warning("BanglaBox: recogniser still misses %s in %r", missing, chunk[:60])
            return wav, sr
        halves = _halve(chunk)
        if halves is None:
            return wav, sr
        logger.info("BanglaBox: takes skipped %s; re-generating %r in two halves", missing, chunk[:60])
        a, sr = self._render(kit, halves[0], ref, depth + 1)
        b, sr = self._render(kit, halves[1], ref, depth + 1)
        return np.concatenate([np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)]), sr

    def _norm(self, chunk: str) -> str:
        norm = getattr(self._kit_module, "_stage2_norm", None)
        try:
            return norm(chunk) if norm else chunk
        except Exception:
            return chunk

    def synthesize(
        self,
        text: str,
        ref_audio_path: Optional[str],
        gen_overrides: Optional[dict] = None,
        sentence_pause_s: Optional[float] = None,
    ) -> tuple[np.ndarray, int]:
        """Blocking synthesis. Returns ``(float32 waveform, sample_rate)``.

        *gen_overrides* replaces entries of upstream's locked ``GEN`` sampling
        dict (``exaggeration``, ``cfg_weight``, ``temperature`` ...) for this
        call only; narrative styles use it to change emotion and pacing.
        *sentence_pause_s* is the total silence between sentences (default
        ~0.2 s: 80 ms lead + 50 ms tail padding + ``_CHUNK_GAP_S``).
        """
        if not ref_audio_path:
            raise ValueError(
                "BanglaBox requires a reference voice (3-10 s of clear speech). "
                "Please select a saved voice or upload a reference audio file."
            )
        if not _BENGALI_CHAR.search(text):
            logger.warning("BanglaBox is Bangla-only; input has no Bengali characters.")

        kit = self._ensure_loaded()
        ref = self._prepare_reference(ref_audio_path)
        text = _spell_long_digit_runs(text)
        text = _apply_lexicon(text)
        chunks = _split_text(text) or [text.strip()]
        logger.info("BanglaBox synthesizing %d chars in %d chunk(s)", len(text), len(chunks))

        sr: int = kit.sr
        gap_s = _CHUNK_GAP_S
        if sentence_pause_s is not None:
            gap_s = max(0.0, min(2.0, sentence_pause_s - 0.13))  # minus chunk padding
        gap = np.zeros(int(sr * gap_s), dtype=np.float32)
        parts: list[np.ndarray] = []
        gen = getattr(self._kit_module, "GEN", None)
        allowed = {"exaggeration", "cfg_weight", "temperature", "min_p", "repetition_penalty"}
        overrides = {k: v for k, v in (gen_overrides or {}).items() if k in allowed}
        with self._gen_lock:
            saved = dict(gen) if isinstance(gen, dict) else None
            if overrides and saved is not None:
                gen.update(overrides)
                logger.info("BanglaBox sampling overrides: %s", overrides)
            try:
                for i, chunk in enumerate(chunks):
                    wav, sr = self._render(kit, chunk, ref)
                    if i:
                        parts.append(gap)
                    parts.append(np.asarray(wav, dtype=np.float32))
            finally:
                if overrides and saved is not None:
                    gen.clear()
                    gen.update(saved)
        return np.concatenate(parts), sr
