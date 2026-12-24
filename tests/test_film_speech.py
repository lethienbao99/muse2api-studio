"""Films in which muse.ai speaks: voice samples, pitch correction and the TTS that remains."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.drivers.base import MediaResult
from muse2api.errors import UpstreamRefused
from muse2api.film import editor, speech
from muse2api.film.editor import FfmpegError, find_ffmpeg
from muse2api.film.tts import Voice

pytest.importorskip("numpy")
try:
    FFMPEG = find_ffmpeg()
except FfmpegError:
    FFMPEG = ""
pytestmark = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")

Json = dict[str, Any]


def _voice(hz: float, seconds: float = 4) -> list[str]:
    """A buzzing, voice-like tone: a fundamental with falling harmonics."""
    wave = "+".join(f"0.2/{k}*sin(2*PI*{hz * k}*t)" for k in range(1, 7))
    return ["-f", "lavfi", "-i", f"aevalsrc='{wave}':s=16000:d={seconds}"]


def _clip(path: Path, hz: float) -> bytes:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=90x160:r=24:d=4",
                    *_voice(hz), "-pix_fmt", "yuv420p", str(path)], check=True)
    return path.read_bytes()


@pytest.mark.parametrize("hz", [95, 160, 240])
def test_pitch_is_measured_without_octave_errors(tmp_path: Path, hz: int) -> None:
    _clip(tmp_path / "a.mp4", hz)
    assert speech.median_pitch(FFMPEG, tmp_path / "a.mp4") == pytest.approx(hz, rel=0.03)


def test_silence_has_no_pitch_and_small_or_huge_gaps_are_left_alone(tmp_path: Path) -> None:
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "anoisesrc=d=3:a=0.05:c=brown", str(tmp_path / "wind.wav")], check=True)
    assert speech.median_pitch(FFMPEG, tmp_path / "wind.wav") is None
    assert speech.pitch_ratio(200, 204) is None and speech.pitch_ratio(200, None) is None
    assert speech.pitch_ratio(200, 230) == pytest.approx(0.8696)
    assert speech.pitch_ratio(200, 120) is None and speech.too_far(200, 120)


class FakeTts:
    def __init__(self) -> None:
        self.said: list[str] = []

    async def voices(self) -> list[Voice]:
        return [Voice("Thiện Minh", "male", "north", "tu_nhien", 1, "")]

    async def synth(self, text: str, voice: str, out: Path) -> float:  # noqa: ARG002
        self.said.append(text)
        await asyncio.to_thread(subprocess.run, [FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                                                 "sine=frequency=440:duration=1", str(out)], check=True)
        return 1.0


def _script() -> str:
    def shot(speaker: str, text: str) -> Json:
        return {"scene": "s1", "characters": ["c1", "c2"], "image_prompt": "a yard", "duration": 4,
                "video_prompt": "she talks", "dialogue": {"speaker": speaker, "text": text}}
    return json.dumps({
        "title": "Mèo", "characters": [
            {"id": "c1", "name": "Bà Năm", "gender": "female", "look": "old", "voice": "hoarse old voice"},
            {"id": "c2", "name": "Tí", "gender": "male", "look": "boy"}],
        "scenes": [{"id": "s1", "title": "Sân", "location": "yard"}],
        "shots": [shot("narrator", "Ngày xưa"), shot("c1", "Mèo ơi"), shot("c1", "Về nhà nào")]})


@pytest.fixture
def studio(client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Json:
    monkeypatch.setattr(editor, "SIZES", {"9:16": (90, 160), "16:9": (160, 90), "1:1": (120, 120)})
    films = client.app.state.services.films  # type: ignore[attr-defined]
    films.tts = FakeTts()
    log: Json = {"films": films, "requests": [], "pitch": {"Mèo ơi": 200, "Về nhà nào": 230}, "fail": None}

    async def chat(_: Any) -> str:
        return _script()

    async def video(req: Any, **_: Any) -> MediaResult:
        log["requests"].append(req)
        if log["fail"] and (error := log["fail"](req)):
            raise error
        hz = next((p for text, p in log["pitch"].items() if text in req.prompt), 300)
        return MediaResult(data=_clip(tmp_path / f"v{len(log['requests'])}.mp4", hz), mime="video/mp4", kind="video")

    monkeypatch.setattr(films.gateway, "chat_complete", chat)
    monkeypatch.setattr(films.gateway, "generate_video", video)
    return log


def _film(client: TestClient, h: dict[str, str], film_id: str = "") -> Json:
    if not film_id:
        film_id = client.post("/admin/films", headers=h, json={
            "idea": "Tìm mèo", "shots": 3, "voice_mode": "muse", "music": "none"}).json()["id"]
    deadline = time.time() + 60
    while time.time() < deadline:
        film = client.get(f"/admin/films/{film_id}", headers=h).json()
        if not film["running"] and film["status"] not in ("queued", "running"):
            assert film["status"] == "succeeded", film["message"]
            return film
        time.sleep(0.1)
    pytest.fail("film still running")


def test_one_voice_across_the_videos(client: TestClient, admin: dict[str, str], studio: Json) -> None:
    film = _film(client, admin)
    asked = {next((t for t in studio["pitch"] if t in r.prompt), ""): r for r in studio["requests"]}
    assert len(studio["requests"]) == 3
    assert "Nobody speaks" in asked[""].prompt and not asked[""].reference_media
    pilot, later = asked["Mèo ơi"], asked["Về nhà nào"]
    assert studio["requests"][-1] is later  # filmed once the voice is known
    assert not pilot.reference_media and [m.kind for m in later.reference_media] == ["audio"]
    assert "@Audio1" in later.prompt and "Tí never speak in this clip" in later.prompt
    assert all("hoarse old voice" in r.prompt for r in (pilot, later))

    grandma = film["characters"][0]
    assert grandma["voice_sample"] and grandma["voice_pitch"] == pytest.approx(200, rel=0.03)
    assert studio["films"].tts.said == ["Ngày xưa"]  # the narrator only
    folder = studio["films"].dir_of(film["id"])
    assert film["shots"][2]["pitch"] == pytest.approx(230, rel=0.03)
    assert speech.median_pitch(FFMPEG, folder / "speech_03.wav") == pytest.approx(200, rel=0.04)
    assert film["shots"][1]["spoken"] == ["c1: Mèo ơi"] and not film["shots"][1]["error"]


def test_a_voice_that_is_far_off_is_reported_not_bent(client: TestClient, admin: dict[str, str],
                                                      studio: Json) -> None:
    studio["pitch"]["Về nhà nào"] = 330
    film = _film(client, admin)
    assert "lệch nhiều" in film["shots"][2]["error"]
    folder = studio["films"].dir_of(film["id"])
    assert speech.median_pitch(FFMPEG, folder / "speech_03.wav") == pytest.approx(330, rel=0.04)

    # A new description starts a new voice; the sample goes away until the next video.
    url = f"/admin/films/{film['id']}"
    r = client.patch(f"{url}/characters/c1", headers=admin, json={"voice_desc": "bright voice"}).json()
    assert r["characters"][0]["voice_sample"] is None and r["characters"][0]["voice_desc"] == "bright voice"
    client.post(f"{url}/shots/3/regenerate?what=video", headers=admin)
    film = _film(client, admin, film["id"])
    assert film["characters"][0]["voice_pitch"] == pytest.approx(330, rel=0.03)
    assert "bright voice" in studio["requests"][-1].prompt and film["shots"][2]["error"] is None


def test_a_refused_sample_and_a_failed_video(client: TestClient, admin: dict[str, str], studio: Json) -> None:
    def fail(req: Any) -> Exception | None:
        return UpstreamRefused("audio input is not supported") if req.reference_media else None

    studio["fail"] = fail
    film = _film(client, admin)
    assert len(studio["requests"]) == 4 and film["shots"][2]["video"]
    assert "@Audio1" not in studio["requests"][-1].prompt and "Về nhà nào" in studio["requests"][-1].prompt

    # Without a video nobody speaks on screen, so TTS reads the character's line too.
    studio["fail"] = lambda _: UpstreamRefused("no")
    client.post(f"/admin/films/{film['id']}/shots/3/regenerate?what=video", headers=admin)
    film = _film(client, admin, film["id"])
    assert film["shots"][2]["video_fallback"] and studio["films"].tts.said == ["Ngày xưa", "Về nhà nào"]


def test_a_still_shot_costs_no_video_and_switching_back_is_free(client: TestClient, admin: dict[str, str],
                                                                studio: Json) -> None:
    film_id = client.post("/admin/films", headers=admin, json={
        "idea": "Tìm mèo", "shots": 3, "voice_mode": "muse", "music": "none", "review": True}).json()["id"]
    url = f"/admin/films/{film_id}"
    deadline = time.time() + 30
    while client.get(url, headers=admin).json()["status"] != "review":
        assert time.time() < deadline
        time.sleep(0.1)
    for n in (1, 2):
        client.patch(f"{url}/shots/{n}", headers=admin, json={"still": True})
    client.post(f"{url}/approve", headers=admin)
    film = _film(client, admin, film_id)
    assert len(studio["requests"]) == 1 and "Về nhà nào" in studio["requests"][0].prompt
    assert [bool(s["video"]) for s in film["shots"]] == [False, False, True]
    assert film["shots"][0]["error"] is None
    assert studio["films"].tts.said == ["Ngày xưa", "Mèo ơi"]

    # A filmed shot turned into a still keeps its video: switching costs nothing either way.
    client.patch(f"{url}/shots/3", headers=admin, json={"still": True})
    client.post(f"{url}/render", headers=admin)
    film = _film(client, admin, film_id)
    assert film["shots"][2]["video"] and studio["films"].tts.said[-1] == "Về nhà nào"
    client.patch(f"{url}/shots/3", headers=admin, json={"still": False})
    client.post(f"{url}/render", headers=admin)
    film = _film(client, admin, film_id)
    assert len(studio["requests"]) == 1 and len(studio["films"].tts.said) == 3
    # The clip speaks again: the recording made for the still must not play on top of it.
    with zipfile.ZipFile(studio["films"].dir_of(film_id) / film["capcut"]) as z:
        assert z.read("edl.csv").decode().splitlines()[3].split(",")[5] == ""

    client.post(f"{url}/shots/1/regenerate?what=video", headers=admin)
    film = _film(client, admin, film_id)
    assert film["shots"][0]["video"] and not film["shots"][0]["still"]


def test_only_ticked_shots_are_made_and_the_rest_can_follow(client: TestClient, admin: dict[str, str],
                                                            studio: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    films = studio["films"]
    images: list[str] = []
    real = films.gateway.generate_image

    async def image(req: Any) -> Any:
        images.append(req.prompt)
        return await real(req)

    monkeypatch.setattr(films.gateway, "generate_image", image)
    film_id = client.post("/admin/films", headers=admin, json={
        "idea": "Tìm mèo", "shots": 3, "voice_mode": "muse", "music": "none", "review": True}).json()["id"]
    url = f"/admin/films/{film_id}"
    deadline = time.time() + 30
    while client.get(url, headers=admin).json()["status"] != "review":
        assert time.time() < deadline
        time.sleep(0.1)
    for n in (1, 2, 3):
        client.patch(f"{url}/shots/{n}", headers=admin, json={"make": False})
    assert client.post(f"{url}/approve", headers=admin).status_code == 400

    client.patch(f"{url}/shots/2", headers=admin, json={"make": True})
    images.clear()
    client.post(f"{url}/approve", headers=admin)
    film = _film(client, admin, film_id)
    assert len(studio["requests"]) == 1 and len(images) == 2  # the location and one keyframe
    assert [bool(s["image"]) for s in film["shots"]] == [False, True, False]
    assert film["final"] and not film["warnings"] and "1/3 shot" in film["message"]
    assert films.tts.said == []
    trial, clip = film["duration"], film["shots"][1]["video"]

    for n in (1, 3):
        client.patch(f"{url}/shots/{n}", headers=admin, json={"make": True})
    client.post(f"{url}/render", headers=admin)
    film = _film(client, admin, film_id)
    assert len(studio["requests"]) == 3 and film["shots"][1]["video"] == clip
    assert film["duration"] > trial and film["message"] == "Hoàn thành"


def test_remake_one_then_assemble(client: TestClient, admin: dict[str, str], studio: Json) -> None:
    film = _film(client, admin)
    fid = film["id"]
    base = f"/admin/films/{fid}"
    folder = studio["films"].dir_of(fid)
    before = (folder / film["final"]).read_bytes()
    original = film["shots"]
    studio["requests"].clear()
    url = f"{base}/shots/2/regenerate?standalone=true&what=video"
    assert client.post(url, headers=admin).status_code == 200
    ready = _film(client, admin, fid)
    assert len(studio["requests"]) == 1 and "Mèo ơi" in studio["requests"][0].prompt
    assert ready["needs_render"] and ready["final"] == film["final"]
    assert (folder / ready["final"]).read_bytes() == before
    assert ready["capcut"] == film["capcut"]
    assert ready["shots"][0] == original[0] and ready["shots"][2] == original[2]
    new = ready["shots"][1]
    assert new["pending_merge"] and new["video"] != original[1]["video"]
    assert new["image"] == original[1]["image"]
    assert client.post(f"{base}/assemble", headers=admin).status_code == 200
    cut = _film(client, admin, fid)
    assert len(studio["requests"]) == 1 and not cut["needs_render"]
    assert cut["final"] != ready["final"] and cut["capcut"] != ready["capcut"]
    assert (folder / cut["final"]).stat().st_size
    assert not any(s["pending_merge"] for s in cut["shots"])
    assert [s["video"] for s in cut["shots"]] == [s["video"] for s in ready["shots"]]
    with zipfile.ZipFile(folder / cut["capcut"]) as z:
        assert len(z.read("edl.csv").decode().splitlines()) == 4


def test_remake_failure_preserves_take(client: TestClient, admin: dict[str, str], studio: Json) -> None:
    film = _film(client, admin)
    fid = film["id"]
    base = f"/admin/films/{fid}"
    folder = studio["films"].dir_of(fid)
    studio["fail"] = lambda _: UpstreamRefused("blocked")
    result = client.post(f"{base}/shots/1/regenerate?standalone=true&what=image", headers=admin)
    assert result.status_code == 200
    for _ in range(300):
        saved = client.get(base, headers=admin).json()
        if not saved["running"]:
            break
        time.sleep(0.1)
    assert saved["status"] == "failed" and "blocked" in saved["error"]
    assert saved["final"] == film["final"] and saved["shots"] == film["shots"]
    for key in ("image", "video", "voice"):
        assert (folder / saved["shots"][0][key]).is_file()
    # Missing files should never trigger additional generations during assembly.
    (folder / saved["shots"][0]["video"]).unlink()
    assert client.post(f"{base}/assemble", headers=admin).status_code == 400
    client.patch(f"{base}/shots/1", json={"make": False}, headers=admin)
    assert client.post(f"{base}/assemble", headers=admin).status_code == 200
    cut = _film(client, admin, fid)
    assert len(studio["requests"]) == 4
    with zipfile.ZipFile(folder / cut["capcut"]) as z:
        assert len(z.read("edl.csv").decode().splitlines()) == 3


def test_import_local_clip_with_separate_audio(client: TestClient, admin: dict[str, str],
                                               studio: Json, tmp_path: Path) -> None:
    film = _film(client, admin)
    fid = film["id"]
    base = f"/admin/films/{fid}"
    url = f"{base}/shots/2/import"
    folder = studio["films"].dir_of(fid)
    video = tmp_path / "vertical.mp4"
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=s=90x160:r=30:d=15",
                    "-an", str(video)], check=True)
    files = {"video": ("vertical.mp4", video.read_bytes(), "video/mp4")}
    assert client.post(url, headers=admin, files=files, data={"mode": "original"}).status_code == 400
    assert client.post(url, headers=admin, files=files, data={"mode": "clip"}).status_code == 400
    assert client.get(base, headers=admin).json()["shots"] == film["shots"]
    files["audio"] = ("reference.mp4", (folder / film["shots"][0]["video"]).read_bytes(), "video/mp4")
    r = client.post(url, headers=admin, files=files, data={"mode": "file"})
    assert r.status_code == 200, r.text
    imported = r.json()
    shot = imported["shots"][1]
    assert shot["imported_audio"] == "file" and shot["duration"] == 15
    assert shot["pending_merge"] and not shot["spoken"] and not shot["still"]
    assert imported["shots"][0] == film["shots"][0] and imported["shots"][2] == film["shots"][2]
    assert imported["final"] == film["final"] and imported["needs_render"]
    assert (folder / shot["image"]).is_file()
    assert client.post(f"{base}/assemble", headers=admin).status_code == 200
    cut = _film(client, admin, fid)
    assert cut["duration"] > 21 and not cut["shots"][1]["pending_merge"]
    assert len(studio["requests"]) == 3 and studio["films"].tts.said == ["Ngày xưa"]
    with zipfile.ZipFile(folder / cut["capcut"]) as z:
        assert "ambient/original_02.wav" in z.namelist()
