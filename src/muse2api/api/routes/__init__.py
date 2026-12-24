from fastapi import APIRouter

from . import (
    admin,
    batches,
    chat,
    dashboard,
    films,
    health,
    ideas,
    images,
    media,
    messages,
    models,
    proxies,
    responses,
    videos,
)


def build_router() -> APIRouter:
    router = APIRouter()
    for module in (health, models, chat, responses, messages, images, videos, media, admin, films, batches, ideas,
                   proxies, dashboard):
        router.include_router(module.router)
    return router
