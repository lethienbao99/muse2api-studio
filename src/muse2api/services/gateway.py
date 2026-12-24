"""Gateway: runs driver calls on pooled accounts with automatic failover."""

from __future__ import annotations

import asyncio
import logging
import time
import types
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from functools import wraps
from typing import Any, TypeVar, cast

from ..accounts.model import Account
from ..accounts.pool import AccountPool, Lease
from ..core.quota import reset_time
from ..drivers.base import (
    ChatRequest,
    ImageRequest,
    MediaResult,
    MuseDriver,
    MusicRequest,
    VideoRequest,
)
from ..errors import AccountBusy, UpstreamError, UpstreamQuotaError
from .clips import ClipLog, mp4_seconds
from .request_log import note_account

log = logging.getLogger(__name__)
T = TypeVar("T")

_ANONYMOUS = Account(id="anonymous", label="driver without accounts")


_T = TypeVar("_T")


class _AsyncContextManager(AbstractAsyncContextManager[_T]):
    """Compact async-context-manager decorator (stdlib-compatible semantics)."""

    def __init__(self, func: Callable[..., AsyncIterator[_T]], args: tuple[Any, ...],
                 kwargs: dict[str, Any]) -> None:
        self._func = func
        self._args = args
        self._kwargs = kwargs
        self._agen: AsyncGenerator[_T, Any] | None = None

    async def __aenter__(self) -> _T:
        agen = self._func(*self._args, **self._kwargs)
        self._agen = cast(AsyncGenerator[_T, Any], agen)
        return await self._agen.__anext__()

    async def __aexit__(self, typ: type[BaseException] | None,
                        value: BaseException | None,
                        traceback: types.TracebackType | None) -> bool:
        if self._agen is None:
            return False
        try:
            if typ is not None:
                await self._agen.athrow(cast(BaseException, value))
            else:
                await self._agen.__anext__()
        except StopAsyncIteration:
            return False
        except BaseException as exc:
            if typ is not None and issubclass(typ, type(exc)):
                return False
            raise
        return False


def _asynccontextmanager(
    func: Callable[..., AsyncIterator[_T]],
) -> Callable[..., _AsyncContextManager[_T]]:
    @wraps(func)
    def helper(*args: Any, **kwargs: Any) -> _AsyncContextManager[_T]:
        return _AsyncContextManager(func, args, kwargs)

    return helper


class Gateway:
    def __init__(self, pool: AccountPool, driver: MuseDriver, *, max_failover: int = 2,
                 clips: ClipLog | None = None) -> None:
        self.pool = pool
        self.driver = driver
        self.max_failover = max_failover
        self.clips = clips
        self._reset_reads: dict[str, asyncio.Task[None]] = {}

    _RESET_READ_TRIES = 6
    _RESET_READ_PAUSE = 30.0

    def _read_reset_soon(self, account: Account) -> None:
        """In the background, replace the default quota block by the real reset date."""
        if account.id in self._reset_reads or not self.driver.capabilities.quota:
            return
        task = asyncio.create_task(self._read_reset(account), name=f"quota-reset:{account.id}")
        self._reset_reads[account.id] = task
        task.add_done_callback(lambda _t: self._reset_reads.pop(account.id, None))

    async def shutdown(self) -> None:
        reads = list(self._reset_reads.values())
        for task in reads:
            task.cancel()
        await asyncio.gather(*reads, return_exceptions=True)

    async def _read_reset(self, account: Account) -> None:
        for attempt in range(self._RESET_READ_TRIES):
            if attempt:
                await asyncio.sleep(self._RESET_READ_PAUSE)
            try:
                snapshot = await self.driver.quota(account)
            except AccountBusy:  # its tabs are serving requests
                continue
            except Exception as exc:  # noqa: BLE001 - the default block stays in place
                log.warning("could not read the quota reset of %s: %s", account.id, exc)
                return
            await self.pool.align_quota_blocks(
                account.id, reset_time(snapshot.get("resets_at"), time.time()))
            return

    @_asynccontextmanager
    async def _lease(self, exclude: list[str], hint: str | None,
                     kind: str | None = None) -> AsyncIterator[Lease]:
        if not self.driver.requires_account and not self.pool.all():
            note_account(_ANONYMOUS.id)
            yield Lease(_ANONYMOUS)
            return
        lease: Lease | None = None
        try:
            async with self.pool.lease(exclude=exclude, hint=hint, kind=kind) as lease:
                note_account(lease.account.id)
                yield lease
        finally:
            # After the release, so the pool's default block is there to be moved.
            if kind and lease is not None and type(lease.error) is UpstreamQuotaError:
                self._read_reset_soon(lease.account)

    def _should_retry(self, exc: UpstreamError, attempt: int, tried: list[str],
                      kind: str | None = None) -> bool:
        # With no other account to switch to, a retry would only replace the real
        # error with "no usable account in pool".
        return (exc.retryable and attempt < self.max_failover
                and self.pool.has_alternative(tried, kind))

    async def chat_stream(self, req: ChatRequest) -> AsyncIterator[str]:
        tried: list[str] = []
        for attempt in range(self.max_failover + 1):
            async with self._lease(tried, req.conversation_hint) as lease:
                emitted = False
                try:
                    async for delta in self.driver.chat_stream(lease.account, req):
                        emitted = True
                        yield delta
                except UpstreamError as exc:
                    lease.fail(exc)
                    tried.append(lease.account.id)
                    # Once text reached the client we cannot transparently switch accounts.
                    if emitted or not self._should_retry(exc, attempt, tried):
                        raise
                    log.warning("chat failed on %s (%s), failing over", lease.account.id, exc)
                    continue
                return

    async def chat_complete(self, req: ChatRequest) -> str:
        """Non-streaming chat: the driver's final reply text, with failover."""
        return await self._run(lambda acc: self.driver.chat_complete(acc, req),
                               hint=req.conversation_hint)

    async def _run(self, fn: Callable[[Account], Awaitable[T]], hint: str | None = None,
                   kind: str | None = None) -> T:
        tried: list[str] = []
        for attempt in range(self.max_failover + 1):
            async with self._lease(tried, hint, kind) as lease:
                try:
                    return await fn(lease.account)
                except UpstreamError as exc:
                    lease.fail(exc)
                    tried.append(lease.account.id)
                    if not self._should_retry(exc, attempt, tried, kind):
                        raise
                    log.warning("call failed on %s (%s), failing over", lease.account.id, exc)
        message = "unreachable"
        raise AssertionError(message)

    async def generate_image(self, req: ImageRequest) -> list[MediaResult]:
        return await self._run(lambda acc: self.driver.generate_image(acc, req))

    async def generate_video(self, req: VideoRequest) -> MediaResult:
        async def make(acc: Account) -> MediaResult:
            try:
                result = await self.driver.generate_video(acc, req)
            except UpstreamQuotaError as exc:
                # The exact type: a subclass means the account may not make video at all.
                if self.clips and type(exc) is UpstreamQuotaError:
                    self.clips.add(acc.id, "limit")
                raise
            if self.clips:
                self.clips.add(acc.id, "ok", mp4_seconds(result.data) or req.duration or 5)
            return result

        return await self._run(make, kind="video")

    async def generate_music(self, req: MusicRequest) -> MediaResult:
        return await self._run(lambda acc: self.driver.generate_music(acc, req), kind="audio")
