"""How many images a batch makes at once follows the images wanted and the accounts ready."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from typing import Any

import pytest

from muse2api.accounts import Account, AccountPool, AccountStatus, JsonAccountStore
from muse2api.batch.models import BatchOptions, ItemDraft, ItemStatus
from muse2api.batch.runner import BatchMaker
from muse2api.drivers.base import MediaResult
from muse2api.drivers.mock import MockDriver
from muse2api.errors import UpstreamQuotaError
from muse2api.services.gateway import Gateway


class _Driver(MockDriver):
    """Counts images in flight; accounts in ``empty`` are out of quota."""

    requires_account = True

    def __init__(self, empty: tuple[str, ...] = ()) -> None:
        super().__init__(delay=0)
        self.empty = empty
        self.running = self.peak = 0
        self.used: Counter[str] = Counter()

    async def generate_image(self, account: Account, req: Any) -> list[MediaResult]:
        if account.id in self.empty:
            raise UpstreamQuotaError("usage limit")
        self.running += 1
        self.peak = max(self.peak, self.running)
        self.used[account.id] += 1
        await asyncio.sleep(0.02)
        self.running -= 1
        return [MediaResult(data=b"\x89PNG", mime="image/png", kind="image")]


async def _maker(settings: Any, accounts: int, driver: _Driver) -> BatchMaker:
    settings.ensure_dirs()
    pool = AccountPool(JsonAccountStore(settings.accounts_file), acquire_timeout=1,
                       max_concurrency=4)
    for i in range(accounts):
        await pool.upsert(Account(id=f"a{i}", cookies={"hatch_sess": "x"}))
    return BatchMaker(settings, Gateway(pool, driver))


async def _run(maker: BatchMaker, items: int, per_item: int = 1) -> Any:
    batch = maker.create(BatchOptions(
        per_item=per_item, items=[ItemDraft(prompt=f"picture {i}") for i in range(items)]))
    await maker._runs[batch.id]
    return batch


@pytest.mark.parametrize(("accounts", "images", "at_once"), [
    (3, 20, 6), (10, 20, 10), (10, 4, 4), (3, 1, 1), (1, 20, 2),
])
async def test_images_at_once(settings: Any, accounts: int, images: int, at_once: int):
    driver = _Driver()
    batch = await _run(await _maker(settings, accounts, driver), images)
    assert driver.peak == at_once
    assert all(it.status == ItemStatus.DONE for it in batch.items)
    assert len(driver.used) == min(accounts, images)
    assert max(driver.used.values()) - min(driver.used.values()) <= 1  # shared evenly


async def test_several_images_of_one_item_run_side_by_side(settings: Any):
    driver = _Driver()
    batch = await _run(await _maker(settings, 4, driver), 1, per_item=4)
    assert driver.peak == 4 and len(batch.items[0].images) == 4


async def test_the_batch_goes_on_with_the_accounts_that_have_quota(settings: Any):
    """More empty accounts than the gateway's failover tries must not end the batch."""
    driver = _Driver(empty=("a0", "a1", "a2", "a3", "a4"))
    batch = await _run(await _maker(settings, 6, driver), 12)
    assert all(it.status == ItemStatus.DONE for it in batch.items), batch.warnings
    assert set(driver.used) == {"a5"} and not batch.warnings


async def test_ready_accounts_and_the_video_and_fixed_limits(settings: Any):
    maker = await _maker(settings, 4, _Driver())
    pool = maker.gateway.pool
    pool.get("a0").enabled = False  # type: ignore[union-attr]
    pool.get("a1").meta["quota_blocked_until"] = {"video": time.time() + 999}  # type: ignore[union-attr]
    pool.get("a2").status = AccountStatus.INVALID  # type: ignore[union-attr]
    assert pool.ready_count() == 2 and pool.ready_count("video") == 1
    assert maker._parallel("image", 20) == (4, 2)
    assert maker._parallel("video", 20) == (1, 1)
    settings.batch_max_parallel = 3
    assert maker._parallel("image", 20) == (3, 2)
