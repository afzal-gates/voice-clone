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

    def prefix_end(self, wav: np.ndarray, sr: int, prefix: str, text: str) -> Optional[int]:
        """Sample index where ``text`` starts after a spoken ``prefix``."""
        cut = self.body_span(wav, sr, prefix, text, "")
        return None if cut is None else cut[0]

    def body_span(
        self, wav: np.ndarray, sr: int, lead: str, text: str, tail: str
    ) -> Optional[tuple[int, int]]:
        """(start, end) samples of ``text`` in audio of "<lead> <text> <tail>".

        Forced-aligns the whole string. Each cut is the midpoint between the
        last frame of one part and the first frame of the next (CTC spikes
        sit inside a sound, so midpoints keep onsets and codas). ``lead`` or
        ``tail`` may be empty. None if the alignment fails.
        """
        self._ensure()
        import librosa
        from torchaudio.functional import forced_align

        lead_t, body, tail_t = self._targets(lead), self._targets(text), self._targets(tail)
        if not body:
            return None
        delim = self._proc.tokenizer.get_vocab()[self._proc.tokenizer.word_delimiter_token]
        target = list(lead_t) + ([delim] if lead_t else []) + body + ([delim] if tail_t else []) + list(tail_t)
        b0 = len(lead_t) + (1 if lead_t else 0)  # first body target index
        b1 = b0 + len(body) - 1  # last body target index
        t0 = b1 + 2 if tail_t else None  # first tail target index
        w16 = np.asarray(wav, dtype=np.float32)
        if sr != 16000:
            w16 = librosa.resample(w16, orig_sr=sr, target_sr=16000)
        x = self._proc(w16, sampling_rate=16000, return_tensors="pt").input_values
        x = x.to(self._device, dtype=next(self._model.parameters()).dtype)
        with torch.inference_mode():
            logp = self._model(x).logits.float().log_softmax(-1).cpu()
        if logp.shape[1] < len(target) * 2:
            return None
        blank = self._proc.tokenizer.pad_token_id
        try:
            path, _ = forced_align(logp, torch.tensor([target], dtype=torch.int32), blank=blank)
        except Exception:
            return None
        # Frames per target index (a new target starts at a non-blank frame
        # that differs from the previous frame).
        first, last = {}, {}
        idx, prev = -1, blank
        for fr, tok in enumerate(path[0].tolist()):
            if tok != blank and tok != prev:
                idx += 1
            if tok != blank:
                first.setdefault(idx, fr)
                last[idx] = fr
            prev = tok
        if b0 not in first or b1 not in last:
            return None
        if lead_t and (b0 - 2) not in last:
            return None
        if tail_t and t0 not in first:
            return None
        start = self._quietest(wav, sr, last[b0 - 2], first[b0]) if lead_t else 0
        end = self._quietest(wav, sr, last[b1], first[t0]) if tail_t else len(wav)
        return start, end

    def final_gap(self, wav: np.ndarray, sr: int, text: str) -> Optional[tuple[int, int, str]]:
        """Silent stretch between the last two aligned characters of ``text``.

        Returns (start, end, last_char) in ``wav`` samples for the longest run
        of 10 ms windows below 10% of the utterance RMS, or None.
        """
        self._ensure()
        import librosa
        from torchaudio.functional import forced_align

        import re

        # The CTC vocab includes the danda; drop punctuation so the last
        # target is the last spoken letter.
        tgt = self._targets(re.sub(r"[।॥?!.,;:'\"-]", " ", text))
        if len(tgt) < 2:
            return None
        w = np.asarray(wav, dtype=np.float32)
        w16 = librosa.resample(w, orig_sr=sr, target_sr=16000) if sr != 16000 else w
        x = self._proc(w16, sampling_rate=16000, return_tensors="pt").input_values
        x = x.to(self._device, dtype=next(self._model.parameters()).dtype)
        with torch.inference_mode():
            logp = self._model(x).logits.float().log_softmax(-1).cpu()
        blank = self._proc.tokenizer.pad_token_id
        if logp.shape[1] < len(tgt) * 2:
            return None
        try:
            path, _ = forced_align(logp, torch.tensor([tgt], dtype=torch.int32), blank=blank)
        except Exception:
            return None
        first, last, idx, prev = {}, {}, -1, blank
        for fr, tok in enumerate(path[0].tolist()):
            if tok != blank and tok != prev:
                idx += 1
            if tok != blank:
                first.setdefault(idx, fr)
                last[idx] = fr
            prev = tok
        n = len(tgt) - 1
        if n not in first or (n - 1) not in first:
            return None
        hop = 0.02 * sr
        win = max(1, int(0.01 * sr))
        # From the previous sound's loudest point to just after the last
        # letter's onset. Real speech stays at ~31% of the vowel peak going
        # into a final ল; BanglaBox dips to ~10%, which sounds like a break.
        v_lo = int(first[n - 1] * hop)
        l_on = min(len(w), int((first[n] + 1) * hop))
        if l_on - v_lo <= 3 * win:
            return None
        e = np.sqrt(np.convolve(w[v_lo:l_on] ** 2, np.ones(win, dtype=np.float32) / win, mode="same"))
        pk = int(np.argmax(e))
        peak = float(e[pk])
        if peak <= 0:
            return None
        lo = v_lo + pk
        quiet = e[pk:] < 0.20 * peak
        best, run_start = (0, 0), None
        for i, q in enumerate(np.append(quiet, False)):
            if q and run_start is None:
                run_start = i
            elif not q and run_start is not None:
                if i - run_start > best[1] - best[0]:
                    best = (run_start, i)
                run_start = None
        if best[1] - best[0] <= 0:
            return None
        inv = {v: k for k, v in self._proc.tokenizer.get_vocab().items()}
        return lo + best[0], lo + best[1], inv.get(tgt[n], "")

    def medial_t_pauses(self, wav: np.ndarray, sr: int, text: str) -> list[tuple[int, int]]:
        """Silent stretches at word-internal ত + consonant clusters.

        For each ত / ৎ (optionally with hasanta) followed by a consonant in
        the same word (নাতনি, কতটা, শীতকালে), returns the longest run of
        5 ms windows below 10% of the local peak between the preceding sound
        and the next consonant's onset, as (start, end) samples of ``wav``.
        That run is the ত closure: ~50-85 ms in real speech, often 130 ms+
        from BanglaBox, which sounds like ত spoken on its own.
        """
        self._ensure()
        import re

        import librosa
        from torchaudio.functional import forced_align

        tgt = self._targets(re.sub(r"[।॥?!.,;:'\"-]", " ", text))
        inv = {v: k for k, v in self._proc.tokenizer.get_vocab().items()}
        chars = [inv[t] for t in tgt]
        consonant = re.compile(r"[ক-হড়ঢ়য়]")
        sites = []
        for i, ch in enumerate(chars):
            if ch not in "তৎ" or i == 0 or not re.match(r"[ঀ-৿]", chars[i - 1]):
                continue
            j = i + 1 + (1 if i + 1 < len(chars) and chars[i + 1] == "্" else 0)
            if j < len(chars) and consonant.match(chars[j]):
                sites.append((i, j))
        if not sites:
            return []
        w = np.asarray(wav, dtype=np.float32)
        w16 = librosa.resample(w, orig_sr=sr, target_sr=16000) if sr != 16000 else w
        x = self._proc(w16, sampling_rate=16000, return_tensors="pt").input_values
        x = x.to(self._device, dtype=next(self._model.parameters()).dtype)
        with torch.inference_mode():
            logp = self._model(x).logits.float().log_softmax(-1).cpu()
        blank = self._proc.tokenizer.pad_token_id
        if logp.shape[1] < len(tgt) * 2:
            return []
        try:
            path, _ = forced_align(logp, torch.tensor([tgt], dtype=torch.int32), blank=blank)
        except Exception:
            return []
        first, idx, prev = {}, -1, blank
        for fr, tok in enumerate(path[0].tolist()):
            if tok != blank and tok != prev:
                idx += 1
            if tok != blank:
                first.setdefault(idx, fr)
            prev = tok
        hop = 0.02 * sr
        win = max(1, int(0.005 * sr))
        out = []
        for i, j in sites:
            if (i - 1) not in first or j not in first:
                continue
            lo = int(first[i - 1] * hop)
            hi = min(len(w), int((first[j] + 1) * hop))
            if hi - lo <= 4 * win:
                continue
            e = np.sqrt(np.convolve(w[lo:hi] ** 2, np.ones(win, dtype=np.float32) / win, mode="same"))
            peak = float(e.max())
            if peak <= 0:
                continue
            best, run_start = (0, 0), None
            for k, q in enumerate(np.append(e < 0.10 * peak, False)):
                if q and run_start is None:
                    run_start = k
                elif not q and run_start is not None:
                    if k - run_start > best[1] - best[0]:
                        best = (run_start, k)
                    run_start = None
            if best[1] > best[0]:
                out.append((lo + best[0], lo + best[1]))
        return out

    @staticmethod
    def _quietest(wav: np.ndarray, sr: int, f_prev: int, f_next: int) -> int:
        """Cut point between two aligned sounds: the quietest 10 ms in the
        stretch from the previous sound's last CTC frame to the next sound's
        first one (inclusive). CTC spikes sit inside sounds, and a midpoint
        cut fell inside ল in "ঢুকল তো"; the energy minimum is the closure /
        transition between the words.
        """
        hop = 0.02 * sr  # wav2vec2 frame
        lo = int(f_prev * hop)
        hi = min(len(wav), int((f_next + 1) * hop))
        win = max(1, int(0.01 * sr))
        if hi - lo <= win:
            return int((lo + hi) / 2)
        seg = np.asarray(wav[lo:hi], dtype=np.float32) ** 2
        energy = np.convolve(seg, np.ones(win, dtype=np.float32) / win, mode="valid")
        return lo + int(np.argmin(energy)) + win // 2


_scorer: Optional[BanglaCTCScorer] = None


def get_scorer() -> BanglaCTCScorer:
    global _scorer
    if _scorer is None:
        _scorer = BanglaCTCScorer()
    return _scorer
