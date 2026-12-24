"""Routes behind the dashboard page "Tìm ý tưởng", all behind the admin key."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends

from ...ideas.models import IdeaSearch, SearchRequest
from ...services.container import Services
from ..deps import get_services, require_admin_key

router = APIRouter(prefix="/admin/ideas", tags=["ideas"], dependencies=[Depends(require_admin_key)])

SvcDep = Annotated[Services, Depends(get_services)]


@router.get("")
async def list_searches(svc: SvcDep) -> dict[str, Any]:
    return {"youtube": svc.ideas.youtube is not None,
            "data": [{**s.model_dump(mode="json", include={"id", "topic", "regions", "market", "status", "stage", "created_at"}),
                      "count": len(s.ideas)} for s in svc.ideas.list()]}


@router.post("")
async def start_search(body: SearchRequest, svc: SvcDep) -> IdeaSearch:
    return svc.ideas.start(body)


@router.get("/{search_id}")
async def get_search(search_id: str, svc: SvcDep) -> IdeaSearch:
    return svc.ideas.get(search_id)


@router.delete("/{search_id}")
async def delete_search(search_id: str, svc: SvcDep) -> dict[str, Any]:
    await svc.ideas.delete(search_id)
    return {"id": search_id, "deleted": True}
