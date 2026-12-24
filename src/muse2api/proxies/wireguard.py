"""WireGuard entries: normalise a ``.conf`` and run it as a local SOCKS5 proxy.

``wireproxy`` speaks WireGuard in user space, so nothing on the machine changes its
routes: only the accounts assigned to the entry use the tunnel.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import ipaddress
import os
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .relay import split_host_port

START_TIMEOUT = 5.0
_EXE = "wireproxy.exe" if os.name == "nt" else "wireproxy"


@dataclass(frozen=True)
class WireGuardConf:
    text: str
    """Normalised config, without the local listener."""
    endpoint: str
    fingerprint: str
    """Hash of the private key: two tunnels on one key knock each other offline."""
    name: str


def _key(value: str, what: str) -> str:
    try:
        ok = len(base64.b64decode(value, validate=True)) == 32
    except (binascii.Error, ValueError):
        ok = False
    if not ok:
        message = f"{what} trong file WireGuard không hợp lệ"
        raise ValueError(message)
    return value


def parse_conf(raw: str) -> WireGuardConf:
    """Keep only the fields the tunnel needs (never PostUp and the like).

    Raises ``ValueError`` with a message for the user."""
    sections: list[tuple[str, dict[str, str]]] = []
    name = ""
    for raw_line in raw.lstrip("\ufeff").splitlines():
        line, _, comment = raw_line.partition("#")
        line = line.strip()
        comment = comment.strip()
        if comment and not name and "=" not in comment and sections and sections[-1][0] == "peer":
            name = comment[:60]  # Proton and others name the server above PublicKey
        if line.startswith("[") and line.endswith("]"):
            sections.append((line[1:-1].strip().lower(), {}))
        elif "=" in line and sections:
            key, _, value = line.partition("=")
            fields = sections[-1][1]
            key, value = key.strip().lower(), value.strip()
            fields[key] = f"{fields[key]}, {value}" if key in fields else value
    interfaces = [f for s, f in sections if s == "interface"]
    peers = [f for s, f in sections if s == "peer"]
    if len(interfaces) != 1 or len(peers) != 1:
        message = "File WireGuard phải có đúng một phần [Interface] và một phần [Peer]"
        raise ValueError(message)
    interface, peer = interfaces[0], peers[0]
    private = _key(interface.get("privatekey", ""), "PrivateKey")
    public = _key(peer.get("publickey", ""), "PublicKey")
    addresses = _ipv4(interface.get("address", ""))
    if not addresses:
        message = "File WireGuard thiếu Address dạng IPv4"
        raise ValueError(message)
    endpoint = peer.get("endpoint", "")
    try:
        host, port = split_host_port(endpoint, 0)
    except ValueError:
        host, port = "", 0
    if not host or not port:
        message = "File WireGuard thiếu Endpoint dạng máy-chủ:cổng"
        raise ValueError(message)
    dns = _ipv4(interface.get("dns", "")) or ["1.1.1.1"]
    lines = ["[Interface]", f"PrivateKey = {private}", f"Address = {', '.join(addresses)}",
             f"DNS = {', '.join(dns)}"]
    if interface.get("mtu", "").isdigit():
        lines.append(f"MTU = {interface['mtu']}")
    lines += ["", "[Peer]", f"PublicKey = {public}"]
    if peer.get("presharedkey"):
        lines.append(f"PresharedKey = {_key(peer['presharedkey'], 'PresharedKey')}")
    lines += [f"Endpoint = {endpoint}", "AllowedIPs = 0.0.0.0/0", "PersistentKeepalive = 25", ""]
    return WireGuardConf("\n".join(lines), endpoint,
                         hashlib.sha256(private.encode()).hexdigest()[:16], name or host)


def _ipv4(value: str) -> list[str]:
    found = []
    for part in value.split(","):
        with contextlib.suppress(ValueError):
            if ipaddress.ip_interface(part.strip()).version == 4:
                found.append(part.strip())
    return found


def find_wireproxy(configured: str, data_dir: Path) -> str | None:
    if configured:
        return str(Path(configured).resolve()) if Path(configured).is_file() else None
    bundled = data_dir / "bin" / _EXE
    return str(bundled.resolve()) if bundled.is_file() else shutil.which("wireproxy")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _kill_leftover(pid_file: Path) -> None:
    """End the tunnel of a server that was killed; a reused pid is left alone."""
    try:
        pid = int(pid_file.read_text())
    except (OSError, ValueError):
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/FI", f"PID eq {pid}",  # noqa: S603, S607
                        "/FI", f"IMAGENAME eq {_EXE}"], capture_output=True, check=False)
    else:
        with contextlib.suppress(OSError):
            if Path(f"/proc/{pid}/comm").read_text().strip() == _EXE:
                os.kill(pid, 15)
    pid_file.unlink(missing_ok=True)


class Tunnel:
    """One ``wireproxy`` process listening on a loopback SOCKS5 port."""

    def __init__(self, command: list[str], conf: str, base: Path) -> None:
        self._command = command
        self._conf = conf
        self._conf_file = base.with_suffix(".conf")
        self._log_file = base.with_suffix(".log")
        self._pid_file = base.with_suffix(".pid")
        self._process: subprocess.Popen[bytes] | None = None
        self.port = 0

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    async def start(self) -> None:
        """Raises ``RuntimeError`` with the last log line when the process gives up."""
        await asyncio.to_thread(_kill_leftover, self._pid_file)
        self.port = _free_port()
        self._conf_file.parent.mkdir(parents=True, exist_ok=True)
        self._conf_file.touch(mode=0o600)
        self._conf_file.write_text(
            f"{self._conf}\n[Socks5]\nBindAddress = 127.0.0.1:{self.port}\n", encoding="utf-8")
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            with self._log_file.open("wb") as out:
                self._process = subprocess.Popen(  # noqa: ASYNC220, S603
                    [*self._command, "-c", str(self._conf_file)], stdin=subprocess.DEVNULL,
                    stdout=out, stderr=subprocess.STDOUT, creationflags=flags)
        except OSError:
            await self.stop()  # do not leave the key file behind
            raise
        self._pid_file.write_text(str(self._process.pid))
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline and self.alive:
            with contextlib.suppress(OSError):
                _, writer = await asyncio.open_connection("127.0.0.1", self.port)
                writer.close()
                return
            await asyncio.sleep(0.1)
        tail = self._log_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        await self.stop()
        message = tail[-1][-200:] if tail else "wireproxy did not open its port"
        raise RuntimeError(message)

    async def stop(self) -> None:
        process, self._process = self._process, None
        if process and process.poll() is None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, 3)
            except subprocess.TimeoutExpired:
                process.kill()
        for file in (self._pid_file, self._conf_file):
            with contextlib.suppress(OSError):
                file.unlink(missing_ok=True)
