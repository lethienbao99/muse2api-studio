from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from muse2api.accounts import Account, AccountPool, AccountStatus, JsonAccountStore
from muse2api.drivers.base import ChatRequest
from muse2api.drivers.mock import MockDriver
from muse2api.errors import NoAccountAvailable, UpstreamAuthError, UpstreamError
from muse2api.services.gateway import Gateway


async def _pool(tmp_path: Path, n=2, **kw):
    pool = AccountPool(JsonAccountStore(tmp_path / "acc.json"), acquire_timeout=0.2, **kw)
    for i in range(n):
        await pool.upsert(Account(id=f"a{i}", cookies={"hatch_sess": "x"}))
    return pool


async def test_empty_pool_raises(tmp_path: Path):
    pool = await _pool(tmp_path, n=0)
    with pytest.raises(NoAccountAvailable):
        await pool.acquire()


async def test_lru_spreads_load(tmp_path: Path):
    pool = await _pool(tmp_path, strategy="lru")
    first = await pool.acquire()
    await pool.release(first)
    second = await pool.acquire()
    assert first.id != second.id


async def test_concurrency_limit_waits_then_times_out(tmp_path: Path):
    pool = await _pool(tmp_path, n=1)
    held = await pool.acquire()
    with pytest.raises(NoAccountAvailable, match="busy"):
        await pool.acquire()
    waiter = asyncio.create_task(pool.acquire())
    await asyncio.sleep(0.05)
    await pool.release(held)
    assert (await waiter).id == held.id


async def test_auth_error_invalidates(tmp_path: Path):
    pool = await _pool(tmp_path, n=1)
    with pytest.raises(UpstreamAuthError):
        async with pool.lease():
            raise UpstreamAuthError("bad cookie")
    assert pool.get("a0").status == AccountStatus.INVALID  # type: ignore[attr-defined]
    with pytest.raises(NoAccountAvailable):
        await pool.acquire()


async def test_persistence_roundtrip(tmp_path: Path):
    await _pool(tmp_path, n=2)
    reloaded = AccountPool(JsonAccountStore(tmp_path / "acc.json"))
    await reloaded.load()
    assert {a.id for a in reloaded.all()} == {"a0", "a1"}


class _FlakyDriver(MockDriver):
    requires_account = True

    def __init__(self, bad: set[str]):
        super().__init__(delay=0)
        self.bad = bad

    async def chat_stream(self, account, req):
        if account.id in self.bad:
            raise UpstreamError("boom")
        async for d in super().chat_stream(account, req):
            yield d


async def test_gateway_fails_over(tmp_path: Path):
    pool = await _pool(tmp_path, n=2, strategy="round_robin")
    gw = Gateway(pool, _FlakyDriver({"a0"}), max_failover=2)
    text = "".join([d async for d in gw.chat_stream(ChatRequest(prompt="hi", model="m"))])
    assert "hi" in text
    assert pool.get("a0").status == AccountStatus.COOLING  # type: ignore[attr-defined]
    assert pool.get("a1").success_count == 1  # type: ignore[attr-defined]


async def test_single_account_failure_keeps_original_error(tmp_path: Path):
    pool = await _pool(tmp_path, n=1)
    driver = _FlakyDriver({"a0"})
    gw = Gateway(pool, driver, max_failover=2)
    # No other account: no pointless retry that would hide "boom" behind NoAccountAvailable.
    with pytest.raises(UpstreamError, match="boom"):
        _ = [d async for d in gw.chat_stream(ChatRequest(prompt="hi", model="m"))]
    assert pool.get("a0").fail_count == 1  # type: ignore[attr-defined]


async def test_acquire_waits_for_cooldown_to_end(tmp_path: Path):
    pool = await _pool(tmp_path, n=1)
    acc = pool.get("a0")
    acc.status, acc.cooldown_until = AccountStatus.COOLING, time.time() + 0.1  # type: ignore[attr-defined]
    got = await pool.acquire()  # acquire_timeout is 0.2s, cooldown ends after 0.1s
    assert got.id == "a0"


async def test_acquire_fails_fast_when_cooldown_outlasts_timeout(tmp_path: Path):
    pool = await _pool(tmp_path, n=1)
    acc = pool.get("a0")
    acc.status, acc.cooldown_until = AccountStatus.COOLING, time.time() + 60  # type: ignore[attr-defined]
    started = time.monotonic()
    with pytest.raises(NoAccountAvailable, match="cooling"):
        await pool.acquire()
    assert time.monotonic() - started < 0.1


async def test_timeout_does_not_cool_the_account(tmp_path: Path):
    from muse2api.errors import UpstreamTimeout

    pool = await _pool(tmp_path, n=1)
    with pytest.raises(UpstreamTimeout):
        async with pool.lease():
            raise UpstreamTimeout("video generation timed out")
    acc = pool.get("a0")
    assert acc.status == AccountStatus.ACTIVE and acc.fail_count == 1  # type: ignore[attr-defined]
    assert (await pool.acquire()).id == "a0"


async def test_other_upstream_errors_still_cool_down(tmp_path: Path):
    pool = await _pool(tmp_path, n=1, cooldown=30)
    with pytest.raises(UpstreamError):
        async with pool.lease():
            raise UpstreamError("browser error")
    assert pool.get("a0").status == AccountStatus.COOLING  # type: ignore[attr-defined]


async def test_video_quota_blocks_only_video(tmp_path: Path):
    from muse2api.errors import UpstreamQuotaError

    pool = await _pool(tmp_path, n=1)
    with pytest.raises(UpstreamQuotaError):
        async with pool.lease(kind="video"):
            raise UpstreamQuotaError("weekly video generation limit")
    acc = pool.get("a0")
    assert acc is not None and acc.status == AccountStatus.ACTIVE
    assert acc.meta["quota_blocked_until"]["video"] > time.time() + 3600
    # chat and images still run on it
    async with pool.lease() as lease:
        assert lease.account.id == "a0"
    async with pool.lease(kind="image") as lease:
        assert lease.account.id == "a0"
    # video fails fast with a clear reason instead of retrying the same account
    with pytest.raises(NoAccountAvailable, match="out of video quota"):
        await pool.acquire(kind="video")


async def test_video_quota_moves_video_to_other_account(tmp_path: Path):
    from muse2api.errors import UpstreamQuotaError

    pool = await _pool(tmp_path, n=2)
    with pytest.raises(UpstreamQuotaError):
        async with pool.lease(kind="video") as lease:
            first = lease.account.id
            raise UpstreamQuotaError("limit reached")
    for _ in range(3):
        async with pool.lease(kind="video") as lease:
            assert lease.account.id != first
    assert not pool.has_alternative({a for a in ("a0", "a1") if a != first}, "video")


async def test_quota_without_kind_still_cools_whole_account(tmp_path: Path):
    from muse2api.errors import UpstreamQuotaError

    pool = await _pool(tmp_path, n=1)
    with pytest.raises(UpstreamQuotaError):
        async with pool.lease():
            raise UpstreamQuotaError("usage limit")
    assert pool.get("a0").status == AccountStatus.COOLING  # type: ignore[union-attr]


async def test_a_kind_the_account_can_never_do_stays_blocked_until_reset(tmp_path: Path):
    from muse2api.errors import UpstreamUnsupportedError

    pool = await _pool(tmp_path, n=2, quota_block=0)  # a quota block would expire at once
    with pytest.raises(UpstreamUnsupportedError):
        async with pool.lease(kind="video") as lease:
            first = lease.account.id
            raise UpstreamUnsupportedError("not available in its country or region")
    for _ in range(3):
        async with pool.lease(kind="video") as lease:
            assert lease.account.id != first
    acc = pool.get(first)
    assert acc is not None and acc.status == AccountStatus.ACTIVE
    assert acc.meta["unsupported_kinds"] == ["video"] and "quota_blocked_until" not in acc.meta
    async with pool.lease(kind="image", exclude=[lease.account.id]) as image:
        assert image.account.id == first
    lease.account.meta["unsupported_kinds"] = ["video"]
    with pytest.raises(NoAccountAvailable, match="no account can generate video"):
        await pool.acquire(kind="video")


def test_reset_clears_the_unsupported_mark(client: TestClient, admin: dict[str, str]):
    r = client.post("/admin/accounts", headers=admin, json={"cookies": {"hatch_sess": "x"}})
    acc_id = r.json()["account"]["id"]
    acc = client.app.state.services.pool.get(acc_id)  # type: ignore[attr-defined]
    acc.meta["unsupported_kinds"] = ["video"]
    r = client.post(f"/admin/accounts/{acc_id}/reset", headers=admin)
    assert "unsupported_kinds" not in r.json()["account"]["meta"]


async def test_finished_request_survives_a_failed_save(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pool = AccountPool(JsonAccountStore(tmp_path / "acc.json"))
    await pool.upsert(Account(id="a", cookies={"hatch_sess": "x"}))

    async def locked(_accounts: list[Account]) -> None:
        raise PermissionError("in use by another program")

    with monkeypatch.context() as m:
        m.setattr(pool.store, "save", locked)
        async with pool.lease() as lease:
            result = lease.account.id
    assert result == "a"
    assert pool.stats()["inflight"] == 0
    await pool.persist()
    assert (await pool.store.load())[0].success_count == 1
