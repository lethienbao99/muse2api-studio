"""Translate between the Anthropic Messages format and the gateway's own shapes.

Requests become the OpenAI-style message/tool dicts that ``core.prompt`` and
``core.tools`` already understand; replies become Anthropic content blocks.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any, cast

from ..errors import InvalidRequest
from .tools import extract_tool_calls

log = logging.getLogger(__name__)

# Anthropic error types by HTTP status; anything else is an ``api_error``.
_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    409: "conflict_error",
    413: "request_too_large",
    429: "rate_limit_error",
    503: "overloaded_error",
    504: "timeout_error",
}
_ONE_FENCE_RE = re.compile(r"\A\s*(?:json\s*)?(`{3,})[\w+-]*[ \t]*\r?\n(.*?)\r?\n?\1\s*\Z",
                           re.DOTALL | re.IGNORECASE)


def error_body(status: int, message: str) -> dict[str, Any]:
    kind = _ERROR_TYPES.get(status, "invalid_request_error" if status < 500 else "api_error")
    return {"type": "error", "error": {"type": kind, "message": message}}


# --- request ---
def _image_part(block: dict[str, Any]) -> dict[str, Any]:
    source = cast(dict[str, Any], block.get("source") or {})
    kind = source.get("type")
    if kind == "base64" and source.get("data"):
        url = f"data:{source.get('media_type') or 'image/png'};base64,{source['data']}"
    elif kind == "url" and source.get("url"):
        url = str(source["url"])
    else:
        message = f"image source type {kind!r} is not supported; use 'base64' or 'url'"
        raise InvalidRequest(message)
    return {"type": "image_url", "image_url": {"url": url}}


def _document_part(block: dict[str, Any]) -> dict[str, Any]:
    source = cast(dict[str, Any], block.get("source") or {})
    if source.get("type") != "text":
        message = "only plain-text documents are supported; muse2api cannot read PDFs or file ids"
        raise InvalidRequest(message)
    title = block.get("title")
    text = str(source.get("data", ""))
    return {"type": "text", "text": f"[Document: {title}]\n{text}" if title else text}


def _parts(content: Any) -> list[dict[str, Any]]:
    """Text and image parts of a message, system prompt or tool result."""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    parts: list[dict[str, Any]] = []
    for block in cast(list[dict[str, Any]], content):
        kind = block.get("type")
        if kind == "text":
            parts.append({"type": "text", "text": str(block.get("text", ""))})
        elif kind == "image":
            parts.append(_image_part(block))
        elif kind == "document":
            parts.append(_document_part(block))
        elif kind == "tool_reference":  # what Claude Code's ToolSearch returns
            name = block.get("tool_name", "")
            parts.append({"type": "text", "text": f"Function {name} is available now."})
        # The rest (thinking, server-tool blocks...) has no meaning for muse.ai.
    return parts


def _tool_result(block: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    call_id = str(block.get("tool_use_id", ""))
    parts = _parts(block.get("content"))
    if block.get("is_error"):
        parts.insert(0, {"type": "text", "text": "The function failed:"})
    return {"role": "tool", "tool_call_id": call_id, "name": names.get(call_id),
            "content": parts or "(no output)"}


def _tool_use(block: dict[str, Any]) -> dict[str, Any]:
    return {"id": block.get("id"), "type": "function",
            "function": {"name": block.get("name", ""), "arguments": block.get("input") or {}}}


def to_messages(system: Any, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI-style messages for ``flatten_messages`` / ``message_turns``."""
    out: list[dict[str, Any]] = []
    if parts := _parts(system):
        out.append({"role": "system", "content": parts})
    names: dict[str, str] = {}
    for msg in messages:
        role, content = msg["role"], msg.get("content")
        blocks = cast(list[dict[str, Any]], content) if isinstance(content, list) else []
        calls = [b for b in blocks if b.get("type") == "tool_use"]
        names.update({str(b.get("id")): str(b.get("name")) for b in calls})
        # Tool results come first in a user message, before any text added to it.
        out.extend(_tool_result(b, names) for b in blocks if b.get("type") == "tool_result")
        entry: dict[str, Any] = {"role": role, "content": _parts(content)}
        if calls:
            entry["tool_calls"] = [_tool_use(b) for b in calls]
        if entry["content"] or calls:
            out.append(entry)
    return out


def to_tools(tools: list[dict[str, Any]] | None, tool_choice: Any) -> list[dict[str, Any]] | None:
    """OpenAI-style function definitions, or None when no tool may be called."""
    choice = cast(dict[str, Any], tool_choice) if isinstance(tool_choice, dict) else {}
    if not tools or choice.get("type") == "none":
        return None
    out: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool.get("input_schema"), dict):
            # Tools Anthropic runs or defines itself (web_search_..., bash_...).
            log.info("tool %r has no input_schema; not offered to muse.ai",
                     tool.get("name") or tool.get("type"))
            continue
        out.append({"type": "function", "function": {
            "name": tool.get("name", ""),
            "description": tool.get("description", ""),
            "parameters": tool["input_schema"],
        }})
    return out or None


def to_tool_choice(tool_choice: Any) -> Any:
    choice = cast(dict[str, Any], tool_choice) if isinstance(tool_choice, dict) else {}
    if choice.get("type") == "any":
        return "required"
    if choice.get("type") == "tool":
        return {"type": "function", "function": {"name": choice.get("name")}}
    return None


def json_schema(output_config: Any) -> dict[str, Any] | None:
    """The schema of ``output_config.format``, when structured output was asked for."""
    if not isinstance(output_config, dict):
        return None
    fmt = cast(dict[str, Any], output_config).get("format")
    if not isinstance(fmt, dict) or fmt.get("type") != "json_schema":
        return None
    schema = cast(dict[str, Any], fmt).get("schema")
    return cast(dict[str, Any], schema) if isinstance(schema, dict) else None


def json_instruction(schema: dict[str, Any]) -> str:
    return ("Reply with only one JSON value in a ```json code block, no other text. "
            "It must match this JSON Schema:\n" + json.dumps(schema, ensure_ascii=False))


# --- reply ---
def _unfence(text: str) -> str:
    match = _ONE_FENCE_RE.match(text)
    return match.group(2).strip() if match else text


def _cut_at_stop(text: str, stops: list[str]) -> tuple[str, str | None]:
    found = [(at, stop) for stop in stops if stop and (at := text.find(stop)) >= 0]
    if not found:
        return text, None
    at, stop = min(found)
    return text[:at], stop


def _tool_use_block(call: dict[str, Any]) -> dict[str, Any]:
    fn = call["function"]
    try:
        args = json.loads(fn["arguments"])
    except ValueError:
        args = None
    # Bad arguments still go out as a call: the client reports what is missing and
    # the model gets another try.
    return {"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex[:24]}", "name": fn["name"],
            "input": args if isinstance(args, dict) else {}}


def reply_blocks(
    text: str,
    *,
    tools: list[dict[str, Any]] | None = None,
    single_call: bool = False,
    stops: list[str] | None = None,
    as_json: bool = False,
) -> tuple[list[dict[str, Any]], str, str | None]:
    """Content blocks, ``stop_reason`` and the matched stop sequence of a full reply."""
    text, stop = _cut_at_stop(text, stops or [])
    if tools:
        calls, rest = extract_tool_calls(text, [t["function"]["name"] for t in tools])
        if calls:
            blocks: list[dict[str, Any]] = [{"type": "text", "text": rest}] if rest else []
            blocks.extend(_tool_use_block(c) for c in (calls[:1] if single_call else calls))
            return blocks, "tool_use", None
    if as_json:
        text = _unfence(text)
    return [{"type": "text", "text": text}], "stop_sequence" if stop else "end_turn", stop
