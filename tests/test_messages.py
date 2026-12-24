"""The Anthropic Messages API (``/v1/messages``), driven by the official SDK and raw HTTP."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient

from muse2api.accounts.model import Account
from muse2api.api.routes import messages as messages_route
from muse2api.app import create_app
from muse2api.config import Settings
from muse2api.core.anthropic import reply_blocks, to_messages, to_tools
from muse2api.drivers.base import ChatRequest
from muse2api.drivers.mock import MockDriver
from muse2api.errors import UpstreamQuotaError, UpstreamTimeout

HEADERS = {"x-api-key": "test-key", "anthropic-version": "2023-06-01"}
WEATHER = {"name": "get_weather", "description": "Weather of a city",
           "input_schema": {"type": "object", "properties": {"city": {"type": "string"}},
                            "required": ["city"]}}
TWO_CALLS = ('Checking.\n```json\n{"tool_calls": [{"name": "get_weather", "arguments": '
             '{"city": "Huế"}}, {"name": "get_weather", "arguments": {"city": "Hà Nội"}}]}\n```')


class ScriptedDriver(MockDriver):
    """Answers with the given pieces; an exception among them is raised."""

    def __init__(self) -> None:
        super().__init__(delay=0)
        self.script: list[str | Exception] = []
        self.seen: list[ChatRequest] = []

    async def chat_stream(self, account: Account, req: ChatRequest) -> AsyncIterator[str]:  # noqa: ARG002
        self.seen.append(req)
        for piece in self.script:
            if isinstance(piece, Exception):
                raise piece
            yield piece


@pytest.fixture
def driver() -> ScriptedDriver:
    return ScriptedDriver()


@pytest.fixture
def api(settings: Settings, driver: ScriptedDriver) -> Iterator[TestClient]:
    with TestClient(create_app(settings, driver)) as c:
        yield c


def _sdk(api: TestClient) -> anthropic.AsyncAnthropic:
    return anthropic.AsyncAnthropic(
        base_url="http://testserver", api_key="test-key", max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=api.app)))


def _post(api: TestClient, **body: Any) -> Any:
    payload = {"model": "claude-opus-5-6", "max_tokens": 100,
               "messages": [{"role": "user", "content": "hi"}], **body}
    return api.post("/v1/messages", headers=HEADERS, json=payload)


def _events(text: str) -> list[dict[str, Any]]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


async def test_sdk_plain_reply(api: TestClient, driver: ScriptedDriver):
    driver.script = ["Xin ", "chào"]
    async with _sdk(api) as sdk:
        msg = await sdk.messages.create(model="claude-opus-5-6", max_tokens=100, system="Be brief",
                                        messages=[{"role": "user", "content": "hello"}])
    assert (msg.content[0].text, msg.stop_reason, msg.model) == (  # type: ignore[union-attr]
        "Xin chào", "end_turn", "claude-opus-5-6")
    assert msg.usage.input_tokens > 0
    assert "Be brief" in driver.seen[0].prompt


async def test_sdk_streams_text_as_it_arrives(api: TestClient, driver: ScriptedDriver):
    driver.script = ["Xin ", "chào ", "bạn"]
    async with _sdk(api) as sdk, sdk.messages.stream(
        model="claude-opus-5-6", max_tokens=100, messages=[{"role": "user", "content": "hello"}],
    ) as stream:
        pieces = [t async for t in stream.text_stream]
        final = await stream.get_final_message()
    assert pieces == driver.script
    assert final.stop_reason == "end_turn"
    assert final.usage.output_tokens > 0


async def test_sdk_streams_tool_calls(api: TestClient, driver: ScriptedDriver):
    driver.script = [TWO_CALLS[:40], TWO_CALLS[40:]]
    async with _sdk(api) as sdk, sdk.messages.stream(
        model="claude-opus-5-6", max_tokens=100, tools=[WEATHER],  # type: ignore[list-item]
        messages=[{"role": "user", "content": "weather?"}],
    ) as stream:
        final = await stream.get_final_message()
    assert final.stop_reason == "tool_use"
    assert [b.type for b in final.content] == ["text", "tool_use", "tool_use"]
    assert [b.input for b in final.content[1:]] == [{"city": "Huế"}, {"city": "Hà Nội"}]  # type: ignore[union-attr]
    assert final.content[1].id != final.content[2].id  # type: ignore[union-attr]


def test_tool_result_reaches_the_model_under_its_function_name(
        api: TestClient, driver: ScriptedDriver):
    driver.script = ["It is 30°C."]
    res = _post(api, tools=[WEATHER], messages=[
        {"role": "user", "content": "weather?"},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "secret-thought", "signature": "x"},
            {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Huế"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True,
             "content": [{"type": "text", "text": "sensor offline"}]},
            {"type": "text", "text": "so?"}]},
    ])
    assert res.json()["content"] == [{"type": "text", "text": "It is 30°C."}]
    prompt = driver.seen[0].prompt
    assert "[Tool Output (get_weather)]\nThe function failed:\nsensor offline" in prompt
    assert prompt.index("sensor offline") < prompt.index("so?")
    assert "secret-thought" not in prompt
    assert '"name": "get_weather"' in prompt


@pytest.mark.parametrize(("choice", "calls", "rule"), [
    ({"type": "auto", "disable_parallel_tool_use": True}, 1, "- If a function should run next"),
    ({"type": "any"}, 2, "You must call at least one"),
    ({"type": "tool", "name": "get_weather"}, 2, "You must call `get_weather` next"),
    ({"type": "none"}, 0, None),
])
def test_tool_choice(api: TestClient, driver: ScriptedDriver, choice: dict[str, Any], calls: int,
                     rule: str | None):
    driver.script = [TWO_CALLS]
    res = _post(api, tools=[WEATHER], tool_choice=choice).json()
    assert sum(b["type"] == "tool_use" for b in res["content"]) == calls
    if rule:
        assert rule in driver.seen[0].prompt
    else:
        assert "get_weather" not in driver.seen[0].prompt


def test_images_are_attached(api: TestClient, driver: ScriptedDriver):
    driver.script = ["ok"]
    source = {"type": "base64", "media_type": "image/png",
              "data": base64.b64encode(b"\x89PNG-x").decode()}
    res = _post(api, messages=[{"role": "user", "content": [
        {"type": "image", "source": source}, {"type": "text", "text": "what?"}]}])
    assert res.status_code == 200
    assert [i.data for i in driver.seen[0].images] == [b"\x89PNG-x"]


@pytest.mark.parametrize("stream", [False, True])
def test_stop_sequence_cuts_the_reply(api: TestClient, driver: ScriptedDriver, stream: bool):
    driver.script = ["one ST", "OP two"]
    res = _post(api, stop_sequences=["STOP"], stream=stream)
    if stream:
        events = _events(res.text)
        assert [e["delta"]["text"] for e in events if e["type"] == "content_block_delta"] == ["one "]
        delta = next(e["delta"] for e in events if e["type"] == "message_delta")
    else:
        delta = res.json()
        assert delta["content"][0]["text"] == "one "
    assert (delta["stop_reason"], delta["stop_sequence"]) == ("stop_sequence", "STOP")


def test_structured_output_is_bare_json(api: TestClient, driver: ScriptedDriver):
    driver.script = ['json\n\n```\n{"title": "Hi"}\n```']
    schema = {"type": "object", "properties": {"title": {"type": "string"}}}
    res = _post(api, output_config={"format": {"type": "json_schema", "schema": schema}})
    assert json.loads(res.json()["content"][0]["text"]) == {"title": "Hi"}
    assert '"title"' in driver.seen[0].prompt


@pytest.mark.parametrize(("error", "status", "kind"), [
    (UpstreamQuotaError("used up"), 429, "rate_limit_error"),
    (UpstreamTimeout("too slow"), 504, "timeout_error"),
])
@pytest.mark.parametrize("stream", [False, True])
def test_failures_before_any_text_are_http_errors(  # noqa: PLR0913
        api: TestClient, driver: ScriptedDriver, error: Exception, status: int, kind: str,
        stream: bool):
    driver.script = [error]
    res = _post(api, stream=stream)
    assert res.status_code == status
    assert res.json()["type"] == "error"
    assert res.json()["error"]["type"] == kind


def test_failure_mid_stream_is_an_error_event_and_logged(
        api: TestClient, driver: ScriptedDriver, admin: dict[str, str]):
    driver.script = ["partial", UpstreamTimeout("cut off")]
    events = _events(_post(api, stream=True).text)
    assert events[-1] == {"type": "error", "error": {"type": "timeout_error", "message": "cut off"}}
    assert "message_stop" not in [e["type"] for e in events]
    assert "cut off" in api.get("/admin/requests", headers=admin).text


def test_silent_stream_sends_pings(settings: Settings, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(messages_route, "PING_INTERVAL", 0.005)
    with TestClient(create_app(settings, MockDriver(delay=0.03))) as api:
        events = _events(_post(api, stream=True, tools=[WEATHER]).text)
    kinds = [e["type"] for e in events]
    assert kinds.count("ping") > 3
    assert kinds[0] == "message_start"
    assert kinds[-1] == "message_stop"


def test_bad_requests_use_the_anthropic_error_shape(api: TestClient):
    no_key = api.post("/v1/messages", json={"messages": [{"role": "user", "content": "hi"}]})
    assert (no_key.status_code, no_key.json()["error"]["type"]) == (401, "authentication_error")
    empty = _post(api, messages=[])
    assert (empty.status_code, empty.json()["type"]) == (400, "error")
    pdf = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": ""}}
    res = _post(api, messages=[{"role": "user", "content": [pdf]}])
    assert (res.status_code, res.json()["error"]["type"]) == (400, "invalid_request_error")
    other = api.post("/v1/chat/completions", json={"messages": []})
    assert "code" in other.json()["error"], "the OpenAI routes keep their own shape"


async def test_sdk_count_tokens_grows_with_tools(api: TestClient):
    async with _sdk(api) as sdk:
        ask: Any = {"model": "claude-opus-5-6", "messages": [{"role": "user", "content": "hi"}]}
        plain = await sdk.messages.count_tokens(**ask)
        tooled = await sdk.messages.count_tokens(**ask, tools=[WEATHER])
    assert 0 < plain.input_tokens < tooled.input_tokens


def test_server_tools_are_not_offered():
    assert to_tools([{"type": "web_search_20260318", "name": "web_search"}], None) is None


def test_broken_arguments_still_make_a_call():
    tools = to_tools([WEATHER], None)
    text = '```json\n{"tool_calls": [{"name": "get_weather", "arguments": "nope"}]}\n```'
    blocks, reason, _ = reply_blocks(text, tools=tools)
    assert reason == "tool_use"
    assert blocks[0]["input"] == {}


def test_tool_search_result_names_the_function():
    out = to_messages(None, [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": [
            {"type": "tool_reference", "tool_name": "WebFetch"}]}]}])
    assert "WebFetch" in out[0]["content"][0]["text"]


def test_mid_conversation_system_message_is_kept():
    out = to_messages(None, [{"role": "user", "content": "a"}, {"role": "system", "content": "b"}])
    assert [m["role"] for m in out] == ["user", "system"]
