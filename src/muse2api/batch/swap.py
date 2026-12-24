"""Put other characters and another place into an existing video.

muse.ai edits a clip that is attached with pictures (``@Video1``, ``@Image1``…). The clip
is first cut to the part wanted and converted to what the video model takes: 24 fps, one of
its 720p sizes, at least four seconds. The instructions follow the order its editing guide
recommends: source, change, details to keep, sound.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..errors import InvalidRequest
from ..film.editor import Ffmpeg, FfmpegError
from .models import Aspect

MIN_SECONDS, MAX_SECONDS = 4, 30
MAX_PICTURES = 3
"""muse.ai takes four attachments, one of them being the video."""
SIZES: dict[Aspect, tuple[int, int]] = {
    "16:9": (1280, 720), "9:16": (720, 1280), "1:1": (720, 720), "4:3": (960, 720), "3:4": (720, 960)}
MAX_SIDE = 2048
"""Large pictures can make a video request fail, and add nothing to a 720p video."""


@dataclass
class SwapRequest:
    video: Path
    characters: list[tuple[Path, str]] = field(default_factory=list[tuple[Path, str]])
    """Picture of each new character and who in the video they replace ("" for the main person)."""
    background: Path | None = None
    note: str = ""
    start: float = 0.0
    seconds: int = 8
    keep_audio: bool = True
    title: str = ""

    def check(self) -> None:
        pictures = len(self.characters) + (self.background is not None)
        if not pictures:
            message = "Chọn ít nhất một ảnh nhân vật hoặc ảnh khung cảnh."
            raise InvalidRequest(message)
        if pictures > MAX_PICTURES:
            message = f"Tối đa {MAX_PICTURES} ảnh, tính cả ảnh khung cảnh."
            raise InvalidRequest(message)


def nearest_aspect(width: int, height: int) -> Aspect:
    ratio = width / height
    return min(SIZES, key=lambda a: max(ratio * SIZES[a][1] / SIZES[a][0], SIZES[a][0] / SIZES[a][1] / ratio))


def swap_prompt(who: list[str], *, background: bool, keep_audio: bool, note: str = "") -> str:
    """``who`` has one entry per character picture; the background is the picture after them."""
    parts = ["Edit @Video1."]
    for i, person in enumerate(who, 1):
        target = f"this person in @Video1 ({person})" if person else "the main person in @Video1"
        parts.append(f"Replace {target} with the character from @Image{i} for the whole clip: the same face, "
                     f"hair, build, clothes and accessories as in @Image{i}, from every angle and in every shot. "
                     "Nothing of the original person's look remains.")
    if background:
        parts.append(f"Replace the setting with the place in @Image{len(who) + 1}, in every shot. The people stand "
                     "in it naturally: matching perspective, scale, light and shadows.")
    keep = "the movements, gestures, facial expressions and lip movement, positions in the frame, camera movement, cuts and timing"
    parts.append(f"Keep from @Video1: {keep}{'' if background else ', and the setting'}"
                 f"{', and everyone who is not replaced' if who else ', and the people with their clothes'}.")
    if note.strip():
        parts.append(f"Also: {note.strip().rstrip('.')}.")
    if keep_audio:
        parts.append("Keep the audio from @Video1 unchanged.")
    parts.append("No subtitles, captions or watermarks.")
    return " ".join(parts)


def save_picture(src: Path, dst: Path) -> None:
    """Check an uploaded picture and store it as a JPEG of a sensible size."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(src, formats=("PNG", "JPEG", "WEBP", "GIF")) as im:
            picture = ImageOps.exif_transpose(im).convert("RGBA")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        message = "Không đọc được ảnh. Dùng ảnh PNG, JPEG, WEBP hoặc GIF."
        raise InvalidRequest(message) from exc
    picture.thumbnail((MAX_SIDE, MAX_SIDE))
    flat = Image.new("RGB", picture.size, "white")
    flat.paste(picture, mask=picture.getchannel("A"))
    flat.save(dst, "JPEG", quality=94)


async def cut_source(ff: Ffmpeg, src: Path, dst: Path, start: float, seconds: int) -> tuple[Aspect, int]:
    """Cut and convert the video. Returns its aspect ratio and whole seconds."""
    from PIL import Image

    frame = dst.with_name("frame.jpg")
    try:
        have = (await ff.probe_upload(src)).duration
        left = have - start
        if left < MIN_SECONDS - 0.5:
            message = (f"Đoạn video quá ngắn: từ giây {start:g} chỉ còn {max(0.0, left):.1f} giây, "
                       f"cần ít nhất {MIN_SECONDS} giây.")
            raise InvalidRequest(message)
        seconds = max(MIN_SECONDS, min(MAX_SECONDS, seconds, round(left)))
        await ff.upload_frame(src, frame)
        with Image.open(frame) as im:
            aspect = nearest_aspect(*im.size)
        await ff.cut_upload(src, dst, SIZES[aspect], start, seconds)
    except FfmpegError as exc:
        message = "Không đọc được video. Dùng tệp MP4, MOV hoặc WEBM."
        raise InvalidRequest(message) from exc
    finally:
        frame.unlink(missing_ok=True)
    return aspect, seconds
