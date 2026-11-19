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
# generation at 1000 speech tokens (~40 s), and quality drops on long input.
_MAX_CHUNK_CHARS = 220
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


def _good_enough(hyp: str, want: str) -> bool:
    if any(hyp.count(c) < want.count(c) for c in _WATCHED):
        return False
    return _edit_distance(hyp, want) <= _EARLY_STOP_CER * max(1, len(want))


def _split_text(text: str) -> list[str]:
    """Split *text* into sentence-sized chunks of at most ``_MAX_CHUNK_CHARS``."""
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text) if s and s.strip()]
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        # Hard-split overly long sentences on commas / whitespace.
        while len(sentence) > _MAX_CHUNK_CHARS:
            cut = max(
                sentence.rfind(",", 0, _MAX_CHUNK_CHARS),
                sentence.rfind(" ", 0, _MAX_CHUNK_CHARS),
            )
            if cut <= 0:
                cut = _MAX_CHUNK_CHARS
            head, sentence = sentence[: cut + 1].strip(), sentence[cut + 1 :].strip()
            if current:
                chunks.append(current)
                current = ""
            if head:
                chunks.append(head)
        if not sentence:
            continue
        if current and len(current) + 1 + len(sentence) > _MAX_CHUNK_CHARS:
            chunks.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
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

    def _best_take(self, kit: object, chunk: str, ref: str) -> tuple[np.ndarray, int]:
        """Generate up to BANGLABOX_BEST_OF takes, keep the best-pronounced one.

        Each take is scored by a Bangla CTC recogniser against the normalised
        text (see bn_ctc_scorer). Stops early when a take's transcript already
        matches the text letter for letter.
        """
        n = max(1, int(settings.BANGLABOX_BEST_OF))
        if n > 1 and _HARD_LETTERS.search(chunk):
            n = max(n, int(settings.BANGLABOX_BEST_OF_HARD))
        if n == 1:
            return kit.tts(chunk, ref)
        try:
            from app.pipeline.bn_ctc_scorer import canon, get_scorer

            scorer = get_scorer()
            norm = self._norm(chunk)
            want = re.sub(r"[^ঀ-৿]", "", canon(norm))
        except Exception as exc:  # scorer unavailable: plain single take
            logger.warning("BanglaBox re-ranking disabled: %s", exc)
            return kit.tts(chunk, ref)

        best: tuple[float, np.ndarray, int] | None = None
        for k in range(n):
            wav, sr = kit.tts(chunk, ref)
            try:
                loss, hyp = scorer.score(wav, sr, norm)
            except Exception as exc:
                logger.warning("BanglaBox scoring failed: %s", exc)
                return wav, sr
            logger.debug("BanglaBox take %d/%d loss=%.3f hyp=%s", k + 1, n, loss, hyp)
            if best is None or loss < best[0] or (
                not np.isfinite(loss) and not np.isfinite(best[0]) and len(wav) > len(best[1])
            ):
                best = (loss, wav, sr)
            if _good_enough(re.sub(r"[^ঀ-৿]", "", canon(hyp)), want):
                break
        if not np.isfinite(best[0]):
            logger.warning("BanglaBox: no take of %r matched the text; keeping the longest", chunk[:40])
        return best[1], best[2]

    def _norm(self, chunk: str) -> str:
        norm = getattr(self._kit_module, "_stage2_norm", None)
        try:
            return norm(chunk) if norm else chunk
        except Exception:
            return chunk

    def synthesize(self, text: str, ref_audio_path: Optional[str]) -> tuple[np.ndarray, int]:
        """Blocking synthesis. Returns ``(float32 waveform, sample_rate)``."""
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
        chunks = _split_text(text) or [text.strip()]
        logger.info("BanglaBox synthesizing %d chars in %d chunk(s)", len(text), len(chunks))

        sr: int = kit.sr
        gap = np.zeros(int(sr * _CHUNK_GAP_S), dtype=np.float32)
        parts: list[np.ndarray] = []
        with self._gen_lock:
            for i, chunk in enumerate(chunks):
                wav, sr = self._best_take(kit, chunk, ref)
                if i:
                    parts.append(gap)
                parts.append(np.asarray(wav, dtype=np.float32))
        return np.concatenate(parts), sr
