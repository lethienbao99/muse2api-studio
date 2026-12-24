"""Script review before anything is filmed, and films grouped into series."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.film import editor
from muse2api.film.editor import FfmpegError, find_ffmpeg
from muse2api.film.models import Film, FilmOptions, FilmStatus
from muse2api.film.pipeline import FilmMaker
from muse2api.film.script import apply_script, fallback_script, has_timeline, script_prompt
from muse2api.film.tts import Voice

try:
    FFMPEG = find_ffmpeg()
except FfmpegError:
    FFMPEG = ""
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")

Json = dict[str, Any]


class FakeTts:
    async def voices(self) -> list[Voice]:
        return [Voice("Thiện Minh", "male", "north", "tu_nhien", 1, "")]

    async def synth(self, text: str, voice: str, out: Path) -> float:
        await asyncio.to_thread(subprocess.run, [FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                                                 "sine=frequency=440:duration=1.2", str(out)], check=True)
        return 1.2


def _script(title: str, *characters: tuple[str, str], shots: int = 3) -> str:
    cast = [{"id": f"c{i}", "name": n, "gender": "female", "age": "30", "look": look}
            for i, (n, look) in enumerate(characters, 1)]
    ids = [c["id"] for c in cast]
    return json.dumps({
        "title": title, "logline": f"Chuyện {title}.", "visual_style": "warm", "mood": "calm",
        "characters": cast, "scenes": [{"id": "s1", "title": "Bếp", "location": "kitchen"}],
        "shots": [{"scene": "s1", "summary": f"Việc {i}", "characters": ids,
                   "image_prompt": f"shot {i}: {characters[0][1]} cooking"} for i in range(1, shots + 1)],
    }, ensure_ascii=False)


@pytest.fixture
def writer(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Json:
    """Scripted chat model; also counts the videos asked for."""
    monkeypatch.setattr(editor, "SIZES", {"9:16": (90, 160), "16:9": (160, 90), "1:1": (120, 120)})
    log: Json = {"answers": [], "prompts": [], "videos": 0}
    films: FilmMaker = client.app.state.services.films  # type: ignore[attr-defined]

    async def chat(req: Any) -> str:
        log["prompts"].append(req.prompt)
        return log["answers"].pop(0) if log["answers"] else "sorry"

    real_video = films.gateway.generate_video

    async def video(*args: Any, **kwargs: Any) -> Any:
        log["videos"] += 1
        return await real_video(*args, **kwargs)

    monkeypatch.setattr(films.gateway, "chat_complete", chat)
    monkeypatch.setattr(films.gateway, "generate_video", video)
    return log


def _wait(client: TestClient, admin: dict[str, str], film_id: str) -> Json:
    deadline = time.time() + 90
    while time.time() < deadline:
        film = client.get(f"/admin/films/{film_id}", headers=admin).json()
        if not film["running"] and film["status"] not in ("queued", "running"):
            return film
        time.sleep(0.1)
    pytest.fail(f"film still running: {film['message']}")


def _new(client: TestClient, admin: dict[str, str], **body: Any) -> Json:
    r = client.post("/admin/films", headers=admin, json={
        "idea": "Bữa cơm", "shots": 3, "voice_mode": "none", "music": "none", **body})
    assert r.status_code == 200, r.text
    return _wait(client, admin, r.json()["id"])


@needs_ffmpeg
def test_review_stops_before_filming_until_approved(client: TestClient, admin: dict[str, str],
                                                    writer: Json) -> None:
    writer["answers"] = [_script("Mai", ("Mai", "red shirt"))]
    film = _new(client, admin, review=True)
    url = f"/admin/films/{film['id']}"
    assert film["status"] == "review"
    assert film["characters"][0]["image"] and not film["scenes"][0]["image"]
    assert film["shots"][0]["summary"] == "Việc 1"

    # No way around the approval.
    for path in ("resume", "render", "shots/1/regenerate?what=video"):
        client.post(f"{url}/{path}", headers=admin)
        film = _wait(client, admin, film["id"])
        assert film["status"] == "review", path
    assert writer["videos"] == 0 and not any(s["image"] for s in film["shots"])

    # Edits: a new look reaches the prompts, a shot can go, a picture can be redone.
    old_image = film["characters"][0]["image"]
    film = client.patch(f"{url}/characters/c1", headers=admin, json={"look": "blue dress"}).json()
    assert "blue dress" in film["shots"][0]["image_prompt"]
    film = client.delete(f"{url}/shots/1", headers=admin).json()
    assert [(s["n"], s["summary"]) for s in film["shots"]] == [(1, "Việc 2"), (2, "Việc 3")]
    client.post(f"{url}/characters/c1/redraw", headers=admin)
    film = _wait(client, admin, film["id"])
    assert film["status"] == "review" and film["characters"][0]["image"] != old_image

    # Rewriting sends the edited script and the note, and keeps an unchanged character's picture.
    image = film["characters"][0]["image"]
    writer["answers"] = [_script("Mai vui", ("Mai", "blue dress"), ("Lan", "green hat"))]
    client.post(f"{url}/rewrite", headers=admin, json={"note": "kết vui hơn"})
    film = _wait(client, admin, film["id"])
    assert "kết vui hơn" in writer["prompts"][-1] and "blue dress" in writer["prompts"][-1]
    assert film["title"] == "Mai vui" and film["status"] == "review"
    assert film["characters"][0]["image"] == image and film["characters"][1]["image"]

    # A rewrite the model fails to deliver keeps the current script.
    client.post(f"{url}/rewrite", headers=admin, json={"note": "đổi hết"})
    film = _wait(client, admin, film["id"])
    assert film["title"] == "Mai vui" and film["warnings"] and film["status"] == "review"

    assert client.post(f"{url}/approve", headers=admin).status_code == 200
    film = _wait(client, admin, film["id"])
    assert film["status"] == "succeeded", film["message"]
    assert film["final"] and writer["videos"] >= 3
    assert client.post(f"{url}/rewrite", headers=admin, json={"note": "nữa"}).status_code == 400


@needs_ffmpeg
def test_episodes_share_cast_and_story(client: TestClient, admin: dict[str, str], writer: Json) -> None:
    series = client.post("/admin/series", headers=admin, json={
        "title": "Quán nhỏ", "premise": "Hai chị em giữ quán", "aspect": "16:9"}).json()
    sid = series["id"]
    writer["answers"] = [_script("Mở quán", ("Mai", "red shirt"))]
    one = _new(client, admin, series_id=sid)
    assert (one["status"], one["episode"], one["options"]["aspect"]) == ("succeeded", 1, "16:9")
    series = client.get(f"/admin/series/{sid}", headers=admin).json()
    mai = series["characters"][0]
    picture = client.get(f"/v1/films/{sid}/files/{mai['image']}")
    assert picture.status_code == 200

    # The writer hears about episode 1; Mai keeps her look and picture whatever it answers.
    writer["answers"] = [_script("Khách lạ", ("mai", "something else"), ("Lan", "green hat"))]
    two = _new(client, admin, series_id=sid, review=True)
    prompt = writer["prompts"][-1]
    assert all(t in prompt for t in ("Quán nhỏ", "Hai chị em", "Mở quán", "red shirt", "EPISODE 2"))
    assert two["episode"] == 2 and two["characters"][0]["look"] == "red shirt"
    copied = client.get(f"/v1/films/{two['id']}/files/{two['characters'][0]['image']}")
    assert copied.content == picture.content

    # Only an approved episode adds its new characters to the series.
    names = lambda: [c["name"] for c in client.get(f"/admin/series/{sid}", headers=admin).json()["characters"]]  # noqa: E731
    assert names() == ["Mai"]
    client.post(f"/admin/films/{two['id']}/approve", headers=admin)
    assert _wait(client, admin, two["id"])["status"] == "succeeded"
    assert names() == ["Mai", "Lan"]

    # Series survive a restart; deleting one keeps its episodes.
    films: FilmMaker = client.app.state.services.films  # type: ignore[attr-defined]
    films.series.clear()
    films.films.clear()
    asyncio.run(films.load())
    listing = client.get("/admin/films", headers=admin).json()
    assert [s["episodes"] for s in listing["series"]] == [2]
    assert client.delete(f"/admin/series/{sid}", headers=admin).status_code == 200
    listing = client.get("/admin/films", headers=admin).json()
    assert not listing["series"] and len(listing["data"]) == 2
    assert all(f["series_id"] is None for f in listing["data"])


def test_long_clips_are_written_in_beats_with_several_lines() -> None:
    film = Film(options=FilmOptions(idea="abc", shots=2, clip_seconds=30))
    prompt = script_prompt(film)
    assert "exactly 30 seconds" in prompt and "0-6s" in prompt and '"at": 2' in prompt
    assert "3-6 seconds" in script_prompt(Film(options=FilmOptions(idea="abc")))
    apply_script(film, {"characters": [{"id": "c1", "name": "Mai"}], "shots": [{
        "image_prompt": "a", "duration": 7, "dialogue": [
            {"speaker": "ghost", "text": "Hai", "at": 12}, {"speaker": "c1", "text": "Một", "at": 3}]}]})
    shot = film.shots[0]
    assert shot.duration == 30  # the whole video is used
    assert [(x.speaker, x.text, x.at) for x, _ in shot.lines()] == [("c1", "Một", 3), ("narrator", "Hai", 12)]


def test_flexible_pacing_lets_the_writer_choose_lengths() -> None:
    film = Film(options=FilmOptions(idea="abc", shots=3, total_seconds=60))
    prompt = script_prompt(film)
    assert "about 60 seconds" in prompt and "YOU choose every duration" in prompt
    assert "Exactly 3 shots" not in prompt

    def script(*lengths: Any) -> Json:
        return {"shots": [{"image_prompt": "a", "video_prompt": "0-2s: wide; 2-4s: close-up", "duration": d,
                           "dialogue": [{"speaker": "narrator", "text": "Một", "at": 8}]} for d in lengths]}

    apply_script(film, script(5, 4, 28, 2, 18.4))
    assert [s.duration for s in film.shots] == [5, 4, 28, 4, 18]  # kept, within what muse.ai makes
    assert has_timeline(film.shots[0])
    apply_script(film, script(30, 30, 30, 30))  # twice the length asked for
    assert [s.duration for s in film.shots] == [15] * 4
    assert film.shots[0].dialogue and film.shots[0].dialogue.at == 4
    fallback_script(film)
    assert sum(s.duration for s in film.shots) == 60


def test_lines_never_overlap_and_stay_inside_the_shot() -> None:
    starts, length = editor.place_lines([(2, 3), (3, 4), (28, 5)], 30, 0.5)
    assert starts == pytest.approx([2, 5.3, 24.5]) and length == 30  # the last one moved forward
    starts, length = editor.place_lines([(0, 3), (0, 4)], 5, 0.5)
    assert starts == pytest.approx([0.35, 3.65]) and length == pytest.approx(8.15)
    assert editor.place_lines([], 5, 1) == ([], 5)


@needs_ffmpeg
def test_several_lines_are_voiced_and_editable(client: TestClient, admin: dict[str, str], writer: Json) -> None:
    films: FilmMaker = client.app.state.services.films  # type: ignore[attr-defined]
    films.tts = FakeTts()
    script = json.loads(_script("Mưa", ("Mai", "red shirt"), shots=1))
    script["shots"][0]["dialogue"] = [{"speaker": "c1", "text": "Một", "at": 1},
                                      {"speaker": "narrator", "text": "Hai", "at": 5}]
    writer["answers"] = [json.dumps(script)]
    film = _new(client, admin, shots=1, clip_seconds=10, voice_mode="tts")
    assert film["status"] == "succeeded", film["message"]
    shot = film["shots"][0]
    assert shot["voice"] and shot["more"][0]["voice"] and film["duration"] == 10
    srt = (films.dir_of(film["id"]) / "subtitles.srt").read_text(encoding="utf-8")
    assert "00:00:01,000 -->" in srt and "00:00:05,000 -->" in srt

    r = client.patch(f"/admin/films/{film['id']}/shots/1", headers=admin, json={"more": [
        {"speaker": "narrator", "text": "Hai", "at": 6}, {"speaker": "c1", "text": "Ba", "at": 8},
        {"speaker": "c1", "text": " "}]})
    more = r.json()["shots"][0]["more"]
    assert [(x["text"], x["at"], bool(x["voice"])) for x in more] == [("Hai", 6, True), ("Ba", 8, False)]


@needs_ffmpeg
def test_rewrite_can_change_the_number_and_length_of_videos(client: TestClient, admin: dict[str, str],
                                                            writer: Json) -> None:
    writer["answers"] = [_script("Mai", ("Mai", "red shirt"))]
    film = _new(client, admin, review=True)
    url = f"/admin/films/{film['id']}/rewrite"
    assert client.post(url, headers=admin, json={}).status_code == 400
    writer["answers"] = [_script("Mai", ("Mai", "red shirt"))]
    assert client.post(url, headers=admin, json={"shots": 2, "clip_seconds": 30}).status_code == 200
    film = _wait(client, admin, film["id"])
    assert [s["duration"] for s in film["shots"]] == [30, 30]
    assert "Exactly 2 shots" in writer["prompts"][-1]
    writer["answers"] = [_script("Mai", ("Mai", "red shirt"))]
    assert client.post(url, headers=admin, json={"total_seconds": 45}).status_code == 200
    film = _wait(client, admin, film["id"])
    assert film["options"]["total_seconds"] == 45 and len(film["shots"]) == 3
    writer["answers"] = [_script("Mai", ("Mai", "red shirt"))]
    client.post(url, headers=admin, json={"shots": 1})  # back to equal videos
    film = _wait(client, admin, film["id"])
    assert film["options"]["total_seconds"] is None and [s["duration"] for s in film["shots"]] == [30]


def test_series_cast_and_moving_films(client: TestClient, admin: dict[str, str]) -> None:
    assert client.get("/admin/series/series_x").status_code == 401
    assert client.post("/admin/films", headers=admin,
                       json={"idea": "abc", "series_id": "series_0000000000000000"}).status_code == 404
    sid = client.post("/admin/series", headers=admin, json={"title": "Bộ A"}).json()["id"]
    url = f"/admin/series/{sid}"
    r = client.post(f"{url}/characters", headers=admin, json={"name": "Mai", "look": "red"})
    cid = r.json()["character"]["id"]
    assert client.post(f"{url}/characters", headers=admin, json={"name": " MAI "}).status_code == 400
    r = client.post(f"{url}/characters/{cid}/redraw", headers=admin)
    assert r.json()["characters"][0]["image"]
    assert client.patch(url, headers=admin, json={"premise": "mới"}).json()["premise"] == "mới"

    # A film made on its own can join a series later, and leave it again.
    films: FilmMaker = client.app.state.services.films  # type: ignore[attr-defined]
    film = Film(options=FilmOptions(idea="abc"), title="Lẻ", status=FilmStatus.SUCCEEDED)
    films.save(film)
    films.films[film.id] = film
    r = client.patch(f"/admin/films/{film.id}", headers=admin, json={"series_id": sid, "title": "Tập hay"})
    assert (r.json()["series_id"], r.json()["episode"], r.json()["title"]) == (sid, 1, "Tập hay")
    r = client.patch(f"/admin/films/{film.id}", headers=admin, json={"series_id": None})
    assert r.json()["series_id"] is None and r.json()["episode"] is None
    assert client.delete(f"{url}/characters/{cid}", headers=admin).json()["characters"] == []


@needs_ffmpeg
def test_character_drawn_from_an_uploaded_picture(client: TestClient, admin: dict[str, str], writer: Json,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    films: FilmMaker = client.app.state.services.films  # type: ignore[attr-defined]
    asked: list[Any] = []
    real = films.gateway.generate_image

    async def image(req: Any) -> Any:
        asked.append(req)
        return await real(req)

    monkeypatch.setattr(films.gateway, "generate_image", image)
    sid = client.post("/admin/series", headers=admin, json={"title": "Bộ A"}).json()["id"]
    writer["answers"] = [_script("Mai", ("Mai", "red shirt"))]
    film = _new(client, admin, review=True, series_id=sid)
    url = f"/admin/films/{film['id']}"
    picture = "data:image/png;base64,aGVsbG8="

    def redraw(body: Json | None) -> Json:
        r = client.post(f"{url}/characters/c1/redraw", headers=admin, json=body)
        assert r.status_code == 200, r.text
        return _wait(client, admin, film["id"])["characters"][0]

    assert not asked[-1].reference_images
    c = redraw({"image": picture, "mode": "face"})
    assert c["image"] and c["ref_image"] and c["ref_mode"] == "face"
    assert asked[-1].reference_images[0].data == b"hello" and "not from the image" in asked[-1].prompt
    assert redraw(None)["ref_image"] == c["ref_image"]  # a plain redraw goes on using it
    assert asked[-1].reference_images
    assert redraw({"mode": "all"})["ref_mode"] == "all"
    assert asked[-1].reference_images and "follow the image" in asked[-1].prompt

    r = client.post(f"{url}/characters/c1/redraw", headers=admin, json={"image": "data:text/plain;base64,aGk="})
    assert r.status_code == 400

    # It survives a rewrite, new look included, and reaches the series and its next episode.
    writer["answers"] = [_script("Mai", ("Mai", "blue dress"))]
    client.post(f"{url}/rewrite", headers=admin, json={"note": "x"})
    c = _wait(client, admin, film["id"])["characters"][0]
    assert client.get(f"/v1/films/{film['id']}/files/{c['ref_image']}").content == b"hello"
    client.post(f"{url}/approve", headers=admin)
    _wait(client, admin, film["id"])
    series = client.get(f"/admin/series/{sid}", headers=admin).json()["characters"][0]
    assert client.get(f"/v1/films/{sid}/files/{series['ref_image']}").content == b"hello"
    writer["answers"] = [_script("Hai", ("Mai", "red shirt"))]
    second = _new(client, admin, review=True, series_id=sid)
    c2 = second["characters"][0]
    assert client.get(f"/v1/films/{second['id']}/files/{c2['ref_image']}").content == b"hello"

    r = client.post(f"/admin/series/{sid}/characters/{series['id']}/redraw", headers=admin, json={"image": ""})
    assert r.json()["characters"][0]["ref_image"] is None and not asked[-1].reference_images
    gone = client.get(f"/v1/films/{sid}/files/{series['ref_image']}")
    assert gone.status_code == 404


@needs_ffmpeg
def test_source_script_review(client: TestClient, admin: dict[str, str], writer: Json) -> None:
    source = "Cảnh 1. Mai nấu ăn.\n\nMai: Mời mẹ ăn cơm!\nMẹ ngồi xuống."
    data = json.loads(_script("Bữa cơm", ("Mai", "red shirt"), shots=2))
    first, last = data["shots"]
    first.update(source_lines=[1, 2], video_prompt="Mai cooks",
                 dialogue=[{"speaker": "c1", "text": "Mời mẹ ăn cơm!"}])
    last.update(source_lines=[3, 3], video_prompt="Mother sits down")
    writer["answers"] = ["bad json", json.dumps(data)]
    film = _new(client, admin, idea="", source_script=source, review=False, total_seconds=30)
    assert film["status"] == "review" and film["options"]["review"]
    assert film["options"]["source_script"] == source
    assert film["shots"][1]["source_lines"] == [3, 3]
    assert film["shots"][0]["dialogue"]["text"] == "Mời mẹ ăn cơm!"
    assert not film["characters"][0]["image"] and not writer["videos"]
    assert all("[2] Mai: Mời mẹ ăn cơm!" in prompt for prompt in writer["prompts"])
    assert "Write a short film" not in writer["prompts"][0]
    first["dialogue"][0]["text"] = "Lời thoại bịa ra"
    writer["answers"] = [json.dumps(data)] * 2
    client.post(f"/admin/films/{film['id']}/rewrite", headers=admin, json={"note": "Cận mặt"})
    kept = _wait(client, admin, film["id"])
    assert kept["status"] == "review" and kept["shots"] == film["shots"] and kept["warnings"]
    assert "Cận mặt" in writer["prompts"][-1] and "[3] Mẹ ngồi xuống." in writer["prompts"][-1]


@needs_ffmpeg
def test_manual_portraits_during_source_review(client: TestClient, admin: dict[str, str],
                                              writer: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    films: FilmMaker = client.app.state.services.films  # type: ignore[attr-defined]
    data = json.loads(_script("Bếp", ("Mai", "red shirt"), ("Lan", "blue dress"), shots=1))
    data["shots"][0].update(source_lines=[1, 1], video_prompt="cooking")
    writer["answers"] = [json.dumps(data)]
    requests = []
    real = films.gateway.generate_image

    async def image(req: Any) -> Any:
        requests.append(req)
        if len(requests) == 3:
            raise ValueError("upstream failure")
        return await real(req)

    monkeypatch.setattr(films.gateway, "generate_image", image)
    film = _new(client, admin, source_script="Mai và Lan nấu cơm.")
    assert not requests
    url = f"/admin/films/{film['id']}/characters"

    def draw(cid: str, body: Json | None = None) -> Json:
        r = client.post(f"{url}/{cid}/redraw", headers=admin, json=body)
        assert r.status_code == 200
        result = _wait(client, admin, film["id"])
        assert result["status"] == "review" and not result["approved"]
        assert result["shots"] == film["shots"] and result["scenes"] == film["scenes"]
        return result

    a, b = draw("c1")["characters"]
    assert a["image"] and not b["image"] and len(requests) == 1 and not requests[0].reference_images
    a2, b2 = draw("c2", {"image": "data:image/png;base64,aGVsbG8=", "mode": "face"})["characters"]
    assert a == a2 and b2["image"] and len(requests) == 2
    assert requests[1].reference_images[0].data == b"hello"
    failed = draw("c2")["characters"][1]
    assert failed["image"] == b2["image"] and "upstream failure" in failed["error"]
    assert requests[2].reference_images[0].data == b"hello"
    assert client.get(f"/v1/films/{film['id']}/files/{failed['image']}").status_code == 200
    assert len(writer["prompts"]) == 1 and writer["videos"] == 0


@needs_ffmpeg
def test_source_script_never_falls_back(client: TestClient, admin: dict[str, str], writer: Json) -> None:
    for script in ("  ", "a" * 20001):
        response = client.post("/admin/films", headers=admin, json={"idea": "abc", "source_script": script})
        assert response.status_code == 400
    data = json.loads(_script("Bếp", ("Mai", "red shirt"), shots=1))
    data["shots"][0].update(source_lines=[1, 1], video_prompt="kitchen")
    writer["answers"] = [json.dumps(data)] * 2
    film = _new(client, admin, source_script="Nhà bếp.\nMai bước ra.")
    assert film["status"] == "failed" and not film["shots"] and not film["script_fallback"]
    assert len(writer["prompts"]) == 2 and not writer["videos"]
