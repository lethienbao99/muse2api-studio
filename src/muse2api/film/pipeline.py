"""FilmMaker: one idea in, a finished film out.

Stages run in order and each one only fills what is still missing, so the same
``_run`` serves a fresh film, a resume after a restart or a failure, and a
re-render after the user edits or regenerates a shot. State is saved after
every finished item, which is what makes resuming cheap: nothing already
generated is paid for twice.

Films run one at a time (``_queue``); inside a film, image and video
generations run ``film_max_parallel`` at once through the Gateway, which leases
accounts and fails over exactly as it does for API requests.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import math
import re
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..config import Settings
from ..core.models import resolve_model
from ..deadline import deadline
from ..drivers.base import ChatRequest, ImageRequest, InputImage, MusicRequest, VideoRequest
from ..errors import (
    InvalidRequest,
    NoAccountAvailable,
    NotFound,
    UpstreamQuotaError,
    UpstreamRefused,
)
from ..services.gateway import Gateway
from . import editor, speech
from .editor import Ffmpeg, FfmpegError, TimelineLine, TimelineShot, find_ffmpeg
from .models import (
    Character,
    Dialogue,
    Film,
    FilmOptions,
    FilmStatus,
    Line,
    RefMode,
    Scene,
    Series,
    Shot,
    Stage,
    VoiceMode,
)
from .music import MusicLibrary
from .script import (
    apply_script,
    extract_json,
    fallback_script,
    has_timeline,
    repair_prompt,
    rewrite_prompt,
    script_prompt,
    series_prompt,
)
from .tts import TtsUnavailable, VieneuTts, assign_voices

log = logging.getLogger(__name__)

FILM_ID = re.compile(r"^(film|series)_[0-9a-f]{16}$")
"""Folders under ``data/films``: one per film, and one per series for its cast."""
SAFE_NAME = re.compile(r"^[A-Za-z0-9_\-]+\.[A-Za-z0-9]+$")
Reference = tuple[bytes | None, str, RefMode]
"""An uploaded character picture: data, mime type, what to take from it.
No data (None) keeps the current picture, empty data removes it."""
REF_PROMPTS: dict[RefMode, str] = {
    "all": ("Draw the character in the attached reference image: the same face, hair, build, "
            "clothes and accessories. Where the text differs from the image, follow the image."),
    "face": ("The character has the face, hair and build of the person in the attached reference "
             "image; where the text differs on those, follow the image. Take the clothes and "
             "accessories from the text, not from the image."),
}
EXT_BY_MIME = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
               "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov",
               "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
               "audio/wave": ".wav", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".aac",
               "audio/ogg": ".ogg", "audio/flac": ".flac"}
MUSE_MUSIC = "muse"
"""``FilmOptions.music``: have muse.ai write a track for this film."""
MUSE_VOICE = "muse"
"""``FilmOptions.voice_mode``: the characters speak in the videos themselves."""
VOICE_SAMPLE_SECONDS = 12
MUSIC_TIMEOUT = 600.0
MUSIC_SECONDS = (15, 120)
NO_MUSIC = ("Không có nhạc nền", "Muse chưa tạo được nhạc")
MOOD_MUSIC = {
    "calm": "calm and warm, soft piano or acoustic guitar with light pads, slow",
    "tense": "tense and suspenseful, low strings and a quiet pulse",
    "sad": "sad and tender, slow solo piano with soft strings",
    "happy": "happy and bright, acoustic guitar, light percussion, medium tempo",
    "epic": "epic and cinematic, building strings, brass and drums",
    "romantic": "romantic and intimate, piano and strings, slow",
    "mysterious": "mysterious, sparse bells and airy pads",
    "uplifting": "uplifting and hopeful, piano and strings that slowly build",
    "dark": "dark and uneasy, deep drones and low piano",
    "playful": "playful and light, pizzicato strings and marimba",
}
DEFAULT_STYLE = "cinematic, photorealistic, natural film lighting, shallow depth of field, 35mm"
NO_TEXT = "No text, no subtitles, no watermark, no logo."
# The voices and the music are added later; the clip only brings the sound of the place.
NATURAL_SOUND = ("Sound: only natural ambience and effects of the scene. Nobody speaks or sings, "
                 "no voice-over, no music.")
ACTIVE = (FilmStatus.QUEUED, FilmStatus.RUNNING)
# Share of the progress bar each stage owns.
WEIGHTS = {Stage.SCRIPT: 8, Stage.REFERENCES: 10, Stage.KEYFRAMES: 25, Stage.VIDEOS: 37,
           Stage.VOICES: 8, Stage.MUSIC: 2, Stage.RENDER: 10}
STAGE_LABEL = {Stage.SCRIPT: "Đang viết kịch bản", Stage.REFERENCES: "Đang tạo ảnh tham chiếu",
               Stage.KEYFRAMES: "Đang tạo khung hình", Stage.VIDEOS: "Đang tạo video",
               Stage.VOICES: "Đang lồng tiếng", Stage.MUSIC: "Đang làm nhạc nền",
               Stage.RENDER: "Đang dựng phim", Stage.DONE: "Hoàn thành"}


class FilmError(RuntimeError):
    pass


def _name_key(name: str) -> str:
    """Characters are the same person across episodes when their names match."""
    return " ".join(name.casefold().split())


def _short(exc: BaseException) -> str:
    return (str(exc) or exc.__class__.__name__)[:400]


class FilmMaker:
    def __init__(self, settings: Settings, gateway: Gateway, tts: VieneuTts | None = None) -> None:
        self.settings = settings
        self.gateway = gateway
        self.root = settings.films_dir
        self.tts = tts or VieneuTts()
        self.music = MusicLibrary(settings.music_root)
        self.films: dict[str, Film] = {}
        self.series: dict[str, Series] = {}
        self._runs: dict[str, asyncio.Task[None]] = {}
        self._queue = asyncio.Lock()
        self._ff: Ffmpeg | None = None

    # ---- storage ----

    def dir_of(self, film_id: str) -> Path:
        if not FILM_ID.match(film_id):
            message = "film not found"
            raise NotFound(message)
        return self.root / film_id

    def save(self, film: Film) -> None:
        film.updated_at = time.time()
        d = self.root / film.id
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "film.json.tmp"
        tmp.write_text(film.model_dump_json(indent=1), encoding="utf-8")
        tmp.replace(d / "film.json")

    async def load(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for d in sorted(self.root.iterdir()):
            s = d / "series.json"
            if d.is_dir() and FILM_ID.match(d.name) and s.is_file():
                try:
                    series = Series.model_validate_json(s.read_text(encoding="utf-8"))
                    self.series[series.id] = series
                except ValueError as exc:
                    log.warning("skipping unreadable series %s: %s", d.name, exc)
                continue
            f = d / "film.json"
            if not (d.is_dir() and FILM_ID.match(d.name) and f.is_file()):
                continue
            try:
                film = Film.model_validate_json(f.read_text(encoding="utf-8"))
            except ValueError as exc:
                log.warning("skipping unreadable film %s: %s", d.name, exc)
                continue
            if film.status in ACTIVE:
                film.status = FilmStatus.INTERRUPTED
                film.message = "Bị gián đoạn do server khởi động lại. Bấm Chạy tiếp."
                self.save(film)
            self.films[film.id] = film
        log.info("film maker: loaded %d film(s)", len(self.films))

    async def shutdown(self) -> None:
        runs = list(self._runs.values())
        for task in runs:
            task.cancel()
        for task in runs:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for film in self.films.values():
            if film.status in ACTIVE:
                film.status = FilmStatus.INTERRUPTED
                film.message = "Bị gián đoạn do server dừng. Bấm Chạy tiếp."
                self.save(film)

    def get(self, film_id: str) -> Film:
        film = self.films.get(film_id)
        if film is None:
            message = f"film '{film_id}' not found"
            raise NotFound(message)
        return film

    def list(self) -> list[Film]:
        return sorted(self.films.values(), key=lambda f: f.created_at, reverse=True)

    def file_path(self, film_id: str, name: str) -> Path:
        if not SAFE_NAME.match(name):
            message = "file not found"
            raise NotFound(message)
        p = self.dir_of(film_id) / name
        if not p.is_file():
            message = "file not found"
            raise NotFound(message)
        return p

    def _store(self, film: Film | Series, data: bytes, mime: str, prefix: str, old: str | None) -> str:
        ext = EXT_BY_MIME.get(mime.split(";", 1)[0].strip().lower(), ".bin")
        # A fresh name per version: browsers cache /files/{name} for a long time.
        name = f"{prefix}_{uuid.uuid4().hex[:6]}{ext}"
        (self.root / film.id / name).write_bytes(data)
        self._drop(film, old)
        return name

    def _drop(self, film: Film | Series, name: str | None) -> None:
        if name and SAFE_NAME.match(name):
            with contextlib.suppress(OSError):
                (self.root / film.id / name).unlink(missing_ok=True)

    def ffmpeg(self) -> Ffmpeg:
        if self._ff is None:
            self._ff = Ffmpeg(find_ffmpeg(self.settings.ffmpeg_path))
        return self._ff

    # ---- control ----

    def create(self, options: FilmOptions) -> Film:
        film = Film(options=options, title=options.idea[:120])
        if options.series_id:
            series = self.get_series(options.series_id)
            # Every episode looks alike.
            options.aspect, options.style = series.aspect, series.style
            film.series_id, film.episode = series.id, self._next_episode(series.id)
        self.films[film.id] = film
        self.save(film)
        self.start(film.id)
        return film

    def start(self, film_id: str, *, redraw: Character | None = None,
              job: Callable[[], Awaitable[str]] | None = None) -> Film:
        film = self.get(film_id)
        if film_id in self._runs:
            return film
        film.status = FilmStatus.QUEUED
        film.error = None
        film.message = "Đang chờ phim khác chạy xong" if self._queue.locked() else "Đang bắt đầu"
        self.save(film)
        task = asyncio.create_task(self._run_guarded(film, redraw, job), name=f"film-{film.id}")
        self._runs[film.id] = task
        task.add_done_callback(lambda _t, fid=film.id: self._runs.pop(fid, None))
        return film

    async def cancel(self, film_id: str) -> Film:
        film = self.get(film_id)
        task = self._runs.get(film_id)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            if task.cancelled() and film.status == FilmStatus.QUEUED:
                film.status = FilmStatus.CANCELLED
                film.message = "Đã dừng. Bấm Chạy tiếp để làm nốt."
                self.save(film)
        return film

    async def delete(self, film_id: str) -> None:
        self.get(film_id)
        await self.cancel(film_id)
        self.films.pop(film_id, None)
        shutil.rmtree(self.dir_of(film_id), ignore_errors=True)

    def _editable(self, film: Film) -> None:
        if film.id in self._runs:
            message = "Phim đang chạy; dừng lại hoặc chờ xong rồi sửa."
            raise InvalidRequest(message)

    def update_shot(self, film_id: str, n: int, patch: dict[str, Any]) -> Film:
        film = self.get(film_id)
        self._editable(film)
        shot = film.shot(n)
        if shot is None:
            message = f"shot {n} not found"
            raise NotFound(message)
        for key in ("image_prompt", "video_prompt", "shot_type", "camera"):
            if isinstance(patch.get(key), str):
                setattr(shot, key, patch[key].strip()[:2400])
        if patch.get("transition") in editor.TRANSITION_SECONDS:
            shot.transition = patch["transition"]
        if patch.get("still") is not None:
            shot.still = patch["still"]
        if patch.get("make") is not None:
            shot.make = patch["make"]
        if isinstance(patch.get("duration"), int | float):
            shot.duration = max(2.0, min(30.0, float(patch["duration"])))
        if "dialogue" in patch:
            text = str(patch.get("dialogue") or "").strip()[:300]
            speaker = str(patch.get("speaker") or (shot.dialogue.speaker if shot.dialogue else "narrator"))
            if speaker != "narrator" and film.character(speaker) is None:
                speaker = "narrator"
            old = (shot.dialogue.text, shot.dialogue.speaker) if shot.dialogue else ("", "")
            if (text, speaker) != old:
                at = shot.dialogue.at if shot.dialogue else 0.0
                shot.dialogue = Dialogue(speaker=speaker, text=text, at=at) if text else None
                self._drop(film, shot.voice)
                shot.voice, shot.voice_duration = None, None
        if patch.get("more") is not None:
            old_lines = list(shot.more)
            shot.more = []
            for raw in patch["more"]:
                text = raw["text"].strip()[:300]
                if not text:
                    continue
                speaker = raw["speaker"] if film.character(raw["speaker"]) else "narrator"
                same = next((x for x in old_lines if (x.text, x.speaker) == (text, speaker)), None)
                if same is not None:
                    old_lines.remove(same)
                line = same or Line(speaker=speaker, text=text)
                line.at = raw["at"]
                shot.more.append(line)
            shot.more.sort(key=lambda x: x.at)
            for x in old_lines:
                self._drop(film, x.voice)
        film.needs_render = True
        self.save(film)
        return film

    def update_film(self, film_id: str, patch: dict[str, Any]) -> Film:
        """Rename a film, or move it into, out of or within a series."""
        film = self.get(film_id)
        self._editable(film)
        if patch.get("title"):
            film.title = str(patch["title"]).strip()[:120] or film.title
        if patch.get("logline") is not None:
            film.logline = str(patch["logline"]).strip()[:400]
        if "series_id" in patch and (patch["series_id"] or None) != film.series_id:
            film.series_id, film.episode = None, None
            if patch["series_id"]:
                series = self.get_series(patch["series_id"])
                film.series_id, film.episode = series.id, self._next_episode(series.id)
                self._share_cast(film)
        if patch.get("episode") and film.series_id:
            film.episode = int(patch["episode"])
        self.save(film)
        return film

    # ---- review ----

    def _in_review(self, film: Film) -> None:
        self._editable(film)
        if not film.options.review or film.approved or not film.shots:
            message = "Chỉ làm được khi phim đang chờ duyệt kịch bản."
            raise InvalidRequest(message)

    @staticmethod
    def _some_picked(film: Film) -> None:
        if film.shots and not film.picked:
            message = "Chưa chọn shot nào. Tích “Tạo shot này” ở ít nhất một shot."
            raise InvalidRequest(message)

    def approve(self, film_id: str) -> Film:
        film = self.get(film_id)
        self._in_review(film)
        self._some_picked(film)
        film.approved = True
        self.save(film)
        return self.start(film_id)

    def rewrite(self, film_id: str, note: str = "", shots: int | None = None,
                clip_seconds: int | None = None, total_seconds: int | None = None,
                voice_mode: VoiceMode | None = None) -> Film:
        """Write the script again following ``note`` or a new length.

        ``total_seconds`` switches to flexible pacing, the other two to equal videos.
        """
        film = self.get(film_id)
        self._in_review(film)
        o = film.options
        fixed = bool(shots or clip_seconds) and not total_seconds
        size = (shots or o.shots, clip_seconds or o.clip_seconds,
                None if fixed else total_seconds or o.total_seconds)
        resized = size != (o.shots, o.clip_seconds, o.total_seconds)
        note = note.strip()[:2000]
        revoiced = voice_mode is not None and voice_mode != o.voice_mode
        if not note and not resized and not revoiced:
            message = "Ghi góp ý, hoặc đổi độ dài hay cách lồng tiếng rồi bấm viết lại."
            raise InvalidRequest(message)
        o.shots, o.clip_seconds, o.total_seconds = size
        if resized:
            note += "\nAdapt the script to the number and length of shots given in the constraints."
        if voice_mode is not None and revoiced:
            o.voice_mode = voice_mode
            note += "\nAdapt who speaks in each shot, and the voices, to the dialogue rules in the constraints."
        film.rewrite_note = note.strip()
        self.save(film)
        return self.start(film_id)

    def delete_shot(self, film_id: str, n: int) -> Film:
        film = self.get(film_id)
        self._in_review(film)
        if film.shot(n) is None:
            message = f"shot {n} not found"
            raise NotFound(message)
        if len(film.shots) <= 1:
            message = "Phim phải còn ít nhất một shot."
            raise InvalidRequest(message)
        film.shots = [s for s in film.shots if s.n != n]
        for i, s in enumerate(film.shots, 1):
            s.n = i
        used = {s.scene_id for s in film.shots}
        film.scenes = [s for s in film.scenes if s.id in used]
        self.save(film)
        return film

    def _set_reference(self, owner: Film | Series, c: Character, ref: Reference | None) -> None:
        if ref is None:
            return
        data, mime, c.ref_mode = ref
        if data:
            c.ref_image = self._store(owner, data, mime, f"ref_{c.id}", c.ref_image)
        elif data is not None:
            self._drop(owner, c.ref_image)
            c.ref_image = None

    def redraw_character(self, film_id: str, cid: str, ref: Reference | None = None) -> Film:
        film = self.get(film_id)
        self._in_review(film)
        c = film.character(cid)
        if c is None:
            message = f"character '{cid}' not found"
            raise NotFound(message)
        self._set_reference(film, c, ref)
        # _store replaces the previous portrait only after a successful draw.
        c.error = None
        return self.start(film_id, redraw=c)

    # ---- series ----

    def get_series(self, series_id: str) -> Series:
        series = self.series.get(series_id)
        if series is None:
            message = "Không tìm thấy bộ phim"
            raise NotFound(message)
        return series

    def save_series(self, series: Series) -> None:
        series.updated_at = time.time()
        d = self.root / series.id
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "series.json.tmp"
        tmp.write_text(series.model_dump_json(indent=1), encoding="utf-8")
        tmp.replace(d / "series.json")
        self.series[series.id] = series

    def episodes(self, series_id: str) -> list[Film]:
        return sorted((f for f in self.films.values() if f.series_id == series_id),
                      key=lambda f: (f.episode or 0, f.created_at))

    def _next_episode(self, series_id: str) -> int:
        return max((f.episode or 0 for f in self.episodes(series_id)), default=0) + 1

    def delete_series(self, series_id: str) -> None:
        """Remove the series and its cast; the episodes stay as single films."""
        self.get_series(series_id)
        for film in self.episodes(series_id):
            film.series_id, film.episode = None, None
            self.save(film)
        del self.series[series_id]
        shutil.rmtree(self.dir_of(series_id), ignore_errors=True)

    def series_character(self, series: Series, cid: str) -> Character:
        c = next((c for c in series.characters if c.id == cid), None)
        if c is None:
            message = f"character '{cid}' not found"
            raise NotFound(message)
        return c

    def add_series_character(self, series: Series, fields: dict[str, Any]) -> Character:
        name = str(fields.get("name") or "").strip()
        if any(_name_key(c.name) == _name_key(name) for c in series.characters):
            message = f"Bộ phim đã có nhân vật {name}"
            raise InvalidRequest(message)
        c = Character(**{**fields, "name": name, "id": "c" + uuid.uuid4().hex[:6]})
        series.characters.append(c)
        self.save_series(series)
        return c

    def remove_series_character(self, series: Series, cid: str) -> None:
        c = self.series_character(series, cid)
        series.characters.remove(c)
        self._drop(series, c.image)
        self._drop(series, c.ref_image)
        self._drop(series, c.voice_sample)
        self.save_series(series)

    def update_series_character(self, series: Series, cid: str, patch: dict[str, Any]) -> None:
        c = self.series_character(series, cid)
        if patch.get("voice_desc", c.voice_desc) != c.voice_desc:
            self._forget_voice(series, c)
        for key, value in patch.items():
            setattr(c, key, value)
        self.save_series(series)

    def _forget_voice(self, owner: Film | Series, c: Character) -> None:
        """The next video the character speaks in sets their voice again."""
        self._drop(owner, c.voice_sample)
        c.voice_sample = c.voice_pitch = None

    async def draw_series_character(self, series: Series, cid: str,
                                    ref: Reference | None = None) -> None:
        c = self.series_character(series, cid)
        self._set_reference(series, c, ref)
        await self._draw(series, c, series.style or DEFAULT_STYLE)
        if self.series.get(series.id) is not series:  # deleted while drawing
            shutil.rmtree(self.root / series.id, ignore_errors=True)
            message = "Bộ phim đã bị xoá trong lúc vẽ"
            raise NotFound(message)
        self.save_series(series)

    def _copy_image(self, src: Film | Series, dst: Film | Series, c: Character) -> str | None:
        return self._copy_file(src, dst, c.image, f"char_{c.id}")

    def _copy_file(self, src: Film | Series, dst: Film | Series, source: str | None,
                   prefix: str) -> str | None:
        path = self.root / src.id / source if source else None
        if path is None or not path.is_file():
            return None
        name = f"{prefix}_{uuid.uuid4().hex[:6]}{path.suffix}"
        shutil.copyfile(path, self.root / dst.id / name)
        return name

    def _cast_from_series(self, film: Film, old: list[Character]) -> None:
        """Give the episode's recurring characters their fixed look, voice and picture.

        After a rewrite (``old``) they stay as they were in this episode, edits included.
        """
        series = self.series.get(film.series_id or "")
        if series is None:
            return
        known = {_name_key(c.name): c for c in series.characters}
        for i, c in enumerate(film.characters):
            if (match := known.get(_name_key(c.name))) is None:
                continue
            was = next((o for o in old if _name_key(o.name) == _name_key(c.name)), None)
            same = (was or match).model_copy(update={"id": c.id, "error": None})
            if was is None:
                same.image = self._copy_image(series, film, match)
                same.ref_image = self._copy_file(series, film, match.ref_image, f"ref_{c.id}")
                same.voice_sample = self._copy_file(series, film, match.voice_sample, f"sample_{c.id}")
                same.voice_desc = match.voice_desc or c.voice_desc
            film.characters[i] = same

    def _share_cast(self, film: Film) -> None:
        """Add the episode's new characters to the series, for the episodes after it."""
        series = self.series.get(film.series_id or "")
        if series is None:
            return
        known = {_name_key(c.name): c for c in series.characters}
        used = {cid for s in film.shots for cid in s.characters}
        for c in film.characters:
            if c.id not in used:
                continue
            match = known.get(_name_key(c.name))
            if match is None:
                match = c.model_copy(update={"id": "c" + uuid.uuid4().hex[:6], "image": None,
                                             "ref_image": None, "voice_sample": None, "voice_pitch": None, "error": None})
                series.characters.append(match)
            match.voice = match.voice or c.voice
            match.voice_desc = match.voice_desc or c.voice_desc
            if not match.voice_sample and c.voice_sample and match.voice_desc == c.voice_desc:
                match.voice_sample = self._copy_file(film, series, c.voice_sample, f"sample_{match.id}")
                match.voice_pitch = c.voice_pitch
            if not match.image and c.image:
                match.image = self._copy_image(film, series, c)
                if not match.ref_image:
                    match.ref_image = self._copy_file(film, series, c.ref_image, f"ref_{match.id}")
                    match.ref_mode = c.ref_mode
        self.save_series(series)

    def update_character(self, film_id: str, cid: str, patch: dict[str, Any]) -> Film:
        film = self.get(film_id)
        self._editable(film)
        c = film.character(cid)
        if c is None:
            message = f"character '{cid}' not found"
            raise NotFound(message)
        for key in ("name", "age", "gender", "region"):
            if patch.get(key) is not None:
                setattr(c, key, patch[key])
        look = patch.get("look")
        if look is not None and look != c.look:
            for s in film.shots:  # the writer repeats the look inside the prompts
                if c.look:
                    s.image_prompt = s.image_prompt.replace(c.look, look)
            c.look = look
        if patch.get("voice_desc", c.voice_desc) != c.voice_desc:
            c.voice_desc = patch["voice_desc"].strip()
            self._forget_voice(film, c)
        voice = patch.get("voice")
        if voice and c.voice != voice:
            c.voice = voice
            for s in film.shots:
                for line, rec in s.lines():
                    if line.speaker == cid:
                        self._drop(film, rec.voice)
                        rec.voice, rec.voice_duration = None, None
            film.needs_render = True
        self.save(film)
        return film

    def _postproduction(self, film_id: str) -> Film:
        film = self.get(film_id)
        self._editable(film)
        if not film.shots or (film.options.review and not film.approved):
            raise InvalidRequest("Cần duyệt kịch bản trước khi sinh hoặc ghép shot.")
        return film

    def saved_audio(self, film: Film, n: int) -> Path:
        return self.dir_of(film.id) / "sources" / f"shot_{n:02d}.m4a"

    async def import_video(self, film_id: str, n: int, folder: Path,
                           mode: str) -> Film:
        film = self._postproduction(film_id)
        shot = film.shot(n)
        if shot is None:
            raise NotFound(f"shot {n} not found")
        version = film.updated_at
        video = folder / "video"
        audio = {"clip": video, "original": self.saved_audio(film, n),
                 "file": folder / "audio", "mute": None}[mode]
        if audio is not None and not audio.is_file():
            raise InvalidRequest("Thiếu tệp âm thanh cho shot này.")
        try:
            seconds = await self.ffmpeg().import_clip(video, audio, folder)
        except FfmpegError as exc:
            raise InvalidRequest("Không đọc được video hoặc âm thanh. Nếu clip không có tiếng, "
                                 "hãy chọn nhạc riêng hoặc tắt tiếng.") from exc
        except ValueError as exc:
            raise InvalidRequest(str(exc)) from exc

        # The upload and conversion may run while the dashboard is open in another tab.
        if self._postproduction(film_id).updated_at != version:
            raise InvalidRequest("Phim đã thay đổi trong lúc nhập. Tải lại rồi chọn video lần nữa.")
        take = shot.model_copy(deep=True)
        take.forget_video()
        key = uuid.uuid4().hex[:10]
        take.video, take.image = f"local_{n:02d}_{key}.mp4", f"local_{n:02d}_{key}.jpg"
        take.imported_audio = mode
        take.duration = seconds
        take.make = take.pending_merge = True
        take.still, take.status = False, "done"
        work = self.dir_of(film_id)
        (folder / "poster.jpg").replace(work / take.image)
        (folder / "clip.mp4").replace(work / take.video)
        film.shots[film.shots.index(shot)] = take
        film.needs_render = True
        film.error = None
        film.message = f"Đã thay shot {n} ({seconds:g} giây). Xem thử rồi bấm “Ghép lại phim”."
        self.save(film)
        return film

    def remake_shot(self, film_id: str, n: int, what: str) -> Film:
        film = self._postproduction(film_id)
        shot = film.shot(n)
        if shot is None:
            raise NotFound(f"shot {n} not found")
        if what == "video" and not shot.image:
            raise InvalidRequest("Cần sinh khung hình trước khi tạo video.")
        if what == "voice" and shot.imported_audio and not shot.still:
            raise InvalidRequest("Clip nhập dùng âm thanh đã chọn khi thay video.")
        if what == "voice" and (film.options.voice_mode not in ("tts", MUSE_VOICE) or not any(
            not self._performed(film, shot, line) for line, _ in shot.lines()
        )):
            raise InvalidRequest("Shot không có lời đọc riêng. Hãy sinh lại video để đổi thoại khớp miệng.")
        return self.start(film_id, job=lambda: self._remake_shot(film, shot, what))

    @staticmethod
    def _shot_files(shot: Shot) -> set[str]:
        return {name for name in (shot.image, shot.video, *(rec.voice for _, rec in shot.lines())) if name}

    async def _remake_shot(self, film: Film, original: Shot, what: str) -> str:
        # Work on a detached shot. Intermediate progress saves still point to the playable take.
        take = original.model_copy(deep=True)
        take.make = True
        previous = self._shot_files(original)
        try:
            if what == "voice":
                for line, rec in take.lines():
                    if not self._performed(film, take, line):
                        rec.voice, rec.voice_duration = None, None
            else:
                take.forget_video()
                if what == "image":
                    take.image = None
                    self._stage(film, Stage.KEYFRAMES, f"shot {take.n}")
                    await self._keyframes(film, [take])
                    if not take.image:
                        raise FilmError(take.error or "Không tạo được khung hình.")
                else:
                    take.still = False
                if not take.still:
                    # _heard clears obsolete TTS on success. Keep the original files until commit.
                    for line, rec in take.lines():
                        if film.options.voice_mode == MUSE_VOICE and film.character(line.speaker):
                            rec.voice, rec.voice_duration = None, None
                    self._stage(film, Stage.VIDEOS, f"shot {take.n}")
                    await self._videos(film, [take])
                    if not take.video:
                        raise FilmError(take.error or "Không tạo được video.")
                take.status = "done"
            if self._to_voice(film, take):
                self._stage(film, Stage.VOICES, f"shot {take.n}")
                await self._voices(film, [take])
                if self._to_voice(film, take):
                    raise FilmError("Chưa tạo được giọng đọc.")
        except BaseException as exc:
            for name in self._shot_files(take) - previous:
                self._drop(film, name)
            if isinstance(exc, Exception):
                raise FilmError(f"Shot {take.n} chưa được thay. {_short(exc)}") from exc
            raise
        take.pending_merge = film.needs_render = True
        film.shots[film.shots.index(original)] = take
        self.save(film)
        for name in previous - self._shot_files(take):
            self._drop(film, name)
        return f"Đã sinh riêng shot {take.n}. Xem lại rồi bấm “Ghép lại phim”."

    def assemble(self, film_id: str) -> Film:
        film = self._postproduction(film_id)
        self._some_picked(film)
        work = self.dir_of(film_id)
        missing = []
        for shot in film.picked:
            if not shot.image or not (work / shot.image).is_file():
                missing.append(str(shot.n))
            elif not shot.still and not shot.video_fallback and (
                not shot.video or not (work / shot.video).is_file()
            ):
                missing.append(str(shot.n))
        if missing:
            raise InvalidRequest("Thiếu tư liệu cho shot " + ", ".join(missing)
                                 + ". Hãy sinh riêng hoặc bỏ tích các shot này trước khi ghép.")
        return self.start(film_id, job=lambda: self._assemble(film))

    async def _assemble(self, film: Film) -> str:
        # Reuse the current music and all selected clips. No calls to Muse.
        if any(self._to_voice(film, s) for s in film.picked):
            self._stage(film, Stage.VOICES)
            await self._voices(film)
            if any(self._to_voice(film, s) for s in film.picked):
                raise FilmError("Còn thiếu giọng đọc. Bản dựng cũ được giữ nguyên.")
        self._stage(film, Stage.RENDER)
        await self._render(film, strict=True)
        return f"Đã ghép {len(film.picked)} shot thành phim và cập nhật gói CapCut."

    def regenerate(self, film_id: str, n: int, what: str) -> Film:
        film = self.get(film_id)
        self._editable(film)
        shot = film.shot(n)
        if shot is None:
            message = f"shot {n} not found"
            raise NotFound(message)
        shot.make = True
        if what == "image":
            # The video starts from the keyframe, so a new keyframe means a new video.
            self._drop(film, shot.image)
            self._drop(film, shot.video)
            shot.image = None
            shot.forget_video()
            shot.status = "pending"
        elif what == "video":
            shot.still = False
            self._drop(film, shot.video)
            shot.forget_video()
        elif what == "voice":
            for _, rec in shot.lines():
                self._drop(film, rec.voice)
                rec.voice, rec.voice_duration = None, None
        else:
            message = "what must be image, video or voice"
            raise InvalidRequest(message)
        film.needs_render = True
        self.save(film)
        return self.start(film_id)

    def render(self, film_id: str) -> Film:
        film = self.get(film_id)
        self._editable(film)
        self._some_picked(film)
        film.needs_render = True
        self.save(film)
        return self.start(film_id)

    # ---- the run ----

    async def _run_guarded(self, film: Film, redraw: Character | None = None,
                           job: Callable[[], Awaitable[str]] | None = None) -> None:
        try:
            async with self._queue:
                film.status = FilmStatus.RUNNING
                if redraw is not None:
                    # Explicit portrait requests are independent of automatic film production.
                    self._stage(film, Stage.REFERENCES, redraw.name)
                    await self._draw(film, redraw, self._style(film))
                    film.status = FilmStatus.REVIEW
                    film.message = (f"Không vẽ được {redraw.name}. Xem lỗi ở thẻ nhân vật."
                                    if redraw.error else f"Đã vẽ {redraw.name}. Chờ bạn duyệt.")
                    self.save(film)
                    return
                self.save(film)
                if job is not None:
                    film.message = await job()
                    film.status, film.stage, film.progress = FilmStatus.SUCCEEDED, Stage.DONE, 100
                    self.save(film)
                    return
                finished = await self._run(film)
            if finished:
                film.status = FilmStatus.SUCCEEDED
                film.stage = Stage.DONE
                film.progress = 100
                film.message = "Hoàn thành"
                if len(film.picked) < len(film.shots):
                    film.message = (f"Đã làm {len(film.picked)}/{len(film.shots)} shot. Tích “Tạo shot này” "
                                    f"ở shot muốn làm thêm rồi bấm “Sinh tiếp”.")
            else:
                film.status = FilmStatus.REVIEW
                film.message = "Kịch bản và nhân vật đã xong, chờ bạn duyệt"
        except asyncio.CancelledError:
            film.status = FilmStatus.CANCELLED
            film.message = ("Đã dừng. Bản dựng trước được giữ nguyên." if job else
                            "Đã dừng. Bấm Chạy tiếp để làm nốt.")
            self.save(film)
            raise
        except Exception as exc:  # noqa: BLE001 - every failure ends up on the film card
            log.exception("film %s failed", film.id)
            film.status = FilmStatus.FAILED
            film.error = _short(exc)
            film.message = "Lỗi: " + film.error
        self.save(film)

    def _stage(self, film: Film, stage: Stage, detail: str = "") -> None:
        film.stage = stage
        label = ("Đang phân tích kịch bản và chia cảnh" if stage == Stage.SCRIPT and film.options.source_script
                 else STAGE_LABEL[stage])
        film.message = label + (f" ({detail})" if detail else "")
        film.progress = self._progress(film)
        self.save(film)

    def _progress(self, film: Film) -> int:
        def frac(done: int, total: int) -> float:
            return 1.0 if total == 0 else done / total

        shots = film.picked
        refs: list[Character | Scene] = [*film.characters, *film.scenes]
        parts = {
            Stage.SCRIPT: 1.0 if shots else 0.0,
            Stage.REFERENCES: frac(sum(1 for r in refs if r.image or r.error), len(refs)),
            Stage.KEYFRAMES: frac(sum(1 for s in shots if s.image or s.status == "failed"), len(shots)),
            Stage.VIDEOS: frac(sum(1 for s in shots if s.video or s.video_fallback or s.still
                                   or s.status == "failed"), len(shots)),
            Stage.VOICES: frac(sum(1 for s in shots if not self._to_voice(film, s)), len(shots)),
            Stage.MUSIC: 1.0 if film.stage.value in ("render", "done") else 0.0,
            Stage.RENDER: 1.0 if film.final and not film.needs_render else 0.0,
        }
        if not shots:
            parts = {k: (v if k is Stage.SCRIPT else 0.0) for k, v in parts.items()}
        return min(99, round(sum(WEIGHTS[k] * v for k, v in parts.items())))

    async def _run(self, film: Film) -> bool:
        """Returns False when the film stops for the user to review the script."""
        # Fail before spending quota when the film could never be cut.
        try:
            self.ffmpeg()
        except FfmpegError as exc:
            raise FilmError(str(exc)) from exc
        if not film.shots or film.rewrite_note:
            self._stage(film, Stage.SCRIPT)
            await self._write_script(film)
        if film.options.source_script and not film.approved:
            return False
        self._stage(film, Stage.REFERENCES)
        if film.options.review and not film.approved:
            # Only the characters: the rest is drawn from a script that may still change.
            await self._references(film, scenes=False)
            return False
        self._some_picked(film)
        await self._references(film)
        self._share_cast(film)
        self._stage(film, Stage.KEYFRAMES)
        await self._keyframes(film)
        if not any(s.image for s in film.picked):
            message = "Không tạo được khung hình nào: " + (film.picked[0].error or "lỗi không rõ")
            raise FilmError(message)
        self._stage(film, Stage.VIDEOS)
        await self._videos(film)
        self._stage(film, Stage.VOICES)
        await self._voices(film)
        self._share_cast(film)
        self._stage(film, Stage.MUSIC)
        await self._music(film)
        if not film.final or film.needs_render:
            self._stage(film, Stage.RENDER)
            await self._render(film)
        return True

    async def _parallel(self, film: Film, jobs: list[Callable[[], Awaitable[None]]],
                        stage: Stage) -> None:
        sem = asyncio.Semaphore(max(1, self.settings.film_max_parallel))
        done = 0

        async def one(job: Callable[[], Awaitable[None]]) -> None:
            nonlocal done
            async with sem:
                await job()
            done += 1
            self._stage(film, stage, f"{done}/{len(jobs)}")

        await asyncio.gather(*(one(j) for j in jobs))

    # ---- stages ----

    async def _chat(self, prompt: str) -> str:
        req = ChatRequest(prompt=prompt, model=resolve_model(None, "chat").id,
                          timeout=self.settings.chat_timeout,
                          first_token_timeout=self.settings.first_token_timeout)
        return await self.gateway.chat_complete(req)

    async def _write_script(self, film: Film) -> None:
        context = ""
        if series := self.series.get(film.series_id or ""):
            number = film.episode or 1
            earlier = [f for f in self.episodes(series.id)
                       if f.id != film.id and f.shots and (f.episode or 0) < number]
            context = series_prompt(series, number, earlier, cast_only=bool(film.options.source_script))
        prompt = script_prompt(film, context)
        note, old = film.rewrite_note, film.characters
        if note and film.shots:
            if film.options.source_script:
                prompt += f"\nRevise the shot breakdown only. Keep the screenplay intact. Notes: {note}"
            else:
                prompt += rewrite_prompt(film, note)
        error = ""
        for attempt in range(2):
            correction = (f"Redo the complete breakdown. Correct this error: {error}"
                          if film.options.source_script else repair_prompt(error))
            text = await self._chat(prompt if attempt == 0 else prompt + "\n\n" + correction)
            (self.root / film.id / f"script_{attempt + 1}.txt").write_text(text, encoding="utf-8")
            try:
                apply_script(film, extract_json(text))
            except ValueError as exc:
                error = str(exc)
                continue
            film.rewrite_note = None
            film.script_fallback = False
            film.warnings = []
            self._cast_from_series(film, old)
            self._keep_pictures(film, old)
            self.save(film)
            return
        film.rewrite_note = None
        if film.shots:
            film.warn(f"Muse chưa viết lại được kịch bản ({error}); giữ bản cũ. Bạn thử góp ý lại.")
            self.save(film)
            return
        if film.options.source_script:
            raise FilmError(f"Chưa chia được cảnh từ bản gốc ({error}). Bấm Chạy tiếp để thử lại.")
        fallback_script(film)
        film.warn(f"Model không trả kịch bản hợp lệ ({error}); dùng kịch bản khung từ ý tưởng.")
        self.save(film)

    def _keep_pictures(self, film: Film, old: list[Character]) -> None:
        """After a rewrite: unchanged characters keep their picture and voice."""
        before = {_name_key(c.name): c for c in old}
        kept = set()
        for c in film.characters:
            was = before.get(_name_key(c.name))
            if was is not None:
                c.voice = was.voice
                if film.options.voice_mode == MUSE_VOICE:
                    c.voice_desc = c.voice_desc or was.voice_desc
                else:
                    c.voice_desc = was.voice_desc
                if was.look == c.look and was.image not in kept:
                    c.image = was.image
                    kept.add(was.image)
                if was.ref_image not in kept:
                    c.ref_image, c.ref_mode = was.ref_image, was.ref_mode
                    kept.add(was.ref_image)
        for c in old:
            for name in (c.image, c.ref_image):
                if name not in kept:
                    self._drop(film, name)

    async def _draw(self, owner: Film | Series, c: Character, style: str) -> None:
        prompt = (f"Character reference photo of {c.name}, {c.age}: {c.look}. "
                  f"Front-facing waist-up portrait, plain neutral background, soft even "
                  f"light. {style}. {NO_TEXT}")
        if c.ref_image:
            prompt += " " + REF_PROMPTS[c.ref_mode]
        try:
            refs = [r] if (r := self._input(owner, c.ref_image)) else []
            if c.ref_image and not refs:
                message = "Không còn ảnh mẫu của nhân vật, hãy tải lên lại."
                raise FilmError(message)
            data, mime = await self._image(prompt, "1:1", refs)
            c.image, c.error = self._store(owner, data, mime, f"char_{c.id}", c.image), None
        except Exception as exc:  # noqa: BLE001 - recorded on the card, film goes on
            c.error = _short(exc)

    def _style(self, film: Film) -> str:
        return film.visual_style or film.options.style or DEFAULT_STYLE

    async def _image(self, prompt: str, size: str, refs: list[InputImage]) -> tuple[bytes, str]:
        req = ImageRequest(prompt=prompt, model=resolve_model(None, "image").id, size=size, n=1,
                           reference_images=refs, timeout=self.settings.image_timeout)
        results = await self.gateway.generate_image(req)
        if not results:
            message = "no image returned"
            raise FilmError(message)
        return results[0].data, results[0].mime

    def _input(self, film: Film | Series, name: str | None) -> InputImage | None:
        if not name:
            return None
        p = self.root / film.id / name
        if not p.is_file():
            return None
        mime = next((m for m, e in EXT_BY_MIME.items() if e == p.suffix.lower()), "image/png")
        return InputImage(p.read_bytes(), mime)

    async def _references(self, film: Film, *, scenes: bool = True) -> None:
        style = self._style(film)
        jobs: list[Callable[[], Awaitable[None]]] = []

        def char_job(c: Character) -> Callable[[], Awaitable[None]]:
            async def run() -> None:
                await self._draw(film, c, style)
                self.save(film)
            return run

        def scene_job(s: Scene) -> Callable[[], Awaitable[None]]:
            async def run() -> None:
                prompt = (f"Establishing shot of {s.location}, {s.time_of_day}, {s.mood} "
                          f"atmosphere, empty of people. {style}. {NO_TEXT}")
                try:
                    data, mime = await self._image(prompt, film.options.aspect, [])
                    s.image, s.error = self._store(film, data, mime, f"scene_{s.id}", s.image), None
                except Exception as exc:  # noqa: BLE001
                    s.error = _short(exc)
                self.save(film)
            return run

        shots = film.picked if scenes else film.shots
        used_chars = {cid for s in shots for cid in s.characters}
        used_scenes = {s.scene_id for s in shots}
        jobs += [char_job(c) for c in film.characters if not c.image and c.id in used_chars]
        if scenes:
            jobs += [scene_job(s) for s in film.scenes if not s.image and s.id in used_scenes]
        await self._parallel(film, jobs, Stage.REFERENCES)

    def _keyframe_prompt(self, film: Film, shot: Shot, has_refs: bool) -> str:
        scene = film.scene(shot.scene_id)
        parts = [f"{shot.shot_type} shot. {shot.image_prompt}"]
        for cid in shot.characters:
            c = film.character(cid)
            if c is not None and c.look:
                parts.append(f"{c.name}: {c.look}.")
        if scene is not None and scene.location:
            parts.append(f"Setting: {scene.location}, {scene.time_of_day}.")
        parts.append(f"{self._style(film)}. Cinematic film still. {NO_TEXT}")
        if has_refs:
            parts.append("Use the attached reference images to keep exactly the same faces, "
                         "hair, clothes and location; where the text differs from them, follow the images.")
        return " ".join(parts)

    async def _keyframes(self, film: Film, shots: list[Shot] | None = None) -> None:
        def job(shot: Shot) -> Callable[[], Awaitable[None]]:
            async def run() -> None:
                # Up to 3 character portraits plus the location: the muse.ai upload limit is 4.
                names = [c.image for c in (film.character(cid) for cid in shot.characters[:3]) if c]
                scene = film.scene(shot.scene_id)
                if scene is not None:
                    names.append(scene.image)
                refs = [r for r in (self._input(film, n) for n in names) if r is not None]
                shot.status = "working"
                try:
                    data, mime = await self._image(self._keyframe_prompt(film, shot, bool(refs)),
                                                   film.options.aspect, refs[:4])
                    shot.image = self._store(film, data, mime, f"shot_{shot.n:02d}", shot.image)
                    shot.status, shot.error = "pending", None
                    if film.shot(shot.n) is shot and shot.make:
                        film.needs_render = True
                except Exception as exc:  # noqa: BLE001
                    shot.status, shot.error = "failed", _short(exc)
                self.save(film)
            return run

        await self._parallel(film, [job(s) for s in (film.picked if shots is None else shots) if not s.image], Stage.KEYFRAMES)

    async def _videos(self, film: Film, shots: list[Shot] | None = None) -> None:
        ff = self.ffmpeg()
        # Once the gateway reports video quota gone on every account, the other
        # shots would only wait minutes each for the same answer.
        out_of_quota: list[str] = []

        samples_work = True

        def job(shot: Shot) -> Callable[[], Awaitable[None]]:
            async def run() -> None:
                nonlocal samples_work
                if out_of_quota:
                    shot.video, shot.video_fallback = None, True
                    shot.error = "Hết lượt tạo video, dùng ảnh chuyển động thay thế."
                    shot.status = "done"
                    self.save(film)
                    return
                frame = self._input(film, shot.image)
                talk = self._talk(film, shot)
                only = film.character(talk[0].speaker) if len({x.speaker for x in talk}) == 1 else None
                sample = self._input(film, only.voice_sample) if only and samples_work else None
                sound = self._sound_direction(film, shot, talk, only if sample else None)
                if has_timeline(shot):
                    prompt = (f"{shot.video_prompt}\nStart from the attached first frame, then follow "
                              f"this timeline to the last second, changing camera angle between beats "
                              f"like an edited film scene. Keep the same people, clothes and light "
                              f"throughout. Realistic, natural motion. {sound} {NO_TEXT}")
                else:
                    prompt = (f"{shot.video_prompt}. Camera: {shot.camera}. Animate the attached "
                              f"first frame; keep the same people, clothes, place and light. "
                              f"Realistic, natural motion. {sound} {NO_TEXT}")
                req = VideoRequest(prompt=prompt, model=resolve_model(None, "video").id,
                                   size=film.options.aspect,
                                   duration=max(4, min(30, math.ceil(shot.duration))),
                                   first_frame=frame, timeout=self.settings.video_timeout,
                                   reference_media=[sample] if sample else [])
                if sample:
                    req.prompt = "@Image1 is the exact first frame of the video. " + prompt
                shot.status = "working"
                self.save(film)
                try:
                    try:
                        result = await self.gateway.generate_video(req)
                    except UpstreamRefused:
                        if sample is None:
                            raise
                        # Not every account's video tool takes audio: the description has to do.
                        samples_work = False
                        plain = self._sound_direction(film, shot, talk, None)
                        result = await self.gateway.generate_video(dataclasses.replace(
                            req, prompt=prompt.replace(sound, plain), reference_media=[]))
                    name = self._store(film, result.data, result.mime, f"clip_{shot.n:02d}", shot.video)
                    info = await ff.probe(self.root / film.id / name)
                    if not info.has_video or info.duration < 0.5:
                        self._drop(film, name)
                        message = "video tải về không phát được"
                        raise FilmError(message)
                    shot.forget_video()
                    shot.video, shot.status = name, "done"
                    if film.shot(shot.n) is shot and shot.make:
                        film.needs_render = True
                    if talk:
                        await self._heard(film, shot, talk, only, info.duration)
                except (UpstreamQuotaError, NoAccountAvailable) as exc:
                    if shots is not None:
                        raise
                    out_of_quota.append(_short(exc))
                    film.warn("Tài khoản hết lượt tạo video: các shot còn lại dùng ảnh chuyển động. "
                              "Khi có lượt mới, bấm “Sinh lại video” trên từng shot rồi dựng lại.")
                    shot.video, shot.video_fallback = None, True
                    shot.error = "Hết lượt tạo video, dùng ảnh chuyển động thay thế: " + _short(exc)
                    shot.status = "done"
                except Exception as exc:  # noqa: BLE001 - the shot falls back to a Ken Burns move
                    if shots is not None:
                        raise
                    shot.video, shot.video_fallback = None, True
                    shot.error = "Video lỗi, dùng ảnh chuyển động thay thế: " + _short(exc)
                    shot.status = "done"
                self.save(film)
            return run

        todo = [s for s in (film.picked if shots is None else shots) if s.image and not (s.video or s.video_fallback or s.still)]
        # Whoever has no voice yet gets it from one video; their other lines are filmed after it.
        pilots: dict[str, Shot] = {}
        for s in todo:
            talking = {x.speaker for x in self._talk(film, s)}
            c = film.character(next(iter(talking))) if len(talking) == 1 else None
            if c is not None and not c.voice_sample:
                pilots.setdefault(c.id, s)
        first = [s.n for s in pilots.values()]
        if first and len(first) < len(todo):
            waiting = {s.n for s in todo if s.n not in first
                       and any(x.speaker in pilots for x in self._talk(film, s))}
            await self._parallel(film, [job(s) for s in sorted(
                (s for s in todo if s.n not in waiting), key=lambda s: s.n not in first)], Stage.VIDEOS)
            todo = [s for s in todo if s.n in waiting]
        await self._parallel(film, [job(s) for s in todo], Stage.VIDEOS)

    @staticmethod
    def _talk(film: Film, shot: Shot) -> list[Dialogue]:
        """The lines muse.ai performs in the video (not the narrator's)."""
        if film.options.voice_mode != MUSE_VOICE:
            return []
        return [x for x, _ in shot.lines() if film.character(x.speaker)]

    def _to_voice(self, film: Film, shot: Shot) -> list[tuple[Dialogue, Shot | Line]]:
        """Lines that still need a TTS recording."""
        if shot.imported_audio and not shot.still:
            return []
        if film.options.voice_mode not in ("tts", MUSE_VOICE):
            return []
        return [(x, rec) for x, rec in shot.lines()
                if not rec.voice and not self._performed(film, shot, x)]

    @staticmethod
    def _performed(film: Film, shot: Shot, line: Dialogue) -> bool:
        """Whether a character says the line in the video. Without a video nobody does, and TTS
        reads it like the narrator's."""
        return bool(shot.video and not shot.still and film.options.voice_mode == MUSE_VOICE
                    and film.character(line.speaker))

    @staticmethod
    def _sound_direction(film: Film, shot: Shot, talk: list[Dialogue], sample_of: Character | None) -> str:
        if not talk:
            return NATURAL_SOUND
        speakers = {c.id: c for c in film.characters}
        talking = {x.speaker for x in talk}
        silent = [speakers[i].name for i in shot.characters if i in speakers and i not in talking]
        return speech.speech_direction(talk, speakers, silent, film.options.language, sample_of)

    async def _heard(self, film: Film, shot: Shot, talk: list[Dialogue], only: Character | None,
                     duration: float) -> None:
        """Note what the new video says, and take the speaker's voice from it if they have none."""
        for x, rec in shot.lines():
            if film.character(x.speaker):
                self._drop(film, rec.voice)
                rec.voice, rec.voice_duration = None, None
        shot.spoken = [f"{x.speaker}: {x.text}" for x in talk]
        shot.clip_duration = duration
        if only is None or speech.numpy_or_none() is None:
            return
        ff, clip = self.ffmpeg(), self.root / film.id / str(shot.video)
        shot.pitch = await asyncio.to_thread(speech.median_pitch, ff.exe, clip)
        if shot.pitch is None:
            shot.error = "Không nghe rõ tiếng nói trong video này. Nghe thử, cần thì bấm “Sinh lại video”."
        elif not only.voice_sample:
            name = f"sample_{only.id}_{uuid.uuid4().hex[:6]}.wav"
            try:
                await ff.run(["-y", "-ss", f"{max(0.0, talk[0].at - 0.5):.2f}", "-i", str(clip), "-vn",
                              "-t", str(VOICE_SAMPLE_SECONDS), "-af", "highpass=f=80,lowpass=f=8000",
                              "-ac", "1", "-ar", "24000", str(self.root / film.id / name)])
            except FfmpegError as exc:
                log.warning("film %s: no voice sample from shot %s: %s", film.id, shot.n, exc)
                return
            only.voice_sample, only.voice_pitch = name, shot.pitch
        elif speech.too_far(only.voice_pitch, shot.pitch):
            shot.error = (f"Giọng {only.name} ở đây lệch nhiều so với giọng mẫu. "
                          "Nghe thử, cần thì bấm “Sinh lại video”.")

    async def _voices(self, film: Film, shots: list[Shot] | None = None) -> None:
        lines = [(s, line, rec) for s in (film.picked if shots is None else shots) for line, rec in self._to_voice(film, s)]
        if not lines:
            return
        try:
            voices = await self.tts.voices()
        except TtsUnavailable as exc:
            film.warn(f"{exc}. Phim chỉ có phụ đề.")
            return
        assign_voices(film.characters, voices, self.settings.tts_narrator_voice)
        self.save(film)
        for i, (shot, line, rec) in enumerate(lines, 1):
            c = film.character(line.speaker)
            voice = (c.voice if c and c.voice else None) or self.settings.tts_narrator_voice
            name = f"voice_{shot.n:02d}_{uuid.uuid4().hex[:6]}.wav"
            try:
                rec.voice_duration = await self.tts.synth(line.text, voice, self.root / film.id / name)
                rec.voice = name
            except Exception as exc:  # noqa: BLE001
                film.warn(f"Lồng tiếng shot {shot.n} lỗi: {_short(exc)}")
            self._stage(film, Stage.VOICES, f"{i}/{len(lines)}")

    def set_sound(self, film_id: str, music: str | None = None, ambient: bool | None = None) -> Film:
        """Change the music and/or the clips' own sound, then cut the film again.

        None keeps what the film has; "muse" always writes a new track.
        """
        film = self.get(film_id)
        self._editable(film)
        if not film.shots:
            message = "Phim chưa có kịch bản; hãy chạy xong phim rồi đổi nhạc."
            raise InvalidRequest(message)
        if music is not None:
            if music not in ("auto", "none", MUSE_MUSIC) and self.music.get(music) is None:
                message = f"Không thấy bài '{music}' trong thư mục nhạc."
                raise InvalidRequest(message)
            film.options.music = music
            self._drop(film, film.music_file)
            film.music_file = film.music_track = None
        if ambient is not None:
            film.options.ambient = ambient
        film.needs_render = True
        self.save(film)
        return self.start(film_id)

    def _length(self, film: Film) -> float:
        return sum(self._cut_length(s) for s in film.picked if s.image)

    async def _muse_music(self, film: Film) -> None:
        length = self._length(film)
        seconds = round(max(MUSIC_SECONDS[0], min(MUSIC_SECONDS[1], length + 1)))
        prompt = (f"Style: {MOOD_MUSIC.get(film.mood, MOOD_MUSIC['calm'])}. It plays under narration in a "
                  f"short film, so keep it unobtrusive. The film: {film.logline or film.options.idea}")
        async with deadline(MUSIC_TIMEOUT):
            result = await self.gateway.generate_music(MusicRequest(prompt=prompt, duration=seconds))
        name = self._store(film, result.data, result.mime, "music", None)
        try:
            info = await self.ffmpeg().probe(self.root / film.id / name)
            if not info.has_audio or info.duration < 5:
                message = "file nhạc quá ngắn hoặc không đọc được"
                raise FilmError(message)
        except BaseException:
            self._drop(film, name)
            raise
        self._drop(film, film.music_file)
        film.music_file, film.music_track = name, "Muse tự sinh"
        film.music_seconds = seconds
        self.save(film)

    @staticmethod
    def _cut_length(shot: Shot) -> float:
        """How long the shot stays on screen: at least as long as its lines."""
        return FilmMaker._speech(shot)[1]

    @staticmethod
    def _speech(shot: Shot) -> tuple[list[TimelineLine], float]:
        """When each line is heard in the shot, and the length the shot needs."""
        if shot.imported_audio and not shot.still:
            return [], shot.duration
        lines = shot.lines()
        lengths = [rec.voice_duration or editor.reading_time(line.text) for line, rec in lines]
        # The last line must be over before the next shot, which starts during the transition.
        tail = max(0.5, editor.TRANSITION_SECONDS[shot.transition])
        length = shot.duration
        # Cutting a video short could cut a sentence; only do it when the user asks for less.
        if shot.clip_duration and not shot.still and max(4, math.ceil(length)) + 0.5 >= shot.clip_duration:
            length = shot.clip_duration
        starts, duration = editor.place_lines(
            [(line.at, n) for (line, _), n in zip(lines, lengths, strict=True)], length, tail)
        if not any(rec.voice_duration for _, rec in lines):
            duration = length  # captions alone never stretch the picture
        return [TimelineLine(line.text, start, n)
                for (line, _), start, n in zip(lines, starts, lengths, strict=True)], duration

    async def _music(self, film: Film) -> None:
        film.warnings = [w for w in film.warnings if not w.startswith(NO_MUSIC)]
        choice = film.options.music
        if choice == MUSE_MUSIC:
            # Music written for a trial of a few shots would loop many times under the whole film.
            outgrown = film.music_seconds and self._length(film) > 1.5 * film.music_seconds
            if film.music_file and not outgrown:
                return
            self._stage(film, Stage.MUSIC, "Muse đang viết nhạc, khoảng 1–2 phút")
            try:
                await self._muse_music(film)
            except Exception as exc:  # noqa: BLE001 - a film without its own track is still a film
                log.warning("film %s: no music from muse.ai: %s", film.id, exc)
                film.warn(f"Muse chưa tạo được nhạc, dùng bài trong thư mục nhạc. Lý do: {_short(exc)}")
                choice = "auto"
            else:
                return
        if choice == "none":
            return
        track = self.music.pick(film.mood, film.id) if choice == "auto" else self.music.get(choice)
        if track is None:
            if not film.music_file:
                film.warn(f"Không có nhạc nền: thư mục {self.music.root} chưa có bài nào."
                          if choice == "auto" else
                          f"Không có nhạc nền: không thấy bài '{choice}' trong {self.music.root}.")
            return
        if film.music_track == track.name and film.music_file:
            return
        name = f"music_{uuid.uuid4().hex[:6]}{track.path.suffix.lower()}"
        await asyncio.to_thread(shutil.copyfile, track.path, self.root / film.id / name)
        self._drop(film, film.music_file)
        film.music_file, film.music_track = name, track.name
        self.save(film)

    async def _ambient(self, ff: editor.Ffmpeg, film: Film, shot: Shot, src: Path,
                       duration: float) -> Path | None:
        sound = self.root / film.id / f"{'speech' if shot.spoken else 'ambient'}_{shot.n:02d}.wav"
        try:
            if not shot.spoken:
                return sound if await ff.extract_sound(src, sound, duration) else None
            speaker = film.character(shot.spoken[0].split(":", 1)[0])
            ratio = speech.pitch_ratio(speaker.voice_pitch if speaker else None, shot.pitch)
            try:
                found = await ff.extract_sound(src, sound, duration, level=editor.SPEECH_LEVEL, pitch=ratio)
            except FfmpegError:
                if ratio is None:
                    raise
                film.warn("ffmpeg này không chỉnh được cao độ (thiếu rubberband), giọng có thể lệch.")
                found = await ff.extract_sound(src, sound, duration, level=editor.SPEECH_LEVEL)
            return sound if found else None
        except FfmpegError as exc:  # the film is fine without it
            film.warn(f"Shot {shot.n}: không lấy được tiếng gốc của video: {_short(exc)}")
            return None

    async def _render(self, film: Film, *, strict: bool = False) -> None:
        ff = self.ffmpeg()
        work = self.root / film.id
        size = editor.SIZES[film.options.aspect]
        timeline: list[TimelineShot] = []
        rows: list[dict[str, str]] = []
        usable = [s for s in film.picked if s.image]
        for i, shot in enumerate(usable, 1):
            speech, dur = self._speech(shot)
            clip = work / f"cut_{shot.n:02d}.mp4"
            src = work / shot.video if shot.video and not shot.still else None
            imported = shot.imported_audio if not shot.still else None
            ambient: Path | None = None
            if src is not None and src.is_file():
                try:
                    await ff.normalize(src, clip, size, dur)
                except FfmpegError as exc:
                    if strict or imported:
                        raise FilmError(f"Không đọc được video shot {shot.n}. Giữ bản dựng cũ.") from exc
                    shot.video_fallback = True
                    shot.error = "Video lỗi khi dựng, dùng ảnh chuyển động: " + _short(exc)
                    src = None
                else:
                    if imported and imported != "mute":
                        ambient = work / f"original_{shot.n:02d}.wav"
                        await ff.run(["-y", "-i", str(src), "-vn", "-ar", "48000", "-ac", "2",
                                      "-t", f"{dur:.3f}", str(ambient)])
                    elif not imported and (film.options.ambient or shot.spoken):
                        ambient = await self._ambient(ff, film, shot, src, dur)
            if src is None:
                await ff.ken_burns(work / shot.image, clip, size, dur, shot.camera)  # type: ignore[operator]
            if imported or film.options.voice_mode == "none":
                speech = []
            elif film.options.voice_mode in ("tts", MUSE_VOICE):
                for x, (line, rec) in zip(speech, shot.lines(), strict=True):
                    x.voice = (work / rec.voice if rec.voice and not self._performed(film, shot, line)
                               else None)
            timeline.append(TimelineShot(
                clip=clip, duration=dur, transition=shot.transition, lines=speech,
                ambient=ambient, speech=bool(shot.spoken), soundtrack=bool(imported)))
            rows.append({"dialogue": "" if imported else " / ".join(line.text for line, _ in shot.lines())})
            self._stage(film, Stage.RENDER, f"clip {i}/{len(usable)}")
        if len(usable) < len(film.picked):
            film.warn(f"{len(film.picked) - len(usable)} shot không có khung hình nên bị bỏ khỏi phim.")
        music = work / film.music_file if film.music_file else None
        self._stage(film, Stage.RENDER, "ghép phim")
        out = f"final_{uuid.uuid4().hex[:6]}.mp4"
        duration = await editor.assemble(ff, work, timeline, size, out, music=music,
                                              subtitles=film.options.voice_mode != "none")
        bundle = f"capcut_{uuid.uuid4().hex[:6]}.zip"
        await asyncio.to_thread(editor.write_capcut_bundle, work, bundle, timeline, music, rows)
        previous = (film.final, film.capcut)
        film.final, film.capcut, film.duration = out, bundle, duration
        for shot in usable:
            shot.pending_merge = False
        film.needs_render = False
        self.save(film)
        for name in previous:
            self._drop(film, name)

    # ---- views ----

    def summary(self, film: Film) -> dict[str, Any]:
        return {"id": film.id, "title": film.title, "idea": film.options.idea,
                "status": film.status.value, "stage": film.stage.value, "progress": film.progress,
                "series_id": film.series_id, "episode": film.episode, "logline": film.logline,
                "poster": next((s.image for s in film.shots if s.image), None),
                "message": film.message, "shots": len(film.shots), "aspect": film.options.aspect,
                "created_at": film.created_at, "updated_at": film.updated_at,
                "final": film.final, "running": film.id in self._runs}

    def series_summary(self, series: Series) -> dict[str, Any]:
        return {**series.model_dump(mode="json"), "episodes": len(self.episodes(series.id))}

    def detail(self, film: Film) -> dict[str, Any]:
        data = json.loads(film.model_dump_json())
        data["running"] = film.id in self._runs
        data["saved_audio_shots"] = [s.n for s in film.shots if self.saved_audio(film, s.n).is_file()]
        return data
