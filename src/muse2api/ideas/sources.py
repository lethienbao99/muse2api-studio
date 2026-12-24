"""Public hot lists, read without an account.

None of these is an official API except the Google Trends feed, so each one is read on
its own: a source that changed or blocks us is reported and the others still count.
Answers are kept for a few hours; the lists move slowly and we should not hammer them.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from .models import Region, Signal, SourceReport

log = logging.getLogger(__name__)

CACHE_SECONDS = 3 * 3600
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/140.0 Safari/537.36"}


def short(value: Any, limit: int = 160) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def people(n: Any) -> str:
    """1716000 -> "1,7 triệu"."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".").replace(".", ",") + " triệu"
    return f"{n:,}".replace(",", ".")


def web_url(value: Any) -> str:
    """``value`` when it is an http(s) link, out of muse.ai's redirect; else ""."""
    url = str(value or "").strip()
    try:
        parts = urlsplit(url)
        if parts.hostname == "l.meta.ai":
            url = parse_qs(parts.query).get("u", [""])[0]
            parts = urlsplit(url)
    except ValueError:
        return ""
    return url[:1000] if parts.scheme in ("http", "https") and parts.hostname else ""


# ---- parsers ----

def parse_bilibili(text: str) -> list[Signal]:
    return [Signal(source="Bilibili", title=short(v["title"]),
                   detail=short(" · ".join(x for x in (v.get("tnamev2") or v.get("tname"), v.get("desc")) if x)),
                   metric=f"{people(v['stat']['view'])} lượt xem",
                   url=f"https://www.bilibili.com/video/{quote(str(v['bvid']))}")
            for v in json.loads(text)["data"]["list"]]


def parse_douyin(text: str) -> list[Signal]:
    return [Signal(source="Douyin", title=short(x["word"]), metric=f"độ nóng {people(x.get('hot_value'))}",
                   url=f"https://www.douyin.com/search/{quote(x['word'])}")
            for x in json.loads(text)["word_list"]]


def parse_weibo(text: str) -> list[Signal]:
    return [Signal(source="Weibo", title=short(x["word"]), metric=f"độ nóng {people(x['num'])}",
                   url=f"https://s.weibo.com/weibo?q={quote(x['word'])}")
            for x in json.loads(text)["data"]["realtime"] if x.get("num")]


def parse_baidu(text: str) -> list[Signal]:
    m = re.search(r"<!--s-data:(.*?)-->", text, re.S)
    if not m:
        message = "không thấy dữ liệu trong trang"
        raise ValueError(message)
    rows = json.loads(m.group(1))["data"]["cards"][0]["content"]
    return [Signal(source="Baidu phim bộ", title=short(x["word"]), detail=short(x.get("desc"), 220),
                   metric=f"độ nóng {people(x.get('hotScore'))}",
                   url=web_url(x.get("url")) or f"https://www.baidu.com/s?wd={quote(x['word'])}")
            for x in rows]


def parse_webtoon(text: str) -> list[Signal]:
    out = []
    for path, row in re.findall(r'<a href="https://www\.webtoons\.com(/en/[^"]+title_no=\d+)"[^>]*_ranking_title_a"(.*?)</a>',
                                text, re.S):
        def part(cls: str, row: str = row) -> str:
            m = re.search(rf'class="{cls}">([^<]*)<', row)
            return html.unescape(m.group(1)).strip() if m else ""
        if title := part("title"):
            out.append(Signal(source="Webtoon", title=short(title), detail=part("genre"),
                              metric=f"{part('view_count type_like')} lượt thích",
                              url="https://www.webtoons.com" + html.unescape(path)))
    if not out:
        message = "không thấy bảng xếp hạng trong trang"
        raise ValueError(message)
    return out


def parse_trends(text: str, source: str = "Google Trends", geo: str = "VN") -> list[Signal]:
    out = []
    for item in re.findall(r"<item>(.*?)</item>", text, re.S):
        def tag(name: str, item: str = item) -> str:
            m = re.search(rf"<{name}>(.*?)</{name}>", item, re.S)
            return html.unescape(m.group(1)).strip() if m else ""
        if title := tag("title"):
            out.append(Signal(source=source, title=short(title), detail=short(tag("ht:news_item_title")),
                              metric=f"{tag('ht:approx_traffic')} lượt tìm",
                              url=f"https://trends.google.com/trending?geo={geo}&q={quote(title)}"))
    return out


def parse_suggestions(text: str, source: str = "Gợi ý YouTube") -> list[Signal]:
    return [Signal(source=source, title=short(q), metric="người xem hay gõ",
                   url=f"https://www.youtube.com/results?search_query={quote(q)}")
            for q in json.loads(text)[1] if isinstance(q, str)]


_SOURCES: dict[Region, list[tuple[str, str, str, int, Callable[[str], list[Signal]]]]] = {
    "cn": [
        ("Bilibili", "https://api.bilibili.com/x/web-interface/popular?ps=40&pn=1",
         "https://www.bilibili.com/", 40, parse_bilibili),
        ("Baidu phim bộ", "https://top.baidu.com/board?tab=teleplay", "https://top.baidu.com/", 20, parse_baidu),
        ("Douyin", "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/",
         "https://www.douyin.com/", 20, parse_douyin),
        ("Weibo", "https://weibo.com/ajax/side/hotSearch", "https://weibo.com/", 25, parse_weibo),
    ],
    "vn": [
        ("Google Trends", "https://trends.google.com/trending/rss?geo=VN", "", 10, parse_trends),
    ],
    "intl": [
        ("Webtoon", "https://www.webtoons.com/en/ranking/trending", "https://www.webtoons.com/", 30, parse_webtoon),
        ("Google Trends Mỹ", "https://trends.google.com/trending/rss?geo=US", "", 10,
         partial(parse_trends, source="Google Trends Mỹ", geo="US")),
    ],
}
_SUGGEST = "https://suggestqueries.google.com/complete/search?client=firefox&ds=yt&"


class SourceReader:
    """Reads the hot lists of the chosen countries, side by side."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._cache: dict[str, tuple[float, list[Signal]]] = {}

    async def read(self, regions: list[Region], topic: str) -> tuple[list[Signal], list[SourceReport]]:
        async with httpx.AsyncClient(headers=_HEADERS, timeout=20, follow_redirects=True,
                                     transport=self._transport) as client:
            jobs: list[Awaitable[tuple[list[Signal], SourceReport]]] = [
                self._one(client, name, url, referer, limit, parse)
                for region in ("cn", "intl", "vn") if region in regions
                for name, url, referer, limit, parse in _SOURCES[region]]
            if "vn" in regions:
                jobs.append(self._one(client, "Gợi ý YouTube", _SUGGEST + "hl=vi&gl=VN&q=" + quote(topic or "phim ngắn"), "",
                                      10, parse_suggestions))
            if "intl" in regions:
                # YouTube has no English suggestions for a Vietnamese topic.
                name, seed = "Gợi ý YouTube quốc tế", topic if topic.isascii() and topic else "ai short film"
                jobs.append(self._one(client, name, _SUGGEST + "hl=en&gl=US&q=" + quote(seed), "", 10,
                                      partial(parse_suggestions, source=name)))
            results = await asyncio.gather(*jobs)
        return [s for signals, _ in results for s in signals], [report for _, report in results]

    async def _one(self, client: httpx.AsyncClient, name: str, url: str, referer: str, limit: int,
                   parse: Callable[[str], list[Signal]]) -> tuple[list[Signal], SourceReport]:
        cached = self._cache.get(url)
        if cached and time.time() - cached[0] < CACHE_SECONDS:
            signals = cached[1]
        else:
            try:
                resp = await client.get(url, headers={"Referer": referer} if referer else {})
                resp.raise_for_status()
                signals = parse(resp.text)[:limit]
            except httpx.HTTPStatusError as exc:
                return [], SourceReport(name=name, error=f"trả lỗi HTTP {exc.response.status_code}")
            except httpx.HTTPError as exc:
                return [], SourceReport(name=name, error=f"không kết nối được ({type(exc).__name__})")
            except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
                log.warning("idea source %s changed its format: %r", name, exc)
                return [], SourceReport(name=name, error="đã đổi định dạng, không đọc được")
            if signals:
                self._cache = {k: v for k, v in self._cache.items() if time.time() - v[0] < CACHE_SECONDS}
                self._cache[url] = (time.time(), signals)
        # Copies: the finder numbers them per search.
        return [s.model_copy() for s in signals], SourceReport(
            name=name, count=len(signals), error="" if signals else "không có dữ liệu")
