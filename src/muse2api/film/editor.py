"""Cut the film together with ffmpeg.

Every shot is first normalised to one clip format (same size, 24 fps, H.264,
no audio, exact duration; its own sound goes to a separate file): a generated video is scaled/cropped and, when too
short, slowed a little before its last frame is held, a shot without a usable video becomes a slow Ken Burns
move over its keyframe. The clips are then joined with ``xfade`` (hard
cuts are concatenated), faded in from and out to black, subtitled with an
ASS file, and laid over a soundtrack of the dialogue placed at each shot's
start, the clips' own sound (waves, rain, steps) kept low underneath, and
background music; both duck under the voices.

ffmpeg runs in a worker thread (``subprocess.run``) so the server's event loop,
whatever its type on Windows, never has to support subprocesses.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

FPS = 24
"""What muse.ai delivers. Any other rate repeats frames, which shows as a stutter."""
MAX_SLOWDOWN = 1.25
"""How far a short clip may be slowed so that it does not freeze before the join."""
SIZES = {"9:16": (1080, 1920), "16:9": (1920, 1080), "1:1": (1080, 1080)}
TRANSITION_SECONDS = {"cut": 0.0, "soft": 0.4, "dissolve": 0.8, "fadeblack": 1.0}
# xfade's own "dissolve" is a grainy pixel pattern; "fade" is the smooth cross-dissolve.
XFADE_KIND = {"soft": "fade", "dissolve": "fade", "fadeblack": "fadeblack"}
VOICE_LEAD = 0.35
LINE_GAP = 0.3
FONTS_DIR = Path(__file__).resolve().parent / "fonts"
CAPTION_FONT = "Be Vietnam Pro SemiBold"
"""Bundled (SIL Open Font License), drawn for Vietnamese diacritics."""
"""Seconds into a shot before its line starts."""
FADE_IN, FADE_OUT = 0.6, 1.0
MUSIC_VOLUME = 0.28
AMBIENT_LEVEL = -28.0
"""Mean loudness (dB) of the clips' own sound; muse.ai delivers anything from -57 to -19."""
SPEECH_LEVEL = -22.0
"""Mean loudness (dB) of a clip whose characters speak; it replaces the TTS voices."""
AMBIENT_MAX_GAIN = 18.0
"""A nearly silent clip is not raised further, or only its hiss would be heard."""
AMBIENT_FADE = 0.15
"""Shortest fade at a join, so that a hard cut does not click."""

_MEAN_VOLUME = re.compile(r"mean_volume:\s*(-?\d+(?:\.\d+)?) dB")
_DURATION = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


class FfmpegError(RuntimeError):
    pass


def find_ffmpeg(configured: str = "") -> str:
    if configured:
        if Path(configured).is_file() or shutil.which(configured):
            return configured
        message = f"ffmpeg not found at MUSE2API_FFMPEG_PATH={configured}"
        raise FfmpegError(message)
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # noqa: PLC0415 - optional dependency
    except ImportError:
        message = ("ffmpeg not found: install it, set MUSE2API_FFMPEG_PATH, "
                   "or pip install -e '.[film]' for the bundled binary")
        raise FfmpegError(message) from None
    return imageio_ffmpeg.get_ffmpeg_exe()


def _upload(path: Path) -> list[str]:
    """Input arguments for a file from the user: local media only, no playlists or network."""
    return ["-protocol_whitelist", "file", "-format_whitelist",
            "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,wav,aac,flac,ogg", "-i", str(path)]


@dataclass
class MediaInfo:
    duration: float
    has_video: bool
    has_audio: bool


class Ffmpeg:
    def __init__(self, exe: str) -> None:
        self.exe = exe

    def _run(self, args: list[str], cwd: Path | None = None) -> str:
        proc = subprocess.run(  # noqa: S603 - fixed executable, argument list
            [self.exe, "-hide_banner", "-nostdin", *args],
            cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            tail = "\n".join(proc.stderr.strip().splitlines()[-12:])
            message = f"ffmpeg failed ({proc.returncode}): {tail}"
            raise FfmpegError(message)
        return proc.stderr

    async def run(self, args: list[str], cwd: Path | None = None) -> str:
        return await asyncio.to_thread(self._run, args, cwd)

    def _probe(self, path: Path, *, upload: bool = False) -> MediaInfo:
        proc = subprocess.run(  # noqa: S603
            [self.exe, "-hide_banner", "-nostdin", *(_upload(path) if upload else ["-i", str(path)])],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        out = proc.stderr
        m = _DURATION.search(out)
        duration = (int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))) if m else 0.0
        return MediaInfo(duration=duration, has_video=" Video:" in out, has_audio=" Audio:" in out)

    async def probe(self, path: Path) -> MediaInfo:
        return await asyncio.to_thread(self._probe, path)

    async def probe_upload(self, path: Path) -> MediaInfo:
        return await asyncio.to_thread(self._probe, path, upload=True)

    async def upload_frame(self, src: Path, dst: Path) -> None:
        """The first picture of an uploaded video, turned upright."""
        await self.run(["-y", *_upload(src), "-map", "0:V:0", "-frames:v", "1", "-q:v", "3", str(dst)])

    async def cut_upload(self, src: Path, dst: Path, size: tuple[int, int], start: float, seconds: int) -> None:
        """``seconds`` of an uploaded video from ``start``: that size, constant 24 fps, its sound kept."""
        w, h = size
        await self.run([
            "-y", "-ss", f"{start:.3f}", *_upload(src), "-map", "0:V:0", "-map", "0:a:0?", "-map_metadata", "-1",
            "-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1,fps={FPS},"
                   "tpad=stop_mode=clone:stop_duration=1",
            "-t", str(seconds), "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-maxrate", "8M",
            "-bufsize", "16M", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
            str(dst)])

    async def lay_sound(self, video: Path, sound: Path, dst: Path) -> None:
        """``video`` with the sound track of ``sound``, as long as the picture."""
        seconds = (await self.probe(video)).duration
        await self.run(["-y", "-i", str(video), "-i", str(sound), "-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-af", "apad", "-t", f"{seconds:.3f}",
                        "-movflags", "+faststart", str(dst)])

    async def import_clip(self, src: Path, audio: Path | None, folder: Path) -> float:
        """Produce a browser-safe MP4 and poster. Measure video alone so audio cannot extend it."""
        picture = folder / "picture.mp4"
        await self.run(["-y", "-xerror", *_upload(src), "-map", "0:V:0", "-an", "-t", "31",
                        "-vf", "setpts=PTS-STARTPTS,scale=trunc(iw/2)*2:trunc(ih/2)*2",
                        "-map_metadata", "-1", "-c:v", "libx264", "-preset", "veryfast",
                        "-crf", "17", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(picture)])
        seconds = (await self.probe(picture)).duration
        if not 2 <= seconds <= 30.05:
            raise ValueError("Video phải dài từ 2 đến 30 giây.")
        seconds = min(seconds, 30.0)
        await self.run(["-y", "-i", str(picture), "-frames:v", "1", "-q:v", "2",
                        str(folder / "poster.jpg")])
        out = folder / "clip.mp4"
        if audio is None:
            picture.replace(out)
        else:
            # Use only the selected audio stream, never a mix with the Flow soundtrack.
            await self.run(["-y", "-i", str(picture), *_upload(audio), "-map", "0:v:0", "-map", "1:a:0",
                            "-map_metadata", "-1", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                            "-af", "aresample=48000,apad", "-t", f"{seconds:.3f}",
                            "-movflags", "+faststart", str(out)])
        return seconds

    # ---- per-shot clips ----

    async def normalize(self, src: Path, dst: Path, size: tuple[int, int], duration: float) -> None:
        w, h = size
        slow = _slowdown((await self.probe(src)).duration, duration)
        # Blending in-between frames keeps the slowed motion even.
        stretch = (f"setpts={slow:.4f}*PTS,minterpolate=fps={FPS}:mi_mode=blend,"
                   if slow > 1.01 else "")
        vf = (f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},{stretch}"
              f"fps={FPS},setsar=1,tpad=stop_mode=clone:stop_duration={duration:.3f},format=yuv420p")
        await self.run(["-y", "-i", str(src), "-an", "-vf", vf, "-t", f"{duration:.3f}",
                        *_X264, str(dst)])

    async def extract_sound(self, src: Path, dst: Path, duration: float, *,
                            level: float = AMBIENT_LEVEL, pitch: float | None = None) -> bool:
        """The clip's own sound, levelled and stretched like its picture; False when it has none."""
        info = await self.probe(src)
        if not info.has_audio:
            return False
        measured = _MEAN_VOLUME.search(
            await self.run(["-i", str(src), "-vn", "-af", "volumedetect", "-f", "null", "-"]))
        gain = min(AMBIENT_MAX_GAIN, level - float(measured.group(1))) if measured else 0.0
        slow = _slowdown(info.duration, duration)
        stretch = f"atempo={1 / slow:.4f}," if slow > 1.01 else ""
        if pitch:  # same length, same formants: only higher or lower
            stretch += f"rubberband=pitch={pitch:.4f}:formant=preserved,"
        await self.run(["-y", "-i", str(src), "-vn", "-af", f"{stretch}aresample=48000,volume={gain:.1f}dB,"
                        f"alimiter=limit={0.8 if level > AMBIENT_LEVEL else 0.5}:level=false,apad",
                        "-ac", "2", "-t", f"{duration:.3f}", str(dst)])
        return True

    async def ken_burns(self, image: Path, dst: Path, size: tuple[int, int], duration: float,
                        camera: str = "") -> None:
        """A slow camera move over a still: push in by default, pull out or pan on request."""
        w, h = size
        frames = max(1, round(duration * FPS))
        cam = camera.lower()
        step = 0.12 / frames
        if "out" in cam:
            zoom = f"if(eq(on,0),1.12,max(zoom-{step:.6f},1.0))"
        else:
            zoom = f"min(1.0+on*{step:.6f},1.12)"
        x, y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
        if "left" in cam:
            x = f"(iw-iw/zoom)*(1-on/{frames})"
        elif "right" in cam:
            x = f"(iw-iw/zoom)*on/{frames}"
        # Upscaling first keeps zoompan's integer crop steps from visibly jittering.
        vf = (f"scale={w * 2}:{h * 2}:force_original_aspect_ratio=increase,crop={w * 2}:{h * 2},"
              f"zoompan=z='{zoom}':x='{x}':y='{y}':d={frames}:s={w}x{h}:fps={FPS},"
              f"setsar=1,format=yuv420p")
        await self.run(["-y", "-loop", "1", "-i", str(image), "-vf", vf, "-frames:v", str(frames),
                        "-t", f"{duration:.3f}", *_X264, str(dst)])


def _slowdown(have: float, duration: float) -> float:
    return max(1.0, min(MAX_SLOWDOWN, duration / have)) if have > 0 else 1.0


_X264 = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-r", str(FPS)]


@dataclass
class TimelineLine:
    text: str
    start: float
    """Seconds into the shot."""
    length: float
    voice: Path | None = None


def reading_time(text: str) -> float:
    return max(1.6, len(text.split()) * 0.38)


def place_lines(wanted: list[tuple[float, float]], duration: float, tail: float) -> tuple[list[float], float]:
    """Start of each (at, length) line without overlaps, and how long the shot must be.

    Lines keep their wanted time where possible, move earlier to fit before the
    end, and only make the shot longer when there is no room at all.
    """
    caps: list[float] = []
    limit = duration - tail
    for _, length in reversed(wanted):
        caps.append(limit - length)
        limit = caps[-1] - LINE_GAP
    caps.reverse()
    starts: list[float] = []
    free = VOICE_LEAD
    for (at, length), cap in zip(wanted, caps, strict=True):
        starts.append(max(min(at, cap), free))
        free = starts[-1] + length + LINE_GAP
    end = free - LINE_GAP + tail if wanted else 0.0
    return starts, max(duration, end)


@dataclass
class TimelineShot:
    clip: Path
    duration: float
    transition: str = "cut"
    """Transition into the next shot."""
    lines: list[TimelineLine] = field(default_factory=list)
    ambient: Path | None = None
    """The clip's own sound, as long as the shot."""
    soundtrack: bool = False
    """Play the imported track at its original level, without the film music underneath."""
    speech: bool = False
    """The characters speak in ``ambient``: it is a voice, not background."""


@dataclass
class Placement:
    start: float
    duration: float


def layout(shots: list[TimelineShot]) -> tuple[list[Placement], list[float], float]:
    """Start time of every shot, the overlap of each join, and the total length."""
    placements: list[Placement] = []
    overlaps: list[float] = []
    t = 0.0
    for i, s in enumerate(shots):
        placements.append(Placement(t, s.duration))
        if i < len(shots) - 1:
            nxt = shots[i + 1]
            o = min(TRANSITION_SECONDS.get(s.transition, 0.0), s.duration / 3, nxt.duration / 3)
            overlaps.append(o)
            t += s.duration - o
    total = t + shots[-1].duration if shots else 0.0
    return placements, overlaps, total


def _ts_ass(t: float) -> str:
    cs = max(0, round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _ts_srt(t: float) -> str:
    ms = max(0, round(t * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def subtitle_spans(shots: list[TimelineShot], placements: list[Placement]) -> list[tuple[float, float, str]]:
    spans = []
    for s, p in zip(shots, placements, strict=True):
        for x in s.lines:
            start = p.start + x.start
            if x.text:
                spans.append((start, min(start + x.length + 0.15, p.start + p.duration), x.text))
    return spans


def _phrases(text: str, limit: int) -> list[str]:
    """Cut a long line into captions of at most ``limit`` characters, at punctuation if possible."""
    words, out = text.split(), []
    while words:
        size, fits, pause = 0, 1, 0
        for n, word in enumerate(words, 1):
            size += len(word) + (n > 1)
            if size > limit:
                break
            fits = n
            if word[-1] in ".!?…,;:" and size >= limit * 0.3:
                pause = n
        # A caption that would leave one or two words behind reads badly: share them out.
        take = len(words) if fits == len(words) else pause or (
            fits - 2 if len(words) - fits <= 2 and fits > 4 else fits)
        out.append(" ".join(words[:take]))
        words = words[take:]
    return out


def _wrap(text: str, width: int) -> str:
    """One line, or two of similar length broken after punctuation where there is some."""
    words = text.split()
    if len(text) <= width or len(words) < 2:
        return text

    def cost(n: int) -> float:
        top, bottom = " ".join(words[:n]), " ".join(words[n:])
        overflow = max(0, max(len(top), len(bottom)) - width)
        return abs(len(top) - len(bottom)) + 20 * overflow - (8 if top[-1] in ".!?…,;:" else 0)

    n = min(range(1, len(words)), key=cost)
    return " ".join(words[:n]) + r"\N" + " ".join(words[n:])


def captions(spans: list[tuple[float, float, str]], limit: int) -> list[tuple[float, float, str]]:
    """Split long lines into captions shown one after the other, timed by their length."""
    out = []
    for a, b, text in spans:
        parts = _phrases(text, limit)
        total, t = sum(len(x) for x in parts), a
        for part in parts:
            end = t + (b - a) * len(part) / total
            out.append((t, end, part))
            t = end
    return out


def write_ass(path: Path, spans: list[tuple[float, float, str]], size: tuple[int, int]) -> None:
    """White captions over a soft shadow (a blurred dark copy underneath), without a hard outline."""
    w, h = size
    font = round(min(w, h) * (0.078 if h > w else 0.066))
    # Short-video apps cover the bottom of a vertical frame with their own UI.
    margin_v = round(h * (0.19 if h > w else 0.07))
    margin_h = round(w * 0.07)
    width = 25 if h > w else 30 if h == w else 44
    style = f"{CAPTION_FONT},{font},{{color}},{{color}},&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,{{outline}},0,2," \
            f"{margin_h},{margin_h},{margin_v},1\n"
    header = (
        "[Script Info]\nScriptType: v4.00+\nScaledBorderAndShadow: yes\n"
        f"PlayResX: {w}\nPlayResY: {h}\nWrapStyle: 2\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Shadow," + style.format(color="&H00000000", outline=round(font * 0.09, 1))
        + "Style: Text," + style.format(color="&H00FFFFFF", outline=0) + "\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events = []
    for a, b, text in captions(spans, width * 2 - 4):
        shown = _wrap(text.replace("{", "(").replace("}", ")"), width)
        when = f"{_ts_ass(a)},{_ts_ass(b)}"
        blur = round(font * 0.09, 1)
        events.append(f"Dialogue: 0,{when},Shadow,,0,0,0,,{{\\fad(120,100)\\blur{blur}\\alpha&H40&}}{shown}\n"
                      f"Dialogue: 1,{when},Text,,0,0,0,,{{\\fad(120,100)}}{shown}\n")
    path.write_text(header + "".join(events), encoding="utf-8")


def write_srt(path: Path, spans: list[tuple[float, float, str]]) -> None:
    blocks = [f"{i}\n{_ts_srt(a)} --> {_ts_srt(b)}\n{t}\n" for i, (a, b, t) in enumerate(spans, 1)]
    path.write_text("\n".join(blocks), encoding="utf-8")


async def assemble(ff: Ffmpeg, workdir: Path, shots: list[TimelineShot], size: tuple[int, int],
                   out_name: str, music: Path | None = None, subtitles: bool = True) -> float:
    """Join the normalised clips into ``workdir/out_name``; return its length in seconds.

    Paths are passed relative to ``workdir`` (ffmpeg runs there), which keeps the
    subtitles filter free of Windows drive-letter escaping.
    """
    if not shots:
        message = "no shots to assemble"
        raise FfmpegError(message)
    placements, overlaps, total = layout(shots)

    args = ["-y"]
    for s in shots:
        args += ["-i", s.clip.name]
    n = len(shots)
    voice_inputs: list[tuple[int, float]] = []
    for s, p in zip(shots, placements, strict=True):
        for x in s.lines:
            if x.voice is not None:
                voice_inputs.append((n + len(voice_inputs), p.start + x.start))
                args += ["-i", x.voice.name]
    music_index = None
    if music is not None:
        music_index = n + len(voice_inputs)
        args += ["-stream_loop", "-1", "-i", music.name]
    ambient_inputs: list[tuple[int, int]] = []
    first_ambient = n + len(voice_inputs) + (music is not None)
    for i, s in enumerate(shots):
        if s.ambient is not None:
            ambient_inputs.append((first_ambient + len(ambient_inputs), i))
            args += ["-i", s.ambient.name]

    parts: list[str] = []
    # video: hard cuts are concatenated, dissolves and fades go through xfade.
    # A cut must not be a one-frame xfade: 1/30 s rounds below one frame and
    # xfade then emits non-monotonic timestamps that end the film after a few
    # seconds while the soundtrack runs on.
    # concat and xfade must see one time base, or the graph fails to reinitialise.
    for i in range(n):
        parts.append(f"[{i}:v]settb=AVTB,setpts=PTS-STARTPTS[s{i}]")
    if n == 1:
        parts.append("[s0]null[vjoin]")
    else:
        prev = "[s0]"
        for i in range(1, n):
            label = "[vjoin]" if i == n - 1 else f"[vx{i}]"
            kind = XFADE_KIND.get(shots[i - 1].transition)
            if kind is None or overlaps[i - 1] <= 0:
                parts.append(f"{prev}[s{i}]concat=n=2:v=1:a=0,settb=AVTB{label}")
            else:
                parts.append(f"{prev}[s{i}]xfade=transition={kind}:duration={overlaps[i - 1]:.3f}:"
                             f"offset={placements[i].start:.3f}{label}")
            prev = label
    vchain = (f"[vjoin]fade=t=in:st=0:d={FADE_IN},"
              f"fade=t=out:st={max(0.0, total - FADE_OUT):.3f}:d={FADE_OUT}")
    spans = subtitle_spans(shots, placements)
    if subtitles and spans:
        write_ass(workdir / "subtitles.ass", spans, size)
        # The bundled font: relative to the work folder it would depend on where the data lives.
        fonts = FONTS_DIR.as_posix()
        # Quotes protect the value from the graph parser; the option parser still
        # splits on ':', so the drive letter's colon needs its own escape.
        fonts_opt = f":fontsdir='{fonts.replace(':', chr(92) + ':')}'"
        vchain += ",subtitles=subtitles.ass" + fonts_opt
    parts.append(vchain + "[vout]")

    # audio: every voice at its time, music ducked under them
    voice_labels = []
    ambient_labels = []
    for idx, i in ambient_inputs:
        start, length = placements[i].start, placements[i].duration
        fade_in = FADE_IN if i == 0 else max(AMBIENT_FADE, overlaps[i - 1])
        fade_out = FADE_OUT if i == n - 1 else max(AMBIENT_FADE, overlaps[i])
        delay = round(start * 1000)
        parts.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,"
                     f"afade=t=in:st=0:d={fade_in:.3f},"
                     f"afade=t=out:st={max(0.0, length - fade_out):.3f}:d={fade_out:.3f},"
                     f"adelay={delay}|{delay}[m{i}]")
        (voice_labels if shots[i].speech or shots[i].soundtrack else ambient_labels).append(f"[m{i}]")
    for idx, start in voice_inputs:
        delay = round(start * 1000)
        parts.append(f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,"
                     f"adelay={delay}|{delay}[v{idx}]")
        voice_labels.append(f"[v{idx}]")
    have_voice = bool(voice_labels)
    if have_voice:
        if len(voice_labels) == 1:
            parts.append(f"{voice_labels[0]}apad=whole_dur={total:.3f}[voices]")
        else:
            parts.append(f"{''.join(voice_labels)}amix=inputs={len(voice_labels)}:normalize=0:"
                         f"dropout_transition=0,apad=whole_dur={total:.3f}[voices]")
    if music_index is not None:
        mute = "".join(
            f"volume=0:enable='between(t,{p.start:.3f},{p.start + p.duration:.3f})',"
            for shot, p in zip(shots, placements, strict=True) if shot.soundtrack
        )
        parts.append(f"[{music_index}:a]aresample=48000,aformat=channel_layouts=stereo,{mute}"
                     f"atrim=0:{total:.3f},volume={MUSIC_VOLUME},afade=t=in:st=0:d=1.5,"
                     f"afade=t=out:st={max(0.0, total - 2.5):.3f}:d=2.5[music]")
    beds: list[tuple[str, str]] = []  # what plays under the voices, and how far it ducks
    if music_index is not None:
        beds.append(("[music]", "threshold=0.02:ratio=10:attack=30:release=500"))
    if ambient_labels:
        parts.append(f"{''.join(ambient_labels)}amix=inputs={len(ambient_labels)}:normalize=0:"
                     f"dropout_transition=0,apad=whole_dur={total:.3f}[ambient]")
        beds.append(("[ambient]", "threshold=0.03:ratio=3:attack=60:release=600"))
    mix = [label for label, _ in beds]
    if have_voice and beds:
        keys = "".join(f"[vkey{k}]" for k in range(len(beds)))
        parts.append(f"[voices]asplit={len(beds) + 1}[vmix]{keys}")
        for k, (label, duck) in enumerate(beds):
            parts.append(f"{label}[vkey{k}]sidechaincompress={duck}[bed{k}]")
        mix = ["[vmix]", *(f"[bed{k}]" for k in range(len(beds)))]
    elif have_voice:
        mix = ["[voices]"]
    if mix:
        joined = f"amix=inputs={len(mix)}:normalize=0:dropout_transition=0," if len(mix) > 1 else ""
        parts.append(f"{''.join(mix)}{joined}alimiter=limit=0.95:level=false[aout]")
    else:
        parts.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{total:.3f}[aout]")

    args += ["-filter_complex", ";".join(parts), "-map", "[vout]", "-map", "[aout]",
             *_X264, "-c:a", "aac", "-b:a", "192k", "-t", f"{total:.3f}",
             "-movflags", "+faststart", out_name]
    await ff.run(args, cwd=workdir)
    write_srt(workdir / "subtitles.srt", spans)
    return total


def write_capcut_bundle(workdir: Path, out_name: str, shots: list[TimelineShot],
                        music: Path | None, rows: list[dict[str, str]]) -> None:
    """Zip the raw material so the film can be re-cut in CapCut or any editor."""
    placements, _, total = layout(shots)
    edl = ["#,start,duration,transition,clip,voice,voice_start,dialogue"]
    for i, (s, p, row) in enumerate(zip(shots, placements, rows, strict=True), 1):
        text = row.get("dialogue", "").replace('"', "'")
        voiced = [x for x in s.lines if x.voice]
        files = "; ".join(f"voice/{x.voice.name}" for x in voiced if x.voice)
        starts = "; ".join(f"{p.start + x.start:.2f}" for x in voiced)
        edl.append(f'{i},{p.start:.2f},{p.duration:.2f},{s.transition},clips/{s.clip.name},'
                   f'{files},{starts},"{text}"')
    readme = (
        "Gói dựng lại phim trong CapCut\n"
        "================================\n"
        "1. Tạo dự án mới, kéo các file trong clips/ vào timeline theo thứ tự tên (shot_01, shot_02...).\n"
        "2. Kéo voice/ vào track âm thanh, đặt mỗi file ở giây ghi trong cột voice_start của edl.csv.\n"
        "3. Kéo file nhạc (music.*) vào track nhạc, giảm âm lượng còn khoảng 25%.\n"
        "   Tiếng gốc của từng video (sóng, mưa, bước chân...) nằm trong ambient/, đặt cùng chỗ với clip cùng số.\n"
        "   Shot có tên speech_XX: nhân vật nói sẵn trong tiếng gốc, đặt đúng đầu clip để khớp miệng.\n"
        "4. Phụ đề: Văn bản > Nhập phụ đề > chọn subtitles.srt.\n"
        "5. Cột transition: cut = cắt thẳng, soft = chuyển mềm, dissolve = hoà tan, fadeblack = mờ qua đen.\n"
        f"Tổng thời lượng bản dựng sẵn: {total:.1f} giây.\n"
    )
    with zipfile.ZipFile(workdir / out_name, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", readme)
        z.writestr("edl.csv", "\n".join(edl) + "\n")
        for s in shots:
            z.write(s.clip, f"clips/{s.clip.name}")
            if s.ambient is not None:
                z.write(s.ambient, f"ambient/{s.ambient.name}")
            for x in s.lines:
                if x.voice is not None:
                    z.write(x.voice, f"voice/{x.voice.name}")
        if music is not None:
            z.write(music, f"music{music.suffix}")
        srt = workdir / "subtitles.srt"
        if srt.is_file():
            z.write(srt, "subtitles.srt")
