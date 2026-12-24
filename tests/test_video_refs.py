"""Reference videos and audio for video generation: edit / extend modes, the
@Video1 / @Image1 / @Audio1 legend, attachment order and upload waiting."""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.drivers.base import InputImage, VideoRequest
from muse2api.drivers.browser.driver import BrowserDriver
from muse2api.errors import UpstreamQuotaError, UpstreamUnsupportedError
from test_batch import _png_data_url, _wait

CLIP = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
SONG = b"ID3" + b"\x00" * 64


def _data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def _spy_video(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    gateway = client.app.state.services.gateway  # type: ignore[attr-defined]
    seen: list[Any] = []
    real = gateway.generate_video

    async def spy(req: Any) -> Any:
        seen.append(req)
        return await real(req)

    monkeypatch.setattr(gateway, "generate_video", spy)
    return seen


def test_media_prompt_names_every_attachment_and_the_mode():
    p = BrowserDriver._media_prompt("make the sky purple", "video", "16:9", 8,
                                    attachments=["video", "image", "audio"], video_mode="edit")
    assert "@Video1 is attachment 1 (a video); @Image1 is attachment 2 (an image); " \
           "@Audio1 is attachment 3 (an audio clip)" in p
    assert "edit @Video1, do not continue it" in p
    assert "@Audio1 as the soundtrack" in p
    assert "Use only the files attached to this message" in p
    assert "built-in Muse channel" in p
    assert "first frame" not in p

    ext = BrowserDriver._media_prompt("she turns around", "video", None,
                                      attachments=["video"], video_mode="extend")
    assert "continue seamlessly from the end of @Video1" in ext

    plain = BrowserDriver._media_prompt("waves", "video", None, attachments=["video"])
    assert "@Video1 for motion, camera movement and pacing" in plain

    # Pictures only: the old wording stays, unless the prompt names @Image tags.
    two = BrowserDriver._media_prompt("a cup", "video", None, first_frame=True, references=1,
                                      attachments=["image", "image"])
    assert "exact first frame" in two and "Attachments:" not in two
    tagged = BrowserDriver._media_prompt("@Image2 walks into @Image1", "video", None,
                                         references=2, attachments=["image", "image"])
    assert "@Image2 is attachment 2 (an image)" in tagged


def test_video_attachments_put_reference_videos_first():
    frame, pic = InputImage(b"f", "image/png"), InputImage(b"p", "image/jpeg")
    clip, song = InputImage(CLIP, "video/mp4"), InputImage(SONG, "audio/mpeg")
    req = VideoRequest(prompt="x", model="m", first_frame=frame, reference_images=[pic],
                       reference_media=[song, clip], video_mode="extend")
    assert BrowserDriver._video_attachments(req) == [clip, frame, pic, song]
    assert [f.kind for f in BrowserDriver._video_attachments(req)] == ["video", "image", "image", "audio"]


class _FakeSession:
    def __init__(self, counts: list[int]) -> None:
        self.counts = counts
        self.calls: list[str] = []

    async def evaluate(self, expression: str, **_: Any) -> Any:
        if "remove" in expression and "attachment" in expression:
            return self.counts.pop(0) if len(self.counts) > 1 else self.counts[0]
        self.calls.append("inline")
        return {"ok": True}

    async def send(self, method: str, params: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        self.calls.append(method)
        if method == "Runtime.evaluate":
            return {"result": {"objectId": "input-1"}}
        assert method == "DOM.setFileInputFiles"
        assert params and params["objectId"] == "input-1"
        return {}


class _FakeTab:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session


def test_attach_waits_for_each_upload_and_sends_clips_from_disk(settings: Any):
    driver = BrowserDriver(settings)
    session = _FakeSession([0, 0, 1, 1, 2])
    files = [InputImage(CLIP, "video/mp4"), InputImage(b"png", "image/png")]
    asyncio.run(driver._attach(_FakeTab(session), files))  # type: ignore[arg-type]
    assert session.calls == ["Runtime.evaluate", "DOM.setFileInputFiles", "inline"]
    uploads = list((settings.data_dir / "uploads").iterdir())
    assert len(uploads) == 1 and uploads[0].name.endswith("_input_1.mp4")
    assert uploads[0].read_bytes() == CLIP


def test_attach_falls_back_to_a_pause_when_the_page_shows_no_count(settings: Any,
                                                                   monkeypatch: pytest.MonkeyPatch):
    driver = BrowserDriver(settings)
    monkeypatch.setattr(BrowserDriver, "_INLINE_ATTACH_BYTES", 1)  # force the disk path
    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    async def fast_sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    session = _FakeSession([0])
    asyncio.run(driver._attach(_FakeTab(session), [InputImage(b"png!", "image/png")]))  # type: ignore[arg-type]
    assert session.calls == ["Runtime.evaluate", "DOM.setFileInputFiles"]


def test_video_batch_edits_a_reference_clip(client: TestClient, admin: dict[str, str],
                                            monkeypatch: pytest.MonkeyPatch):
    seen = _spy_video(client, monkeypatch)
    r = client.post("/admin/batches", headers=admin, json={
        "kind": "video", "ref_mode": "edit", "aspect": "9:16",
        "refs": [_data_url("video/mp4", CLIP), _png_data_url(), _data_url("audio/mpeg", SONG)],
        "items": [{"prompt": "Turn it into a rainy night", "refs": [0, 1, 2]}]})
    assert r.status_code == 200, r.text
    b = _wait(client, admin, r.json()["id"])
    assert b["status"] == "succeeded", b
    req = seen[0]
    assert req.video_mode == "edit" and req.first_frame is None
    assert [f.kind for f in req.reference_media] == ["video", "audio"]
    assert len(req.reference_images) == 1
    refs = b["items"][0]["refs"]
    assert refs[0].endswith(".mp4") and refs[2].endswith(".mp3")
    served = client.get(f"/v1/batches/{b['id']}/files/{refs[2]}")
    assert served.status_code == 200 and served.headers["content-type"] == "audio/mpeg"


def test_continue_video_adds_an_item_that_extends_the_clip(client: TestClient, admin: dict[str, str],
                                                           monkeypatch: pytest.MonkeyPatch):
    seen = _spy_video(client, monkeypatch)
    r = client.post("/admin/batches", headers=admin, json={
        "kind": "video", "items": [{"prompt": "A woman walks down a street", "filename": "pho.mp4"}]})
    b = _wait(client, admin, r.json()["id"])
    clip = b["items"][0]["images"][0]
    r = client.post(f"/admin/batches/{b['id']}/items/1/continue", headers=admin,
                    json={"name": clip, "prompt": "She turns and smiles", "mode": "extend"})
    assert r.status_code == 200, r.text
    b = _wait(client, admin, b["id"])
    assert b["status"] == "succeeded", b
    new = b["items"][1]
    assert new["n"] == 2 and new["refs"] == [clip] and new["video_mode"] == "extend"
    assert b["names"][new["images"][0]] == "pho_tiep.mp4"
    last = seen[-1]
    assert last.video_mode == "extend" and last.reference_media[0].kind == "video"
    bad = client.post(f"/admin/batches/{b['id']}/items/1/continue", headers=admin,
                      json={"name": "nope.mp4", "prompt": "x"})
    assert bad.status_code == 404


def test_image_batches_take_no_video_references(client: TestClient, admin: dict[str, str]):
    r = client.post("/admin/batches", headers=admin, json={
        "kind": "image", "refs": [_data_url("video/mp4", CLIP)], "items": [{"prompt": "a cup"}]})
    assert r.status_code == 400


def test_video_api_takes_reference_clips_and_our_own_media(client: TestClient, auth: dict[str, str],
                                                           monkeypatch: pytest.MonkeyPatch):
    seen = _spy_video(client, monkeypatch)

    def run(body: dict[str, Any]) -> dict[str, Any]:
        r = client.post("/v1/videos", headers=auth, json=body)
        assert r.status_code == 200, r.text
        for _ in range(200):
            task = client.get(f"/v1/videos/{r.json()['id']}", headers=auth).json()
            if task["status"] in ("succeeded", "failed"):
                return task
            time.sleep(0.02)
        raise AssertionError("video task did not finish")

    first = run({"prompt": "waves at dawn"})
    assert first["status"] == "succeeded", first
    url = first["result"]["url"]  # http://testserver/v1/media/vid_….mp4, a file we made
    task = run({"prompt": "the tide comes in", "videos": [url], "video_mode": "extend",
                "audios": [_data_url("audio/mpeg", SONG)], "reference_images": [_png_data_url()]})
    assert task["status"] == "succeeded", task
    req = seen[-1]
    assert req.video_mode == "extend"
    assert [f.kind for f in req.reference_media] == ["video", "audio"]
    assert len(req.reference_images) == 1

    r = client.post("/v1/videos", headers=auth, json={"prompt": "x", "video_mode": "edit"})
    assert r.status_code == 400
    r = client.post("/v1/videos", headers=auth, json={"prompt": "x", "videos": [_png_data_url()]})
    assert r.status_code == 400


def test_a_finished_video_that_shows_only_its_poster_is_opened(settings: Any):
    """muse.ai loads the clip only when its card is opened: waiting for a <video>
    in the card timed out although the video was done."""
    driver = BrowserDriver(settings)
    replies: list[dict[str, Any]] = [{"ok": False, "err": "player did not load"},
                                     {"ok": True, "src": "blob:clip", "w": 1280, "h": 720}]

    class Session:
        async def evaluate(self, expression: str, **_: Any) -> Any:
            return replies.pop(0) if "data-hatch-video-wrapper" in expression else None

    card = {"tid": "hatch-chat-attachment-presentation-video", "index": 0, "poster": True,
            "kind": "image", "src": "blob:poster"}
    state = {"attachments": [card], "agentCount": 1, "lastText": "Done", "generating": False}
    ctx: dict[str, Any] = {"base_atts": 0, "base_count": 0, "grace": 90.0, "denied": False,
                           "asked": False, "text_done_at": None, "busy": False}
    tab: Any = _FakeTab(Session())  # type: ignore[arg-type]
    assert asyncio.run(driver._step_media(tab, state, "video", ctx)) == ("continue", None)
    outcome, att = asyncio.run(driver._step_media(tab, state, "video", ctx))
    assert outcome == "fresh" and att == {"src": "blob:clip", "kind": "video", "w": 1280, "h": 720}


@pytest.mark.parametrize("reply", [
    "Tính năng tạo video hiện không khả dụng cho tài khoản ở quốc gia/khu vực này.",
    "Video generation isn’t available for this account in its country or region.",
])
def test_a_region_refusal_moves_on_to_another_account(settings: Any, reply: str):
    driver = BrowserDriver(settings)
    ctx: dict[str, Any] = {"base_count": 0, "grace": 90.0, "denied": False, "asked": False,
                           "text_done_at": None}
    state = {"agentCount": 1, "lastText": reply, "generating": False}
    with pytest.raises(UpstreamUnsupportedError, match="cannot generate videos"):
        asyncio.run(driver._settle_text_only(None, state, "video", ctx))  # type: ignore[arg-type]
    assert not driver._account_cannot_make("Here is a video of the coastal region at dawn.")


@pytest.mark.parametrize(("refusal", "error"), [
    ("Anh ơi, em chưa tạo được video này ạ. Hệ thống vừa từ chối vì tính năng sinh video hiện "
     "không khả dụng cho tài khoản ở quốc gia/khu vực này.", UpstreamUnsupportedError),
    ("You've reached your weekly video generation limit.", UpstreamQuotaError),
])
def test_a_refusal_in_an_earlier_bubble_of_the_turn_is_seen(settings: Any, refusal: str,
                                                            error: type[Exception]):
    driver = BrowserDriver(settings)
    question = "Anh muốn em gửi phản hồi cho đội Muse về việc sinh video bị chặn này không ạ?"
    ctx: dict[str, Any] = {"base_count": 1, "grace": 90.0, "denied": False, "asked": False,
                           "text_done_at": None}
    state = {"agentCount": 4, "lastText": question, "generating": False,
             "texts": ["(older turn)", "Em đang tạo video 5 giây cho anh đây ạ.", refusal, question]}
    with pytest.raises(error) as caught:
        asyncio.run(driver._settle_text_only(None, state, "video", ctx))  # type: ignore[arg-type]
    assert type(caught.value) is error
    # The same words in a bubble from before this request say nothing about it.
    old = {**state, "texts": [refusal, "Em đang tạo video.", question], "agentCount": 3}
    assert asyncio.run(driver._settle_text_only(None, old, "video", ctx)) == ("continue", None)  # type: ignore[arg-type]


@pytest.mark.parametrize(("att", "reply", "expected"), [
    # the chat shows a thumbnail; the viewer has the original
    ({"index": 0, "src": "blob:thumb", "w": 498, "h": 280},
     {"ok": True, "src": "blob:full", "w": 2048, "h": 1152}, ("blob:full", 2048, 1)),
    # the viewer fails: the thumbnail is better than nothing
    ({"index": 0, "src": "blob:thumb", "w": 498, "h": 280},
     {"ok": False, "err": "original did not load"}, ("blob:thumb", 498, 1)),
    # already the original, or a link found in the text: nothing to open
    ({"index": 0, "src": "blob:big", "w": 1152, "h": 2048}, None, ("blob:big", 1152, 0)),
    ({"src": "https://cdn/x.png", "w": 0, "h": 0}, None, ("https://cdn/x.png", 0, 0)),
])
def test_the_original_is_taken_instead_of_the_chat_thumbnail(
        settings: Any, att: dict[str, Any], reply: Any, expected: tuple[str, int, int]):
    calls: list[str] = []

    class Session:
        async def evaluate(self, expression: str, **_: Any) -> Any:
            calls.append(expression)
            return reply

    tab: Any = _FakeTab(Session())  # type: ignore[arg-type]
    got = asyncio.run(BrowserDriver(settings)._original_image(tab, att))
    assert (got["src"], got["w"], len(calls)) == expected
