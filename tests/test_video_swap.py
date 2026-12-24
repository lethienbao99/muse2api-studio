"""Putting other characters and another place into an existing video."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.batch.swap import nearest_aspect, swap_prompt
from muse2api.drivers.base import MediaResult
from muse2api.errors import UpstreamRefused
from muse2api.film.editor import Ffmpeg, FfmpegError, find_ffmpeg
from test_batch import _wait

Image = pytest.importorskip("PIL.Image")
try:
    FFMPEG = find_ffmpeg()
except FfmpegError:
    FFMPEG = ""
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")


def _movie(path: Path, size: str, seconds: float, *, sound: bool = True) -> bytes:
    audio = ["-f", "lavfi", "-i", "sine=frequency=440"] if sound else []
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=s={size}:r=30", *audio,
                    "-t", str(seconds), "-pix_fmt", "yuv420p", str(path)], check=True)
    return path.read_bytes()


def _picture(size: tuple[int, int] = (40, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, (200, 30, 30, 128)).save(buf, "PNG")
    return buf.getvalue()


def test_prompt_numbers_the_pictures_and_says_what_stays():
    p = swap_prompt(["", "the man in red"], background=True, keep_audio=True, note="at dusk.")
    assert p.startswith("Edit @Video1.")
    assert "the main person in @Video1 with the character from @Image1" in p
    assert "(the man in red) with the character from @Image2" in p
    assert "setting with the place in @Image3" in p and "and the setting" not in p
    assert "camera movement" in p and "Also: at dusk." in p and "Keep the audio from @Video1 unchanged." in p
    place = swap_prompt([], background=True, keep_audio=False)
    assert "@Image1" in place and "character from" not in place and "audio" not in place
    assert "and the setting" in swap_prompt([""], background=False, keep_audio=False)


@pytest.mark.parametrize(("size", "aspect"), [((1920, 1080), "16:9"), ((1080, 2340), "9:16"), ((800, 780), "1:1"),
                                              ((640, 480), "4:3"), ((2560, 1080), "16:9")])
def test_nearest_aspect(size: tuple[int, int], aspect: str):
    assert nearest_aspect(*size) == aspect


@needs_ffmpeg
def test_swap_cuts_the_clip_and_puts_its_sound_back(client: TestClient, admin: dict[str, str], tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch):
    gateway = client.app.state.services.gateway  # type: ignore[attr-defined]
    seen: list[Any] = []
    silent = _movie(tmp_path / "made.mp4", "90x160", 5, sound=False)

    async def video(req: Any) -> MediaResult:
        seen.append(req)
        return MediaResult(data=silent, mime="video/mp4", kind="video")

    monkeypatch.setattr(gateway, "generate_video", video)
    source = _movie(tmp_path / "source.mov", "180x320", 9)
    r = client.post("/admin/batches/swap", headers=admin,
                    files={"video": ("a.mov", source, "video/quicktime"), "character1": ("c.png", _picture(), "image/png"),
                           "background": ("b.png", _picture((3000, 1500)), "image/png")},
                    data={"start": "2", "seconds": "5", "note": "trời mưa"})
    assert r.status_code == 200, r.text
    b = _wait(client, admin, r.json()["id"])
    assert b["status"] == "succeeded" and not b["warnings"], b

    req = seen[0]
    assert req.video_mode == "edit" and req.duration == 5 and req.size == "9:16" and req.first_frame is None
    assert "@Image2" in req.prompt and "trời mưa" in req.prompt
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(req.reference_media[0].data)
    info = Ffmpeg(FFMPEG)._probe(clip)
    assert info.duration == pytest.approx(5, abs=0.1) and info.has_audio
    log = subprocess.run([FFMPEG, "-hide_banner", "-i", str(clip)], capture_output=True, text=True, check=False).stderr
    assert "720x1280" in log and "24 fps" in log
    assert [max(Image.open(io.BytesIO(i.data)).size) for i in req.reference_images] == [60, 2048]

    # The edit came back silent: the clip's own sound is laid under it.
    out = tmp_path / "out.mp4"
    out.write_bytes(client.get(f"/v1/batches/{b['id']}/files/{b['items'][0]['images'][0]}").content)
    info = Ffmpeg(FFMPEG)._probe(out)
    assert info.has_audio and info.duration == pytest.approx(5, abs=0.15)
    folder = client.app.state.services.batches.dir_of(b["id"])  # type: ignore[attr-defined]
    assert not list(folder.glob("tmp_*")) and not (folder / "frame.jpg").exists()


@needs_ffmpeg
def test_swap_rejects_bad_input_and_reports_a_refusal(client: TestClient, admin: dict[str, str], tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch):
    movie = ("a.mp4", _movie(tmp_path / "a.mp4", "160x90", 4, sound=False), "video/mp4")
    face = ("c.png", _picture(), "image/png")

    def post(files: dict[str, Any], **data: str) -> Any:
        return client.post("/admin/batches/swap", headers=admin, files=files, data=data)

    assert client.post("/admin/batches/swap", files={"video": movie}).status_code == 401
    for r in (post({"video": movie}), post({"video": movie, "character1": face}, start="2"),
              post({"video": ("a.mp4", b"not a video", "video/mp4"), "character1": face}),
              post({"video": ("a.mp4", b"#EXTM3U\nhttp://127.0.0.1/x.ts", "video/mp4"), "character1": face}),
              post({"video": movie, "character1": ("c.png", b"nope", "image/png")})):
        assert r.status_code == 400, r.text
    batches = client.app.state.services.batches  # type: ignore[attr-defined]
    assert not batches.batches and not [d for d in batches.root.iterdir() if d.is_dir()]

    async def refuse(_: Any) -> Any:
        raise UpstreamRefused("cannot edit this person")

    monkeypatch.setattr(client.app.state.services.gateway, "generate_video", refuse)  # type: ignore[attr-defined]
    r = post({"video": movie, "character1": face})
    b = _wait(client, admin, r.json()["id"])
    assert b["status"] == "failed" and "cannot edit" in b["items"][0]["error"]
    assert b["items"][0]["sound_from"] == ""
