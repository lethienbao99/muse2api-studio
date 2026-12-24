"""An account out of video quota is kept off video until the reset muse.ai shows."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from muse2api.accounts import Account, AccountPool, JsonAccountStore
from muse2api.core.quota import reset_time
from muse2api.drivers.base import VideoRequest
from muse2api.drivers.mock import MockDriver
from muse2api.errors import AccountBusy, UpstreamQuotaError
from muse2api.services.gateway import Gateway


def _ts(*parts: int) -> float:
    return datetime(*parts).timestamp()  # type: ignore[arg-type]


@pytest.mark.parametrize(("text", "expected"), [
    ("Dec 27", _ts(2026, 12, 27)),
    ("December 27 at 3:30 PM", _ts(2026, 12, 27, 15, 30)),
    ("27 Dec", _ts(2026, 12, 27)),
    ("12月27日", _ts(2026, 12, 27)),
    ("Jan 2", _ts(2027, 1, 2)),  # over New Year
    ("Dec 23", _ts(2026, 12, 23)),  # today
    ("Mar 5", None),  # no weekly reset is that far away
    ("Feb 30", None),
    ("soon", None),
    (None, None),
])
def test_reset_time(text: str | None, expected: float | None):
    assert reset_time(text, _ts(2026, 12, 23, 12, 0)) == expected


class _OutOfVideo(MockDriver):
    def __init__(self, resets_at: str | None, busy: int = 0) -> None:
        super().__init__(delay=0)
        self.resets_at, self.busy = resets_at, busy

    async def generate_video(self, account: Account, req: VideoRequest) -> Any:
        raise UpstreamQuotaError("weekly video generation limit")

    async def quota(self, account: Account) -> dict[str, Any]:
        if self.busy:
            self.busy -= 1
            raise AccountBusy("serving a request")
        return {"resets_at": self.resets_at}


async def _block_after_failure(tmp_path: Path, driver: MockDriver) -> tuple[AccountPool, float]:
    pool = AccountPool(JsonAccountStore(tmp_path / "acc.json"), acquire_timeout=0.2)
    await pool.upsert(Account(id="a0", cookies={"hatch_sess": "x"}))
    gateway = Gateway(pool, driver)
    gateway._RESET_READ_PAUSE = 0  # type: ignore[misc]
    with pytest.raises(UpstreamQuotaError):
        await gateway.generate_video(VideoRequest(prompt="x", model="muse-video"))
    await asyncio.gather(*gateway._reset_reads.values())
    acc = pool.get("a0")
    assert acc is not None
    return pool, acc.meta["quota_blocked_until"]["video"]


async def test_the_block_moves_to_the_reset_date_even_if_the_account_is_busy_first(tmp_path: Path):
    day = datetime.fromtimestamp(time.time() + 4 * 86400)
    _, until = await _block_after_failure(tmp_path, _OutOfVideo(day.strftime("%b %d"), busy=2))
    assert until == day.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


async def test_on_the_reset_day_it_is_retried_every_few_hours(tmp_path: Path):
    _, until = await _block_after_failure(tmp_path, _OutOfVideo(time.strftime("%b %d")))
    assert 2.9 * 3600 < until - time.time() <= 3 * 3600


async def test_without_a_date_the_default_block_stays_and_a_reset_is_not_undone(tmp_path: Path):
    pool, until = await _block_after_failure(tmp_path, _OutOfVideo(None))
    assert 23.9 * 3600 < until - time.time() <= 24 * 3600
    acc = pool.get("a0")
    assert acc is not None
    del acc.meta["quota_blocked_until"]  # the user pressed Reset
    await pool.align_quota_blocks("a0", time.time() + 86400)
    assert "quota_blocked_until" not in acc.meta
