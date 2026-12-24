"""Image batches ("Ảnh hàng loạt"): brief parsing, the run, routes and the zip."""

from __future__ import annotations

import io
import time
import zipfile
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.app import create_app
from muse2api.batch.parse import analysis_prompt, parse_analysis, rule_items
from muse2api.drivers.mock import MockDriver


def test_rule_items_reads_numbered_and_bulleted_lists():
    text = """# Bộ ảnh quán cà phê
1. **Mặt tiền**: Mặt tiền quán cà phê nhỏ ở Hà Nội lúc bình minh
2. Ly cà phê trứng trên bàn gỗ, nắng xiên qua cửa sổ
   có hơi nước bốc lên
- Barista đang pha phin, cận cảnh đôi tay
- ngắn
"""
    items = rule_items(text, 10)
    assert [i.title for i in items] == ["Mặt tiền", "", ""]
    assert items[1].prompt.endswith("có hơi nước bốc lên")  # continuation line joined
    assert len(rule_items(text, 2)) == 2


def test_rule_items_reads_markdown_sections_and_paragraphs():
    sections = "## Ảnh 1\nMột cô gái đi dưới mưa ở Sài Gòn\n\n## Ảnh 2\nChợ nổi Cái Răng buổi sáng sớm"
    assert [(i.title, i.prompt) for i in rule_items(sections, 10)] == [
        ("Ảnh 1", "Một cô gái đi dưới mưa ở Sài Gòn"), ("Ảnh 2", "Chợ nổi Cái Răng buổi sáng sớm")]
    paragraphs = "Con mèo cam ngủ trên bậu cửa sổ\n\nCánh đồng lúa chín vàng lúc hoàng hôn"
    assert len(rule_items(paragraphs, 10)) == 2
    assert len(rule_items("Một ý tưởng duy nhất về biển đêm đầy sao", 10)) == 1


def test_parse_analysis_takes_the_models_json_and_drops_junk():
    answer = """Đây là kế hoạch:
```json
{"title": "Quán Mộc", "style": "warm film look",
 "items": [{"title": "Mặt tiền", "prompt": "A small wooden cafe facade at dawn", "aspect": "16:9"},
           {"title": "x", "prompt": "..."},
           {"prompt": "Latte art heart on a ceramic cup, top view", "aspect": "21:9"},
           "A barista pouring Vietnamese phin coffee, close-up"]}
```"""
    a = parse_analysis(answer, max_items=10)
    assert a.method == "ai" and a.title == "Quán Mộc" and a.style == "warm film look"
    assert [i.aspect for i in a.items] == ["16:9", None, None]  # unknown ratio -> batch default
    assert len(parse_analysis(answer, max_items=1).items) == 1
    with pytest.raises(ValueError):
        parse_analysis('{"items": []}', max_items=5)


def _wait(client: TestClient, admin: dict[str, str], batch_id: str, timeout: float = 60) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        b = client.get(f"/admin/batches/{batch_id}", headers=admin).json()
        if not b["running"] and b["status"] not in ("queued", "running"):
            return b
        time.sleep(0.1)
    pytest.fail("batch still running")


def test_batch_routes_need_the_admin_key(client: TestClient, auth: dict[str, str]):
    assert client.get("/admin/batches").status_code == 401
    assert client.post("/admin/batches/analyze", headers=auth, json={"text": "x"}).status_code == 401
    assert client.get("/v1/batches/batch_0123456789abcdef/files/..%2Fbatch.json").status_code == 404


def test_analyze_falls_back_to_rules_when_the_model_gives_no_json(client: TestClient,
                                                                  admin: dict[str, str]):
    # The mock chat model echoes the prompt back: no JSON with items in it.
    r = client.post("/admin/batches/analyze", headers=admin,
                    json={"text": "1. Con mèo cam ngủ trên bậu cửa sổ\n2. Cánh đồng lúa chín lúc hoàng hôn"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["method"] == "rules" and len(body["items"]) == 2 and body["warnings"]
    r = client.post("/admin/batches/analyze", headers=admin, json={"text": "ab", "use_ai": False})
    assert r.status_code == 400


def test_batch_end_to_end_with_mock_driver(client: TestClient, admin: dict[str, str], settings: Any):
    settings.batch_max_parallel = 2
    r = client.post("/admin/batches", headers=admin, json={
        "title": "Quán Mộc Đà Lạt", "style": "warm film look", "aspect": "1:1", "per_item": 2,
        "source": "brief gốc",
        "items": [{"title": "Mặt tiền", "prompt": "A wooden cafe facade at dawn"},
                  {"title": "Latte", "prompt": "Latte art on a ceramic cup", "aspect": "16:9"},
                  {"prompt": "A barista pouring phin coffee"}]})
    assert r.status_code == 200, r.text
    b = _wait(client, admin, r.json()["id"])
    assert b["status"] == "succeeded", b
    assert b["images"] == 6 and all(len(it["images"]) == 2 for it in b["items"])
    assert b["items"][1]["aspect"] == "16:9"
    name = b["items"][0]["images"][0]
    img = client.get(f"/v1/batches/{b['id']}/files/{name}")
    assert img.status_code == 200 and img.headers["content-type"] == "image/png"

    # one more image for item 2; editing the prompt first
    client.patch(f"/admin/batches/{b['id']}/items/2", headers=admin, json={"prompt": "Latte art, top view"})
    client.post(f"/admin/batches/{b['id']}/items/2/regenerate", headers=admin)
    b = _wait(client, admin, b["id"])
    assert len(b["items"][1]["images"]) == 3 and b["items"][1]["prompt"] == "Latte art, top view"
    # and drop one
    gone = b["items"][1]["images"][0]
    b = client.delete(f"/admin/batches/{b['id']}/items/2/images/{gone}", headers=admin).json()
    assert gone not in b["items"][1]["images"]

    z = client.get(f"/v1/batches/{b['id']}/zip")
    assert z.status_code == 200 and "quan-moc-da-lat.zip" in z.headers["content-disposition"]
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert "prompts.csv" in names and "brief.txt" in names
    assert "001_mat-tien.png" in names and "001_mat-tien_2.png" in names and sum(n.endswith(".png") for n in names) == 6

    assert client.delete(f"/admin/batches/{b['id']}", headers=admin).status_code == 200
    assert client.get(f"/admin/batches/{b['id']}", headers=admin).status_code == 404


def test_image_quota_skips_the_rest_of_the_batch(client: TestClient, admin: dict[str, str],
                                                 monkeypatch: pytest.MonkeyPatch, settings: Any):
    from muse2api.errors import UpstreamQuotaError

    settings.batch_max_parallel = 1
    gateway = client.app.state.services.gateway  # type: ignore[attr-defined]
    calls = 0

    async def no_quota(_req: Any) -> Any:
        nonlocal calls
        calls += 1
        message = "usage limit"
        raise UpstreamQuotaError(message)

    monkeypatch.setattr(gateway, "generate_image", no_quota)
    r = client.post("/admin/batches", headers=admin, json={
        "items": [{"prompt": f"Image number {i} of a quiet beach"} for i in range(4)]})
    b = _wait(client, admin, r.json()["id"])
    assert b["status"] == "failed"
    assert calls == 1
    assert [it["status"] for it in b["items"]] == ["failed", "skipped", "skipped", "skipped"]
    assert b["warnings"]


def test_rule_items_take_the_file_name_the_brief_asks_for():
    text = """1. Logo quán cà phê tối giản màu nâu, đặt tên là logo-main.png
2. Banner trang chủ quán cà phê buổi sáng (tên file: banner_home)
3. **Menu**: Ảnh ly latte trên bàn gỗ, lưu thành `latte 01.jpg`
4. Ảnh mặt tiền quán buổi tối sp_04.webp
5. Ảnh không có tên gì cả nhưng đủ dài
"""
    got = [(i.filename, i.title, i.prompt) for i in rule_items(text, 10)]
    assert got == [
        ("logo-main.png", "", "Logo quán cà phê tối giản màu nâu"),
        ("banner_home", "", "Banner trang chủ quán cà phê buổi sáng"),
        ("latte 01.jpg", "Menu", "Ảnh ly latte trên bàn gỗ"),
        ("sp_04.webp", "", "Ảnh mặt tiền quán buổi tối"),
        ("", "", "Ảnh không có tên gì cả nhưng đủ dài"),
    ]
    heading = rule_items("## hero-section.png\nCô gái cầm ly cà phê bên cửa sổ, nắng sớm", 5)
    assert heading[0].filename == "hero-section.png"


def test_parse_analysis_keeps_the_models_file_names():
    answer = ('{"items": [{"prompt": "A minimal brown coffee logo", "filename": "logo/main?.png"},'
              ' {"prompt": "A morning cafe banner, save as banner_home.jpg"}]}')
    items = parse_analysis(answer, max_items=5).items
    assert items[0].filename == "logo_main_.png"  # only characters no file system takes change
    assert items[1].filename == "banner_home.jpg" and "banner_home" not in items[1].prompt


def test_downloads_use_the_requested_names_and_formats(client: TestClient, admin: dict[str, str]):
    from PIL import Image

    r = client.post("/admin/batches", headers=admin, json={"per_item": 2, "items": [
        {"prompt": "A minimal brown coffee logo", "filename": "logo-main.jpg"},
        {"prompt": "A morning cafe banner", "filename": "Ảnh bìa"},
        {"prompt": "Another logo that asks for the same name", "filename": "logo-main.jpg"},
        {"title": "Không tên", "prompt": "A cup of latte on a table"}]})
    b = _wait(client, admin, r.json()["id"])
    assert b["status"] == "succeeded", b
    names = sorted(b["names"].values())
    assert names == sorted(["logo-main.jpg", "logo-main_2.jpg", "logo-main_3.jpg", "logo-main_2_2.jpg",
                            "Ảnh bìa.png", "Ảnh bìa_2.png",
                            "004_khong-ten.png", "004_khong-ten_2.png"])

    first = b["items"][0]["images"][0]
    d = client.get(f"/v1/batches/{b['id']}/download/{first}")
    assert d.status_code == 200 and d.headers["content-type"] == "image/jpeg"
    assert "filename*=UTF-8''logo-main.jpg" in d.headers["content-disposition"]
    assert Image.open(io.BytesIO(d.content)).format == "JPEG"  # converted from the stored PNG
    cover = b["items"][1]["images"][0]
    d = client.get(f"/v1/batches/{b['id']}/download/{cover}")
    assert "%E1%BA%A2nh%20b%C3%ACa.png" in d.headers["content-disposition"]

    z = zipfile.ZipFile(io.BytesIO(client.get(f"/v1/batches/{b['id']}/zip").content))
    assert sorted(n for n in z.namelist() if not n.endswith((".csv", ".txt"))) == names
    assert Image.open(io.BytesIO(z.read("logo-main.jpg"))).format == "JPEG"

    # renaming an item renames its downloads
    client.patch(f"/admin/batches/{b['id']}/items/4", headers=admin, json={"filename": "latte.webp"})
    b = client.get(f"/admin/batches/{b['id']}", headers=admin).json()
    assert {b["names"][n] for n in b["items"][3]["images"]} == {"latte.webp", "latte_2.webp"}


def _png_data_url(color: tuple[int, int, int] = (200, 30, 30)) -> str:
    import base64

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def test_whole_split_keeps_the_prompt_word_for_word(client: TestClient, admin: dict[str, str]):
    text = "Cận cảnh ly cà phê sữa đá.\n\n- đá tan chậm\n- máy quay đẩy vào. Đặt tên là cafe-sua-da.mp4"
    r = client.post("/admin/batches/analyze", headers=admin,
                    json={"kind": "video", "split": "whole", "use_ai": False, "text": text})
    item = r.json()["items"]
    assert len(item) == 1 and item[0]["filename"] == "cafe-sua-da.mp4"
    assert item[0]["prompt"].startswith("Cận cảnh ly cà phê sữa đá.\n\n- đá tan chậm\n- máy quay đẩy vào.")


def test_video_batch_with_first_frame_and_references(client: TestClient, admin: dict[str, str],
                                                     monkeypatch: pytest.MonkeyPatch):
    gateway = client.app.state.services.gateway  # type: ignore[attr-defined]
    seen: list[Any] = []
    real = gateway.generate_video

    async def spy(req: Any) -> Any:
        seen.append(req)
        return await real(req)

    monkeypatch.setattr(gateway, "generate_video", spy)
    r = client.post("/admin/batches", headers=admin, json={
        "kind": "video", "duration": 8, "ref_mode": "first_frame", "aspect": "16:9",
        "refs": [_png_data_url(), _png_data_url((0, 0, 200))],
        "items": [{"prompt": "The cup slowly rotates", "refs": [0, 1], "filename": "xoay-ly.mp4"},
                  {"prompt": "A plain shot with no picture", "refs": []}]})
    assert r.status_code == 200, r.text
    b = _wait(client, admin, r.json()["id"])
    assert b["status"] == "succeeded", b
    assert b["kind"] == "video" and len(b["items"][0]["refs"]) == 2
    first = next(q for q in seen if q.prompt.startswith("The cup"))
    plain = next(q for q in seen if q.prompt.startswith("A plain"))
    assert first.first_frame is not None and len(first.reference_images) == 1
    assert first.duration == 8 and first.size == "16:9"
    assert plain.first_frame is None and plain.reference_images == []
    names = b["names"]
    assert names[b["items"][0]["images"][0]] == "xoay-ly.mp4"
    assert names[b["items"][1]["images"][0]].endswith(".mp4")
    ref = client.get(f"/v1/batches/{b['id']}/files/{b['items'][0]['refs'][0]}")
    assert ref.status_code == 200 and ref.headers["content-type"] == "image/png"
    listed = client.get("/admin/batches?kind=video", headers=admin).json()["data"]
    assert [x["id"] for x in listed] == [b["id"]]
    assert client.get("/admin/batches?kind=image", headers=admin).json()["data"] == []


def test_bad_reference_images_are_refused(client: TestClient, admin: dict[str, str]):
    r = client.post("/admin/batches", headers=admin, json={
        "kind": "video", "refs": ["data:text/plain;base64,aGVsbG8="], "items": [{"prompt": "x" * 20}]})
    assert r.status_code == 400
    assert client.get("/admin/batches", headers=admin).json()["data"] == []


def test_media_prompt_says_what_the_attachments_are_for():
    from muse2api.drivers.browser.driver import BrowserDriver

    p = BrowserDriver._media_prompt("a cup rotates", "video", "16:9", 5, first_frame=True, references=1)
    assert p.startswith("Generate a video (aspect ratio 16:9, 5 seconds long): a cup rotates")
    assert "first attached image as the exact first frame" in p and "other attached images" in p
    p = BrowserDriver._media_prompt("a cup", "image", "1:1", references=2)
    assert "Use the attached images as reference" in p
    assert "Use only the images attached to this message" in p
    assert "MuseGate" not in p  # the channel grant is for videos only

    plain = BrowserDriver._media_prompt("a cup", "image", None)
    assert plain.startswith("Generate an image: a cup ")
    assert "do not look up earlier images or ask me for a source image" in plain

    video = BrowserDriver._media_prompt("waves", "video", None)
    assert "built-in Muse channel" in video and "do not ask me to confirm" in video


def test_generated_files_are_served_with_no_sniff_and_a_sandbox(client: TestClient, admin: dict[str, str]):
    r = client.post("/admin/batches", headers=admin, json={"items": [{"prompt": "A quiet beach at dawn"}]})
    b = _wait(client, admin, r.json()["id"])
    name = b["items"][0]["images"][0]
    for url in (f"/v1/batches/{b['id']}/files/{name}", f"/v1/batches/{b['id']}/download/{name}",
                f"/v1/batches/{b['id']}/zip"):
        res = client.get(url)
        assert res.status_code == 200
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["content-security-policy"] == "default-src 'none'; sandbox"
    # the dashboard itself must not get the sandbox, or its scripts would stop running
    assert "content-security-policy" not in client.get("/dashboard").headers


def test_media_types_do_not_depend_on_the_os_registry(monkeypatch: pytest.MonkeyPatch):
    import mimetypes

    from muse2api.core.media import MediaStore

    monkeypatch.setattr(mimetypes, "guess_type", lambda *_a, **_k: (None, None))  # a bare Windows registry
    assert MediaStore.mime_of("img_x.webp") == "image/webp"
    assert MediaStore.mime_of("vid_x.mp4") == "video/mp4"
    assert MediaStore.mime_of("x.bin") == "application/octet-stream"


def test_auto_size_leaves_the_size_to_the_prompt(settings: Any, admin: dict[str, str]):
    sizes: list[Any] = []

    class Recorder(MockDriver):
        async def generate_image(self, account: Any, req: Any) -> Any:
            sizes.append((req.prompt, req.size))
            return await super().generate_image(account, req)

    with TestClient(create_app(settings, Recorder(delay=0))) as client:
        r = client.post("/admin/batches", headers=admin, json={"aspect": "auto", "items": [
            {"prompt": "A tea shop poster, 1080x1350 portrait"},
            {"prompt": "A wide shop banner", "aspect": "16:9"}]})
        assert r.status_code == 200, r.text
        b = _wait(client, admin, r.json()["id"])
    assert [i["aspect"] for i in b["items"]] == ["auto", "16:9"]
    assert dict(sizes) == {"A tea shop poster, 1080x1350 portrait": None, "A wide shop banner": "16:9"}


def test_analysis_prompt_with_auto_size_keeps_the_size_in_the_prompt():
    p = analysis_prompt("3 poster 1080x1350", aspect="auto", style="", max_items=5)
    assert "keep it in that prompt exactly" in p
    assert "Default aspect ratio" not in p
    assert '"aspect": "", "filename": ""}]}' in p
    p = analysis_prompt("x", aspect="16:9", style="", max_items=5)
    assert "Default aspect ratio: 16:9" in p
    assert '"aspect": "1:1", "filename": ""}]}' in p
