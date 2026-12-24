"""``async with deadline(seconds):`` - ``asyncio.timeout`` for Python 3.10 too.

``asyncio.wait_for`` is not a replacement: before Python 3.12 it drops a cancellation that
arrives as the awaited work completes, so a stopped task would go on running.
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator


@contextlib.asynccontextmanager
async def _deadline(seconds: float) -> AsyncIterator[None]:
    task = asyncio.current_task()
    expired = False

    def expire() -> None:
        nonlocal expired
        expired = True
        if task:
            task.cancel()

    timer = asyncio.get_running_loop().call_later(seconds, expire)
    try:
        yield
    except asyncio.CancelledError:
        if expired:
            raise TimeoutError from None
        raise
    finally:
        timer.cancel()


if sys.version_info >= (3, 11):
    deadline = asyncio.timeout
else:
    deadline = _deadline
