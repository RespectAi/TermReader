"""Shared data models for synthesized TTS clips and word timings."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class WordTiming:
    """One spoken word's audio timing window and matched span in SpokenSentence.spoken_text."""

    text: str
    start_ms: int
    end_ms: int
    spoken_char_start: int
    spoken_char_end: int


@dataclass(frozen=True)
class SynthesizedClip:
    """Synthesized sentence audio file with millisecond word boundaries."""

    sentence_index: int
    audio_path: str
    duration_ms: int
    words: list[WordTiming]
    engine: Literal["edge", "sapi"]
    native_rate: float = 1.0


def speed_to_edge_rate(speed: float) -> str:
    """Convert numeric speed multiplier (e.g. 1.15) to Edge TTS rate string (e.g. '+15%')."""
    clamped = max(0.5, min(2.5, float(speed)))
    pct = int(round((clamped - 1.0) * 100))
    return f"+{pct}%" if pct >= 0 else f"{pct}%"


def speed_to_sapi_rate(speed: float) -> int:
    """Convert numeric speed multiplier (0.75..2.0) to SAPI5 Rate integer (-10..+10)."""
    # SAPI5: 0 is normal (~1.0x), +2 is ~1.2x, +5 is ~1.5x, -2 is ~0.8x
    clamped = max(0.5, min(2.5, float(speed)))
    if clamped >= 1.0:
        return min(10, int(round((clamped - 1.0) * 8.0)))
    return max(-10, int(round((clamped - 1.0) * 10.0)))
