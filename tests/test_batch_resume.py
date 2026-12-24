import asyncio
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from muse2api.api.routes.batches import get_batch_zip
from muse2api.batch.models import BatchOptions, ItemDraft, ItemStatus
from muse2api.batch.runner import BatchMaker


@pytest.fixture
def maker(settings):
    gateway = Mock()
    gateway.pool.all.return_value = []
    gateway.generate_video = AsyncMock(return_value=Mock(data=b"clip", mime="video/mp4"))
    gateway.generate_image = AsyncMock(return_value=[Mock(data=b"image", mime="image/png")])
    return BatchMaker(settings, gateway)


@pytest.mark.parametrize("extend", [False, True])
async def test_targeted_run_leaves_failed_neighbor_for_resume(maker, extend):
    generate = maker.gateway.generate_video
    generate.side_effect = [generate.return_value, RuntimeError("temporary")]
    batch = maker.create(BatchOptions(kind="video", items=[
        ItemDraft(prompt="morning"), ItemDraft(prompt="night")]))
    await maker._runs[batch.id]
    first, other = batch.items
    generate.side_effect = None
    generate.reset_mock()
    if extend:
        maker.continue_video(batch.id, 1, first.images[0], "later")
    else:
        maker.regenerate(batch.id, 1)
    await maker._runs[batch.id]
    assert generate.await_count == 1
    assert other.status == ItemStatus.FAILED and other.error == "temporary"
    assert batch.items[2].images if extend else len(first.images) == 2
    maker.start(batch.id)
    await maker._runs[batch.id]
    assert generate.await_count == 2 and other.status == ItemStatus.DONE


@pytest.mark.parametrize(("kind", "name"), [
    ("image", "photo.png"), ("video", "frame.jpg"), ("video", "source.mp4"), ("video", "voice.wav"),
])
async def test_missing_reference_fails_before_generation(maker, kind, name):
    batch = maker.create(BatchOptions(kind=kind, items=[ItemDraft(prompt="morning")]))
    item = batch.items[0]
    item.refs = [name]
    await maker._runs[batch.id]
    assert item.status == ItemStatus.FAILED
    assert "Thiếu tệp tham chiếu" in item.error and name in item.error
    maker.gateway.generate_image.assert_not_awaited()
    maker.gateway.generate_video.assert_not_awaited()


@pytest.mark.parametrize("cancel", [True, False])
async def test_resume_owed_extra_after_restart(maker, cancel):
    batch = maker.create(BatchOptions(items=[ItemDraft(prompt="morning")]))
    await maker._runs[batch.id]
    generate = maker.gateway.generate_image
    started = asyncio.Event()

    async def hold(request):
        started.set()
        await asyncio.Event().wait()

    generate.side_effect = hold if cancel else RuntimeError("temporary")
    maker.regenerate(batch.id, 1)
    if cancel:
        await asyncio.wait_for(started.wait(), 1)
        await maker.cancel(batch.id)
    else:
        await maker._runs[batch.id]
    generate.side_effect = None
    restored = BatchMaker(maker.settings, maker.gateway)
    await restored.load()
    for _ in range(2):
        restored.start(batch.id)
        await restored._runs[batch.id]
        assert len(restored.get(batch.id).items[0].images) == 2


async def test_zip_downloads_have_independent_lifetimes(maker):
    batch = maker.create(BatchOptions(items=[ItemDraft(prompt="morning")]))
    await maker._runs[batch.id]
    services = Mock(batches=maker)
    first = get_batch_zip(batch.id, services)
    with await asyncio.to_thread(Path(first.path).open, "rb") as stream:
        second = get_batch_zip(batch.id, services)
        assert first.path != second.path
        assert zipfile.is_zipfile(stream)
    for response in (first, second):
        assert zipfile.is_zipfile(response.path)
        await _send(response)
        assert not await asyncio.to_thread(Path(response.path).exists)


async def _send(response, headers=(), send=None):
    scope = {"type": "http", "method": "GET", "headers": list(headers), "asgi": {"spec_version": "2.4"}}
    await response(scope, AsyncMock(), send or AsyncMock())


async def test_zip_is_removed_when_the_download_ends_early(maker):
    batch = maker.create(BatchOptions(items=[ItemDraft(prompt="morning")]))
    await maker._runs[batch.id]
    services = Mock(batches=maker)
    send = AsyncMock()
    await _send(get_batch_zip(batch.id, services), [(b"range", b"bytes=99999999-")], send)
    assert send.await_args_list[0].args[0]["status"] == 416
    with pytest.raises(RuntimeError):
        await _send(get_batch_zip(batch.id, services), send=AsyncMock(side_effect=RuntimeError("gone")))
    assert not await asyncio.to_thread(lambda: list(maker.dir_of(batch.id).glob("*.zip")))
