"""Keep an SSE connection alive while the first text of a reply is awaited."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

KEEPALIVE = b": keepalive\n\n"


async def wait_first(stream: AsyncIterator[str], interval: float) -> AsyncIterator[str | None]:
    """``None`` for every ``interval`` seconds without text, then the first delta ("" when
    the stream ends without one). Wrap it in ``contextlib.aclosing``: ``stream`` cannot be
    closed while a read is still pending."""

    async def read() -> str:
        return await anext(stream, "")

    pending = asyncio.ensure_future(read())
    try:
        while not (await asyncio.wait({pending}, timeout=interval))[0]:
            yield None
        yield pending.result()
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.wait({pending})
