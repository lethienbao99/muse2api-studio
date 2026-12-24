"""Film maker routes behind the dashboard's "Làm phim" page.

Control endpoints sit under ``/admin/films`` and take the admin key like the
rest of the dashboard. Asset files are served from ``/v1/films/{id}/files/{name}``
without auth, like ``/v1/media``: ``<img>``/``<video>`` tags cannot send a
Bearer header, film ids are random and names are checked against a strict pattern.
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Form, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ...batch.runner import decode_ref
from ...film.models import Aspect, FilmOptions, RefMode, Series, Transition, VoiceMode
from ...film.pipeline import Reference
from ...film.tts import TtsUnavailable
from ...services.container import Services
from ..deps import get_services, require_admin_key, stage_upload

router = APIRouter(tags=["films"])
admin = APIRouter(prefix="/admin/films", dependencies=[Depends(require_admin_key)])
series_admin = APIRouter(prefix="/admin/series", dependencies=[Depends(require_admin_key)])

SvcDep = Annotated[Services, Depends(get_services)]

_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp", ".mp4": "video/mp4",
         ".webm": "video/webm", ".mov": "video/quicktime", ".wav": "audio/wav",
         ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".flac": "audio/flac",
         ".aac": "audio/aac", ".zip": "application/zip", ".txt": "text/plain; charset=utf-8",
         ".srt": "text/plain; charset=utf-8"}


class LinePatch(BaseModel):
    speaker: str = "narrator"
    text: str = Field(default="", max_length=300)
    at: float = Field(default=0, ge=0, le=60)


class ShotPatch(BaseModel):
    image_prompt: str | None = None
    video_prompt: str | None = None
    shot_type: str | None = None
    camera: str | None = None
    transition: Transition | None = None
    duration: float | None = Field(default=None, ge=2, le=30)
    still: bool | None = None
    """A camera move over the keyframe instead of a generated video."""
    make: bool | None = None
    """False leaves the shot out: nothing is generated for it."""
    dialogue: str | None = None
    speaker: str | None = None
    more: list[LinePatch] | None = Field(default=None, max_length=12)
    """The lines after ``dialogue``, replacing the current ones."""


class MusicChange(BaseModel):
    music: str | None = Field(default=None, min_length=1, max_length=200)
    """None keeps the current track."""
    ambient: bool | None = None
    """Whether the clips' own sound stays in the film; None keeps the current choice."""


class CharacterPatch(BaseModel):
    voice: str | None = Field(default=None, min_length=1, max_length=80)
    voice_desc: str | None = Field(default=None, max_length=200)
    """How the character sounds when muse.ai speaks."""
    name: str | None = Field(default=None, min_length=1, max_length=60, pattern=r"\S")
    age: str | None = Field(default=None, max_length=30)
    gender: Literal["male", "female", "unknown"] | None = None
    region: Literal["north", "central", "south", "unknown"] | None = None
    look: str | None = Field(default=None, max_length=500)


class RedrawBody(BaseModel):
    image: str | None = None
    """Data URL of the picture to draw from; None keeps the current one, empty removes it."""
    mode: RefMode = "all"

    def reference(self) -> Reference:
        if self.image is None:
            return None, "", self.mode
        return (*(decode_ref(self.image) if self.image else (b"", "")), self.mode)


class CharacterCreate(CharacterPatch):
    name: str = Field(min_length=1, max_length=60, pattern=r"\S")


class FilmPatch(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    logline: str | None = Field(default=None, max_length=400)
    series_id: str | None = None
    """Move the film into this series; empty takes it out."""
    episode: int | None = Field(default=None, ge=1, le=9999)


class RewriteBody(BaseModel):
    note: str = Field(default="", max_length=2000)
    shots: int | None = Field(default=None, ge=1, le=24)
    clip_seconds: int | None = Field(default=None, ge=4, le=30)
    total_seconds: int | None = Field(default=None, ge=8, le=600)
    voice_mode: VoiceMode | None = None


class SeriesCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120, pattern=r"\S")
    premise: str = Field(default="", max_length=2000)
    aspect: Aspect = "9:16"
    style: str = Field(default="", max_length=300)


class SeriesPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"\S")
    premise: str | None = Field(default=None, max_length=2000)
    aspect: Aspect | None = None
    style: str | None = Field(default=None, max_length=300)


@admin.get("")
async def list_films(svc: SvcDep) -> dict[str, Any]:
    series = sorted(svc.films.series.values(), key=lambda s: s.created_at, reverse=True)
    return {"data": [svc.films.summary(f) for f in svc.films.list()],
            "series": [svc.films.series_summary(s) for s in series]}


@admin.post("")
async def create_film(body: FilmOptions, svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(svc.films.create(body))


@admin.get("/voices")
async def list_voices(svc: SvcDep) -> dict[str, Any]:
    if not svc.films.tts.available():
        return {"available": False, "narrator": svc.settings.tts_narrator_voice, "data": []}
    try:
        voices = await svc.films.tts.voices()
    except TtsUnavailable as exc:
        return {"available": False, "error": str(exc), "data": []}
    return {"available": True, "narrator": svc.settings.tts_narrator_voice,
            "data": [{"name": v.name, "gender": v.gender, "region": v.region, "label": v.label}
                     for v in voices]}


@admin.get("/music")
async def list_music(svc: SvcDep) -> dict[str, Any]:
    tracks = svc.films.music.tracks()
    return {"folder": str(svc.films.music.root.resolve()),
            "data": [{"name": t.name, "tags": t.tags.strip()[:200]} for t in tracks]}


@admin.get("/{film_id}")
async def get_film(film_id: str, svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(svc.films.get(film_id))


@admin.post("/{film_id}/resume")
async def resume_film(film_id: str, svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(svc.films.start(film_id))


@admin.post("/{film_id}/cancel")
async def cancel_film(film_id: str, svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(await svc.films.cancel(film_id))


@admin.patch("/{film_id}")
async def patch_film(film_id: str, body: FilmPatch, svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(svc.films.update_film(film_id, body.model_dump(exclude_unset=True)))


@admin.post("/{film_id}/approve")
async def approve_film(film_id: str, svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(svc.films.approve(film_id))


@admin.post("/{film_id}/rewrite")
async def rewrite_film(film_id: str, body: RewriteBody, svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(svc.films.rewrite(
        film_id, body.note, body.shots, body.clip_seconds, body.total_seconds,
        body.voice_mode))


@admin.delete("/{film_id}/shots/{n}")
async def delete_shot(film_id: str, n: int, svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(svc.films.delete_shot(film_id, n))


@admin.post("/{film_id}/characters/{cid}/redraw")
async def redraw_character(film_id: str, cid: str, svc: SvcDep,
                           body: RedrawBody | None = None) -> dict[str, Any]:
    return svc.films.detail(svc.films.redraw_character(film_id, cid, body and body.reference()))


@admin.post("/{film_id}/music")
async def change_music(film_id: str, body: MusicChange, svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(svc.films.set_sound(film_id, body.music, body.ambient))


@admin.post("/{film_id}/render")
async def render_film(film_id: str, svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(svc.films.render(film_id))


@admin.post("/{film_id}/assemble")
async def assemble_film(film_id: str, svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(svc.films.assemble(film_id))


@admin.delete("/{film_id}")
async def delete_film(film_id: str, svc: SvcDep) -> dict[str, Any]:
    await svc.films.delete(film_id)
    return {"id": film_id, "deleted": True}


@admin.patch("/{film_id}/shots/{n}")
async def patch_shot(film_id: str, n: int, body: ShotPatch, svc: SvcDep) -> dict[str, Any]:
    patch = body.model_dump(exclude_unset=True)
    return svc.films.detail(svc.films.update_shot(film_id, n, patch))


@admin.post("/{film_id}/shots/{n}/import")
async def import_video(film_id: str, n: int, svc: SvcDep, video: UploadFile,
                       mode: Annotated[Literal["clip", "original", "file", "mute"], Form()] = "clip",
                       audio: UploadFile | None = None) -> dict[str, Any]:
    films = svc.films
    films.get(film_id)
    with TemporaryDirectory(dir=films.root) as tmp:
        folder = Path(tmp)
        await stage_upload(video, folder / "video")
        if mode == "file" and audio is not None:
            await stage_upload(audio, folder / "audio")
        result = await films.import_video(film_id, n, folder, mode)
        return films.detail(result)


@admin.post("/{film_id}/shots/{n}/regenerate")
async def regenerate_shot(film_id: str, n: int, svc: SvcDep,
                          what: Literal["image", "video", "voice"] = "video",
                          standalone: bool = False) -> dict[str, Any]:
    if standalone:
        return svc.films.detail(svc.films.remake_shot(film_id, n, what))
    return svc.films.detail(svc.films.regenerate(film_id, n, what))


@admin.patch("/{film_id}/characters/{cid}")
async def patch_character(film_id: str, cid: str, body: CharacterPatch,
                          svc: SvcDep) -> dict[str, Any]:
    return svc.films.detail(svc.films.update_character(
        film_id, cid, body.model_dump(exclude_none=True)))


@router.get("/v1/films/{film_id}/files/{name}")
def get_film_file(film_id: str, name: str, svc: SvcDep) -> FileResponse:
    path = svc.films.file_path(film_id, name)
    headers = {"Cache-Control": "public, max-age=86400"}
    if path.suffix == ".zip":
        headers["Content-Disposition"] = f'attachment; filename="{film_id}_{name}"'
    return FileResponse(path, media_type=_MIME.get(path.suffix.lower(), "application/octet-stream"),
                        headers=headers)


def _series_detail(svc: Services, series: Series) -> dict[str, Any]:
    return {**series.model_dump(mode="json"),
            "films": [svc.films.summary(f) for f in svc.films.episodes(series.id)]}


@series_admin.post("")
async def create_series(body: SeriesCreate, svc: SvcDep) -> dict[str, Any]:
    series = Series(**body.model_dump())
    svc.films.save_series(series)
    return _series_detail(svc, series)


@series_admin.get("/{series_id}")
async def get_series(series_id: str, svc: SvcDep) -> dict[str, Any]:
    return _series_detail(svc, svc.films.get_series(series_id))


@series_admin.patch("/{series_id}")
async def patch_series(series_id: str, body: SeriesPatch, svc: SvcDep) -> dict[str, Any]:
    series = svc.films.get_series(series_id)
    for key, value in body.model_dump(exclude_none=True).items():
        setattr(series, key, value)
    svc.films.save_series(series)
    return _series_detail(svc, series)


@series_admin.delete("/{series_id}")
async def delete_series(series_id: str, svc: SvcDep) -> dict[str, Any]:
    svc.films.delete_series(series_id)
    return {"id": series_id, "deleted": True}


@series_admin.post("/{series_id}/characters")
async def add_series_character(series_id: str, body: CharacterCreate, svc: SvcDep) -> dict[str, Any]:
    series = svc.films.get_series(series_id)
    c = svc.films.add_series_character(series, body.model_dump(exclude_none=True))
    return {"character": c.model_dump(mode="json"), **_series_detail(svc, series)}


@series_admin.patch("/{series_id}/characters/{cid}")
async def patch_series_character(series_id: str, cid: str, body: CharacterPatch,
                                 svc: SvcDep) -> dict[str, Any]:
    series = svc.films.get_series(series_id)
    svc.films.update_series_character(series, cid, body.model_dump(exclude_none=True))
    return _series_detail(svc, series)


@series_admin.post("/{series_id}/characters/{cid}/redraw")
async def redraw_series_character(series_id: str, cid: str, svc: SvcDep,
                                  body: RedrawBody | None = None) -> dict[str, Any]:
    """Waits for the picture, about half a minute."""
    series = svc.films.get_series(series_id)
    await svc.films.draw_series_character(series, cid, body and body.reference())
    return _series_detail(svc, series)


@series_admin.delete("/{series_id}/characters/{cid}")
async def delete_series_character(series_id: str, cid: str, svc: SvcDep) -> dict[str, Any]:
    series = svc.films.get_series(series_id)
    svc.films.remove_series_character(series, cid)
    return _series_detail(svc, series)


router.include_router(admin)
router.include_router(series_admin)
