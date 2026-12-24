"""Film data model: Film -> Scene -> Shot, persisted as ``data/films/{id}/film.json``.

Asset fields (``image``, ``video``, ``voice`` …) hold bare file names inside the
film's own folder; the dashboard reaches them through
``/v1/films/{id}/files/{name}``.
"""

from __future__ import annotations

import time
import uuid
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, model_validator

Aspect = Literal["9:16", "16:9", "1:1"]
VoiceMode = Literal["tts", "muse", "subtitles", "none"]
"""``muse``: the characters speak in the generated videos, lips in sync; the narrator is TTS."""
Transition = Literal["cut", "soft", "dissolve", "fadeblack"]


class FilmStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    REVIEW = "review"
    """Script and characters are written; waiting for the user to approve them."""


class Stage(str, Enum):
    SCRIPT = "script"
    REFERENCES = "references"
    KEYFRAMES = "keyframes"
    VIDEOS = "videos"
    VOICES = "voices"
    MUSIC = "music"
    RENDER = "render"
    DONE = "done"


STAGE_ORDER = [Stage.SCRIPT, Stage.REFERENCES, Stage.KEYFRAMES, Stage.VIDEOS,
               Stage.VOICES, Stage.MUSIC, Stage.RENDER, Stage.DONE]


RefMode = Literal["all", "face"]


class Character(BaseModel):
    id: str
    name: str
    gender: Literal["male", "female", "unknown"] = "unknown"
    age: str = ""
    region: Literal["north", "central", "south", "unknown"] = "unknown"
    look: str = ""
    """Fixed visual description, repeated in every prompt the character appears in."""
    voice: str = ""
    """TTS preset."""
    voice_desc: str = ""
    """How the character sounds when muse.ai speaks, repeated in every video prompt."""
    voice_sample: str | None = None
    """Recording from the first video they speak in, and its pitch in Hz."""
    voice_pitch: float | None = None
    image: str | None = None
    ref_image: str | None = None
    """Picture the user uploaded for the portrait to be drawn from."""
    ref_mode: RefMode = "all"
    """"all" copies the person and their clothes, "face" takes the clothes from ``look``."""
    error: str | None = None


class Scene(BaseModel):
    id: str
    title: str = ""
    location: str = ""
    time_of_day: str = ""
    mood: str = ""
    image: str | None = None
    """Establishing reference image of the location."""
    error: str | None = None


class Dialogue(BaseModel):
    speaker: str = ""
    """Character id, or "narrator"."""
    text: str = ""
    at: float = 0.0
    """Seconds into the shot when it should be said; the edit moves it if lines would collide."""


class Line(Dialogue):
    """A further line in the same shot, with its own recording."""

    voice: str | None = None
    voice_duration: float | None = None


class Shot(BaseModel):
    source_lines: tuple[int, int] | None = None
    """Inclusive range of non-empty lines in the submitted screenplay, starting at 1."""
    n: int
    scene_id: str
    summary: str = ""
    """What the viewer sees, in the film's language, for the person reviewing the script."""
    shot_type: str = "medium"
    camera: str = "static"
    duration: float = 4.0
    characters: list[str] = Field(default_factory=list)
    image_prompt: str = ""
    video_prompt: str = ""
    dialogue: Dialogue | None = None
    more: list[Line] = Field(default_factory=list)
    """What is said after ``dialogue``; long shots hold a whole exchange."""
    transition: Transition = "cut"
    make: bool = True
    """False leaves the shot for later: nothing is generated for it and the cut goes without it."""
    image: str | None = None
    video: str | None = None
    still: bool = False
    """The user wants a slow camera move over the keyframe here, which costs no video. A video
    the shot already has is kept, so switching back is free."""
    imported_audio: Literal["clip", "original", "file", "mute"] | None = None
    """A local video has its own finished soundtrack, or is intentionally silent."""
    pending_merge: bool = False
    """A new take is ready but has not been included in a cut yet."""
    video_fallback: bool = False
    """True when the clip is a Ken Burns move over the keyframe, not a generated video."""
    voice: str | None = None
    voice_duration: float | None = None
    spoken: list[str] = Field(default_factory=list)
    """What the characters say in the current video ("speaker: text"), when muse.ai speaks."""
    clip_duration: float | None = None
    """Real length of a video with speech, which must not be cut short."""
    pitch: float | None = None
    """Pitch (Hz) of the only speaker in the video."""
    status: Literal["pending", "working", "done", "failed"] = "pending"
    error: str | None = None

    def forget_video(self) -> None:
        self.imported_audio = None
        self.video, self.video_fallback, self.error = None, False, None
        self.spoken, self.clip_duration, self.pitch = [], None, None

    def lines(self) -> list[tuple[Dialogue, Shot | Line]]:
        """Every spoken line with the object that holds its recording."""
        first: list[tuple[Dialogue, Shot | Line]] = (
            [(self.dialogue, self)] if self.dialogue and self.dialogue.text else [])
        return first + [(x, x) for x in self.more if x.text]


class FilmOptions(BaseModel):
    idea: str = Field(default="", max_length=500)
    source_script: str | None = Field(default=None, max_length=20000)
    aspect: Aspect = "9:16"
    shots: int = Field(default=8, ge=1, le=24)
    clip_seconds: int | None = Field(default=None, ge=4, le=30)
    """Length of every generated video; muse.ai makes up to 30 s. None: short 3-6 s shots."""
    total_seconds: int | None = Field(default=None, ge=8, le=600)
    """Flexible pacing: the writer picks how many videos make up this length and gives each
    one the 4-30 s its scene needs. ``shots`` and ``clip_seconds`` are then ignored."""
    style: str = Field(default="", max_length=300)
    voice_mode: VoiceMode = "tts"
    music: str = "auto"
    """"auto", "none", "muse" (muse.ai writes a track) or a file name in the music folder."""
    ambient: bool = True
    """Keep the sound muse.ai makes with each video, low under the voices and the music."""
    language: str = "vi"
    review: bool = False
    """Stop after the script and the character pictures until the user approves."""
    series_id: str | None = None
    """Make this film the next episode of a series."""

    @model_validator(mode="after")
    def validate_input(self) -> FilmOptions:
        if self.source_script is not None:
            if len(self.source_script.strip()) < 2:
                raise ValueError("Hãy nhập nội dung kịch bản.")
            if not self.idea:
                self.idea = self.source_script.strip().splitlines()[0][:120]
                if len(self.idea) < 2:
                    self.idea = "Kịch bản có sẵn"
            self.review = True
        elif len(self.idea.strip()) < 2:
            raise ValueError("Nhập tiêu đề ý tưởng.")
        return self


class Series(BaseModel):
    """Episodes that share a world: same characters, look and format."""

    id: str = Field(default_factory=lambda: "series_" + uuid.uuid4().hex[:16])
    title: str
    premise: str = ""
    aspect: Aspect = "9:16"
    style: str = ""
    characters: list[Character] = Field(default_factory=list)
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)


class Film(BaseModel):
    id: str = Field(default_factory=lambda: "film_" + uuid.uuid4().hex[:16])
    options: FilmOptions
    status: FilmStatus = FilmStatus.QUEUED
    stage: Stage = Stage.SCRIPT
    progress: int = 0
    message: str = ""
    error: str | None = None
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)

    title: str = ""
    logline: str = ""
    visual_style: str = ""
    mood: str = ""
    characters: list[Character] = Field(default_factory=list)
    scenes: list[Scene] = Field(default_factory=list)
    shots: list[Shot] = Field(default_factory=list)
    script_fallback: bool = False
    series_id: str | None = None
    episode: int | None = None
    approved: bool = False
    """The user accepted the script (only asked for with ``options.review``)."""
    rewrite_note: str | None = None
    """What to change in the script on the next run."""

    music_file: str | None = None
    music_track: str | None = None
    """Name of the library track the film's music_file was copied from."""
    music_seconds: float | None = None
    """Film length that muse.ai wrote the music for."""
    needs_render: bool = False
    """An edit or regeneration happened after the last render."""
    final: str | None = None
    capcut: str | None = None
    duration: float | None = None
    warnings: list[str] = Field(default_factory=list)

    @property
    def picked(self) -> list[Shot]:
        """The shots to make now; the others wait until the user ticks them."""
        return [s for s in self.shots if s.make]

    def character(self, cid: str) -> Character | None:
        return next((c for c in self.characters if c.id == cid), None)

    def scene(self, sid: str) -> Scene | None:
        return next((s for s in self.scenes if s.id == sid), None)

    def shot(self, n: int) -> Shot | None:
        return next((s for s in self.shots if s.n == n), None)

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)
