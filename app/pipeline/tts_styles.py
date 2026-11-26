"""Narrative styles for text-to-speech.

A style changes *how* a voice speaks without changing *who* speaks.

Styles act **only through the model's own generation settings**. The
finished audio is never post-processed (no EQ, compression, reverb, time
stretch or pitch shift): on cloned voices any such processing is audible
and sounds artificial, so every bit of character has to be produced by the
model itself.

Per model:

* **BanglaBox** (Chatterbox): ``exaggeration`` (emotional intensity),
  ``cfg_weight`` (lower = slower, more deliberate pacing), ``temperature``
  (variation), plus the silence between generated sentences. Strongest
  effect.
* **MMS-TTS** (VITS): native ``speaking_rate`` (duration model, not a
  stretch), ``noise_scale`` (intonation variation) and
  ``noise_scale_duration`` (rhythm variation).
* **Qwen3-TTS** (Base / clone model, no instruction input): sampling
  ``temperature`` / ``top_p`` only. Subtle effect.
* **IndicF5**: no prosody controls, style has no effect.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

DEFAULT_STYLE = "neutral"


@dataclass(frozen=True)
class NarrativeStyle:
    id: str
    name: str
    description: str
    chatterbox: dict = field(default_factory=dict)  # BanglaBox sampling overrides
    sentence_pause_s: Optional[float] = None  # BanglaBox silence between sentences
    qwen: dict = field(default_factory=dict)  # Qwen3-TTS generate kwargs
    mms: dict = field(default_factory=dict)  # VITS: speaking_rate, noise_scale, noise_scale_duration

    def to_public(self) -> dict:
        return {"id": self.id, "name": self.name, "description": self.description}


# BanglaBox defaults (upstream "locked" values): exaggeration 0.5,
# cfg_weight 0.5, temperature 0.5, inter-sentence gap ~0.2 s.
# Values are kept within a moderate range around them: extremes hurt
# Bangla pronunciation more than they add expression.
STYLES: dict[str, NarrativeStyle] = {
    s.id: s
    for s in [
        NarrativeStyle(
            id="neutral",
            name="Neutral",
            description="The model's natural delivery.",
        ),
        NarrativeStyle(
            id="storyteller",
            name="Storyteller",
            description="Warm, unhurried narration with a little more feeling and longer breaths between sentences.",
            chatterbox={"exaggeration": 0.6, "cfg_weight": 0.4, "temperature": 0.55},
            sentence_pause_s=0.45,
            qwen={"temperature": 0.85},
            mms={"speaking_rate": 0.92, "noise_scale": 0.75},
        ),
        NarrativeStyle(
            id="news",
            name="News / Formal",
            description="Steady, even and controlled, with little emotional colour.",
            chatterbox={"exaggeration": 0.35, "cfg_weight": 0.55, "temperature": 0.4},
            sentence_pause_s=0.15,
            qwen={"temperature": 0.65, "top_p": 0.85},
            mms={"speaking_rate": 1.05, "noise_scale": 0.5, "noise_scale_duration": 0.6},
        ),
        NarrativeStyle(
            id="conversational",
            name="Conversational",
            description="Relaxed and natural, like everyday talk.",
            chatterbox={"exaggeration": 0.55, "cfg_weight": 0.45, "temperature": 0.6},
            sentence_pause_s=0.2,
            qwen={"temperature": 0.95},
            mms={"noise_scale": 0.75, "noise_scale_duration": 0.9},
        ),
        NarrativeStyle(
            id="calm",
            name="Calm / Soothing",
            description="Soft, slow and even, with long pauses.",
            chatterbox={"exaggeration": 0.3, "cfg_weight": 0.35, "temperature": 0.4},
            sentence_pause_s=0.7,
            qwen={"temperature": 0.6, "top_p": 0.85},
            mms={"speaking_rate": 0.85, "noise_scale": 0.45, "noise_scale_duration": 0.6},
        ),
        NarrativeStyle(
            id="expressive",
            name="Expressive / Excited",
            description="Lively and animated, with more energy and varied intonation.",
            chatterbox={"exaggeration": 0.75, "cfg_weight": 0.4, "temperature": 0.65},
            sentence_pause_s=0.15,
            qwen={"temperature": 1.05, "top_p": 0.95},
            mms={"speaking_rate": 1.08, "noise_scale": 0.85},
        ),
        NarrativeStyle(
            id="dramatic",
            name="Dramatic",
            description="Intense and emotional, slower, with weighty pauses.",
            chatterbox={"exaggeration": 0.85, "cfg_weight": 0.3, "temperature": 0.6},
            sentence_pause_s=0.6,
            qwen={"temperature": 1.0, "top_p": 0.95},
            mms={"speaking_rate": 0.9, "noise_scale": 0.85},
        ),
    ]
}


def get_style(style_id: Optional[str]) -> NarrativeStyle:
    """Return the style for *style_id*, falling back to neutral."""
    if not style_id:
        return STYLES[DEFAULT_STYLE]
    return STYLES.get(style_id.strip().lower(), STYLES[DEFAULT_STYLE])


def list_styles() -> list[dict]:
    return [s.to_public() for s in STYLES.values()]
