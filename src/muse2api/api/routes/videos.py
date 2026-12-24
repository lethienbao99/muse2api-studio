from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from ...core.media import load_image_ref, load_media_ref
from ...core.models import resolve_model
from ...drivers.base import InputImage, ProgressCallback, VideoRequest
from ...errors import InvalidRequest, NotFound
from ...services.container import Services
from ...services.tasks import Task
from ..deps import get_services, public_base, require_api_key
from ..schemas import VideoCreateRequest

router = APIRouter(tags=["videos"], dependencies=[Depends(require_api_key)])


def _task_view(task: Task) -> dict[str, Any]:
    return {
        "id": task.id,
        "object": "video",
        "status": task.status.value,
        "progress": task.progress,
        "created_at": int(task.created_at),
        "model": task.request.get("model"),
        "result": task.result,
        "error": task.error,
    }


@router.post("/v1/videos")
async def create_video(body: VideoCreateRequest, request: Request,
                       svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    request.state.model = body.model  # logged even if it does not resolve
    spec = resolve_model(body.model, "video")
    request.state.model = body.model or spec.id
    frame_ref = body.image or body.input_reference
    first_frame = InputImage(*(await load_image_ref(frame_ref))) if frame_ref else None
    pictures = [InputImage(*(await load_media_ref(r, "image", svc.media)))
                for r in body.reference_images]
    media = [InputImage(*(await load_media_ref(r, "video", svc.media))) for r in body.videos]
    media += [InputImage(*(await load_media_ref(r, "audio", svc.media))) for r in body.audios]
    if body.video_mode and not body.videos:
        message = "video_mode needs a reference video in 'videos'"
        raise InvalidRequest(message)
    base = public_base(request)

    async def runner(progress: ProgressCallback) -> dict[str, Any]:
        req = VideoRequest(prompt=body.prompt, model=spec.id, size=body.size,
                           duration=body.duration or body.seconds, first_frame=first_frame,
                           reference_images=pictures, reference_media=media,
                           video_mode=body.video_mode,
                           timeout=svc.settings.video_timeout, on_progress=progress)
        result = await svc.gateway.generate_video(req)
        name = svc.media.save(result.data, result.mime, prefix="vid")
        return {"url": f"{base}/v1/media/{name}", "mime": result.mime,
                "width": result.width, "height": result.height}

    request_meta: dict[str, Any] = {"model": spec.id, "prompt": body.prompt, "size": body.size,
                    "duration": body.duration or body.seconds, "has_first_frame": bool(first_frame),
                    "references": {"images": len(pictures), "videos": len(body.videos),
                                   "audios": len(body.audios)},
                    "video_mode": body.video_mode}
    task = svc.tasks.submit("video", request_meta, runner)
    request.state.task_id = task.id
    return _task_view(task)


@router.get("/v1/videos/{task_id}")
async def get_video(task_id: str, request: Request,
                    svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    task = svc.tasks.get(task_id)
    if task is None or task.kind != "video":
        message = f"video task '{task_id}' not found"
        raise NotFound(message)
    request.state.model = task.request.get("model")
    return _task_view(task)
