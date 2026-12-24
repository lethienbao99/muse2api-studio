"""Batch routes behind the dashboard pages "Ảnh hàng loạt" and "Tạo video".

Control endpoints sit under ``/admin/batches`` behind the admin key. Images and
the zip are served from ``/v1/batches/{id}/files/{name}`` without auth, like
``/v1/films``: ``<img>`` tags and download links cannot send a Bearer header,
batch ids are random and names are checked against a strict pattern.
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from starlette.types import Receive, Scope, Send

from ...batch.models import AnalyzeRequest, Aspect, BatchOptions, Kind
from ...batch.runner import slug
from ...batch.swap import SwapRequest
from ...services.container import Services
from ..deps import get_services, require_admin_key, stage_upload

router = APIRouter(tags=["batches"])
admin = APIRouter(prefix="/admin/batches", dependencies=[Depends(require_admin_key)])

SvcDep = Annotated[Services, Depends(get_services)]

_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
         ".gif": "image/gif", ".mp4": "video/mp4", ".webm": "video/webm",
         ".mov": "video/quicktime", ".zip": "application/zip", ".mp3": "audio/mpeg",
         ".wav": "audio/wav", ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg"}


class ItemPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    filename: str | None = Field(default=None, max_length=150)
    prompt: str | None = Field(default=None, min_length=1, max_length=4000)
    aspect: Aspect | None = None


@admin.get("")
async def list_batches(svc: SvcDep, kind: Kind | None = None) -> dict[str, Any]:
    return {"data": [svc.batches.summary(b) for b in svc.batches.list()
                     if kind is None or b.kind == kind]}


@admin.post("/analyze")
async def analyze(body: AnalyzeRequest, svc: SvcDep) -> dict[str, Any]:
    return (await svc.batches.analyze(body)).model_dump(mode="json")


@admin.post("")
async def create_batch(body: BatchOptions, svc: SvcDep) -> dict[str, Any]:
    return svc.batches.detail(svc.batches.create(body))


@admin.post("/swap")
async def swap_characters(svc: SvcDep, video: UploadFile, character1: UploadFile | None = None,
                          character2: UploadFile | None = None, background: UploadFile | None = None,
                          who1: Annotated[str, Form(max_length=200)] = "",
                          who2: Annotated[str, Form(max_length=200)] = "",
                          note: Annotated[str, Form(max_length=2000)] = "",
                          title: Annotated[str, Form(max_length=200)] = "",
                          start: Annotated[float, Form(ge=0, le=36000)] = 0,
                          seconds: Annotated[int, Form(ge=4, le=30)] = 8,
                          keep_audio: Annotated[bool, Form()] = True) -> dict[str, Any]:
    """Replace people and/or the setting of an uploaded video with those in the pictures."""
    with TemporaryDirectory(dir=svc.batches.root) as tmp:
        folder = Path(tmp)

        async def staged(file: UploadFile, name: str, megabytes: int) -> Path:
            await stage_upload(file, folder / name, megabytes)
            return folder / name

        req = SwapRequest(video=folder / "video", note=note, title=title, start=start, seconds=seconds,
                          keep_audio=keep_audio)
        for i, (picture, who) in enumerate(((character1, who1), (character2, who2)), 1):
            if picture is not None:
                req.characters.append((await staged(picture, f"character{i}", 30), who))
        if background is not None:
            req.background = await staged(background, "background", 30)
        req.check()
        await staged(video, "video", 250)
        return svc.batches.detail(await svc.batches.create_swap(req))


@admin.get("/{batch_id}")
async def get_batch(batch_id: str, svc: SvcDep) -> dict[str, Any]:
    return svc.batches.detail(svc.batches.get(batch_id))


@admin.post("/{batch_id}/resume")
async def resume_batch(batch_id: str, svc: SvcDep) -> dict[str, Any]:
    return svc.batches.detail(svc.batches.start(batch_id))


@admin.post("/{batch_id}/cancel")
async def cancel_batch(batch_id: str, svc: SvcDep) -> dict[str, Any]:
    return svc.batches.detail(await svc.batches.cancel(batch_id))


@admin.delete("/{batch_id}")
async def delete_batch(batch_id: str, svc: SvcDep) -> dict[str, Any]:
    await svc.batches.delete(batch_id)
    return {"id": batch_id, "deleted": True}


@admin.patch("/{batch_id}/items/{n}")
async def patch_item(batch_id: str, n: int, body: ItemPatch, svc: SvcDep) -> dict[str, Any]:
    return svc.batches.detail(svc.batches.update_item(batch_id, n, body.model_dump(exclude_unset=True)))


@admin.post("/{batch_id}/items/{n}/regenerate")
async def regenerate_item(batch_id: str, n: int, svc: SvcDep) -> dict[str, Any]:
    return svc.batches.detail(svc.batches.regenerate(batch_id, n))


class ContinueVideo(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    """The generated video of the item to start from."""
    prompt: str = Field(min_length=1, max_length=4000)
    mode: Literal["extend", "edit"] = "extend"


@admin.post("/{batch_id}/items/{n}/continue")
async def continue_item(batch_id: str, n: int, body: ContinueVideo, svc: SvcDep) -> dict[str, Any]:
    """Add an item that continues (or edits) one of item ``n``'s generated videos."""
    batch = svc.batches.continue_video(batch_id, n, body.name, body.prompt, body.mode)
    return svc.batches.detail(batch)


@admin.delete("/{batch_id}/items/{n}/images/{name}")
async def delete_image(batch_id: str, n: int, name: str, svc: SvcDep) -> dict[str, Any]:
    return svc.batches.detail(svc.batches.remove_image(batch_id, n, name))


@router.get("/v1/batches/{batch_id}/zip")
def get_batch_zip(batch_id: str, svc: SvcDep) -> FileResponse:
    batch = svc.batches.get(batch_id)
    path = svc.batches.build_zip(batch_id)
    filename = f"{slug(batch.title, 60)}.zip"
    return _OneTimeFile(path, media_type="application/zip",
                        headers={"Content-Disposition": _attachment(filename),
                                 "Cache-Control": "no-store"})


class _OneTimeFile(FileResponse):
    """Deletes its file however the response ends. A background task is skipped when the
    range is refused (416) or the client goes away."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._remove()

    def _remove(self) -> None:
        # Not awaited in a thread: this also runs while the request is being cancelled.
        Path(self.path).unlink(missing_ok=True)


def _attachment(filename: str) -> str:
    """Content-Disposition keeping a Unicode name (``Ảnh bìa.png``) intact."""
    ascii_name = filename.encode("ascii", "replace").decode().replace('"', "_")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


@router.get("/v1/batches/{batch_id}/download/{name}")
def download_image(batch_id: str, name: str, svc: SvcDep) -> Response:
    """One image under the name the brief asked for, converted to that name's format."""
    data, filename = svc.batches.download(batch_id, name)
    media = _MIME.get("." + filename.rsplit(".", 1)[-1].lower(), "application/octet-stream")
    return Response(data, media_type=media,
                    headers={"Content-Disposition": _attachment(filename), "Cache-Control": "no-store"})


@router.get("/v1/batches/{batch_id}/files/{name}")
def get_batch_file(batch_id: str, name: str, svc: SvcDep) -> FileResponse:
    path = svc.batches.file_path(batch_id, name)
    return FileResponse(path, media_type=_MIME.get(path.suffix.lower(), "application/octet-stream"),
                        headers={"Cache-Control": "public, max-age=86400"})


router.include_router(admin)
