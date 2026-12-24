"""Background music from a local folder of royalty-free tracks.

Tracks are matched to the film's mood by keywords: the file name
(``sad_piano_01.mp3``) and, when present, a sidecar text file with the same
stem (``sad_piano_01.txt`` holding e.g. "sad, emotional, piano, slow").
Ties are broken by a hash of the film id, so re-rendering a film keeps its
track while different films spread across the library.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}

# Words that count as a match for each film mood (English and Vietnamese).
MOOD_WORDS: dict[str, tuple[str, ...]] = {
    "calm": ("calm", "chill", "ambient", "soft", "peaceful", "relax", "nhe", "em"),
    "tense": ("tense", "suspense", "thriller", "tension", "cang", "hoi hop"),
    "sad": ("sad", "emotional", "melancholy", "piano", "buon", "tam trang"),
    "happy": ("happy", "joy", "fun", "bright", "vui", "tuoi"),
    "epic": ("epic", "cinematic", "trailer", "orchestral", "hung trang", "hung trang"),
    "romantic": ("romantic", "love", "lang man", "tinh"),
    "mysterious": ("mysterious", "mystery", "dark ambient", "bi an"),
    "uplifting": ("uplifting", "inspiring", "hope", "motivational", "truyen cam hung"),
    "dark": ("dark", "horror", "creepy", "u am", "kinh di"),
    "playful": ("playful", "quirky", "comedy", "hai huoc", "vui nhon"),
}

_NON_WORD = re.compile(r"[^a-z0-9]+")
_VI = str.maketrans(
    "àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ",
    "aaaaaaaaaaaaaaaaaeeeeeeeeeeeiiiiiooooooooooooooooouuuuuuuuuuuyyyyyd",
)


def _norm(text: str) -> str:
    return " " + _NON_WORD.sub(" ", text.lower().translate(_VI)).strip() + " "


@dataclass
class Track:
    name: str
    path: Path
    tags: str


class MusicLibrary:
    def __init__(self, root: Path) -> None:
        self.root = root

    def tracks(self) -> list[Track]:
        if not self.root.is_dir():
            return []
        out = []
        for p in sorted(self.root.iterdir()):
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
                side = p.with_suffix(".txt")
                tags = side.read_text(encoding="utf-8", errors="ignore") if side.is_file() else ""
                out.append(Track(p.name, p, tags))
        return out

    def get(self, name: str) -> Track | None:
        return next((t for t in self.tracks() if t.name == name), None)

    def pick(self, mood: str, seed: str) -> Track | None:
        tracks = self.tracks()
        if not tracks:
            return None
        words = MOOD_WORDS.get(mood, (mood,))
        scored = []
        for t in tracks:
            hay = _norm(t.name.rsplit(".", 1)[0] + " " + t.tags)
            score = sum(hay.count(_norm(w)) for w in words)
            scored.append((score, t))
        best = max(s for s, _ in scored)
        pool = [t for s, t in scored if s == best]
        digest = int(hashlib.sha256(seed.encode()).hexdigest(), 16)
        return pool[digest % len(pool)]
