"""How crowded a topic is on YouTube, from the official Data API v3.

One topic costs two ``search.list`` calls (YouTube allows 100 a day for a free key):
the most viewed videos of the last 90 days, and the newest ones to see how fast others
publish. View and subscriber counts come from ``videos.list`` / ``channels.list``.
"""

from __future__ import annotations

import html
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .models import Market, Niche, VideoSample
from .sources import short

log = logging.getLogger(__name__)

API = "https://www.googleapis.com/youtube/v3"
CACHE_SECONDS = 24 * 3600
POPULAR_VIEWS = 100_000
SMALL_CHANNEL = 10_000
RECENT_DAYS = 90
NEWEST_DAYS = 28
_WHERE: dict[Market, dict[str, str]] = {"vn": {"regionCode": "VN", "relevanceLanguage": "vi"},
                                       "intl": {"regionCode": "US", "relevanceLanguage": "en"}}


class YouTubeError(Exception):
    """The key or its daily allowance does not work: no point in trying more topics."""


def judge(query: str, videos: list[VideoSample], per_week: float, *, capped: bool = False) -> Niche:
    """Score 0-100: 40 for demand, 40 for small channels that made it, 20 for little competition."""
    popular = sum(v.views >= POPULAR_VIEWS for v in videos)
    wins = {v.channel for v in videos if v.subscribers is not None and v.subscribers < SMALL_CHANNEL
            and v.views >= max(SMALL_CHANNEL, 10 * v.subscribers)}
    small = len(wins)
    room = 0.0 if capped else max(0.0, min(1.0, (50 - per_week) / 45))
    score = round(40 * min(popular, 5) / 5 + 40 * min(small, 3) / 3 + 20 * room)
    level: Any
    if popular == 0:
        level, verdict = "bad", "Ít người xem: chưa có video nào quá 100.000 lượt trong 90 ngày"
        score = min(score, 30)
    elif small == 0:
        level, verdict = "bad", "Khó chen: chưa thấy kênh nhỏ nào có video bùng lên"
        score = min(score, 45)
    elif popular >= 3 and small >= 3:
        level, verdict = ("good", "Đáng thử: nhiều người xem, kênh nhỏ vẫn lên được") if room > 0 else (
            "maybe", "Kênh nhỏ lên được nhưng rất đông người làm")
    else:
        level, verdict = "maybe", "Có tín hiệu nhưng còn ít, nên thử vài video trước"
    ordered = sorted(videos, key=lambda v: (v.channel in wins, v.views), reverse=True)
    return Niche(query=query, score=score, verdict=verdict, level=level, popular=popular, small_wins=small,
                 per_week=round(per_week, 1), capped=capped, samples=ordered[:3])


def _when(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class YouTube:
    def __init__(self, api_key: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.api_key = api_key
        self._transport = transport
        self._cache: dict[str, tuple[float, Niche]] = {}

    async def check(self, query: str, market: Market = "vn") -> Niche:
        key = f"{market}:{query.casefold()}"
        cached = self._cache.get(key)
        if cached and time.time() - cached[0] < CACHE_SECONDS:
            return cached[1]
        # The key goes in a header: httpx logs every URL.
        async with httpx.AsyncClient(headers={"X-goog-api-key": self.api_key}, timeout=20,
                                     transport=self._transport) as client:
            niche = await self._measure(client, query, market)
        self._cache[key] = (time.time(), niche)
        return niche

    async def _measure(self, client: httpx.AsyncClient, query: str, market: Market) -> Niche:
        now = datetime.now(timezone.utc)
        top = await self._search(client, query, market, "viewCount", now - timedelta(days=RECENT_DAYS), 25)
        newest = await self._search(client, query, market, "date", now - timedelta(days=NEWEST_DAYS), 50)
        videos = await self._samples(client, top)
        per_week, capped = len(newest) / (NEWEST_DAYS / 7), False
        if len(newest) >= 50:  # a full page: measure how short a time it covers
            days = (now - min(_when(x["snippet"]["publishedAt"]) for x in newest)).total_seconds() / 86400
            capped = days < 1
            per_week = 50 / max(days, 1) * 7
        return judge(query, videos, per_week, capped=capped)

    async def _search(self, client: httpx.AsyncClient, query: str, market: Market, order: str,
                      after: datetime, limit: int) -> list[dict[str, Any]]:
        data = await self._get(client, "search", part="snippet", type="video", q=query, order=order,
                               maxResults=limit, **_WHERE[market],
                               publishedAfter=after.strftime("%Y-%m-%dT%H:%M:%SZ"))
        return [x for x in data.get("items", []) if x.get("id", {}).get("videoId")]

    async def _samples(self, client: httpx.AsyncClient, found: list[dict[str, Any]]) -> list[VideoSample]:
        if not found:
            return []
        stats = await self._get(client, "videos", part="statistics,snippet",
                                id=",".join(x["id"]["videoId"] for x in found))
        items = stats.get("items", [])
        channels = await self._get(client, "channels", part="statistics",
                                   id=",".join(sorted({v["snippet"]["channelId"] for v in items}))) if items else {}
        # A channel may hide its subscriber count: unknown, not small.
        subs = {c["id"]: int(c["statistics"]["subscriberCount"]) for c in channels.get("items", [])
                if not c["statistics"].get("hiddenSubscriberCount") and "subscriberCount" in c["statistics"]}
        return [VideoSample(title=short(html.unescape(v["snippet"]["title"])),
                            url=f"https://www.youtube.com/watch?v={v['id']}",
                            views=int(v["statistics"].get("viewCount", 0)),
                            channel=short(html.unescape(v["snippet"]["channelTitle"]), 80),
                            subscribers=subs.get(v["snippet"]["channelId"])) for v in items]

    async def _get(self, client: httpx.AsyncClient, path: str, **params: Any) -> dict[str, Any]:
        resp = await client.get(f"{API}/{path}", params=params)
        if resp.status_code in (400, 401, 403, 429):
            try:
                message = resp.json()["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = f"HTTP {resp.status_code}"
            raise YouTubeError(short(html.unescape(strip_tags(message)), 200))
        resp.raise_for_status()
        return resp.json()


def strip_tags(text: str) -> str:
    """Google's quota message carries an HTML link."""
    out, inside = [], False
    for ch in str(text):
        if ch == "<":
            inside = True
        elif ch == ">" and inside:
            inside = False
        elif not inside:
            out.append(ch)
    return "".join(out)
