"""Background music written by muse.ai: browser delivery, account choice, film fallback."""

from __future__ import annotations

import asyncio
import subprocess
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.accounts.model import Account
from muse2api.config import Settings
from muse2api.drivers.browser.driver import BrowserDriver
from muse2api.drivers.mock import MockDriver
from muse2api.errors import UpstreamRefused
from muse2api.film import editor
from muse2api.film.editor import FfmpegError, find_ffmpeg

try:
    FFMPEG = find_ffmpeg()
except FfmpegError:
    FFMPEG = ""
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")


def test_an_announced_track_is_waited_for_and_loaded(settings: Settings) -> None:
    """The agent first says it is working on it; the card holds no file until Play."""
    driver = BrowserDriver(settings)

    class Tab:
        class session:  # noqa: N801
            replies = [{"ok": False, "err": "track did not load"}, {"ok": True, "src": "blob:track"}]

            @classmethod
            async def evaluate(cls, expression: str, **_: Any) -> Any:
                return cls.replies.pop(0) if 'aria-label="Play"' in expression else None

    async def run() -> None:
        ctx: dict[str, Any] = {"base_atts": 0, "base_count": 0, "grace": driver._MEDIA_GRACE["audio"],
                               "denied": False, "asked": False, "text_done_at": None, "busy": False}
        tab: Any = Tab()
        told = {"attachments": [], "agentCount": 1, "generating": False,
                "lastText": "Generating your track now — I'll attach the MP3 when it's ready."}
        assert await driver._step_media(tab, told, "audio", ctx) == ("continue", None)
        card = {"tid": "hatch-chat-attachment-presentation-audio", "index": 0, "audio": True,
                "kind": "unknown", "src": ""}
        done = {**told, "agentCount": 2, "lastText": "0:00", "attachments": [card]}
        assert await driver._step_media(tab, done, "audio", ctx) == ("continue", None)
        assert await driver._step_media(tab, done, "audio", ctx) == (
            "fresh", {"src": "blob:track", "kind": "audio"})
    asyncio.run(run())


def test_music_goes_to_accounts_without_video_quota_first(client: TestClient) -> None:
    pool = client.app.state.services.pool  # type: ignore[attr-defined]

    async def run() -> None:
        for name, meta in (("a", {}), ("b", {"quota_blocked_until": {"video": time.time() + 999}})):
            await pool.upsert(Account(id=name, cookies={"x": "y"}, meta=meta))
        for _ in range(3):
            acc = await pool.acquire(kind="audio")
            await pool.release(acc, None, "audio")
            assert acc.id == "b"
        assert (await pool.acquire(kind="audio", exclude=["b"])).id == "a"
    asyncio.run(run())


def _wait(client: TestClient, h: dict[str, str], film_id: str) -> dict[str, Any]:
    deadline = time.time() + 90
    while time.time() < deadline:
        film = client.get(f"/admin/films/{film_id}", headers=h).json()
        if not film["running"] and film["status"] not in ("queued", "running"):
            return film
        time.sleep(0.2)
    pytest.fail(film["message"])


@needs_ffmpeg
def test_film_with_music_by_muse_and_its_fallback(client: TestClient, settings: Settings,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(editor, "SIZES", {"9:16": (90, 160)})
    h = {"Authorization": f"Bearer {settings.admin_key}"}
    asked: list[int] = []
    make = MockDriver.generate_music

    async def counted(self: MockDriver, account: Account, req: Any) -> Any:
        asked.append(req.duration)
        return await make(self, account, req)

    monkeypatch.setattr(MockDriver, "generate_music", counted)
    film = _wait(client, h, client.post("/admin/films", headers=h, json={
        "idea": "Chú mèo về nhà", "shots": 3, "voice_mode": "none", "music": "muse"}).json()["id"])
    assert film["status"] == "succeeded", film["message"]
    assert film["music_track"] == "Muse tự sinh" and film["music_file"].endswith(".wav")
    assert asked[0] >= 15

    # Cutting the film again keeps the track; changing the music asks for a new one.
    url = f"/admin/films/{film['id']}"
    client.post(f"{url}/render", headers=h)
    assert _wait(client, h, film["id"])["music_file"] == film["music_file"]
    assert film["options"]["ambient"] is True
    client.post(f"{url}/music", headers=h, json={"ambient": False})
    quiet = _wait(client, h, film["id"])
    assert quiet["options"]["ambient"] is False and quiet["music_file"] == film["music_file"]
    client.post(f"{url}/music", headers=h, json={"music": "muse"})
    again = _wait(client, h, film["id"])
    assert again["music_file"] != film["music_file"] and len(asked) == 2

    async def refuse(*_: Any) -> Any:
        message = "cannot do that"
        raise UpstreamRefused(message)

    monkeypatch.setattr(MockDriver, "generate_music", refuse)
    client.post(f"{url}/music", headers=h, json={"music": "muse"})
    failed = _wait(client, h, film["id"])
    assert failed["status"] == "succeeded" and failed["music_file"] is None
    assert len(failed["warnings"]) >= 2

    settings.music_root.mkdir(parents=True, exist_ok=True)
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=220:duration=3", str(settings.music_root / "calm.mp3")], check=True)
    client.post(f"{url}/music", headers=h, json={"music": "muse"})
    backup = _wait(client, h, film["id"])
    assert backup["music_track"] == "calm.mp3"
    assert not any(w.startswith("Không có nhạc nền") for w in backup["warnings"])  # stale one gone
    assert client.post(f"{url}/music", headers=h, json={"music": "../x.mp3"}).status_code == 400
