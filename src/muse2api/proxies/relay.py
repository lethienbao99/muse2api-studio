"""Loopback HTTP proxy that forwards everything to one upstream proxy.

Chromium takes no credentials with ``proxyServer`` and cannot log in to a SOCKS5
proxy at all. Each pool entry therefore gets a relay on 127.0.0.1 which adds the
login. Names are resolved by the upstream proxy, and nothing is ever fetched
directly: when the upstream fails, the client gets a 502.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import logging
from dataclasses import dataclass, field
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

CONNECT_TIMEOUT = 15.0
_HEAD_LIMIT = 64 * 1024
_CHUNK = 64 * 1024
_SOCKS_ERRORS = {
    1: "general failure", 2: "not allowed by the proxy's rules", 3: "network unreachable",
    4: "host unreachable", 5: "connection refused", 6: "TTL expired",
    7: "command not supported", 8: "address type not supported",
}


class RelayError(Exception):
    """The upstream proxy did not open the connection. Never contains credentials."""


@dataclass(frozen=True)
class Upstream:
    scheme: str  # "http" or "socks5"
    host: str
    port: int
    username: str = ""
    password: str = field(default="", repr=False)

    def basic_auth(self) -> str:
        if not self.username:
            return ""
        token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
        return f"Proxy-Authorization: Basic {token}\r\n"


def split_host_port(value: str, default: int) -> tuple[str, int]:
    parts = urlsplit(f"//{value}")
    if not parts.hostname:
        message = "missing host"
        raise ValueError(message)
    return parts.hostname, parts.port or default


async def _socks5(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                  up: Upstream, host: str, port: int) -> None:
    writer.write(b"\x05\x02\x00\x02" if up.username else b"\x05\x01\x00")
    version, method = await reader.readexactly(2)
    if version != 5:
        message = "this is not a SOCKS5 proxy"
        raise RelayError(message)
    if method == 2 and up.username:
        user, pwd = up.username.encode(), up.password.encode()
        writer.write(bytes([1, len(user)]) + user + bytes([len(pwd)]) + pwd)
        if (await reader.readexactly(2))[1] != 0:
            message = "the proxy rejected the username or password"
            raise RelayError(message)
    elif method != 0:
        message = "the proxy requires a username and password"
        raise RelayError(message)
    try:
        ip = ipaddress.ip_address(host)
        address = bytes([1 if ip.version == 4 else 4]) + ip.packed
    except ValueError:
        name = host.encode("idna")
        address = bytes([3, len(name)]) + name
    writer.write(b"\x05\x01\x00" + address + port.to_bytes(2, "big"))
    _, code, _, kind = await reader.readexactly(4)
    if code != 0:
        message = f"the proxy could not connect: {_SOCKS_ERRORS.get(code, f'code {code}')}"
        raise RelayError(message)
    length = {1: 4, 4: 16}.get(kind)
    if length is None:
        length = (await reader.readexactly(1))[0]
    await reader.readexactly(length + 2)


async def _http_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                        up: Upstream, host: str, port: int) -> None:
    target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{up.basic_auth()}\r\n".encode())
    head = await reader.readuntil(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].split(b" ")
    code = status[1].decode("latin-1") if len(status) > 1 else ""
    if not status[0].startswith(b"HTTP/"):
        message = "this is not an HTTP proxy"
        raise RelayError(message)
    if code == "407":
        message = "the proxy rejected the username or password"
        raise RelayError(message)
    if not code.startswith("2"):
        message = f"the proxy answered HTTP {code}"
        raise RelayError(message)


async def _dial(up: Upstream, host: str | None, port: int,
                ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to the upstream and, given a ``host``, open a tunnel to it."""
    writer: asyncio.StreamWriter | None = None

    async def connect() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        nonlocal writer
        reader, writer = await asyncio.open_connection(up.host, up.port, limit=_HEAD_LIMIT)
        if host is not None:
            handshake = _socks5 if up.scheme == "socks5" else _http_connect
            await handshake(reader, writer, up, host, port)
        return reader, writer

    try:
        return await asyncio.wait_for(connect(), CONNECT_TIMEOUT)
    except BaseException as exc:
        if writer:
            writer.close()
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            message = "the proxy did not answer in time"
            raise RelayError(message) from None
        if isinstance(exc, (asyncio.IncompleteReadError, asyncio.LimitOverrunError)):
            message = "the proxy closed the connection or sent an unexpected answer"
            raise RelayError(message) from None
        if isinstance(exc, (OSError, UnicodeError)):
            message = f"cannot connect to the proxy ({type(exc).__name__})"
            raise RelayError(message) from None
        raise


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(_CHUNK):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


class Relay:
    def __init__(self, upstream: Upstream) -> None:
        self.upstream = upstream
        self.last_error: str | None = None
        self._server: asyncio.Server | None = None
        self._clients: set[asyncio.Task[None]] = set()

    @property
    def url(self) -> str:
        if self._server is None:
            message = "relay is not running"
            raise RuntimeError(message)
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0, limit=_HEAD_LIMIT)

    async def stop(self) -> None:
        """Stop listening and cut every open connection."""
        server, self._server = self._server, None
        if server:
            server.close()
        tasks = list(self._clients)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task:
            self._clients.add(task)
        try:
            await self._serve(reader, writer)
        except asyncio.CancelledError:
            pass  # stop() cut the connection
        except (OSError, EOFError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            pass  # either side went away
        finally:
            if task:
                self._clients.discard(task)
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), CONNECT_TIMEOUT)
        lines = head[:-4].decode("latin-1").split("\r\n")
        try:
            method, target, _ = lines[0].split(" ", 2)
            if method == "CONNECT":
                host, port = split_host_port(target, 443)
                first = b""
            else:
                url = urlsplit(target)
                if url.scheme != "http":
                    raise ValueError
                host, port = split_host_port(url.netloc.rpartition("@")[2], 80)
                first = self._rewrite(method, target, lines[1:])
        except ValueError:
            writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        # Plain http:// goes to an HTTP proxy as is; everything else is tunnelled.
        direct = bool(first) and self.upstream.scheme == "http"
        try:
            up_reader, up_writer = await _dial(self.upstream, None if direct else host, port)
        except RelayError as exc:
            self.last_error = str(exc)
            log.warning("proxy %s:%s failed for %s: %s", self.upstream.host, self.upstream.port, host, exc)
            body = str(exc).encode()
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\n\r\n" + body)
            await writer.drain()
            return
        self.last_error = None
        try:
            if first:
                up_writer.write(first)
            else:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            pipes = [asyncio.create_task(_pipe(reader, up_writer)),
                     asyncio.create_task(_pipe(up_reader, writer))]
            try:
                await asyncio.gather(*pipes)
            finally:
                for pipe in pipes:
                    pipe.cancel()
                await asyncio.gather(*pipes, return_exceptions=True)
        finally:
            with contextlib.suppress(Exception):
                up_writer.close()

    def _rewrite(self, method: str, target: str, headers: list[str]) -> bytes:
        """A plain-http request for the upstream: one request per connection."""
        keep = [h for h in headers
                if not h.lower().startswith(("proxy-", "connection:"))]
        auth = ""
        if self.upstream.scheme == "http":
            auth = self.upstream.basic_auth()
        else:
            url = urlsplit(target)
            target = (url.path or "/") + (f"?{url.query}" if url.query else "")
        return (f"{method} {target} HTTP/1.1\r\n" + "".join(f"{h}\r\n" for h in keep)
                + f"{auth}Connection: close\r\n\r\n").encode("latin-1")
