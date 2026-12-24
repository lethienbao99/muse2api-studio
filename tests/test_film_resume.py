from unittest.mock import AsyncMock, Mock

import pytest

from muse2api.errors import NotFound
from muse2api.film.models import Character, Dialogue, Film, FilmOptions, FilmStatus, Series, Shot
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


async def test_cancel_before_first_task_turn(settings):
    maker = FilmMaker(settings, AsyncMock())
    film = maker.create(FilmOptions(idea="Rainy morning"))
    await maker.cancel(film.id)
    assert film.status == FilmStatus.CANCELLED
    assert film.id not in maker._runs
    restored = FilmMaker(settings, AsyncMock())
    await restored.load()
    assert restored.get(film.id).status == FilmStatus.CANCELLED


async def test_series_deleted_while_drawing_stays_deleted(settings):
    maker = FilmMaker(settings, AsyncMock())
    series = Series(title="Mưa", characters=[Character(id="c1", name="An")])
    maker.save_series(series)

    async def draw(_req):
        maker.delete_series(series.id)
        return [Mock(data=b"image", mime="image/png")]

    maker.gateway.generate_image = draw
    with pytest.raises(NotFound):
        await maker.draw_series_character(series, "c1")
    assert series.id not in maker.series
    assert not (maker.root / series.id).exists()


def test_editing_the_first_line_keeps_its_time(settings):
    maker = FilmMaker(settings, AsyncMock())
    film = Film(options=FilmOptions(idea="Rainy morning"), status=FilmStatus.SUCCEEDED,
                shots=[Shot(n=1, scene_id="s1",
                            dialogue=Dialogue(speaker="narrator", text="old", at=4))])
    maker.films[film.id] = film
    line = maker.update_shot(film.id, 1, {"dialogue": "new"}).shots[0].dialogue
    assert (line.text, line.at) == ("new", 4)
