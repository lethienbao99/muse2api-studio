"""Keep-alive comments must go out while the reply is awaited, not together with it."""

from __future__ import annotations

import asyncio
from contextlib import aclosing

import pytest

from muse2api.api.heartbeat import wait_first
from muse2api.errors import UpstreamError


async def test_beats_arrive_before_the_first_text():
    ready = asyncio.Event()

    async def reply():
        await ready.wait()
        yield "hello"
        yield " world"

    stream = reply()
    async with aclosing(wait_first(stream, 0.01)) as waiting:
        # The reply cannot start before this beat has been received.
        assert await asyncio.wait_for(anext(waiting), 2) is None
        ready.set()
        rest = [x async for x in waiting if x is not None]
    assert rest == ["hello"]
    assert [x async for x in stream] == [" world"]


async def test_empty_and_failed_replies():
    async def empty():
        return
        yield

    async def failing():
        raise UpstreamError("boom")
        yield

    assert [x async for x in wait_first(empty(), 1)] == [""]
    with pytest.raises(UpstreamError):
        await anext(wait_first(failing(), 1))


async def test_client_leaving_early_lets_the_stream_close():
    closed = []

    async def never():
        try:
            await asyncio.Event().wait()
            yield "x"
        finally:
            closed.append(True)

    stream = never()
    async with aclosing(wait_first(stream, 0.01)) as waiting:
        assert await anext(waiting) is None
    await stream.aclose()
    assert closed == [True]
