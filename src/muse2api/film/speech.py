"""Speech that muse.ai performs inside the videos ("muse" voice mode).

Every video gets a freshly invented voice, so three things keep a character
sounding like one person: the same voice description in every prompt, a sample
taken from the first video they speak in, and a pitch correction towards that
sample when the film is cut. The correction does not move anything in time, so
the lips stay in sync.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from .models import Character, Dialogue

RATE = 16000
FRAME, HOP = 640, 320  # 40 ms windows every 20 ms
MIN_HZ, MAX_HZ = 70, 450
MIN_VOICED = 12
"""Voiced windows (about a quarter second) below which there is no speech to speak of."""
PITCH_TOLERANCE = 0.05
MAX_PITCH_SHIFT = 0.25
"""Beyond this a corrected voice sounds artificial; the video is better made again."""

_REGION = {"north": "northern Vietnamese (Hanoi) accent", "central": "central Vietnamese accent",
           "south": "southern Vietnamese (Saigon) accent"}


def voice_line(c: Character) -> str:
    """The one description of a character's voice, repeated word for word in every prompt."""
    if c.voice_desc:
        return c.voice_desc
    who = {"male": "male voice", "female": "female voice"}.get(c.gender, "natural voice")
    return ", ".join(x for x in (who, f"age {c.age}" if c.age else "", _REGION.get(c.region, ""),
                                 "calm, clear, medium pace") if x)


def speech_direction(lines: list[Dialogue], speakers: dict[str, Character], silent: list[str],
                     language: str, sample_of: Character | None = None) -> str:
    """The part of a video prompt that makes the characters say ``lines``."""
    lang = "Vietnamese" if language == "vi" else language
    cast = list({x.speaker: speakers[x.speaker] for x in lines}.values())
    out = [f"SPOKEN DIALOGUE, in {lang} only, lips in sync, each line said exactly once, word for word:"]
    out += [f'- at about {x.at:g}s, {speakers[x.speaker].name} says: "{x.text}"' for x in lines]
    out += [f"Voice of {c.name}, identical in every clip of the film: {voice_line(c)}." for c in cast]
    if sample_of is not None:
        out.append(f"@Audio1 is a recording of {sample_of.name}'s voice: speak the line above with that "
                   "same voice (timbre, pitch, accent), but never repeat the words of the recording "
                   "and do not use it as a soundtrack.")
    out.append("The speaker's face is visible while talking. All speech ends at least half a second "
               "before the clip ends. No stammering, no repeated words, no other language.")
    if silent:
        out.append(f"{', '.join(silent)} never speak in this clip and never move their lips as if talking.")
    out.append("Nobody says anything else; no narrator, no music. Otherwise only natural ambience.")
    return "\n".join(out)


def _samples(exe: str, path: Path, seconds: float) -> bytes:
    # Voices sit well inside this band; wind, waves and hiss mostly do not.
    return subprocess.run(  # noqa: S603 - fixed executable, argument list
        [exe, "-v", "error", "-nostdin", "-i", str(path), "-t", f"{seconds:.1f}", "-vn", "-ac", "1",
         "-ar", str(RATE), "-af", "highpass=f=70,lowpass=f=1200", "-f", "s16le", "-"],
        capture_output=True, check=False, timeout=60).stdout


def numpy_or_none() -> Any:
    try:
        import numpy as np  # noqa: PLC0415 - comes with the optional [film] extra
    except ImportError:
        return None
    return np


def median_pitch(exe: str, path: Path, seconds: float = 30.0) -> float | None:
    """Median pitch (Hz) of the speech in a file; None without clear speech or without numpy."""
    np = numpy_or_none()
    if np is None:
        return None
    raw = _samples(exe, path, seconds)
    x = np.frombuffer(raw[: len(raw) // 2 * 2], dtype=np.int16).astype(np.float64) / 32768
    if len(x) < FRAME * 2:
        return None
    frames = np.lib.stride_tricks.sliding_window_view(x, FRAME)[::HOP]
    frames = frames - frames.mean(axis=1, keepdims=True)
    energy = np.sqrt((frames ** 2).mean(axis=1))
    frames = frames[energy > max(0.003, float(energy.max()) * 0.2)]
    if not len(frames):
        return None
    # Autocorrelation, corrected for the shrinking overlap at longer lags.
    spectrum = np.abs(np.fft.rfft(frames, FRAME * 2, axis=1)) ** 2
    corr = np.fft.irfft(spectrum, axis=1)[:, :FRAME]
    lo, hi = RATE // MAX_HZ, RATE // MIN_HZ
    lags = np.arange(lo, hi + 1)
    corr = corr[:, lo:hi + 1] / corr[:, :1] * (FRAME / (FRAME - lags))
    best = corr.max(axis=1)
    pitches = []
    for row, top in zip(corr[best > 0.6], best[best > 0.6], strict=True):
        # The first peak nearly as high as the best one: the best may be an octave too low.
        i = int(np.argmax(row >= top * 0.9))
        while i + 1 < len(row) and row[i + 1] > row[i]:
            i += 1
        if 0 < i < len(row) - 1:  # a maximum on the border is no peak
            pitches.append(RATE / lags[i])
    return float(np.median(pitches)) if len(pitches) >= MIN_VOICED else None


def pitch_ratio(wanted: float | None, has: float | None) -> float | None:
    """How far to shift a clip, None when it needs nothing (or is too far off to correct)."""
    if not wanted or not has:
        return None
    ratio = wanted / has
    if abs(ratio - 1) <= PITCH_TOLERANCE or too_far(wanted, has):
        return None
    return round(ratio, 4)


def too_far(wanted: float | None, has: float | None) -> bool:
    return bool(wanted and has and abs(wanted / has - 1) > MAX_PITCH_SHIFT)
