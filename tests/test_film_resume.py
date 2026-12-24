from unittest.mock import AsyncMock, Mock

import pytest

from muse2api.film.models import Film, FilmOptions, Shot
from muse2api.film.pipeline import FilmMaker


@pytest.mark.parametrize("clip", [False, True])
async def test_recovered_media_invalidates_cut(settings, clip):
    gateway = AsyncMock()
    gateway.generate_image.return_value = [Mock(data=b"image", mime="image/png")]
    gateway.generate_video.return_value = Mock(data=b"clip", mime="video/mp4")
    maker = FilmMaker(settings, gateway)
    maker._ff = AsyncMock()
    maker._ff.probe.return_value = Mock(has_video=True, duration=4)
    film = Film(options=FilmOptions(idea="Rainy morning"), final="old.mp4", needs_render=False,
                shots=[Shot(n=1, scene_id="s1", image="frame.png" if clip else None),
                       Shot(n=2, scene_id="s1", make=False)])
    maker.save(film)
    if clip:
        await maker._videos(film)
        assert film.shots[0].video
    else:
        await maker._keyframes(film)
        assert film.shots[0].image
    assert not film.shots[1].image
    assert Film.model_validate_json((maker.dir_of(film.id) / "film.json").read_bytes()).needs_render
