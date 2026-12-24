"""Film maker: script parsing, timeline math, voice/music choice, and a full
offline run through the API with the mock driver.

The mock driver's chat only echoes the prompt and its "video" is not a
playable file, so the end-to-end run also covers the two fallbacks a live run
can hit: the skeleton script and Ken Burns clips over the keyframes.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.film import editor
from muse2api.film.editor import TimelineShot, find_ffmpeg, layout
from muse2api.film.models import Character, Film, FilmOptions
from muse2api.film.music import MusicLibrary
from muse2api.film.script import apply_script, extract_json, fallback_script
from muse2api.film.tts import Voice, assign_voices

try:
    FFMPEG = find_ffmpeg()
except editor.FfmpegError:
    FFMPEG = ""
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")


def _film(shots: int = 4) -> Film:
    return Film(options=FilmOptions(idea="Bữa cơm cuối cùng", shots=shots))


SCRIPT: dict[str, Any] = {
    "title": "Bữa cơm", "logline": "Một gia đình.", "visual_style": "warm 35mm", "mood": "SAD",
    "characters": [{"id": "c1", "name": "Mai", "gender": "female", "region": "north", "look": "30s"},
                   {"id": "c2", "name": "Bà Lệ", "gender": "female", "region": "south", "look": "70s"}],
    "scenes": [{"id": "s1", "title": "Phòng ăn", "location": "dining room"},
               {"id": "s9", "title": "Never used", "location": "nowhere"}],
    "shots": [
        {"scene": "s1", "shot_type": "wide", "duration": 30, "characters": ["c1", "zz"],
         "image_prompt": "wide dining room", "dialogue": {"speaker": "c1", "text": "Mẹ ơi"},
         "transition": "dissolve"},
        {"scene": "nope", "image_prompt": "close-up of hands", "duration": "x",
         "dialogue": {"speaker": "ghost", "text": "Ngày xưa…"}, "transition": "wipe"},
        {"scene": "s1", "image_prompt": "..."},
        {"scene": "s1", "image_prompt": "insert on the envelope", "dialogue": None},
    ],
}


# ---- script parsing ----

def test_extract_json_from_fence_prose_and_trailing_commas():
    assert extract_json('Sure!\n```json\n{"a": 1}\n```\nEnjoy') == {"a": 1}
    assert extract_json('Here it is: {"a": [1, 2,], } thanks') == {"a": [1, 2]}
    with pytest.raises(ValueError, match="JSON"):
        extract_json("no json here")


def test_apply_script_normalises_what_the_model_returns():
    film = _film(shots=10)
    apply_script(film, SCRIPT)
    assert film.mood == "sad"
    assert [s.n for s in film.shots] == [1, 2, 3]  # the "..." placeholder is dropped
    first, second, third = film.shots
    assert first.duration == 8.0  # clamped
    assert first.characters == ["c1"]  # unknown id dropped
    assert first.transition == "dissolve"
    assert second.scene_id == "s1"  # unknown scene -> previous shot's
    assert second.duration == 4.0
    assert second.transition == "soft"
    assert second.dialogue is not None and second.dialogue.speaker == "narrator"
    assert third.dialogue is None
    assert [s.id for s in film.scenes] == ["s1"]  # unused scene costs no image


def test_apply_script_respects_the_requested_shot_count():
    film = _film(shots=3)
    data = dict(SCRIPT, shots=[{"scene": "s1", "image_prompt": f"shot {i}"} for i in range(9)])
    apply_script(film, data)
    assert len(film.shots) == 3


def test_apply_script_without_shots_raises():
    with pytest.raises(ValueError, match="no shots"):
        apply_script(_film(), {"title": "x"})


def test_fallback_script_is_three_acts_with_fades_between_them():
    film = _film(shots=7)
    fallback_script(film)
    assert len(film.shots) == 7
    assert film.script_fallback
    acts = [s.scene_id for s in film.shots]
    assert acts[0] == "s1" and acts[-1] == "s3"
    for a, b in zip(film.shots, film.shots[1:], strict=False):
        assert a.transition == ("fadeblack" if a.scene_id != b.scene_id else "soft")


# ---- timeline, voices, music ----

def test_layout_overlaps_transitions():
    shots = [TimelineShot(Path("a.mp4"), 4.0, "dissolve"), TimelineShot(Path("b.mp4"), 3.0, "cut"),
             TimelineShot(Path("c.mp4"), 5.0)]
    placements, overlaps, total = layout(shots)
    assert overlaps[0] == pytest.approx(0.8)
    assert overlaps[1] == 0  # a cut does not overlap
    assert placements[1].start == pytest.approx(3.2)
    assert total == pytest.approx(4 + 3 + 5 - 0.8)


def _video_frames(path: Path) -> int:
    out = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path), "-map", "0:v", "-f", "null", "-"],
                         capture_output=True, text=True, check=False).stderr
    line = [x for x in out.splitlines() if "frame=" in x][-1]
    return int(line.split("frame=")[1].split()[0])


@needs_ffmpeg
def test_assemble_keeps_every_frame_across_cuts_and_fades(tmp_path: Path):
    """Regression: a cut used to be a one-frame xfade, which broke the timestamps
    and ended the picture after the first shot while the sound ran on."""
    for i, color in enumerate(("red", "green", "blue", "white"), 1):
        subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"color=c={color}:s=90x160:r=24:d=3", "-pix_fmt", "yuv420p",
                        str(tmp_path / f"cut_{i:02d}.mp4")], check=True)
    shots = [TimelineShot(tmp_path / "cut_01.mp4", 3.0, "cut"),
             TimelineShot(tmp_path / "cut_02.mp4", 3.0, "dissolve"),
             TimelineShot(tmp_path / "cut_03.mp4", 3.0, "soft"),
             TimelineShot(tmp_path / "cut_04.mp4", 3.0, "fadeblack")]
    ff = editor.Ffmpeg(FFMPEG)
    total = asyncio.run(editor.assemble(ff, tmp_path, shots, (90, 160), "out.mp4", subtitles=False))
    assert total == pytest.approx(12 - 0.8 - 0.4)
    assert abs(_video_frames(tmp_path / "out.mp4") - round(total * editor.FPS)) <= 2


@needs_ffmpeg
def test_a_short_clip_is_slowed_instead_of_freezing(tmp_path: Path):
    src, dst = tmp_path / "src.mp4", tmp_path / "dst.mp4"
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=90x160:r=24:d=2", "-pix_fmt", "yuv420p", str(src)], check=True)
    asyncio.run(editor.Ffmpeg(FFMPEG).normalize(src, dst, (90, 160), 2.4))
    assert abs(_video_frames(dst) - round(2.4 * editor.FPS)) <= 1
    out = subprocess.run([FFMPEG, "-hide_banner", "-i", str(dst), "-vf", "freezedetect=n=0.0005:d=0.25",
                          "-f", "null", "-"], capture_output=True, text=True, check=False).stderr
    assert "freeze_start" not in out


@needs_ffmpeg
def test_clip_sound_is_kept_under_the_voices(tmp_path: Path):
    def make(name: str, *args: str) -> Path:
        subprocess.run([FFMPEG, "-y", "-loglevel", "error", *args, str(tmp_path / name)], check=True)
        return tmp_path / name

    def level(start: float, length: float, band: int) -> float:
        out = subprocess.run([FFMPEG, "-hide_banner", "-ss", str(start), "-t", str(length), "-i",
                              str(tmp_path / "out.mp4"), "-vn", "-af",
                              f"bandpass=f={band}:width_type=h:w=60,volumedetect", "-f", "null", "-"],
                             capture_output=True, text=True, check=True).stderr
        return float(out.split("mean_volume:")[1].split()[0])

    color = ["-f", "lavfi", "-i", "color=c=red:s=90x160:r=24:d=3"]
    src = make("src.mp4", *color, "-f", "lavfi", "-i", "sine=frequency=500:duration=3", "-pix_fmt", "yuv420p")
    mute = make("mute.mp4", *color, "-pix_fmt", "yuv420p")
    voice = make("voice.wav", "-f", "lavfi", "-i", "sine=frequency=2000:duration=1", "-af", "volume=6")
    ff = editor.Ffmpeg(FFMPEG)
    sound = tmp_path / "ambient_01.wav"
    assert asyncio.run(ff.extract_sound(src, sound, 3.6))  # stretched with the slowed picture
    assert asyncio.run(ff.probe(sound)).duration == pytest.approx(3.6, abs=0.05)
    assert not asyncio.run(ff.extract_sound(mute, tmp_path / "none.wav", 3))

    shots = [TimelineShot(mute, 3.0, "cut"),
             TimelineShot(mute, 3.0, lines=[editor.TimelineLine("a", 1.0, 1.0, voice)], ambient=sound)]
    asyncio.run(editor.assemble(ff, tmp_path, shots, (90, 160), "out.mp4", subtitles=False))
    assert level(0.5, 2, 500) < -60  # the first shot has no sound of its own
    alone, under = level(3.3, 0.5, 500), level(4.3, 0.6, 500)
    assert alone > -40 and under < alone - 2
    assert level(4.3, 0.6, 2000) > -30


def test_captions_are_short_and_break_at_punctuation(tmp_path: Path):
    text = "Hoàng hôn xuống, chú mèo cam nhỏ vẫn chưa tìm thấy đường về."
    parts = editor.captions([(1.0, 5.0, text)], 46)
    assert [x for _, _, x in parts] == ["Hoàng hôn xuống,", "chú mèo cam nhỏ vẫn chưa tìm thấy đường về."]
    assert parts[0][0] == 1.0 and parts[-1][1] == pytest.approx(5.0) and parts[0][1] == parts[1][0]
    editor.write_ass(tmp_path / "x.ass", [(0.35, 3, "Về nhà với bà nhé, ngoài này lạnh lắm.")], (1080, 1920))
    ass = (tmp_path / "x.ass").read_text(encoding="utf-8")
    assert r"Về nhà với bà nhé,\Nngoài này lạnh lắm." in ass
    assert (editor.FONTS_DIR / "BeVietnamPro-SemiBold.ttf").is_file()


def test_assign_voices_matches_gender_and_accent_without_repeats():
    voices = [Voice("Nam Bắc", "male", "north", "tu_nhien", 1, ""),
              Voice("Nữ Bắc", "female", "north", "tu_nhien", 2, ""),
              Voice("Nữ Nam", "female", "south", "tu_nhien", 3, ""),
              Voice("Nữ Bắc 2", "female", "north", "tin_tuc", 4, "")]
    chars = [Character(id="c1", name="Mai", gender="female", region="north"),
             Character(id="c2", name="Lệ", gender="female", region="south"),
             Character(id="c3", name="Hà", gender="female", region="north"),
             Character(id="c4", name="An", gender="male", region="north", voice="Nữ Nam")]
    assign_voices(chars, voices, narrator="Nam Bắc")
    # c1 gets the best northern female voice; c2's southern voice is already c4's, so
    # a free voice wins over the accent; c3 has no free female voice left and shares.
    assert [c.voice for c in chars] == ["Nữ Bắc", "Nữ Bắc 2", "Nữ Bắc", "Nữ Nam"]
    assert "Nam Bắc" not in [c.voice for c in chars]  # the narrator keeps its own voice


def test_music_pick_prefers_matching_mood(tmp_path: Path):
    for name in ("happy_ukulele.mp3", "track_02.mp3", "notes.txt"):
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "track_02.txt").write_text("buồn, piano, sâu lắng", encoding="utf-8")
    lib = MusicLibrary(tmp_path)
    assert [t.name for t in lib.tracks()] == ["happy_ukulele.mp3", "track_02.mp3"]
    assert lib.pick("sad", "film_1").name == "track_02.mp3"  # type: ignore[union-attr]
    assert lib.pick("happy", "film_1").name == "happy_ukulele.mp3"  # type: ignore[union-attr]
    assert MusicLibrary(tmp_path / "missing").pick("sad", "x") is None


# ---- API ----

def test_film_routes_need_the_admin_key(client: TestClient, auth: dict[str, str]):
    assert client.get("/admin/films").status_code == 401
    assert client.get("/admin/films", headers=auth).status_code == 401


def test_film_file_route_rejects_bad_names(client: TestClient):
    assert client.get("/v1/films/film_0123456789abcdef/files/..%2Ffilm.json").status_code == 404
    assert client.get("/v1/films/../files/film.json").status_code == 404
    assert client.get("/v1/films/film_0123456789abcdef/files/nope.png").status_code == 404


class FakeTts:
    """Writes a short tone instead of loading the real VieNeu model."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def available(self) -> bool:
        return True

    async def voices(self) -> list[Voice]:
        return [Voice("Thiện Minh", "male", "north", "doc_truyen", 3, ""),
                Voice("Ngọc Huyền", "female", "north", "tu_nhien", 8, "")]

    async def synth(self, text: str, voice: str, out: Path) -> float:
        self.calls.append((text, voice))
        await asyncio.to_thread(subprocess.run, [FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi",
                                                 "-i", "sine=frequency=440:duration=1.2", str(out)],
                                check=True)
        return 1.2


def _wait(client: TestClient, admin: dict[str, str], film_id: str, timeout: float = 120) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        film = client.get(f"/admin/films/{film_id}", headers=admin).json()
        if not film["running"] and film["status"] not in ("queued", "running"):
            return film
        time.sleep(0.2)
    pytest.fail(f"film still running: {film['message']}")


@needs_ffmpeg
def test_film_end_to_end_with_mock_driver(client: TestClient, admin: dict[str, str],
                                          monkeypatch: pytest.MonkeyPatch, settings: Any):
    monkeypatch.setattr(editor, "SIZES", {"9:16": (180, 320), "16:9": (320, 180), "1:1": (240, 240)})
    films = client.app.state.services.films  # type: ignore[attr-defined]
    tts = FakeTts()
    films.tts = tts
    settings.music_root.mkdir(parents=True, exist_ok=True)
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=220:duration=3", str(settings.music_root / "calm_pad.mp3")],
                   check=True)

    r = client.post("/admin/films", headers=admin,
                    json={"idea": "Một lá thư chưa gửi", "shots": 3, "aspect": "9:16"})
    assert r.status_code == 200, r.text
    film = _wait(client, admin, r.json()["id"])
    assert film["status"] == "succeeded", film["message"]
    assert film["script_fallback"]  # the mock only echoes the prompt
    assert len(film["shots"]) == 3
    assert all(s["image"] and s["video_fallback"] for s in film["shots"])  # mock video is unplayable
    assert tts.calls == [("Một lá thư chưa gửi", "Thiện Minh")]  # narrator line of shot 1
    assert film["music_track"] == "calm_pad.mp3"
    assert film["duration"] > 9

    final = client.get(f"/v1/films/{film['id']}/files/{film['final']}")
    assert final.status_code == 200
    assert final.headers["content-type"] == "video/mp4"
    path = films.dir_of(film["id"]) / film["final"]
    out = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True, text=True,
                         check=False).stderr
    assert "Video: h264" in out and "Audio: aac" in out
    assert abs(_video_frames(path) - round(film["duration"] * editor.FPS)) <= 2  # picture as long as sound

    bundle = client.get(f"/v1/films/{film['id']}/files/{film['capcut']}")
    assert bundle.headers["content-disposition"].startswith("attachment")
    with zipfile.ZipFile(films.dir_of(film["id"]) / film["capcut"]) as z:
        names = set(z.namelist())
    assert {"README.txt", "edl.csv", "subtitles.srt", "clips/cut_01.mp4", "music.mp3"} <= names
    assert any(n.startswith("voice/voice_01_") for n in names)

    # Editing a line drops its old voice and asks for a re-render.
    r = client.patch(f"/admin/films/{film['id']}/shots/1", headers=admin,
                     json={"dialogue": "Con xin lỗi mẹ."})
    assert r.json()["needs_render"] and r.json()["shots"][0]["voice"] is None
    client.post(f"/admin/films/{film['id']}/render", headers=admin)
    again = _wait(client, admin, film["id"])
    assert again["status"] == "succeeded"
    assert again["final"] != film["final"] and not again["needs_render"]
    assert tts.calls[-1] == ("Con xin lỗi mẹ.", "Thiện Minh")
    assert not (films.dir_of(film["id"]) / film["final"]).exists()  # old cut removed

    listed = client.get("/admin/films", headers=admin).json()["data"]
    assert [f["id"] for f in listed] == [film["id"]]
    assert client.delete(f"/admin/films/{film['id']}", headers=admin).json()["deleted"]
    assert not films.dir_of(film["id"]).exists()


@needs_ffmpeg
def test_video_quota_stops_asking_for_more_videos(client: TestClient, admin: dict[str, str],
                                                   monkeypatch: pytest.MonkeyPatch, settings: Any):
    from muse2api.errors import UpstreamQuotaError

    monkeypatch.setattr(editor, "SIZES", {"9:16": (180, 320), "16:9": (320, 180), "1:1": (240, 240)})
    settings.film_max_parallel = 1
    gateway = client.app.state.services.gateway  # type: ignore[attr-defined]
    calls = 0

    async def no_quota(_req: Any) -> Any:
        nonlocal calls
        calls += 1
        message = "weekly video generation limit"
        raise UpstreamQuotaError(message)

    monkeypatch.setattr(gateway, "generate_video", no_quota)
    r = client.post("/admin/films", headers=admin,
                    json={"idea": "Hết lượt video", "shots": 4, "voice_mode": "none", "music": "none"})
    film = _wait(client, admin, r.json()["id"])
    assert film["status"] == "succeeded", film["message"]
    assert calls == 1  # the other three shots did not ask again
    assert all(s["video_fallback"] for s in film["shots"])
    assert any("hết lượt tạo video" in w.lower() for w in film["warnings"])


def test_interrupted_films_are_marked_on_load(settings: Any):
    from muse2api.film.pipeline import FilmMaker

    film = _film()
    film.status = film.status.RUNNING  # type: ignore[assignment]
    d = settings.films_dir / film.id
    d.mkdir(parents=True)
    (d / "film.json").write_text(film.model_dump_json(), encoding="utf-8")
    maker = FilmMaker(settings, gateway=None)  # type: ignore[arg-type]
    asyncio.run(maker.load())
    assert maker.get(film.id).status.value == "interrupted"
