"""Proxy pool: relay to HTTP and SOCKS5 proxies with a login, storage, assignment, WireGuard."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from muse2api.accounts.model import Account
from muse2api.config import Settings
from muse2api.drivers.browser.driver import BrowserDriver, Tab
from muse2api.errors import InvalidRequest
from muse2api.proxies import ProxyError, ProxyPool, relay
from muse2api.proxies.pool import parse_proxy
from muse2api.proxies.relay import Relay, Upstream
from muse2api.proxies.wireguard import Tunnel, parse_conf

USER, PASSWORD = "bob", "s3cret-p@ss"
KEY_A = base64.b64encode(b"a" * 32).decode()
KEY_B = base64.b64encode(b"b" * 32).decode()
CONF = f"""[Interface]
PrivateKey = {KEY_A}
Address = 10.2.0.2/32, fd00::2/128
DNS = 10.2.0.1
PostUp = rm -rf /

[Peer]
# VN-FREE#7
PublicKey = {KEY_B}
AllowedIPs = 0.0.0.0/0, ::/0
Endpoint = 203.0.113.5:51820
"""


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(OSError):
        while data := await reader.read(4096):
            writer.write(data)
            await writer.drain()
        writer.close()


async def _origin(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.readuntil(b"\r\n\r\n")
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello")
    await writer.drain()
    writer.close()


class FakeProxy:
    """An upstream proxy that demands a login and sends every target to ``origin``."""

    def __init__(self, kind: str, origin: int) -> None:
        self.kind, self.origin = kind, origin
        self.targets: list[str] = []

    async def __aenter__(self) -> FakeProxy:
        handler = self._socks if self.kind == "socks5" else self._http
        self.server = await asyncio.start_server(handler, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.server.close()

    async def _join(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                    first: bytes = b"") -> None:
        up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self.origin)
        up_writer.write(first)
        await asyncio.gather(_pump(reader, up_writer), _pump(up_reader, writer))

    async def _http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.IncompleteReadError:  # the reachability check
            writer.close()
            return
        want = b"Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode())
        if want not in head:
            writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
            writer.close()
            return
        method, target = head.split(b" ")[:2]
        self.targets.append(target.decode())
        if method == b"CONNECT":
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
            await self._join(reader, writer)
        else:
            await self._join(reader, writer, head)

    async def _socks(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            _, count = await reader.readexactly(2)
        except asyncio.IncompleteReadError:
            writer.close()
            return
        methods = await reader.readexactly(count)
        if 2 not in methods:
            writer.write(b"\x05\xff")
            writer.close()
            return
        writer.write(b"\x05\x02")
        await reader.readexactly(1)
        user = await reader.readexactly((await reader.readexactly(1))[0])
        password = await reader.readexactly((await reader.readexactly(1))[0])
        ok = (user.decode(), password.decode()) == (USER, PASSWORD)
        writer.write(b"\x01\x00" if ok else b"\x01\x01")
        if not ok:
            writer.close()
            return
        assert (await reader.readexactly(4))[3] == 3, "the name must be resolved by the proxy"
        name = await reader.readexactly((await reader.readexactly(1))[0])
        port = int.from_bytes(await reader.readexactly(2), "big")
        self.targets.append(f"{name.decode()}:{port}")
        writer.write(b"\x05\x00\x00\x01" + bytes(6))
        await self._join(reader, writer)


@contextlib.asynccontextmanager
async def _setup(kind: str, password: str = PASSWORD) -> Any:
    origin = await asyncio.start_server(_origin, "127.0.0.1", 0)
    async with FakeProxy(kind, origin.sockets[0].getsockname()[1]) as proxy:
        relay = Relay(Upstream(kind, "127.0.0.1", proxy.port, USER, password))
        await relay.start()
        try:
            yield proxy, relay
        finally:
            await relay.stop()
            origin.close()


async def _tunnel(url: str, target: str) -> bytes:
    """CONNECT through the relay, then one request in the tunnel."""
    reader, writer = await asyncio.open_connection("127.0.0.1", int(url.rsplit(":", 1)[1]))
    writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    head = await reader.readuntil(b"\r\n\r\n")
    if b" 200 " in head:
        writer.write(b"GET / HTTP/1.1\r\n\r\n")
    body = head + await reader.read()
    writer.close()
    return body


@pytest.mark.parametrize("kind", ["http", "socks5"])
def test_relay_logs_in_and_leaves_names_to_the_proxy(kind: str) -> None:
    async def run() -> None:
        async with _setup(kind) as (proxy, relay):
            assert (await _tunnel(relay.url, "nowhere.invalid:443")).endswith(b"hello")
            async with httpx.AsyncClient(proxy=relay.url, trust_env=False) as client:
                assert (await client.get("http://plain.invalid/x")).text == "hello"
            assert proxy.targets[0] == "nowhere.invalid:443"
            assert "plain.invalid" in proxy.targets[1]
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["http", "socks5"])
def test_relay_reports_a_rejected_login_without_the_password(kind: str) -> None:
    async def run() -> None:
        async with _setup(kind, "wrong-pw") as (_, relay):
            answer = await _tunnel(relay.url, "nowhere.invalid:443")
            assert answer.startswith(b"HTTP/1.1 502")
            assert b"rejected the username or password" in answer
            assert b"wrong-pw" not in answer
    asyncio.run(run())


async def test_dial_timeout_closes_open_writer(monkeypatch):
    writer = Mock()
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(return_value=(Mock(), writer)))
    monkeypatch.setattr(relay, "_http_connect", AsyncMock(side_effect=asyncio.TimeoutError))
    with pytest.raises(relay.RelayError, match="in time"):
        await relay._dial(Upstream("http", "localhost", 1234), "localhost", 8080)
    writer.close.assert_called_once()


def test_stopping_a_relay_cuts_open_tunnels() -> None:
    async def run() -> None:
        async with _setup("http") as (_, relay):
            reader, writer = await asyncio.open_connection("127.0.0.1", int(relay.url.rsplit(":", 1)[1]))
            writer.write(b"CONNECT a.invalid:443 HTTP/1.1\r\n\r\n")
            await reader.readuntil(b"\r\n\r\n")
            await asyncio.wait_for(relay.stop(), 3)
            with contextlib.suppress(OSError):
                assert await asyncio.wait_for(reader.read(), 3) == b""
            writer.close()
    asyncio.run(run())


@pytest.mark.parametrize(("text", "want"), [
    ("socks5h://u:p%40x@h.example:1080", ("socks5", "h.example:1080", "u", "p@x")),
    ("1.2.3.4:8080:u:p", ("http", "1.2.3.4:8080", "u", "p")),
    ("1.2.3.4:8080", ("http", "1.2.3.4:8080", "", "")),
])
def test_proxy_formats(text: str, want: tuple[str, ...]) -> None:
    assert tuple(parse_proxy(text).values()) == want


@pytest.mark.parametrize("text", ["ftp://h:1", "http://h", "http://h:99999", "socks5://h:1/path", "x"])
def test_bad_proxies_are_refused(text: str) -> None:
    with pytest.raises(InvalidRequest):
        parse_proxy(text)


def test_pool_never_falls_back_to_a_direct_connection(tmp_path: Path) -> None:
    async def run() -> None:
        pool = ProxyPool(tmp_path)
        with pytest.raises(ProxyError):
            await pool.connect("px_gone")
        entry = pool.add("http://127.0.0.1:9")  # nothing listens on the discard port
        with pytest.raises(ProxyError):
            await pool.connect(entry.id)
        assert (await pool.check(entry.id)).last_check["ok"] is False  # type: ignore[index]
        await pool.update(entry.id, enabled=False)
        with pytest.raises(ProxyError, match="đang tắt"):
            await pool.connect(entry.id)
        again = ProxyPool(tmp_path)
        await again.load()
        assert [e.enabled for e in again.all()] == [False]
    asyncio.run(run())


def test_wireguard_conf_is_reduced_to_what_the_tunnel_needs() -> None:
    conf = parse_conf(CONF)
    assert "PostUp" not in conf.text
    assert "fd00" not in conf.text
    assert "PersistentKeepalive = 25" in conf.text
    assert conf.endpoint == "203.0.113.5:51820"
    assert KEY_A not in conf.fingerprint
    for broken in ("", CONF.replace(KEY_A, "abc"), CONF.replace("Endpoint", "Nope")):
        with pytest.raises(ValueError, match="WireGuard"):
            parse_conf(broken)


FAKE_WIREPROXY = """
import re, socket, sys, time
conf = open(sys.argv[2], encoding="utf-8").read()
if "fail" in sys.argv[0]:
    sys.exit("bad config line")
s = socket.create_server(("127.0.0.1", int(re.search(r"BindAddress = 127.0.0.1:(\\d+)", conf)[1])))
time.sleep(60)
"""


def test_tunnel_starts_stops_and_removes_its_key_file(tmp_path: Path) -> None:
    async def run() -> None:
        for name in ("ok", "fail"):
            script = tmp_path / f"{name}.py"
            script.write_text(FAKE_WIREPROXY)
            base = tmp_path / "run" / name
            tunnel = Tunnel([sys.executable, str(script)], parse_conf(CONF).text, base)
            if name == "fail":
                with pytest.raises(RuntimeError, match="bad config line"):
                    await tunnel.start()
            else:
                await tunnel.start()
                assert tunnel.alive
                await tunnel.stop()
            assert not tunnel.alive
            assert not base.with_suffix(".conf").exists()
    asyncio.run(run())


def _account(client: TestClient, h: dict[str, str], label: str) -> str:
    return client.post("/admin/accounts", headers=h, json={
        "label": label, "cookies": {"hatch_sess": "x" * 20}}).json()["account"]["id"]


def test_admin_flow(client: TestClient, settings: Settings) -> None:
    h = {"Authorization": f"Bearer {settings.admin_key}"}
    assert client.get("/admin/proxies").status_code == 401
    added = client.post("/admin/proxies", headers=h, json={
        "text": f"A | socks5://{USER}:s3cretpass@h1.example:1080\nnonsense\nhttp://h2.example:80"})
    assert [e["line"] for e in added.json()["errors"]] == [2]
    a, b = (p["id"] for p in added.json()["data"])
    wg = client.post("/admin/proxies/wireguard", headers=h, json={"config": CONF})
    assert wg.json()["proxy"]["name"] == "VN-FREE#7"
    assert client.post("/admin/proxies/wireguard", headers=h, json={"config": CONF}).status_code == 400
    listing = client.get("/admin/proxies", headers=h).text
    for secret in ("s3cretpass", KEY_A):
        assert secret not in added.text + wg.text + listing

    ids = [_account(client, h, f"acc{i}") for i in range(7)]
    for i in ids[:5]:
        assert client.patch(f"/admin/accounts/{i}", headers=h, json={"proxy_id": a}).status_code == 200
    assert client.patch(f"/admin/accounts/{ids[5]}", headers=h, json={"proxy_id": a}).status_code == 400
    assert client.patch(f"/admin/accounts/{ids[5]}", headers=h, json={"proxy_id": "no"}).status_code == 404
    # New cookies or a rename leave the assignment alone.
    client.patch(f"/admin/accounts/{ids[0]}", headers=h, json={"cookies": {"hatch_sess": "y" * 20}})
    assert client.delete(f"/admin/proxies/{a}", headers=h).status_code == 400

    done = client.post("/admin/proxies/auto-assign", headers=h).json()
    assert [x["account_id"] for x in done["assigned"]] == ids[5:]
    assert done["assigned"][0]["proxy_id"] == b
    assert client.patch(f"/admin/accounts/{ids[5]}", headers=h, json={"proxy_id": ""}).json()[
        "account"]["proxy_id"] is None
    assert client.delete(f"/admin/proxies/{b}", headers=h).status_code == 200


class _Session:
    async def close(self) -> None:
        pass


def test_a_changed_proxy_gets_a_new_browser_context(settings: Settings) -> None:
    async def run() -> None:
        driver = BrowserDriver(settings)
        sent: list[tuple[str, dict[str, Any]]] = []

        class Browser:
            closed = False

            async def send(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                sent.append((method, params))
                return {"browserContextId": f"ctx{len(sent)}"}

        driver._browser = Browser()  # type: ignore[assignment]
        acc = Account(proxy_id="px_x")
        with pytest.raises(Exception, match="proxy"):
            await driver._proxy_url(acc)
        old = await driver._context(acc, None)
        new = await driver._context(acc, "http://127.0.0.1:1")
        assert old != new == await driver._context(acc, "http://127.0.0.1:1")
        assert "proxyServer" not in sent[0][1]
        assert sent[1][1]["proxyServer"] == "http://127.0.0.1:1"
        tabs = [Tab(acc.id, c, f"t{c}", _Session()) for c in (old, new)]  # type: ignore[arg-type]
        driver._tabs[acc.id] = list(tabs)
        await driver._close_tab(tabs[0])
        assert ("Target.disposeBrowserContext", {"browserContextId": old}) in sent
        assert driver._contexts[acc.id][0] == new
        await driver._close_tab(tabs[1])
        assert acc.id not in driver._contexts
    asyncio.run(run())
