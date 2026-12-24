"""Anthropic-compatible Messages API (``/v1/messages``), served by muse.ai."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from ...core.anthropic import (
    error_body,
    json_instruction,
    json_schema,
    reply_blocks,
    to_messages,
    to_tool_choice,
    to_tools,
)
from ...core.media import load_image_ref
from ...core.models import resolve_model
from ...core.prompt import FlatPrompt, flatten_messages, message_turns
from ...drivers.base import ChatRequest, InputImage
from ...errors import InvalidRequest, Muse2APIError
from ...services.container import Services
from ..deps import conversation_key, get_services, require_api_key
from ..schemas import AnthropicCountRequest, AnthropicMessagesRequest

log = logging.getLogger(__name__)
router = APIRouter(tags=["messages"], dependencies=[Depends(require_api_key)])

# Clients drop a stream that stays silent, and a reply with tools is only sent
# once it is complete, so ``ping`` events fill the wait.
PING_INTERVAL = 10.0


@dataclass(frozen=True)
class _Call:
    """One request, translated."""
    id: str
    model: str
    flat: FlatPrompt
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None
    single_call: bool
    stops: list[str]
    as_json: bool

    @property
    def buffered(self) -> bool:
        """The whole reply is needed before any of it can be sent."""
        return bool(self.tools or self.stops or self.as_json)

    def blocks(self, text: str) -> tuple[list[dict[str, Any]], str, str | None]:
        return reply_blocks(text, tools=self.tools, single_call=self.single_call,
                            stops=self.stops, as_json=self.as_json)


def _tokens(text: str) -> int:
    """muse.ai reports no token counts; this is a rough estimate."""
    return max(1, len(text) // 4)


def _translate(body: AnthropicCountRequest) -> _Call:
    tools = to_tools(body.tools, body.tool_choice)
    messages = to_messages(body.system, [m.model_dump() for m in body.messages])
    schema = json_schema(body.output_config)
    if schema is not None:
        messages.insert(0, {"role": "system", "content": json_instruction(schema)})
    flat = flatten_messages(messages, tools=tools, tool_choice=to_tool_choice(body.tool_choice))
    if not flat.text and not flat.images:
        message = "messages contain no text or images"
        raise InvalidRequest(message)
    choice = body.tool_choice if isinstance(body.tool_choice, dict) else {}
    return _Call(
        id=f"msg_{uuid.uuid4().hex[:24]}",
        model=body.model or resolve_model(None, "chat").id,
        flat=flat,
        messages=messages,
        tools=tools,
        single_call=bool(choice.get("disable_parallel_tool_use")),
        stops=body.stop_sequences or [],
        as_json=schema is not None,
    )


def _message(call: _Call, blocks: list[dict[str, Any]], reason: str | None,
             stop: str | None, output_tokens: int) -> dict[str, Any]:
    return {
        "id": call.id, "type": "message", "role": "assistant", "model": call.model,
        "content": blocks, "stop_reason": reason, "stop_sequence": stop,
        "usage": {"input_tokens": _tokens(call.flat.text), "output_tokens": output_tokens,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
    }


@router.post("/v1/messages/count_tokens")
async def count_tokens(body: AnthropicCountRequest) -> dict[str, int]:
    return {"input_tokens": _tokens(_translate(body).flat.text)}


@router.post("/v1/messages", response_model=None)
async def create_message(
    body: AnthropicMessagesRequest, request: Request,
    svc: Annotated[Services, Depends(get_services)],
) -> dict[str, Any] | StreamingResponse:
    request.state.model = body.model
    spec = resolve_model(body.model, "chat")
    call = _translate(body)
    cancel = asyncio.Event()
    user = str((body.metadata or {}).get("user_id") or "")
    req = ChatRequest(
        prompt=call.flat.text,
        model=spec.id,
        images=[InputImage(*(await load_image_ref(ref))) for ref in call.flat.images],
        timeout=svc.settings.chat_timeout,
        first_token_timeout=svc.settings.first_token_timeout,
        # As in chat.py: a continued thread would drop the agent framing and tool output.
        conversation_hint=None if call.tools else conversation_key(request, user),
        turns=message_turns(call.messages),
        cancel=cancel,
    )
    if not body.stream:
        text = await svc.gateway.chat_complete(req)
        return _message(call, *call.blocks(text), _tokens(text))

    stream = svc.gateway.chat_stream(req)
    first: str | None = None
    if svc.settings.stream_heartbeat_interval <= 0:
        # Wait for the first text so that a failure is still a proper HTTP error.
        first = await anext(stream, "")
    return StreamingResponse(
        _events(stream, call, cancel, first), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- streaming ---
def _sse(data: dict[str, Any]) -> bytes:
    return f"event: {data['type']}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def _start_block(index: int, block: dict[str, Any]) -> bytes:
    return _sse({"type": "content_block_start", "index": index, "content_block": block})


def _delta(index: int, delta: dict[str, Any]) -> bytes:
    return _sse({"type": "content_block_delta", "index": index, "delta": delta})


def _stop_block(index: int) -> bytes:
    return _sse({"type": "content_block_stop", "index": index})


def _block_events(index: int, block: dict[str, Any]) -> list[bytes]:
    if block["type"] == "tool_use":
        delta = {"type": "input_json_delta",
                 "partial_json": json.dumps(block["input"], ensure_ascii=False)}
        opening = {**block, "input": {}}
    else:
        delta = {"type": "text_delta", "text": block["text"]}
        opening = {"type": "text", "text": ""}
    return [_start_block(index, opening), _delta(index, delta), _stop_block(index)]


async def _with_pings(stream: AsyncIterator[str], interval: float) -> AsyncIterator[str | None]:
    """The text deltas, with ``None`` for every ``interval`` seconds without one."""
    pending: asyncio.Future[str] | None = None
    try:
        while True:
            pending = pending or asyncio.ensure_future(anext(stream))
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield None
                continue
            try:
                delta = pending.result()
            except StopAsyncIteration:
                return
            finally:
                pending = None
            yield delta
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.wait({pending})


async def _content(deltas: AsyncIterator[str | None], call: _Call,
                   first: str) -> AsyncIterator[bytes]:
    """Everything between ``message_start`` and ``message_stop``."""
    text = first
    reason, stop = "end_turn", None
    if not call.buffered:
        yield _start_block(0, {"type": "text", "text": ""})
        if first:
            yield _delta(0, {"type": "text_delta", "text": first})
    async for delta in deltas:
        if delta is None:
            yield _sse({"type": "ping"})
            continue
        text += delta
        if not call.buffered:
            yield _delta(0, {"type": "text_delta", "text": delta})
    if call.buffered:
        blocks, reason, stop = call.blocks(text)
        for index, block in enumerate(blocks):
            for event in _block_events(index, block):
                yield event
    else:
        yield _stop_block(0)
    yield _sse({"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": stop},
                "usage": {"output_tokens": _tokens(text)}})


async def _events(stream: AsyncIterator[str], call: _Call, cancel: asyncio.Event,
                  first: str | None) -> AsyncIterator[bytes]:
    deltas = _with_pings(stream, PING_INTERVAL)
    try:
        yield _sse({"type": "message_start", "message": _message(call, [], None, None, 0)})
        yield _sse({"type": "ping"})
        async for event in _content(deltas, call, first or ""):
            yield event
        yield _sse({"type": "message_stop"})
    except Muse2APIError as exc:
        yield _sse(error_body(exc.status_code, exc.message))
    except Exception:
        log.exception("stream crashed")
        yield _sse(error_body(500, "internal error"))
    finally:
        cancel.set()
        await deltas.aclose()  # type: ignore[attr-defined]  # both are async generators
        await stream.aclose()  # type: ignore[attr-defined]
