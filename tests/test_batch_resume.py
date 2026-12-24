from unittest.mock import AsyncMock, Mock

import pytest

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
