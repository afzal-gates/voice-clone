"""Bangla pronunciation scorer for picking the best of several TTS takes.

BanglaBox samples speech tokens, so the same sentence comes out slightly
differently every time; some takes blur aspirated / voiced consonants
(ঘ -> খ/ক, ঢ -> ধ, ঠ -> থ). Codec round-trip tests show these letters survive
the vocoder, so the errors are sampling errors and a re-ranker can avoid them.

Scorer: ``arijitx/wav2vec2-xls-r-300m-bengali`` (CTC, character level, Apache
2.0). It hears ঢ / ঘ / ঠ correctly on 11-15 of 12-16 real corpus clips,
unlike Whisper (which writes ঢ as ধ). The score is the CTC loss of the target
text given the audio, per target character: lower = closer to the text.
"""

from __future__ import annotations

import logging
import threading
import unicodedata
from typing import Optional

import numpy as np
import torch

logger = logging.getLogger(__name__)

_MODEL_ID = "arijitx/wav2vec2-xls-r-300m-bengali"
_COMPOSE = (("ঢ়", "ঢ়"), ("ড়", "ড়"), ("য়", "য়"))


def canon(text: str) -> str:
    """NFC plus nukta letters in precomposed form (as in the CTC vocab)."""
    text = unicodedata.normalize("NFC", text)
    for a, b in _COMPOSE:
        text = text.replace(a, b)
    return text


class BanglaCTCScorer:
    def __init__(self, device: Optional[str] = None) -> None:
        self._device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self._proc = None
        self._model = None
        self._lock = threading.Lock()

    def _ensure(self) -> None:
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor

            logger.info("Loading Bangla CTC scorer %s", _MODEL_ID)
            self._proc = Wav2Vec2Processor.from_pretrained(_MODEL_ID)
            model = Wav2Vec2ForCTC.from_pretrained(_MODEL_ID)
            if self._device == "cuda":
                model = model.half()
            self._model = model.to(self._device).eval()

    def _targets(self, text: str) -> list[int]:
        vocab = self._proc.tokenizer.get_vocab()
        delim = self._proc.tokenizer.word_delimiter_token
        ids: list[int] = []
        for ch in canon(text):
            if ch.isspace():
                if ids and ids[-1] != vocab[delim]:
                    ids.append(vocab[delim])
            elif ch in vocab:
                ids.append(vocab[ch])
        while ids and ids[-1] == vocab[delim]:
            ids.pop()
        return ids

    def score(self, wav: np.ndarray, sr: int, text: str) -> tuple[float, str]:
        """Return (CTC loss per target char, greedy transcript). Lower is better."""
        self._ensure()
        import librosa

        w16 = np.asarray(wav, dtype=np.float32)
        if sr != 16000:
            w16 = librosa.resample(w16, orig_sr=sr, target_sr=16000)
        target = self._targets(text)
        x = self._proc(w16, sampling_rate=16000, return_tensors="pt").input_values
        x = x.to(self._device, dtype=next(self._model.parameters()).dtype)
        with torch.inference_mode():
            logits = self._model(x).logits.float()
        hyp = self._proc.decode(logits.argmax(-1)[0])
        if not target:
            return 0.0, hyp
        logp = logits.log_softmax(-1).transpose(0, 1)  # (T, 1, C)
        loss = torch.nn.functional.ctc_loss(
            logp,
            torch.tensor([target]),
            torch.tensor([logp.shape[0]]),
            torch.tensor([len(target)]),
            blank=self._proc.tokenizer.pad_token_id,
            reduction="sum",
            zero_infinity=False,
        )
        # Audio too short for the text (e.g. a take cut off early) has no
        # valid alignment: infinite loss, so it can never be picked.
        loss = float(loss)
        if not np.isfinite(loss):
            return float("inf"), hyp
        return loss / len(target), hyp


_scorer: Optional[BanglaCTCScorer] = None


def get_scorer() -> BanglaCTCScorer:
    global _scorer
    if _scorer is None:
        _scorer = BanglaCTCScorer()
    return _scorer
