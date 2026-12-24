"""The proxy pool: stored entries, their relays and tunnels, and the exit-IP test.

An account assigned to an entry only ever goes out through it. When the entry is
missing, disabled or down, :meth:`ProxyPool.connect` raises; there is no fallback
to the direct connection.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

import httpx
from pydantic import BaseModel, Field

from ..deadline import deadline
from ..errors import InvalidRequest, NotFound, UpstreamError
from .relay import Relay, Upstream, split_host_port
from .wireguard import Tunnel, find_wireproxy, parse_conf

log = logging.getLogger(__name__)

MAX_ACCOUNTS_PER_PROXY = 5
REACH_TIMEOUT = 6.0
PROBE_TIMEOUT = 20.0
PROBE_URLS = ("https://ipinfo.io/json", "https://api.ipify.org?format=json")


class ProxyError(UpstreamError):
    """The account's proxy cannot be used. Another account may take the request."""

    code = "proxy_unavailable"


class ProxyEntry(BaseModel):
    id: str = Field(default_factory=lambda: "px_" + uuid.uuid4().hex[:10])
    name: str = ""
    kind: Literal["http", "socks5", "wireguard"]
    server: str
    """``host:port`` of the proxy, or the WireGuard endpoint."""
    username: str = ""
    password: str = Field(default="", repr=False)
    config: str = Field(default="", repr=False)
    fingerprint: str = ""
    enabled: bool = True
    created_at: float = Field(default_factory=time.time)
    last_check: dict[str, Any] | None = None

    def public(self) -> dict[str, Any]:
        data = self.model_dump(mode="json", exclude={"password", "config", "fingerprint"})
        data["has_password"] = bool(self.password)
        return data


def parse_proxy(value: str) -> dict[str, str]:
    """``scheme://user:pass@host:port`` (or ``host:port:user:pass``) -> entry fields."""
    text = value.strip()
    if "://" not in text:
        bits = text.split(":")
        # The format most proxy shops hand out.
        text = (f"http://{bits[0]}:{bits[1]}" if len(bits) == 4 else f"http://{text}")
        login = (bits[2], bits[3]) if len(bits) == 4 else None
    else:
        login = None
    try:
        url = urlsplit(text)
        scheme = {"http": "http", "socks5": "socks5", "socks5h": "socks5"}.get(url.scheme.lower())
        host, port = split_host_port(url.netloc.rpartition("@")[2], 0)
    except ValueError:
        scheme, host, port = None, "", 0
    if scheme is None or not host or not port or url.path not in ("", "/"):
        message = "Proxy phải có dạng http://user:pass@máy-chủ:cổng hoặc socks5://user:pass@máy-chủ:cổng"
        raise InvalidRequest(message)
    user, password = login or (unquote(url.username or ""), unquote(url.password or ""))
    if len(user.encode()) > 255 or len(password.encode()) > 255 or not (user + password).isprintable():
        message = "Tên đăng nhập hoặc mật khẩu proxy không hợp lệ"
        raise InvalidRequest(message)
    server = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    return {"kind": scheme, "server": server, "username": user, "password": password}


class ProxyPool:
    def __init__(self, data_dir: Path, wireproxy: str = "") -> None:
        self._file = data_dir / "proxies.json"
        self._run_dir = data_dir / "proxies"
        self._data_dir = data_dir
        self._wireproxy = wireproxy
        self._entries: dict[str, ProxyEntry] = {}
        self._relays: dict[str, Relay] = {}
        self._tunnels: dict[str, Tunnel] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ---- storage ----
    async def load(self) -> None:
        if self._file.is_file():
            raw = json.loads(await asyncio.to_thread(self._file.read_text, encoding="utf-8"))
            self._entries = {e.id: e for e in map(ProxyEntry.model_validate, raw)}

    def _save(self) -> None:
        tmp = self._file.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        tmp.touch(mode=0o600)
        tmp.write_text(json.dumps([e.model_dump(mode="json") for e in self._entries.values()],
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._file)

    def all(self) -> list[ProxyEntry]:
        return list(self._entries.values())

    def get(self, proxy_id: str) -> ProxyEntry:
        entry = self._entries.get(proxy_id)
        if entry is None:
            message = "Không tìm thấy proxy"
            raise NotFound(message)
        return entry

    def wireproxy_path(self) -> str | None:
        return find_wireproxy(self._wireproxy, self._data_dir)

    def _command(self) -> list[str]:
        path = self.wireproxy_path()
        if path is None:
            message = "Chưa có chương trình wireproxy nên chưa dùng được WireGuard (xem README, mục Kho proxy)"
            raise ProxyError(message)
        return [path]

    # ---- editing ----
    def add(self, value: str, name: str = "") -> ProxyEntry:
        fields = parse_proxy(value)
        self._refuse_duplicate(fields)
        entry = ProxyEntry(name=name.strip()[:80] or fields["server"], **fields)  # type: ignore[arg-type]
        self._entries[entry.id] = entry
        self._save()
        return entry

    def _refuse_duplicate(self, fields: dict[str, str], skip: str = "") -> None:
        for e in self._entries.values():
            if e.id != skip and all(getattr(e, k) == fields[k] for k in ("kind", "server", "username")):
                message = f"Proxy này đã có trong kho: {e.name}"
                raise InvalidRequest(message)

    def add_wireguard(self, config: str, name: str = "") -> ProxyEntry:
        try:
            conf = parse_conf(config)
        except ValueError as exc:
            raise InvalidRequest(str(exc)) from None
        for e in self._entries.values():
            if e.fingerprint == conf.fingerprint:
                message = (f"File này dùng chung PrivateKey với {e.name}. Hai kết nối cùng khoá sẽ "
                           "làm rớt nhau; hãy tạo file .conf mới trên trang của VPN.")
                raise InvalidRequest(message)
        entry = ProxyEntry(name=name.strip()[:80] or conf.name, kind="wireguard", server=conf.endpoint,
                           config=conf.text, fingerprint=conf.fingerprint)
        self._entries[entry.id] = entry
        self._save()
        return entry

    async def update(self, proxy_id: str, *, name: str | None = None, enabled: bool | None = None,
                     url: str | None = None) -> ProxyEntry:
        entry = self.get(proxy_id)
        fields: dict[str, str] = {}
        if url:
            if entry.kind == "wireguard":
                message = "Không đổi địa chỉ của mục WireGuard được; hãy xoá rồi thêm file mới"
                raise InvalidRequest(message)
            fields = parse_proxy(url)
            self._refuse_duplicate(fields, skip=entry.id)
        if name is not None and name.strip():
            entry.name = name.strip()[:80]
        for key, value in fields.items():
            setattr(entry, key, value)
        if fields:
            entry.last_check = None
        if enabled is not None:
            entry.enabled = enabled
        self._save()
        if fields or not entry.enabled:
            await self._stop(entry.id)
        return entry

    async def remove(self, proxy_id: str) -> None:
        self.get(proxy_id)
        del self._entries[proxy_id]
        self._save()
        await self._stop(proxy_id)
        (self._run_dir / f"{proxy_id}.log").unlink(missing_ok=True)

    # ---- running ----
    async def connect(self, proxy_id: str) -> str:
        """The loopback URL that goes out through this entry; starts it when needed."""
        entry = self._entries.get(proxy_id)
        if entry is None:
            message = "Proxy gán cho tài khoản này không còn trong kho; hãy gán lại"
            raise ProxyError(message)
        async with self._locks.setdefault(proxy_id, asyncio.Lock()):
            if not entry.enabled:
                message = f"Proxy {entry.name} đang tắt"
                raise ProxyError(message)
            if entry.kind == "wireguard":
                tunnel = self._tunnels.get(proxy_id)
                if tunnel is None or not tunnel.alive:
                    await self._stop_running(proxy_id)
                    tunnel = Tunnel(self._command(), entry.config, self._run_dir / proxy_id)
                    try:
                        await tunnel.start()
                    except (OSError, RuntimeError) as exc:
                        message = f"Không mở được WireGuard {entry.name}: {exc}"
                        raise ProxyError(message) from exc
                    self._tunnels[proxy_id] = tunnel
                upstream = Upstream("socks5", "127.0.0.1", tunnel.port)
            else:
                host, port = split_host_port(entry.server, 0)
                upstream = Upstream(entry.kind, host, port, entry.username, entry.password)
                await self._reach(entry, host, port)
            relay = self._relays.get(proxy_id)
            if relay is None:
                relay = Relay(upstream)
                await relay.start()
                self._relays[proxy_id] = relay
            return relay.url

    @staticmethod
    async def _reach(entry: ProxyEntry, host: str, port: int) -> None:
        """Fail in seconds, by name, instead of as a page that never loads."""
        try:
            async with deadline(REACH_TIMEOUT):
                _, writer = await asyncio.open_connection(host, port)
            writer.close()
        except (OSError, asyncio.TimeoutError):
            message = f"Không kết nối được tới proxy {entry.name} ({entry.server})"
            raise ProxyError(message) from None

    async def _stop_running(self, proxy_id: str) -> None:
        if relay := self._relays.pop(proxy_id, None):
            await relay.stop()
        if tunnel := self._tunnels.pop(proxy_id, None):
            await tunnel.stop()

    async def _stop(self, proxy_id: str) -> None:
        async with self._locks.setdefault(proxy_id, asyncio.Lock()):
            await self._stop_running(proxy_id)

    async def shutdown(self) -> None:
        for proxy_id in {*self._relays, *self._tunnels}:
            await self._stop(proxy_id)

    # ---- test ----
    async def check(self, proxy_id: str) -> ProxyEntry:
        """Ask an IP service through the proxy; the answer is kept in ``last_check``."""
        entry = self.get(proxy_id)
        result: dict[str, Any] = {"ok": False}
        try:
            url = await self.connect(proxy_id)
            result = await self._probe(url)
            if not result["ok"] and (relay := self._relays.get(proxy_id)) and relay.last_error:
                result["error"] = relay.last_error
        except ProxyError as exc:
            result["error"] = exc.message
        entry.last_check = {**result, "at": time.time()}
        if entry.id in self._entries:
            self._save()
        return entry

    @staticmethod
    async def _probe(url: str) -> dict[str, Any]:
        error = ""
        async with httpx.AsyncClient(proxy=url, timeout=PROBE_TIMEOUT, trust_env=False) as client:
            for target in PROBE_URLS:
                started = time.monotonic()
                try:
                    resp = await client.get(target)
                    body = resp.raise_for_status().json()
                    ip = str(body["ip"])[:64]
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    error = type(exc).__name__
                    continue
                return {"ok": True, "ip": ip, "latency_ms": round((time.monotonic() - started) * 1000),
                        "country": str(body.get("country") or "")[:8],
                        "city": str(body.get("city") or "")[:60]}
        return {"ok": False, "error": f"Không lấy được IP đầu ra ({error})"}
