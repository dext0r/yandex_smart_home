from unittest.mock import AsyncMock, Mock

from homeassistant.components.camera import StreamType
from homeassistant.components.stream import Stream
from homeassistant.components.stream.core import Part, Segment

from custom_components.yandex_smart_home.helpers import async_wait_for_playable_hls

from . import MockCacheStore, MockStore


async def test_async_load() -> None:
    cache = MockCacheStore()
    assert cache._data == {"attrs": {}}

    await cache.async_load()
    assert cache._data == {"attrs": {}}

    cache._store = MockStore({"foo": {"bar": "buz"}})
    await cache.async_load()
    assert cache._data == {"foo": {"bar": "buz"}}


async def test_cache() -> None:
    cache = MockCacheStore()
    assert cache.get_attr_value("foo", "bar") is None

    cache.save_attr_value("foo", "bar", ["buz"])
    cache._store.saved_mock.assert_called_once()
    cache._store.saved_mock.reset_mock()

    cache.save_attr_value("foo", "bar", ["buz"])
    cache._store.saved_mock.assert_not_called()

    cache.save_attr_value("foo", "bar", [1, 2, 3])
    cache._store.saved_mock.assert_called_once()
    assert cache.get_attr_value("foo", "bar") == [1, 2, 3]


async def test_async_wait_for_playable_hls_no_provider() -> None:
    stream = Mock(spec=Stream)
    stream.outputs.return_value = {}

    assert await async_wait_for_playable_hls(stream, 0.01) is False


async def test_async_wait_for_playable_hls_non_ll_complete() -> None:
    segment = Mock(spec=Segment)
    segment.complete = True
    track = Mock()
    track.stream_settings = Mock(ll_hls=False)
    track.get_segments.return_value = [segment]
    track.part_recv = AsyncMock(return_value=False)

    stream = Mock(spec=Stream)
    stream.outputs.return_value = {StreamType.HLS: track}

    assert await async_wait_for_playable_hls(stream, 0.01) is True
    track.part_recv.assert_not_called()


async def test_async_wait_for_playable_hls_non_ll_waits_for_complete_segment() -> None:
    segment = Mock(spec=Segment)
    segment.complete = False
    track = Mock()
    track.stream_settings = Mock(ll_hls=False)
    track.get_segments.return_value = [segment]

    async def _complete_after_wait(*_args: object, **_kwargs: object) -> bool:
        segment.complete = True
        return True

    track.part_recv = AsyncMock(side_effect=_complete_after_wait)

    stream = Mock(spec=Stream)
    stream.outputs.return_value = {StreamType.HLS: track}

    assert await async_wait_for_playable_hls(stream, 1) is True
    track.part_recv.assert_called_once()


async def test_async_wait_for_playable_hls_non_ll_timeout() -> None:
    segment = Mock(spec=Segment)
    segment.complete = False
    track = Mock()
    track.stream_settings = Mock(ll_hls=False)
    track.get_segments.return_value = [segment]
    track.part_recv = AsyncMock(return_value=False)

    stream = Mock(spec=Stream)
    stream.outputs.return_value = {StreamType.HLS: track}

    assert await async_wait_for_playable_hls(stream, 0.05) is False


async def test_async_wait_for_playable_hls_ll_hls_parts() -> None:
    segment = Mock(spec=Segment)
    segment.complete = False
    segment.parts = [Mock(spec=Part)]
    track = Mock()
    track.stream_settings = Mock(ll_hls=True)
    track.get_segments.return_value = [segment]
    track.part_recv = AsyncMock(return_value=False)

    stream = Mock(spec=Stream)
    stream.outputs.return_value = {StreamType.HLS: track}

    assert await async_wait_for_playable_hls(stream, 0.01) is True
    track.part_recv.assert_not_called()
