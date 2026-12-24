"""Admin API of the proxy pool. Passwords and WireGuard keys go in and never come out."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ...accounts.model import Account
from ...errors import InvalidRequest, Muse2APIError
from ...proxies import MAX_ACCOUNTS_PER_PROXY, ProxyEntry
from ...services.container import Services
from ..deps import get_services, require_admin_key

router = APIRouter(prefix="/admin/proxies", tags=["proxies"], dependencies=[Depends(require_admin_key)])

Svc = Annotated[Services, Depends(get_services)]


class ProxiesCreate(BaseModel):
    text: str = Field(min_length=1, max_length=200_000,
                      description="One proxy per line: 'name | socks5://user:pass@host:port'")


class WireGuardCreate(BaseModel):
    name: str = Field(default="", max_length=80)
    config: str = Field(min_length=1, max_length=20_000)


class ProxyUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    enabled: bool | None = None
    url: str | None = Field(default=None, max_length=2000)


def _users(svc: Services, proxy_id: str) -> list[Account]:
    return [a for a in svc.pool.all() if a.proxy_id == proxy_id]


def _public(svc: Services, entry: ProxyEntry) -> dict[str, Any]:
    return {**entry.public(),
            "accounts": [{"id": a.id, "label": a.label} for a in _users(svc, entry.id)]}


def assign_proxy(svc: Services, acc: Account, proxy_id: str | None) -> bool:
    """Point ``acc`` at an entry (None = direct). Returns whether anything changed; the
    caller saves the account and releases its open tabs."""
    if proxy_id == acc.proxy_id:
        return False
    if proxy_id:
        entry = svc.proxies.get(proxy_id)
        if len(_users(svc, proxy_id)) >= MAX_ACCOUNTS_PER_PROXY:
            message = f"Proxy {entry.name} đã đủ {MAX_ACCOUNTS_PER_PROXY} tài khoản"
            raise InvalidRequest(message)
    acc.proxy_id = proxy_id
    return True


@router.get("")
async def list_proxies(svc: Svc) -> dict[str, Any]:
    return {"data": [_public(svc, e) for e in svc.proxies.all()],
            "max_accounts": MAX_ACCOUNTS_PER_PROXY,
            "wireguard": svc.proxies.wireproxy_path() is not None}


@router.post("")
async def add_proxies(body: ProxiesCreate, svc: Svc) -> dict[str, Any]:
    """Add one proxy per line; a bad line is reported by number without its content."""
    added: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for number, raw in enumerate(body.text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, url = line.partition("|")
        try:
            entry = svc.proxies.add(url if sep else line, name if sep else "")
        except Muse2APIError as exc:
            errors.append({"line": number, "error": exc.message})
        else:
            added.append(_public(svc, entry))
    if not added and not errors:
        message = "Chưa nhập proxy nào"
        raise InvalidRequest(message)
    return {"data": added, "errors": errors}


@router.post("/wireguard")
async def add_wireguard(body: WireGuardCreate, svc: Svc) -> dict[str, Any]:
    return {"proxy": _public(svc, svc.proxies.add_wireguard(body.config, body.name))}


@router.post("/auto-assign")
async def auto_assign(svc: Svc) -> dict[str, Any]:
    """Give each enabled account without a proxy an unused working entry of its own."""
    free = [e for e in svc.proxies.all()
            if e.enabled and not _users(svc, e.id) and (e.last_check or {}).get("ok") is not False]
    waiting = [a for a in svc.pool.all() if a.enabled and not a.proxy_id]
    assigned = []
    for acc, entry in zip(waiting, free, strict=False):
        acc.proxy_id = entry.id
        await svc.pool.upsert(acc)
        await svc.driver.release_account(acc.id)
        assigned.append({"account_id": acc.id, "proxy_id": entry.id})
    return {"assigned": assigned, "without_proxy": len(waiting) - len(assigned)}


@router.patch("/{proxy_id}")
async def update_proxy(proxy_id: str, body: ProxyUpdate, svc: Svc) -> dict[str, Any]:
    entry = await svc.proxies.update(proxy_id, name=body.name, enabled=body.enabled, url=body.url)
    if body.url or body.enabled is False:
        # Open tabs still point at the relay that was just stopped.
        for acc in _users(svc, proxy_id):
            await svc.driver.release_account(acc.id)
    return {"proxy": _public(svc, entry)}


@router.post("/{proxy_id}/test")
async def test_proxy(proxy_id: str, svc: Svc) -> dict[str, Any]:
    return {"proxy": _public(svc, await svc.proxies.check(proxy_id))}


@router.delete("/{proxy_id}")
async def delete_proxy(proxy_id: str, svc: Svc) -> dict[str, Any]:
    entry = svc.proxies.get(proxy_id)
    if users := _users(svc, proxy_id):
        # Deleting would leave them without a route, or worse, going out directly.
        message = (f"Proxy {entry.name} đang gán cho {len(users)} tài khoản; "
                   "hãy đổi proxy của các tài khoản đó trước")
        raise InvalidRequest(message)
    await svc.proxies.remove(proxy_id)
    return {"deleted": proxy_id}
