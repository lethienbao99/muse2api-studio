"""How many video clips each account made, and how much more it can make this week.

muse.ai counts video by the second and hides the limit. Two readings stand in for it:

* measured: an account refused a video for lack of quota in a week that was counted from
  its start, so the seconds made until then are its limit;
* estimated: until that happens, the figures seen on free accounts (below), checked
  against the weekly percentage muse.ai shows.

Only clips made through this server are counted. One JSON line per event in ``clips.jsonl``.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Literal

from ..core.quota import reset_time

log = logging.getLogger(__name__)

WEEK = 7 * 86400
PCT_PER_SECOND = 0.55
"""Share of the weekly allowance one second of video uses (measured on free accounts)."""
VIDEO_CAP_PCT = 77
"""Weekly percentage at which free accounts were first refused video."""
ESTIMATED_LIMIT = round(VIDEO_CAP_PCT / PCT_PER_SECOND)
CLIP = 5
"""Seconds of the "one clip" that what is left is expressed in."""

Outcome = Literal["ok", "limit"]


def mp4_seconds(data: bytes) -> float | None:
    """Length from the ``mvhd`` box of an MP4/MOV; None when there is none."""
    at = data.find(b"mvhd")
    if at < 0 or len(data) < at + 36:
        return None
    long = data[at + 4] == 1
    pos = at + 8 + (16 if long else 8)
    scale = int.from_bytes(data[pos:pos + 4], "big")
    length = int.from_bytes(data[pos + 4:pos + 4 + (8 if long else 4)], "big")
    return length / scale if scale else None


class ClipLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.events: list[dict[str, Any]] = []
        self.since = time.time()
        """Counting started here; earlier weeks are incomplete."""
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            self._append({"start": self.since})
            return
        for line in lines:
            try:
                row = json.loads(line)
                if "start" in row:
                    self.since = float(row["start"])
                else:
                    self.events.append({"ts": float(row["ts"]), "account": str(row["account"]),
                                        "outcome": row["outcome"], "seconds": float(row["seconds"])})
            except (ValueError, KeyError, TypeError):
                log.warning("skipping unreadable line in %s", path)

    def _append(self, row: dict[str, Any]) -> None:
        # Counting must never cost the user a finished video.
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
        except OSError as exc:
            log.warning("could not write %s: %s", self.path, exc)

    def add(self, account_id: str, outcome: Outcome, seconds: float = 0.0) -> None:
        row = {"ts": time.time(), "account": account_id, "outcome": outcome, "seconds": round(seconds, 2)}
        self.events.append(row)
        self._append(row)

    def summary(self, account_id: str, meta: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        quota = meta.get("quota") if isinstance(meta.get("quota"), dict) else {}
        blocks = meta.get("quota_blocked_until") if isinstance(meta.get("quota_blocked_until"), dict) else {}
        checked = quota.get("checked_at") or 0.0
        reset = reset_time(quota.get("resets_at"), checked or now)
        while reset and reset <= now:
            reset += WEEK
        week_start = reset - WEEK if reset else now - WEEK

        mine = [e for e in self.events if e["account"] == account_id]
        made = [e for e in mine if e["outcome"] == "ok"]
        week = [e for e in made if e["ts"] >= week_start]
        used = sum(e["seconds"] for e in week)

        limit, measured = float(ESTIMATED_LIMIT), False
        if reset:
            for hit in reversed([e for e in mine if e["outcome"] == "limit"]):
                start = week_start
                while start > hit["ts"]:
                    start -= WEEK
                before = sum(e["seconds"] for e in made if start <= e["ts"] <= hit["ts"])
                if start >= self.since and before > 0:
                    limit, measured = before, True
                    break

        left = limit - used
        pct = quota.get("weekly_used_pct")
        if isinstance(pct, (int, float)) and checked >= week_start:
            # Also covers clips made on muse.ai itself or before counting began.
            pct += PCT_PER_SECOND * sum(e["seconds"] for e in week if e["ts"] > checked)
            left = min(left, ((100 if measured else VIDEO_CAP_PCT) - pct) / PCT_PER_SECOND)
        blocked = (blocks.get("video") or 0) > now or "video" in (meta.get("unsupported_kinds") or [])
        left = 0.0 if blocked else max(0.0, left)
        return {"total": len(made), "total_seconds": round(sum(e["seconds"] for e in made)),
                "week": len(week), "week_seconds": round(used), "since": self.since,
                "limit_seconds": round(limit), "limit_clips": int(limit // CLIP), "measured": measured,
                "left_seconds": round(left), "left_clips": int(left // CLIP), "resets_at": reset}
