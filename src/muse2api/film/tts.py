"""Vietnamese voice-over with VieNeu-TTS (https://github.com/pnnbao97/VieNeu-TTS).

The engine is optional (``pip install -e '.[film]'``), loads lazily on first
use (about 10 s, then cached), and runs one synthesis at a time in a worker
thread: on CPU it is roughly 2x real time and gains nothing from parallel
calls. Preset voices carry gender and accent ("Nam · Bắc · …"), which is
how characters get a matching voice.
"""

from __future__ import annotations

import asyncio
import importlib.util
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import Character

_REGION = {"Bắc": "north", "Trung": "central", "Nam": "south"}


@dataclass
class Voice:
    name: str
    gender: str
    region: str
    style: str
    featured: int
    label: str


class TtsUnavailable(RuntimeError):
    pass


class VieneuTts:
    def __init__(self) -> None:
        self._engine: Any = None
        self._voices: list[Voice] | None = None
        self._load_lock = threading.Lock()
        self._lock = asyncio.Lock()

    @staticmethod
    def available() -> bool:
        return importlib.util.find_spec("vieneu") is not None

    def _load(self) -> Any:
        with self._load_lock:
            if self._engine is None:
                if not self.available():
                    message = "VieNeu-TTS is not installed (pip install -e '.[film]')"
                    raise TtsUnavailable(message)
                from vieneu import Vieneu  # noqa: PLC0415 - optional, heavy import

                self._engine = Vieneu()
            return self._engine

    def _list_voices(self) -> list[Voice]:
        engine = self._load()
        voices = []
        for label, name in engine.list_preset_voices():
            meta = engine.get_preset_voice(name)
            parts = [p.strip() for p in str(meta.get("description", "")).split("·")]
            region = _REGION.get(parts[1], "unknown") if len(parts) > 1 else "unknown"
            voices.append(Voice(name=name, gender=str(meta.get("gender", "unknown")), region=region,
                                style=str(meta.get("style", "")),
                                featured=int(meta.get("featured") or 99),
                                label=str(label).replace("⭐", "").strip()))
        return voices

    async def voices(self) -> list[Voice]:
        if self._voices is None:
            self._voices = await asyncio.to_thread(self._list_voices)
        return self._voices

    def _synth(self, text: str, voice: str, out: Path) -> float:
        engine = self._load()
        audio = engine.infer(text, voice=voice)
        engine.save(audio, str(out))
        import soundfile  # noqa: PLC0415 - a VieNeu dependency

        return float(soundfile.info(str(out)).duration)

    async def synth(self, text: str, voice: str, out: Path) -> float:
        """Speak ``text`` into the WAV file ``out``; return its length in seconds."""
        async with self._lock:
            return await asyncio.to_thread(self._synth, text, voice, out)


def assign_voices(characters: list[Character], voices: list[Voice], narrator: str) -> None:
    """Give every character without a voice a preset matching gender and accent.

    Two speakers sharing a voice is worse in a dialogue than a slightly wrong
    accent, so a free voice beats an accent match; gender comes first.
    """
    taken = {c.voice for c in characters if c.voice} | {narrator}
    ranked = sorted(voices, key=lambda v: (v.featured, v.style != "tu_nhien"))
    for c in characters:
        if c.voice:
            continue

        def score(v: Voice, c: Character = c) -> tuple[int, int, int]:
            return (0 if c.gender in ("unknown", v.gender) else 1,
                    1 if v.name in taken else 0,
                    0 if c.region in ("unknown", v.region) else 1)

        best = min(ranked, key=score) if ranked else None
        if best is not None:
            c.voice = best.name
            taken.add(best.name)
