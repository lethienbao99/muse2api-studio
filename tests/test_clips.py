"""Clips counted per account and the weekly video limit worked out from them."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from muse2api.accounts.model import Account
from muse2api.accounts.pool import AccountPool
from muse2api.accounts.store import JsonAccountStore
from muse2api.drivers.base import MediaResult, VideoRequest
from muse2api.drivers.mock import MockDriver
from muse2api.errors import UpstreamQuotaError, UpstreamUnsupportedError
from muse2api.services.clips import ESTIMATED_LIMIT, WEEK, ClipLog, mp4_seconds
from muse2api.services.gateway import Gateway

NOW = datetime(2026, 12, 23, 12).timestamp()
RESET = datetime(2026, 12, 27).timestamp()


def _mp4(seconds: int) -> bytes:
    return (b"\0\0\0\x6cmvhd" + b"\0" * 4 + b"\0" * 8 + (1000).to_bytes(4, "big")
            + (seconds * 1000).to_bytes(4, "big") + b"\0" * 80)


def _log(tmp_path: Path, since: float, *events: tuple[float, str, float]) -> ClipLog:
    log = ClipLog(tmp_path / "clips.jsonl")
    log.since = since
    log.events = [{"ts": ts, "account": "a", "outcome": o, "seconds": s} for ts, o, s in events]
    return log


def _meta(pct: float | None = None, **extra: Any) -> dict[str, Any]:
    return {"quota": {"checked_at": NOW - 3600, "resets_at": "Dec 27", "weekly_used_pct": pct}, **extra}


def test_mp4_length():
    assert mp4_seconds(_mp4(30)) == 30
    assert mp4_seconds(b"not a video") is None and mp4_seconds(b"mvhd") is None


def test_estimate_uses_the_weekly_percentage(tmp_path: Path):
    log = _log(tmp_path, NOW - 100, (RESET - WEEK - 50, "ok", 30), (NOW - 7200, "ok", 5), (NOW - 60, "ok", 10))
    s = log.summary("a", _meta(33), NOW)
    assert (s["total"], s["week"], s["week_seconds"], s["measured"]) == (3, 2, 15, False)
    assert s["limit_seconds"] == ESTIMATED_LIMIT and s["resets_at"] == RESET
    assert s["left_seconds"] == 70  # (77 - 33) / 0.55, less the 10 s made after that reading
    assert log.summary("a", _meta(None), NOW)["left_seconds"] == ESTIMATED_LIMIT - 15
    assert log.summary("a", _meta(90), NOW)["left_clips"] == 0
    assert log.summary("a", _meta(10, quota_blocked_until={"video": NOW + 9}), NOW)["left_clips"] == 0
    assert log.summary("b", {}, NOW)["total"] == 0


def test_limit_is_measured_only_in_a_week_counted_from_its_start(tmp_path: Path):
    last_week = RESET - 2 * WEEK
    events = ((last_week + 10, "ok", 60.0), (last_week + 20, "ok", 50.0), (last_week + 30, "limit", 0.0),
              (NOW - 60, "ok", 10.0))
    s = _log(tmp_path, last_week - 1, *events).summary("a", _meta(5), NOW)
    assert s["measured"] and s["limit_seconds"] == 110 and s["left_seconds"] == 100
    assert _log(tmp_path, last_week + 5, *events).summary("a", _meta(5), NOW)["measured"] is False


def test_log_survives_a_restart_and_a_broken_line(tmp_path: Path):
    log = ClipLog(tmp_path / "clips.jsonl")
    log.add("a", "ok", 5)
    with log.path.open("a", encoding="utf-8") as f:
        f.write("{broken\n")
    again = ClipLog(log.path)
    assert again.since == log.since and again.summary("a", {})["total"] == 1


@pytest.mark.parametrize(("error", "limits"), [(UpstreamQuotaError, 1), (UpstreamUnsupportedError, 0)])
def test_gateway_counts_the_account_that_made_the_clip(tmp_path: Path, error: type, limits: int):
    class Driver(MockDriver):
        async def generate_video(self, account: Account, req: VideoRequest) -> MediaResult:
            if account.id == "a0":
                raise error("no")
            return MediaResult(data=_mp4(12), mime="video/mp4", kind="video")

    async def run() -> ClipLog:
        pool = AccountPool(JsonAccountStore(tmp_path / "accounts.json"))
        for i in range(2):
            await pool.upsert(Account(id=f"a{i}", label=str(i)))
        clips = ClipLog(tmp_path / "clips.jsonl")
        gateway = Gateway(pool, Driver(delay=0), clips=clips)
        for _ in range(2):
            await gateway.generate_video(VideoRequest(prompt="x", model="m", duration=5))
        await gateway.shutdown()
        return clips

    events = asyncio.run(run()).events
    assert [(e["account"], e["seconds"]) for e in events if e["outcome"] == "ok"] == [("a1", 12), ("a1", 12)]
    assert sum(e["outcome"] == "limit" for e in events) == limits


def test_accounts_route_carries_the_count(client, admin):
    client.post("/admin/accounts", headers=admin, json={"label": "x", "cookies": {"a": "b"}})
    rows = client.get("/admin/accounts", headers=admin).json()["data"]
    assert rows and all(r["clips"]["limit_clips"] == 28 for r in rows)
