"""OpenAI-compatible request schemas. Unknown fields are accepted and ignored so that
clients sending newer parameters keep working."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="allow")


class ChatMessage(_Lenient):
    role: str
    content: str | list[dict[str, Any]] | None = None
    name: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


class ChatCompletionRequest(_Lenient):
    model: str | None = None
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    stream_options: dict[str, Any] | None = None
    user: str | None = None
    # Accepted for compatibility; muse.ai does not expose sampling or tool controls.
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None


class AnthropicMessage(_Lenient):
    role: Literal["user", "assistant", "system"]
    content: str | list[dict[str, Any]]


class AnthropicCountRequest(_Lenient):
    model: str | None = None
    messages: list[AnthropicMessage] = Field(min_length=1)
    system: str | list[dict[str, Any]] | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: dict[str, Any] | None = None
    stop_sequences: list[str] | None = None
    output_config: dict[str, Any] | None = None


class AnthropicMessagesRequest(AnthropicCountRequest):
    # Accepted for compatibility; muse.ai has no output limit, sampling or thinking controls.
    max_tokens: int | None = None
    stream: bool = False
    metadata: dict[str, Any] | None = None


class ImageGenerationRequest(_Lenient):
    prompt: str = Field(min_length=1)
    model: str | None = None
    n: int = Field(default=1, ge=1, le=4)
    size: str | None = None
    response_format: Literal["url", "b64_json"] = "url"
    # Same values as OpenAI gpt-image-1. "transparent" cuts the subject out locally
    # and returns an RGBA PNG; "auto"/"opaque" leave the image as generated.
    background: Literal["auto", "opaque", "transparent"] | None = None
    image: str | list[str] | None = Field(
        default=None, description="Reference image(s) as data URL, http(s) URL or base64 (max 4)")
    # A sync call can outlive a proxy's timeout (Cloudflare cuts at ~100 s with 524), so
    # "async": true returns a task to poll at GET /v1/images/generations/{task_id}.
    async_: bool = Field(default=False, alias="async")
    user: str | None = None


class VideoCreateRequest(_Lenient):
    prompt: str = Field(min_length=1)
    model: str | None = None
    size: str | None = None
    duration: int | None = Field(default=None, ge=1, le=60)
    seconds: int | None = Field(default=None, ge=1, le=60)
    image: str | None = Field(default=None, description="First frame as data URL or http(s) URL")
    input_reference: str | None = None
    reference_images: list[str] = Field(default_factory=list[str], max_length=8)
    """Pictures of characters, products or style to keep (``@Image…`` in the prompt)."""
    videos: list[str] = Field(default_factory=list[str], max_length=3)
    """Reference video clips (``@Video1``…): data URL, http(s) URL or a ``/v1/media/`` URL."""
    audios: list[str] = Field(default_factory=list[str], max_length=3)
    """Reference audio clips (``@Audio1``…), e.g. a soundtrack or a voice."""
    video_mode: Literal["edit", "extend"] | None = None
    """With ``videos``: ``edit`` changes @Video1, ``extend`` continues it from its last frame."""


class AccountCreate(BaseModel):
    label: str = ""
    # Three accepted formats (TODO D1):
    #   1. dict {"name": "value"}
    #   2. raw "Cookie" request header string "a=1; b=2"
    #   3. list of cookie-export entries (e.g. EditThisCookie):
    #      [{"name": ..., "value": ..., "expirationDate": ...}, ...]
    cookies: dict[str, str] | str | list[dict[str, Any]]
    cookie_expires: dict[str, int] = Field(default_factory=dict)
    enabled: bool = True


class AccountsImportRequest(BaseModel):
    """Bulk cookie import: every entry is validated like AccountCreate; entries that
    fail are reported individually without aborting the batch."""
    accounts: list[AccountCreate] = Field(min_length=1)


class AccountUpdate(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    cookies: dict[str, str] | None = None
    cookie_expires: dict[str, int] | None = None
    proxy_id: str | None = Field(default=None, description="Proxy pool entry; empty = direct")


class KeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=500)


class KeyUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=500)
    revoked: bool | None = None
