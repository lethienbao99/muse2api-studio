"""Driver interface: the only layer that knows how to talk to muse.ai.

A driver turns normalised requests into upstream actions for one account at a
time. Scheduling, retries, persistence and the OpenAI wire format all live
above this layer, so a new transport (browser automation, direct HTTP/WebSocket
protocol, ...) only needs to implement this class.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, NoReturn

from ..errors import FeatureNotImplemented

if TYPE_CHECKING:
    import asyncio

    from ..accounts.model import Account
    from ..proxies import ProxyPool

ProgressCallback = Callable[[int], None]
"""Receives a 0-100 progress estimate."""


@dataclass
class InputImage:
    """An attached file: an image, or for video requests also a video or audio clip."""

    data: bytes
    mime: str = "image/png"

    @property
    def kind(self) -> Literal["image", "video", "audio"]:
        return media_kind(self.mime)


def media_kind(mime: str) -> Literal["image", "video", "audio"]:
    """``image`` / ``video`` / ``audio`` from a MIME type (anything unknown counts as image)."""
    top = (mime or "").split("/")[0].lower()
    if top == "video":
        return "video"
    if top == "audio":
        return "audio"
    return "image"


VideoMode = Literal["edit", "extend"]
"""What to do with an attached reference video: ``edit`` restyles or changes it,
``extend`` shoots what happens next, starting from its last frame."""


@dataclass
class ChatRequest:
    prompt: str
    model: str
    images: list[InputImage] = field(default_factory=list[InputImage])
    timeout: float = 300.0
    first_token_timeout: float = 75.0
    conversation_hint: str | None = None
    turns: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    """Role/text pairs of the request, used to continue a hot page instead of resending history."""
    cancel: asyncio.Event | None = None


@dataclass
class ImageRequest:
    prompt: str
    model: str
    size: str | None = None
    """Aspect ratio such as ``1:1`` / ``16:9`` or an OpenAI size like ``1024x1024``."""
    n: int = 1
    reference_images: list[InputImage] = field(default_factory=list[InputImage])
    timeout: float = 240.0
    on_progress: ProgressCallback | None = None
    cancel: asyncio.Event | None = None


@dataclass
class VideoRequest:
    prompt: str
    model: str
    size: str | None = None
    duration: int | None = None
    first_frame: InputImage | None = None
    reference_images: list[InputImage] = field(default_factory=list[InputImage])
    """Pictures of the characters, products or style to keep, attached after the first frame."""
    reference_media: list[InputImage] = field(default_factory=list[InputImage])
    """Reference video and audio clips (``@Video1`` / ``@Audio1`` in the prompt)."""
    video_mode: VideoMode | None = None
    """With a reference video: edit it, or continue it from its last frame."""
    timeout: float = 600.0
    on_progress: ProgressCallback | None = None
    cancel: asyncio.Event | None = None


@dataclass
class MusicRequest:
    prompt: str
    """Mood, instruments and what happens on screen."""
    duration: int = 30
    timeout: float = 300.0
    cancel: asyncio.Event | None = None


@dataclass
class MediaResult:
    data: bytes
    mime: str
    kind: Literal["image", "video", "audio"]
    width: int | None = None
    height: int | None = None
    revised_prompt: str | None = None


@dataclass
class SessionInfo:
    ok: bool
    cookies: dict[str, str] = field(default_factory=dict[str, str])
    cookie_expires: dict[str, int] = field(default_factory=dict[str, int])
    meta: dict[str, Any] = field(default_factory=dict[str, Any])


@dataclass(frozen=True)
class DriverCapabilities:
    chat: bool = False
    chat_images: bool = False
    image: bool = False
    image_edit: bool = False
    video: bool = False
    renew_session: bool = False
    quota: bool = False


class MuseDriver(ABC):
    name: str = "base"
    requires_account: bool = True
    capabilities: DriverCapabilities = DriverCapabilities()
    proxies: ProxyPool | None = None
    """Set by the service container; accounts with a ``proxy_id`` go out through it."""

    async def startup(self) -> None:  # noqa: B027
        """Acquire long-lived resources (browser process, HTTP client, ...)."""

    async def shutdown(self) -> None:  # noqa: B027
        """Release resources acquired in ``startup``."""

    def prewarm(self, account: Account) -> None:  # noqa: B027
        """Start getting ``account`` ready for its first request in the background."""

    async def release_account(self, account_id: str) -> None:  # noqa: B027
        """Free everything held for ``account_id`` (removed, disabled or given new cookies)."""

    async def health(self) -> dict[str, Any]:
        return {"driver": self.name, "ok": True}

    def _unsupported(self, what: str) -> NoReturn:
        """Raise FeatureNotImplemented for a capability this driver lacks."""
        message = f"driver '{self.name}' does not support {what}"
        raise FeatureNotImplemented(message)

    @abstractmethod
    def chat_stream(self, account: Account, req: ChatRequest) -> AsyncIterator[str]:
        """Yield assistant text deltas. Implementations are async generators."""

    async def chat_complete(self, account: Account, req: ChatRequest) -> str:
        """The full reply text for a non-streaming call.

        The default assembles the delta stream, which is exact for drivers
        that yield true deltas. Drivers whose native text is a cumulative
        snapshot override this so the reply is the final snapshot itself,
        never a join of deltas that had to stay append-only while streaming.
        """
        return "".join([delta async for delta in self.chat_stream(account, req)])

    async def generate_image(self, account: Account, req: ImageRequest) -> list[MediaResult]:  # noqa: ARG002
        self._unsupported("image generation")

    async def generate_video(self, account: Account, req: VideoRequest) -> MediaResult:  # noqa: ARG002
        self._unsupported("video generation")

    async def generate_music(self, account: Account, req: MusicRequest) -> MediaResult:  # noqa: ARG002
        self._unsupported("music generation")

    async def renew_session(self, account: Account) -> SessionInfo:  # noqa: ARG002
        self._unsupported("session renewal")

    async def quota(self, account: Account) -> dict[str, Any]:  # noqa: ARG002
        self._unsupported("quota lookup")
