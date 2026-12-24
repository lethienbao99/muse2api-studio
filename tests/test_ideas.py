"""Idea finder ("Tìm ý tưởng"): sources, the model's answer, the YouTube score and routes."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from muse2api.ideas.finder import ideas_prompt, parse_findings, parse_ideas
from muse2api.ideas.models import Signal, VideoSample
from muse2api.ideas.sources import SourceReader, parse_webtoon, people, web_url
from muse2api.ideas.youtube import YouTube, YouTubeError, judge

BILIBILI = {"data": {"list": [{"bvid": "BV1x", "title": "古埃及寓言", "tname": "搞笑", "tnamev2": "AI影视",
                               "desc": "", "stat": {"view": 1_716_000}, "owner": {"name": "x"}}]}}
BAIDU = "<html><!--s-data:" + json.dumps({"data": {"cards": [{"content": [
    {"word": "九门", "desc": "民国 长沙", "hotScore": "95471", "url": "javascript:alert(1)"}]}]}}) + "--></html>"
TRENDS = """<rss><channel><title>Daily</title><item><title>quà noel &amp; tết</title>
<ht:approx_traffic>500+</ht:approx_traffic><ht:news_item><ht:news_item_title>Quà gì?</ht:news_item_title></ht:news_item>
</item></channel></rss>"""


def _site(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if host == "api.bilibili.com":
        return httpx.Response(200, json=BILIBILI)
    if host == "top.baidu.com":
        return httpx.Response(200, text=BAIDU)
    if host == "www.iesdouyin.com":
        return httpx.Response(200, text="<html>blocked</html>")
    if host == "weibo.com":
        return httpx.Response(403)
    if host == "trends.google.com":
        return httpx.Response(200, text=TRENDS)
    if host == "suggestqueries.google.com":
        return httpx.Response(200, json=[request.url.params["q"], ["phim mèo", "phim mèo cam"]])
    raise httpx.ConnectError("unknown host")


def test_sources_are_read_apart_and_a_broken_one_is_reported():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return _site(request)

    reader = SourceReader(httpx.MockTransport(handler))
    signals, reports = asyncio.run(reader.read(["vn", "cn"], "mèo"))
    by = {r.name: r for r in reports}
    assert by["Weibo"].error == "trả lỗi HTTP 403" and "định dạng" in by["Douyin"].error
    assert (by["Bilibili"].count, by["Gợi ý YouTube"].count) == (1, 2)
    first = {s.source: s for s in reversed(signals)}
    assert first["Bilibili"].metric == "1,7 triệu lượt xem" and first["Bilibili"].detail == "AI影视"
    assert first["Baidu phim bộ"].url.startswith("https://www.baidu.com/s?wd=")  # never a javascript: link
    assert first["Google Trends"].title == "quà noel & tết" and first["Google Trends"].detail == "Quà gì?"

    asyncio.run(reader.read(["vn", "cn"], "mèo"))
    assert calls.count("api.bilibili.com") == 1 and calls.count("weibo.com") == 2  # only good answers are kept
    only_vn, _ = asyncio.run(reader.read(["vn"], ""))
    assert {s.source for s in only_vn} == {"Google Trends", "Gợi ý YouTube"}


def test_international_sources():
    row = ("""<li><a href="https://www.webtoons.com/en/drama/x/list?title_no=8483" data-title-index="3" """
           """class="link _ranking_title_a" data-genre="DRAMA"><strong class="title">Tom &amp; I</strong>"""
           """<div class="genre">Drama</div> <div class="view_count type_like">1.4M</div></a></li>""")
    seeds: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.webtoons.com":
            return httpx.Response(200, text=row)
        if request.url.host == "suggestqueries.google.com":
            seeds.append(request.url.params["q"])
        return _site(request)

    reader = SourceReader(httpx.MockTransport(handler))
    signals, reports = asyncio.run(reader.read(["intl"], "mèo"))
    assert [r.name for r in reports] == ["Webtoon", "Google Trends Mỹ", "Gợi ý YouTube quốc tế"]
    toon = signals[0]
    assert (toon.title, toon.detail, toon.metric) == ("Tom & I", "Drama", "1.4M lượt thích")
    assert toon.url == "https://www.webtoons.com/en/drama/x/list?title_no=8483"
    assert signals[1].source == "Google Trends Mỹ" and "geo=US" in signals[1].url
    asyncio.run(reader.read(["intl"], "cat"))
    assert seeds == ["ai short film", "cat"]
    with pytest.raises(ValueError):
        parse_webtoon("<html></html>")


def test_links_and_numbers():
    assert web_url("https://l.meta.ai/?u=https%3A%2F%2Fa.vn%2Fx&h=AUD") == "https://a.vn/x"
    assert web_url("https://l.meta.ai/?u=javascript%3Aalert(1)") == web_url("not a link") == web_url(None) == ""
    assert [people(n) for n in (2_000_000, 95471, "x")] == ["2 triệu", "95.471", ""]


def test_ideas_take_numbers_and_links_from_the_sources_only():
    signals = [Signal(ref="S1", source="Bilibili", title="A", metric="1,7 triệu lượt xem", url="https://b/1")]
    answer = "```json\n" + json.dumps({"ideas": [
        {"title": "Bà Tư", "idea": "Bà Tư giữ quán hủ tiếu trong đêm mưa.", "query": "phim ngắn miền tây",
         "crowding": "LOW", "refs": [{"id": "S1", "vi": "Bản dịch"}, "S99", "S1"], "metric": "9 tỉ lượt xem"},
        {"title": "Ngắn", "idea": "x"}, "junk",
        {"title": "Không nguồn", "idea": "Một ý tưởng không có nguồn.", "crowding": "none", "refs": "S1"}]}) + "\n```"
    ideas = parse_ideas(answer, signals)
    assert [i.title for i in ideas] == ["Bà Tư", "Không nguồn"]
    assert [(e.url, e.metric, e.title_vi) for e in ideas[0].evidence] == [("https://b/1", "1,7 triệu lượt xem", "Bản dịch")]
    assert signals[0].title_vi == "" and ideas[0].crowding == "low"
    assert ideas[1].evidence == [] and ideas[1].crowding is None
    with pytest.raises(ValueError):
        parse_ideas('{"ideas": []}', signals)
    prompt = ideas_prompt("mèo", signals, ["Cũ"])
    assert "S1 | Bilibili | A | 1,7 triệu lượt xem" in prompt and "do not repeat: Cũ" in prompt
    found = parse_findings('{"findings": [{"title": "T", "url": "https://l.meta.ai/?u=https%3A%2F%2Fa.vn"}, {"x": 1}]}')
    assert len(found) == 1 and found[0].url == "https://a.vn" and found[0].checked is False


def _video(channel: str, views: int, subs: int | None) -> VideoSample:
    return VideoSample(title="t", url="https://y/1", views=views, channel=channel, subscribers=subs)


def test_niche_score():
    small = [_video(f"c{i}", 300_000, 2_000) for i in range(3)]
    good = judge("q", small, 4)
    assert good.level == "good" and good.small_wins == 3 and good.score == 84
    assert judge("q", small, 400, capped=True).level == "maybe"  # viewers, but everybody does it
    big_only = judge("q", [_video("big", 900_000, 5_000_000), _video("hidden", 900_000, None)], 4)
    assert big_only.level == "bad" and big_only.small_wins == 0  # hidden subscribers are not "small"
    assert judge("q", [_video("a", 20_000, 100)], 1).verdict.startswith("Ít người xem")
    assert judge("q", [], 0).score <= 30
    # one lucky channel with many hits counts once
    assert judge("q", [_video("a", 300_000, 2_000)] * 4, 4).level == "maybe"


def test_youtube_reads_counts_and_keeps_the_key_out_of_urls():
    seen: list[httpx.Request] = []
    now = datetime.now(timezone.utc)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path.rsplit("/", 1)[-1]
        if path == "search":
            n = 50 if request.url.params["order"] == "date" else 1
            return httpx.Response(200, json={"items": [
                {"id": {"videoId": f"v{i}"}, "snippet": {"publishedAt": (now - timedelta(days=i / 7)).isoformat()}}
                for i in range(n)]})
        if path == "videos":
            return httpx.Response(200, json={"items": [{"id": "v0", "statistics": {"viewCount": "500000"}, "snippet": {
                "title": "M&amp;M", "channelId": "c", "channelTitle": "Kênh"}}]})
        return httpx.Response(200, json={"items": [{"id": "c", "statistics": {"subscriberCount": "900"}}]})

    yt = YouTube("secret", httpx.MockTransport(handler))
    niche = asyncio.run(yt.check("Phim mèo"))
    assert (niche.popular, niche.small_wins, niche.per_week) == (1, 1, 50.0)
    assert niche.samples[0].title == "M&M" and niche.samples[0].subscribers == 900
    assert all("secret" not in str(r.url) and r.headers["x-goog-api-key"] == "secret" for r in seen)
    asyncio.run(yt.check("phim mèo"))
    assert len(seen) == 4  # cached
    asyncio.run(yt.check("phim mèo", "intl"))  # another market is another measurement
    assert [r.url.params["regionCode"] for r in seen if r.url.path.endswith("search")] == ["VN", "VN", "US", "US"]

    denied = YouTube("k", httpx.MockTransport(lambda _: httpx.Response(
        403, json={"error": {"message": 'exceeded your <a href="/x">quota</a>.'}})))
    with pytest.raises(YouTubeError, match="^exceeded your quota.$"):
        asyncio.run(denied.check("q"))


def _wait(client: TestClient, admin: dict[str, str], search_id: str) -> dict[str, Any]:
    deadline = time.time() + 20
    while time.time() < deadline:
        s = client.get(f"/admin/ideas/{search_id}", headers=admin).json()
        if s["status"] != "running":
            return s
        time.sleep(0.05)
    pytest.fail("search still running")


@pytest.fixture
def finder(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Any:
    finder = client.app.state.services.ideas  # type: ignore[attr-defined]
    monkeypatch.setattr(finder, "reader", SourceReader(httpx.MockTransport(_site)))
    return finder


def _answers(monkeypatch: pytest.MonkeyPatch, finder: Any, *texts: str) -> list[str]:
    prompts: list[str] = []
    left = list(texts)

    async def chat(req: Any) -> str:
        if "Search the web now" in req.prompt:
            message = "web search is off"
            raise RuntimeError(message)
        prompts.append(req.prompt)
        return left.pop(0)

    monkeypatch.setattr(finder.gateway, "chat_complete", chat)
    return prompts


GOOD = json.dumps({"ideas": [
    {"title": "Một", "idea": "Chuyện thứ nhất ở miền Tây.", "query": "một", "refs": ["S1"]},
    {"title": "Hai", "idea": "Chuyện thứ hai ở miền Tây.", "query": "hai", "refs": []}]})


def test_a_search_runs_to_ideas_and_survives_a_dead_source(client, admin, auth, finder, monkeypatch):
    assert client.get("/admin/ideas", headers=auth).status_code == 401
    prompts = _answers(monkeypatch, finder, "sorry", GOOD, GOOD)
    s = client.post("/admin/ideas", headers=admin, json={"topic": " mèo  cam ", "regions": ["cn", "vn"]}).json()
    done = _wait(client, admin, s["id"])
    assert done["status"] == "done" and done["topic"] == "mèo cam" and len(prompts) == 2  # asked again once
    assert done["ideas"][0]["evidence"][0]["source"] == "Bilibili" and done["ideas"][0]["niche"] is None
    assert {r["name"]: r["error"] for r in done["sources"]}["Muse tìm web"] == "web search is off"
    listing = client.get("/admin/ideas", headers=admin).json()
    assert listing["youtube"] is False and listing["data"][0]["count"] == 2

    second = client.post("/admin/ideas", headers=admin, json={"topic": "mèo cam"}).json()
    _wait(client, admin, second["id"])
    assert "do not repeat: Một; Hai" in prompts[-1]
    assert client.delete(f"/admin/ideas/{s['id']}", headers=admin).status_code == 200
    assert client.get(f"/admin/ideas/{s['id']}", headers=admin).status_code == 404
    assert client.post("/admin/ideas", headers=admin, json={"regions": []}).status_code in (400, 422)


def test_tiktok_is_its_own_source_except_for_china(client, admin, finder, monkeypatch):
    asked: list[str] = []

    async def chat(req: Any) -> str:
        if "Search the web now" not in req.prompt:
            ref = next((line.split(" | ")[0] for line in req.prompt.splitlines() if "| TikTok |" in line), "S1")
            return json.dumps({"ideas": [{"title": "Một", "idea": "Chuyện thứ nhất ở miền Tây.", "refs": [ref]}]})
        asked.append(req.prompt)
        name = "Ốm viu" if "trending on TikTok" in req.prompt else "Khác"
        return json.dumps({"findings": [{"title": name, "metric": "19,6 triệu", "url": "https://a.vn"}]})

    monkeypatch.setattr(finder.gateway, "chat_complete", chat)
    s = client.post("/admin/ideas", headers=admin, json={"regions": ["vn", "cn"]}).json()
    done = _wait(client, admin, s["id"])
    evidence = done["ideas"][0]["evidence"][0]
    assert (evidence["source"], evidence["title"], evidence["checked"]) == ("TikTok", "Ốm viu", False)
    assert [r["name"] for r in done["sources"]][-2:] == ["TikTok", "Muse tìm web"]
    tiktok, web = sorted(asked, key=lambda p: "trending on TikTok" not in p)
    assert "in Vietnam in the last" in tiktok and "Leave TikTok out" in web
    asked.clear()
    s = client.post("/admin/ideas", headers=admin, json={"regions": ["cn"]}).json()
    assert "TikTok" not in [r["name"] for r in _wait(client, admin, s["id"])["sources"]]
    assert len(asked) == 1 and "Leave TikTok out" not in asked[0]


def test_unusable_answers_fail_the_search(client, admin, finder, monkeypatch):
    _answers(monkeypatch, finder, "no", "no")
    s = client.post("/admin/ideas", headers=admin, json={}).json()
    done = _wait(client, admin, s["id"])
    assert done["status"] == "failed" and "AI không trả danh sách" in done["error"]


def test_scored_ideas_are_sorted_and_a_dead_key_keeps_the_ideas(client, admin, finder, monkeypatch):
    class FakeYouTube:
        dead = False

        async def check(self, query: str, market: str) -> Any:
            if self.dead:
                raise YouTubeError("quota")
            return judge(query, [_video(f"c{i}", 300_000, 100) for i in range(3)] if query == "hai" else [], 1)

    fake = FakeYouTube()
    monkeypatch.setattr(finder, "youtube", fake)
    prompts = _answers(monkeypatch, finder, GOOD, GOOD)
    s = client.post("/admin/ideas", headers=admin, json={}).json()
    assert [i["title"] for i in _wait(client, admin, s["id"])["ideas"]] == ["Hai", "Một"]
    assert "Vietnamese viewer" in prompts[0]
    fake.dead = True
    s = client.post("/admin/ideas", headers=admin, json={"market": "intl", "regions": ["cn"]}).json()
    assert s["market"] == "intl"
    done = _wait(client, admin, s["id"])
    assert "English words" in prompts[1] and "Vietnamese viewer" not in prompts[1]
    assert done["status"] == "done" and len(done["ideas"]) == 2 and "quota" in done["warnings"][0]
