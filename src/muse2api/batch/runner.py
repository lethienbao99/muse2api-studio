"""BatchMaker: analyse a brief into prompts, then generate the images or videos.

Batches run one at a time; inside a batch several images (see ``_parallel``) are made
at once through the Gateway, which leases accounts and fails over as it does
for API requests. State is saved after every image, so a restart loses nothing
already made and "Chạy tiếp" only makes what is still missing.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import csv
import io
import logging
import re
import shutil
import time
import unicodedata
import uuid
import zipfile
from pathlib import Path
from typing import Any

from ..config import Settings
from ..core.models import resolve_model
from ..drivers.base import ChatRequest, ImageRequest, InputImage, VideoRequest
from ..errors import InvalidRequest, NoAccountAvailable, NotFound, UpstreamQuotaError
from ..film.editor import Ffmpeg, FfmpegError, find_ffmpeg
from ..services.gateway import Gateway
from .models import (
    Analysis,
    AnalyzeRequest,
    Batch,
    BatchOptions,
    BatchStatus,
    Item,
    ItemStatus,
)
from .parse import (
    IMAGE_EXTS,
    VIDEO_EXTS,
    analysis_prompt,
    clean_filename,
    parse_analysis,
    rule_items,
    whole_item,
)
from .swap import SwapRequest, cut_source, save_picture, swap_prompt

log = logging.getLogger(__name__)

BATCH_ID = re.compile(r"^batch_[0-9a-f]{16}$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9_\-]+\.[A-Za-z0-9]+$")
EXT_BY_MIME = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
               "image/gif": ".gif", "video/mp4": ".mp4", "video/webm": ".webm",
               "video/quicktime": ".mov", "audio/x-m4a": ".m4a", "audio/mpeg": ".mp3",
               "audio/wav": ".wav", "audio/mp4": ".m4a", "audio/aac": ".aac",
               "audio/ogg": ".ogg"}
MIME_BY_EXT = {ext: mime for mime, ext in EXT_BY_MIME.items()}
MAX_REF_BYTES = 12 * 1024 * 1024
MAX_MEDIA_REF_BYTES = 40 * 1024 * 1024
"""Cap on a reference video or audio clip."""
WHAT = {"image": "ảnh", "video": "video"}
AUTO_LIMIT = 10
"""Most images made at once when the number follows the accounts: each holds a Chrome tab."""
ACTIVE = (BatchStatus.QUEUED, BatchStatus.RUNNING)


def _short(exc: BaseException) -> str:
    return (str(exc) or exc.__class__.__name__)[:400]


def slug(text: str, limit: int = 40) -> str:
    """ASCII file-name part from a (Vietnamese) title."""
    text = unicodedata.normalize("NFKD", text.replace("đ", "d").replace("Đ", "D"))
    text = text.encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()[:limit] or "anh"


def decode_ref(data_url: str, *, media: bool = False) -> tuple[bytes, str]:
    """A reference file sent by the dashboard as a data URL: an image, or with
    ``media`` also a video (mp4, webm, mov) or audio clip (mp3, wav, m4a, aac, ogg)."""
    header, sep, payload = data_url.strip().partition(",")
    mime = header[5:].split(";")[0].lower() if header.startswith("data:") else ""
    if mime == "audio/x-wav":
        mime = "audio/wav"
    allowed = ("image/", "video/", "audio/") if media else ("image/",)
    if not sep or mime not in EXT_BY_MIME or not mime.startswith(allowed):
        message = ("tệp tham chiếu phải là ảnh (PNG, JPEG, WEBP, GIF), video (MP4, WEBM, MOV) "
                   "hoặc âm thanh (MP3, WAV, M4A, AAC, OGG)" if media
                   else "ảnh tham chiếu phải là ảnh PNG, JPEG, WEBP hoặc GIF")
        raise InvalidRequest(message)
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        message = "ảnh tham chiếu hỏng (base64 không hợp lệ)"
        raise InvalidRequest(message) from exc
    cap = MAX_REF_BYTES if mime.startswith("image/") else MAX_MEDIA_REF_BYTES
    if not data or len(data) > cap:
        message = f"tệp tham chiếu trống hoặc lớn hơn {cap // (1024 * 1024)} MB"
        raise InvalidRequest(message)
    return data, mime


def _split_ext(filename: str, kind: str = "image") -> tuple[str, str]:
    """("banner", ".png") for "banner.png"; a suffix of the other kind stays in the stem."""
    p = Path(filename)
    if p.suffix.lower() in (VIDEO_EXTS if kind == "video" else IMAGE_EXTS):
        return filename[: -len(p.suffix)], p.suffix
    return filename, ""


def _convert(path: Path, ext: str) -> bytes:
    from PIL import Image

    fmt = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}[ext]
    with Image.open(path) as im:
        img = im.convert("RGB") if fmt == "JPEG" and im.mode != "RGB" else im.copy()
    buf = io.BytesIO()
    img.save(buf, fmt, **({"quality": 95} if fmt in ("JPEG", "WEBP") else {}))
    return buf.getvalue()


def _size(it: Item) -> str | None:
    """The aspect ratio to ask for; None when the prompt itself says it."""
    return None if it.aspect == "auto" else it.aspect


class BatchMaker:
    def __init__(self, settings: Settings, gateway: Gateway) -> None:
        self.settings = settings
        self.gateway = gateway
        self.root = settings.batches_dir
        self.batches: dict[str, Batch] = {}
        self._runs: dict[str, asyncio.Task[None]] = {}
        self._queue = asyncio.Lock()
        self._extra: dict[str, set[int]] = {}
        """Items asked for one more image (``regenerate``), per batch."""

    # ---- storage ----

    def dir_of(self, batch_id: str) -> Path:
        if not BATCH_ID.match(batch_id):
            message = "batch not found"
            raise NotFound(message)
        return self.root / batch_id

    def save(self, batch: Batch) -> None:
        batch.updated_at = time.time()
        d = self.root / batch.id
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "batch.json.tmp"
        tmp.write_text(batch.model_dump_json(indent=1), encoding="utf-8")
        tmp.replace(d / "batch.json")

    async def load(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for d in sorted(self.root.iterdir()):
            f = d / "batch.json"
            if not (d.is_dir() and BATCH_ID.match(d.name) and f.is_file()):
                continue
            try:
                batch = Batch.model_validate_json(f.read_text(encoding="utf-8"))
            except ValueError as exc:
                log.warning("skipping unreadable batch %s: %s", d.name, exc)
                continue
            if batch.status in ACTIVE:
                self._interrupt(batch, "Bị gián đoạn do server khởi động lại. Bấm Chạy tiếp.")
            self.batches[batch.id] = batch
        log.info("image batches: loaded %d batch(es)", len(self.batches))

    def _interrupt(self, batch: Batch, message: str) -> None:
        batch.status = BatchStatus.INTERRUPTED
        batch.message = message
        for it in batch.items:
            if it.status == ItemStatus.RUNNING:
                it.status = ItemStatus.PENDING
        self.save(batch)

    async def shutdown(self) -> None:
        runs = list(self._runs.values())
        for task in runs:
            task.cancel()
        for task in runs:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for batch in self.batches.values():
            if batch.status in ACTIVE:
                self._interrupt(batch, "Bị gián đoạn do server dừng. Bấm Chạy tiếp.")

    def get(self, batch_id: str) -> Batch:
        batch = self.batches.get(batch_id)
        if batch is None:
            message = f"batch '{batch_id}' not found"
            raise NotFound(message)
        return batch

    def list(self) -> list[Batch]:
        return sorted(self.batches.values(), key=lambda b: b.created_at, reverse=True)

    def file_path(self, batch_id: str, name: str) -> Path:
        if not SAFE_NAME.match(name):
            message = "file not found"
            raise NotFound(message)
        p = self.dir_of(batch_id) / name
        if not p.is_file():
            message = "file not found"
            raise NotFound(message)
        return p

    # ---- analysis ----

    async def analyze(self, req: AnalyzeRequest) -> Analysis:
        """Prompts for the brief: the chat model's reading, or the brief's own structure."""
        warnings: list[str] = []
        if req.split == "whole":
            item = whole_item(req.text)
            if item is None:
                message = "nội dung trống"
                raise InvalidRequest(message)
            return Analysis(style=req.style, items=[item], method="rules")
        if req.use_ai:
            prompt = analysis_prompt(req.text, aspect=req.aspect, style=req.style,
                                     max_items=req.max_items, kind=req.kind)
            try:
                text = await self.gateway.chat_complete(ChatRequest(
                    prompt=prompt, model=resolve_model(None, "chat").id,
                    timeout=self.settings.chat_timeout,
                    first_token_timeout=self.settings.first_token_timeout))
                result = parse_analysis(text, max_items=req.max_items)
            except ValueError as exc:
                warnings.append(f"AI không trả danh sách hợp lệ ({exc}); tách theo cấu trúc văn bản.")
            except Exception as exc:  # noqa: BLE001 - any upstream failure falls back to the rules
                log.warning("batch analysis via chat failed: %s", exc)
                warnings.append(f"Không gọi được AI để phân tích ({_short(exc)}); tách theo cấu trúc văn bản.")
            else:
                if not result.style:
                    result.style = req.style
                return result
        items = rule_items(req.text, req.max_items)
        if not items:
            message = "không tìm thấy prompt nào trong nội dung"
            raise InvalidRequest(message)
        return Analysis(style=req.style, items=items, method="rules", warnings=warnings)

    # ---- control ----

    def create(self, options: BatchOptions) -> Batch:
        # Validate before anything is saved. Only videos take video or audio references.
        refs = [decode_ref(r, media=options.kind == "video") for r in options.refs]
        first = options.items[0]
        batch = Batch(
            kind=options.kind, duration=options.duration, ref_mode=options.ref_mode,
            title=options.title or first.title or first.prompt[:80],
            style=options.style, per_item=options.per_item, source=options.source,
        )
        (self.root / batch.id).mkdir(parents=True, exist_ok=True)
        ref_names: list[str] = []
        for i, (data, mime) in enumerate(refs):
            name = f"ref{i + 1:02d}_{uuid.uuid4().hex[:6]}{EXT_BY_MIME[mime]}"
            (self.root / batch.id / name).write_bytes(data)
            ref_names.append(name)
        batch.items = [
            Item(n=i + 1, title=d.title, prompt=d.prompt, aspect=d.aspect or options.aspect,
                 filename=clean_filename(d.filename),
                 refs=[ref_names[k] for k in d.refs if 0 <= k < len(ref_names)])
            for i, d in enumerate(options.items)
        ]
        self.batches[batch.id] = batch
        self.save(batch)
        self.start(batch.id)
        return batch

    async def create_swap(self, req: SwapRequest) -> Batch:
        """A one-item batch that puts other characters or another place into a video."""
        req.check()
        try:
            ff = Ffmpeg(find_ffmpeg(self.settings.ffmpeg_path))
        except FfmpegError as exc:
            raise InvalidRequest(str(exc)) from exc
        batch = Batch(kind="video", ref_mode="edit", title=req.title.strip()[:200] or "Thay nhân vật, khung cảnh")
        folder = self.root / batch.id
        folder.mkdir(parents=True)
        try:
            clip = f"ref01_{uuid.uuid4().hex[:6]}.mp4"
            aspect, batch.duration = await cut_source(ff, req.video, folder / clip, req.start, req.seconds)
            pictures = [p for p, _ in req.characters] + ([req.background] if req.background else [])
            refs = [clip]
            for i, picture in enumerate(pictures, 2):
                name = f"ref{i:02d}_{uuid.uuid4().hex[:6]}.jpg"
                await asyncio.to_thread(save_picture, picture, folder / name)
                refs.append(name)
            sound = req.keep_audio and (await ff.probe(folder / clip)).has_audio
            prompt = swap_prompt([who.strip()[:200] for _, who in req.characters],
                                 background=req.background is not None, keep_audio=sound, note=req.note[:2000])
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        batch.items = [Item(n=1, title=batch.title, prompt=prompt, aspect=aspect, refs=refs, video_mode="edit",
                            sound_from=clip if sound else "")]
        self.batches[batch.id] = batch
        self.save(batch)
        return self.start(batch.id)

    async def _with_sound(self, batch: Batch, it: Item, data: bytes, mime: str) -> tuple[bytes, str]:
        """Lay the source clip's own sound under the edited video: the edit keeps its timing,
        and muse.ai may otherwise change or drop the voices."""
        folder = self.root / batch.id
        made, out = (folder / f"tmp_{uuid.uuid4().hex[:8]}.mp4" for _ in range(2))
        try:
            await asyncio.to_thread(made.write_bytes, data)
            await Ffmpeg(find_ffmpeg(self.settings.ffmpeg_path)).lay_sound(made, folder / it.sound_from, out)
            return await asyncio.to_thread(out.read_bytes), "video/mp4"
        except (FfmpegError, OSError) as exc:
            log.warning("batch %s item %d: original sound not added: %s", batch.id, it.n, exc)
            batch.warn(f"Mục {it.n}: không ghép được tiếng gốc, video giữ tiếng do Muse tạo.")
            return data, mime
        finally:
            for p in (made, out):
                p.unlink(missing_ok=True)

    def start(self, batch_id: str, *, only: Item | None = None) -> Batch:
        batch = self.get(batch_id)
        if batch_id in self._runs:
            return batch
        items = [only] if only is not None else batch.items
        for it in items:
            if it.status in (ItemStatus.FAILED, ItemStatus.SKIPPED):
                it.status, it.error = ItemStatus.PENDING, None
        batch.status, batch.error = BatchStatus.QUEUED, None
        batch.message = "Đang chờ lô trước chạy xong…" if self._queue.locked() else "Đang bắt đầu…"
        self.save(batch)
        task = asyncio.create_task(self._run(batch, items), name=f"batch:{batch.id}")
        self._runs[batch.id] = task
        task.add_done_callback(lambda _t, bid=batch.id: self._runs.pop(bid, None))
        return batch

    async def cancel(self, batch_id: str) -> Batch:
        batch = self.get(batch_id)
        task = self._runs.get(batch_id)
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if batch.status in ACTIVE:
            batch.status = BatchStatus.CANCELLED
            batch.message = "Đã dừng."
            for it in batch.items:
                if it.status == ItemStatus.RUNNING:
                    it.status = ItemStatus.PENDING
            self.save(batch)
        return batch

    async def delete(self, batch_id: str) -> None:
        self.get(batch_id)
        await self.cancel(batch_id)
        self.batches.pop(batch_id, None)
        await asyncio.to_thread(shutil.rmtree, self.dir_of(batch_id), True)

    def _idle(self, batch_id: str) -> Batch:
        batch = self.get(batch_id)
        if batch_id in self._runs:
            message = "lô đang chạy; dừng lô trước khi sửa"
            raise InvalidRequest(message)
        return batch

    def update_item(self, batch_id: str, n: int, patch: dict[str, Any]) -> Batch:
        batch = self._idle(batch_id)
        it = self._item(batch, n)
        if (p := patch.get("prompt")) is not None:
            it.prompt = str(p).strip()[:4000] or it.prompt
        if (t := patch.get("title")) is not None:
            it.title = str(t).strip()[:200]
        if (f := patch.get("filename")) is not None:
            it.filename = clean_filename(str(f))
        if a := patch.get("aspect"):
            it.aspect = a
        self.save(batch)
        return batch

    def regenerate(self, batch_id: str, n: int) -> Batch:
        """Make one more image for item ``n`` (the old ones stay)."""
        batch = self._idle(batch_id)
        it = self._item(batch, n)
        it.status, it.error = ItemStatus.PENDING, None
        self._extra[batch.id] = {*self._extra.get(batch.id, set()), n}
        return self.start(batch_id, only=it)

    def continue_video(self, batch_id: str, n: int, name: str, prompt: str,
                       mode: str = "extend") -> Batch:
        """Add an item that edits or continues the generated video ``name`` of item ``n``."""
        batch = self._idle(batch_id)
        if batch.kind != "video":
            message = "chỉ lô video mới quay tiếp hoặc sửa video được"
            raise InvalidRequest(message)
        it = self._item(batch, n)
        if name not in it.images:
            message = "video not found"
            raise NotFound(message)
        if mode not in ("edit", "extend"):
            message = "mode must be edit or extend"
            raise InvalidRequest(message)
        prompt = prompt.strip()[:4000]
        if not prompt:
            message = "nhập mô tả cho đoạn video mới"
            raise InvalidRequest(message)
        stem, ext = _split_ext(it.filename, "video")
        tag = "tiep" if mode == "extend" else "sua"
        new = Item(n=max(i.n for i in batch.items) + 1,
                   title=f"{it.title or it.prompt[:60]} ({'quay tiếp' if mode == 'extend' else 'sửa'})",
                   prompt=prompt, aspect=it.aspect,
                   filename=f"{stem}_{tag}{ext}" if stem else "",
                   refs=[name], video_mode=mode)  # type: ignore[arg-type]
        batch.items.append(new)
        self.save(batch)
        return self.start(batch_id, only=new)

    def remove_image(self, batch_id: str, n: int, name: str) -> Batch:
        batch = self._idle(batch_id)
        it = self._item(batch, n)
        if name in it.images:
            it.images.remove(name)
            with contextlib.suppress(OSError):
                self.file_path(batch_id, name).unlink()
            if not it.images and it.status == ItemStatus.DONE:
                it.status = ItemStatus.PENDING
            self.save(batch)
        return batch

    @staticmethod
    def _item(batch: Batch, n: int) -> Item:
        it = batch.item(n)
        if it is None:
            message = f"item {n} not found"
            raise NotFound(message)
        return it

    # ---- run ----

    async def _run(self, batch: Batch, items: list[Item]) -> None:
        async with self._queue:
            batch.status, batch.message = BatchStatus.RUNNING, "Đang tạo ảnh…"
            self.save(batch)
            try:
                await self._images(batch, items)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("batch %s failed", batch.id)
                batch.status, batch.error = BatchStatus.FAILED, _short(exc)
                batch.message = "Lỗi."
                self.save(batch)
                return
            done = sum(1 for it in batch.items if it.status == ItemStatus.DONE)
            total = len(batch.items)
            batch.status = BatchStatus.SUCCEEDED if done == total else (
                BatchStatus.PARTIAL if done else BatchStatus.FAILED)
            batch.message = f"Xong {done}/{total} mục."
            self.save(batch)

    def _todo(self, batch: Batch, items: list[Item]) -> list[tuple[Item, int]]:
        """(item, how many images to make) for every item still short of images."""
        extra = self._extra.pop(batch.id, set())
        jobs: list[tuple[Item, int]] = []
        for it in items:
            want = batch.per_item - len(it.images)
            if it.n in extra:
                jobs.append((it, max(want, 1)))
            elif want > 0:
                jobs.append((it, want))
            else:
                it.status = ItemStatus.DONE
        return jobs

    def _parallel(self, kind: str, wanted: int) -> tuple[int, int]:
        """(how many to make at once, accounts ready) for ``wanted`` images still to make.

        ``batch_max_parallel`` fixes the number; at 0 it follows the job: one per ready
        account, up to two when there are more images than accounts (a video account
        takes one at a time), never more than there are images or ``AUTO_LIMIT``."""
        pool = self.gateway.pool
        ready = pool.ready_count("video" if kind == "video" else None)
        if self.settings.batch_max_parallel > 0:
            return min(self.settings.batch_max_parallel, max(1, wanted)), ready
        if not pool.all():  # a driver without accounts
            return min(3, max(1, wanted)), 0
        each = 1 if kind == "video" else min(2, pool.max_concurrency)
        # At least one: with no account left the request itself reports why.
        return max(1, min(wanted, ready * each, AUTO_LIMIT)), ready

    async def _generate_somewhere(self, batch: Batch, it: Item) -> tuple[bytes, str]:
        """One image. The gateway stops after a few accounts; when those were only out of
        quota, go on with the accounts that are left."""
        kind = "video" if batch.kind == "video" else None
        for _ in range(len(self.gateway.pool.all())):
            try:
                return await self._generate(batch, it)
            except UpstreamQuotaError:
                if not self.gateway.pool.ready_count(kind):
                    raise
        return await self._generate(batch, it)

    async def _images(self, batch: Batch, items: list[Item]) -> None:
        jobs = self._todo(batch, items)
        what = WHAT[batch.kind]
        total = sum(count for _, count in jobs)
        left = {it.n: count for it, count in jobs}
        errors: dict[int, str] = {}
        out_of_quota: list[str] = []
        gate = asyncio.Condition()
        running = finished = 0

        def note() -> None:
            limit, ready = self._parallel(batch.kind, total - finished)
            using = f" ({limit} {what} cùng lúc, {ready} tài khoản sẵn sàng)" if ready else ""
            batch.message = f"Đã tạo {finished}/{total} {what}{using}…"
            self.save(batch)

        async def make(it: Item) -> None:
            if out_of_quota:
                errors.setdefault(it.n, "")
                return
            it.status, it.error = ItemStatus.RUNNING, None
            self.save(batch)
            try:
                data, mime = await self._generate_somewhere(batch, it)
                it.images.append(self._store(batch, it, data, mime))
            except (UpstreamQuotaError, NoAccountAvailable) as exc:
                out_of_quota.append(f"Hết lượt tạo {what} hoặc không còn tài khoản: {_short(exc)}")
                errors[it.n] = _short(exc)
            except Exception as exc:  # noqa: BLE001 - one bad image must not stop the batch
                log.warning("batch %s item %d failed: %s", batch.id, it.n, exc)
                errors[it.n] = _short(exc)

        def settle(it: Item) -> None:
            """Give the item its final status once all its images were tried."""
            left[it.n] -= 1
            if left[it.n]:
                return
            error = errors.get(it.n)
            if error is None:
                it.status = ItemStatus.DONE
            elif error:
                it.status, it.error = ItemStatus.FAILED, error
            else:
                it.status, it.error = ItemStatus.SKIPPED, out_of_quota[0]

        async def one(it: Item) -> None:
            nonlocal running, finished
            async with gate:
                # Asked again after every image: accounts run out, come back or are added.
                await gate.wait_for(
                    lambda: running < self._parallel(batch.kind, total - finished)[0])
                running += 1
            try:
                await make(it)
            finally:
                async with gate:
                    running -= 1
                    finished += 1
                    gate.notify_all()
            settle(it)
            note()

        note()
        await asyncio.gather(*(one(it) for it, count in jobs for _ in range(count)))
        if out_of_quota:
            batch.warn(out_of_quota[0] + " Các mục còn lại bị bỏ qua; bấm Chạy tiếp khi có lượt.")

    def _prompt(self, batch: Batch, it: Item) -> str:
        return f"{it.prompt.rstrip('. ')}. Style: {batch.style}" if batch.style else it.prompt

    def _ref_images(self, batch: Batch, it: Item) -> list[InputImage]:
        """Load every reference or fail before requesting a different result."""
        out: list[InputImage] = []
        for name in it.refs:
            p = self.root / batch.id / name
            try:
                data = p.read_bytes()
            except FileNotFoundError as exc:
                raise InvalidRequest(f"Thiếu tệp tham chiếu: {name}. Hãy tải lại tệp.") from exc
            out.append(InputImage(data, MIME_BY_EXT.get(p.suffix.lower(), "image/png")))
        return out

    def _video_request(self, batch: Batch, it: Item) -> VideoRequest:
        refs = self._ref_images(batch, it)
        pictures = [r for r in refs if r.kind == "image"]
        media = [r for r in refs if r.kind != "image"]
        has_video = any(r.kind == "video" for r in media)
        mode = it.video_mode or (batch.ref_mode if batch.ref_mode in ("edit", "extend") else None)
        first = (pictures[0] if pictures and batch.ref_mode == "first_frame" and not has_video
                 else None)
        return VideoRequest(prompt=self._prompt(batch, it), model=resolve_model(None, "video").id,
                            size=_size(it), duration=batch.duration, first_frame=first,
                            reference_images=pictures[1:] if first else pictures,
                            reference_media=media,
                            video_mode=mode if has_video else None,  # type: ignore[arg-type]
                            timeout=self.settings.video_timeout)

    async def _generate(self, batch: Batch, it: Item) -> tuple[bytes, str]:
        if batch.kind == "video":
            req = self._video_request(batch, it)
            result = await self.gateway.generate_video(req)
            if len(result.data) < 1024 and not result.mime.startswith("video/"):
                message = "muse.ai did not return a video file"
                raise RuntimeError(message)
            if it.sound_from:
                return await self._with_sound(batch, it, result.data, result.mime)
            return result.data, result.mime
        refs = self._ref_images(batch, it)
        image_req = ImageRequest(prompt=self._prompt(batch, it), model=resolve_model(None, "image").id,
                                 size=_size(it), n=1, reference_images=refs,
                                 timeout=self.settings.image_timeout)
        results = await self.gateway.generate_image(image_req)
        if not results:
            message = "no image returned"
            raise RuntimeError(message)
        return results[0].data, results[0].mime

    def _store(self, batch: Batch, it: Item, data: bytes, mime: str) -> str:
        default = ".mp4" if batch.kind == "video" else ".png"
        ext = EXT_BY_MIME.get(mime.split(";", 1)[0].strip().lower(), default)
        prefix = "vid" if batch.kind == "video" else "img"
        name = f"{prefix}{it.n:03d}_{uuid.uuid4().hex[:6]}{ext}"
        (self.root / batch.id / name).write_bytes(data)
        return name

    # ---- download ----

    def output_names(self, batch: Batch) -> dict[str, str]:
        """Stored image name -> the name it gets on download.

        An item with a ``filename`` gets exactly that name (its extension decides the
        format; without one the image keeps its own). Extra images of the item add
        ``_2``, ``_3``. Items without a name get ``001_title``. Clashes get ``_n``."""
        names: dict[str, str] = {}
        used: set[str] = set()
        for it in batch.items:
            stem, ext = _split_ext(it.filename, batch.kind)
            if not stem:
                stem = f"{it.n:03d}_{slug(it.title or it.prompt)}"
            for k, name in enumerate(it.images):
                base = stem if k == 0 else f"{stem}_{k + 1}"
                suffix = ext or Path(name).suffix
                out, i = base + suffix, 2
                while out.lower() in used:
                    out, i = f"{base}_{i}{suffix}", i + 1
                used.add(out.lower())
                names[name] = out
        return names

    def image_bytes(self, batch_id: str, name: str, target: str) -> bytes:
        """The stored image, converted when ``target``'s extension asks for another format."""
        path = self.file_path(batch_id, name)
        want = Path(target).suffix.lower()
        if (want == path.suffix.lower() or want not in IMAGE_EXTS
                or path.suffix.lower() not in IMAGE_EXTS):
            return path.read_bytes()
        return _convert(path, want)

    def download(self, batch_id: str, name: str) -> tuple[bytes, str]:
        batch = self.get(batch_id)
        out = self.output_names(batch).get(name)
        if out is None:
            message = "file not found"
            raise NotFound(message)
        return self.image_bytes(batch_id, name, out), out

    def build_zip(self, batch_id: str) -> Path:
        """Every image under its output name, plus prompts.csv. Rebuilt on every call."""
        batch = self.get(batch_id)
        d = self.dir_of(batch_id)
        names = self.output_names(batch)
        rows = io.StringIO()
        writer = csv.writer(rows)
        writer.writerow(["n", "file", "title", "aspect", "prompt"])
        tmp = d / "images.zip.tmp"
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
            for it in batch.items:
                for name in it.images:
                    if not (d / name).is_file():
                        continue
                    out = names[name]
                    z.writestr(out, self.image_bytes(batch_id, name, out))
                    writer.writerow([it.n, out, it.title, it.aspect, self._prompt(batch, it)])
            z.writestr("prompts.csv", "\ufeff" + rows.getvalue())
            if batch.source:
                z.writestr("brief.txt", batch.source)
        target = d / "images.zip"
        tmp.replace(target)
        return target

    # ---- views ----

    def summary(self, batch: Batch) -> dict[str, Any]:
        total = len(batch.items)
        done = sum(1 for it in batch.items if it.status == ItemStatus.DONE)
        return {
            "id": batch.id, "kind": batch.kind, "title": batch.title, "status": batch.status.value,
            "running": batch.id in self._runs, "items": total, "done": done,
            "images": sum(len(it.images) for it in batch.items),
            "progress": round(100 * done / total) if total else 0,
            "message": batch.message, "created_at": batch.created_at, "updated_at": batch.updated_at,
            "cover": next((it.images[0] for it in batch.items if it.images), None),
        }

    def detail(self, batch: Batch) -> dict[str, Any]:
        return {**self.summary(batch), **batch.model_dump(mode="json", exclude={"source"}),
                "names": self.output_names(batch),
                "running": batch.id in self._runs, "has_source": bool(batch.source)}
