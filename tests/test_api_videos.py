"""The dashboard's list of videos made through the API."""

from __future__ import annotations

import time
from typing import Any

from fastapi.testclient import TestClient


def test_api_videos_lists_tasks_and_chat_files(client: TestClient, auth: dict[str, str],
                                               admin: dict[str, str]) -> None:
    assert client.get("/admin/videos").status_code == 401
    media = client.app.state.services.media  # type: ignore[attr-defined]
    chat = media.save(b"x", "video/mp4", prefix="vid")
    media.save(b"x", "image/png", prefix="img")
    task = client.post("/v1/videos", headers=auth, json={"prompt": "sóng biển", "duration": 6}).json()["id"]

    def rows() -> dict[str, dict[str, Any]]:
        return {r["id"]: r for r in client.get("/admin/videos", headers=admin).json()["data"]}

    deadline = time.time() + 10
    while rows()[task]["status"] in ("queued", "running") and time.time() < deadline:
        time.sleep(0.05)
    found = rows()
    assert set(found) == {task, chat}  # the task's own file is not listed twice
    made = found[task]
    assert (made["prompt"], made["duration"], made["status"]) == ("sóng biển", 6, "succeeded")
    assert made["expires_at"] > time.time()
    assert client.get(f"/v1/media/{made['file']}").status_code == 200

    media.path_of(made["file"]).unlink()
    assert rows()[task]["file"] is None  # cleaned up: the entry stays, without a player
