import asyncio

import pytest

from muse2api import deadline as module

EACH = pytest.mark.parametrize("deadline", [module.deadline, module._deadline], ids=["used", "py310"])


@EACH
async def test_deadline_raises_the_builtin_timeout_error(deadline):
    with pytest.raises(TimeoutError):
        async with deadline(0.01):
            await asyncio.sleep(5)


@EACH
async def test_finished_work_is_not_cancelled_later(deadline):
    async with deadline(0.01):
        pass
    await asyncio.sleep(0.05)


@EACH
async def test_cancellation_is_kept_when_the_work_completes_at_the_same_moment(deadline):
    work = asyncio.get_running_loop().create_future()
    went_on = False

    async def run() -> None:
        nonlocal went_on
        async with deadline(5):
            await work
        went_on = True

    task = asyncio.create_task(run())
    await asyncio.sleep(0)
    work.set_result(None)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not went_on
