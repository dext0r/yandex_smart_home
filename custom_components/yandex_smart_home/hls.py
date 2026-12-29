"""Implement HLS views for the video player used by the Yandex apps.

Home Assistant counts media timestamps (tfdt) from the start of the stream. Since December 2026 the player downloads
such segments but does not render them, so media timestamps are shifted to the wall clock.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, Final, cast, override
from weakref import WeakKeyDictionary

from aiohttp import web
from homeassistant.components.stream.const import HLS_PROVIDER
from homeassistant.components.stream.hls import (
    HlsInitView,
    HlsMasterPlaylistView,
    HlsPartView,
    HlsPlaylistView,
    HlsSegmentView,
)
from homeassistant.core import HomeAssistant, callback

if TYPE_CHECKING:
    from homeassistant.components.stream import Stream
    from homeassistant.components.stream.core import Segment

HLS_URL_PREFIX: Final = "/api/yandex_smart_home/hls/{token}"
_ROUTE_PREFIX: Final = HLS_URL_PREFIX.replace("{token}", "{token:[a-f0-9]+}")

# Difference in seconds between the wall clock and media timestamps, by access token and stream_id.
# It must be the same for all segments, otherwise there will be gaps between them.
# Home Assistant issues a new access token each time the stream is started or resumed after being idle.
_time_offsets: WeakKeyDictionary[Stream, dict[tuple[str | None, int], float]] = WeakKeyDictionary()


def _find_boxes(
    data: bytes | bytearray, path: str, start: int = 0, end: int | None = None
) -> Iterator[tuple[int, int]]:
    """Find MP4 boxes by path, return positions of their content."""
    box_type, _, child_path = path.partition("/")
    end = len(data) if end is None else end
    while start + 8 <= end:
        size = int.from_bytes(data[start : start + 4])
        if size < 8:
            return

        if data[start + 4 : start + 8] == box_type.encode():
            if child_path:
                yield from _find_boxes(data, child_path, start + 8, start + size)
            else:
                yield start + 8, start + size

        start += size


def _get_timescales(init: bytes) -> dict[int, int]:
    """Return timescales of tracks by track id."""
    timescales: dict[int, int] = {}
    for trak in _find_boxes(init, "moov/trak"):
        tkhd, _ = next(_find_boxes(init, "tkhd", *trak))
        mdhd, _ = next(_find_boxes(init, "mdia/mdhd", *trak))
        # version and flags, then creation and modification times: 64-bit in version 1, 32-bit in version 0
        track_id = tkhd + (20 if init[tkhd] == 1 else 12)
        timescale = mdhd + (20 if init[mdhd] == 1 else 12)
        timescales[int.from_bytes(init[track_id : track_id + 4])] = int.from_bytes(init[timescale : timescale + 4])

    return timescales


def _get_timestamps(data: bytes, init: bytes) -> Iterator[tuple[int, int, int, int]]:
    """Return position of media timestamps, their values and timescales."""
    timescales = _get_timescales(init)
    for traf in _find_boxes(data, "moof/traf"):
        tfhd, _ = next(_find_boxes(data, "tfhd", *traf))
        tfdt, end = next(_find_boxes(data, "tfdt", *traf))
        start = tfdt + 4
        yield start, end, int.from_bytes(data[start:end]), timescales[int.from_bytes(data[tfhd + 4 : tfhd + 8])]


def _get_time_offset(stream: Stream, segment: Segment) -> float:
    """Return difference in seconds between the wall clock and media timestamps."""
    time_offsets = _time_offsets.setdefault(stream, {})
    key = (stream.access_token, segment.stream_id)
    if key not in time_offsets:
        for old_key in [k for k in time_offsets if k[0] != stream.access_token]:
            del time_offsets[old_key]

        _, _, timestamp, timescale = next(_get_timestamps(segment.parts[0].data, segment.init))
        time_offsets[key] = segment.start_time.timestamp() - timestamp / timescale

    return time_offsets[key]


def shift_timestamps(stream: Stream, segment: Segment, data: bytes) -> bytes:
    """Shift media timestamps of the segment (or its part) to the wall clock."""
    time_offset = _get_time_offset(stream, segment)
    result = bytearray(data)
    for start, end, timestamp, timescale in _get_timestamps(data, segment.init):
        result[start:end] = (timestamp + round(time_offset * timescale)).to_bytes(end - start)

    return bytes(result)


def _shift_response_timestamps(response: web.StreamResponse, stream: Stream, sequence: str) -> web.StreamResponse:
    """Shift media timestamps in the response of a stock view."""
    segment = stream.add_provider(HLS_PROVIDER).get_segment(int(sequence))
    if segment and isinstance(response, web.Response) and isinstance(response.body, bytes):
        response.body = shift_timestamps(stream, segment, response.body)

    return response


class YandexHlsMasterPlaylistView(HlsMasterPlaylistView):
    """View to serve a master playlist."""

    url = _ROUTE_PREFIX + "/master_playlist.m3u8"
    name = "api:yandex_smart_home:hls:master_playlist"


class YandexHlsPlaylistView(HlsPlaylistView):
    """View to serve a media playlist."""

    url = _ROUTE_PREFIX + "/playlist.m3u8"
    name = "api:yandex_smart_home:hls:playlist"


class YandexHlsInitView(HlsInitView):
    """View to serve init.mp4."""

    url = _ROUTE_PREFIX + "/init.mp4"
    name = "api:yandex_smart_home:hls:init"


class YandexHlsPartView(HlsPartView):
    """View to serve a part of a segment."""

    url = _ROUTE_PREFIX + r"/segment/{sequence:\d+}.{part_num:\d+}.m4s"
    name = "api:yandex_smart_home:hls:part"

    @override
    async def handle(self, request: web.Request, stream: Stream, sequence: str, part_num: str) -> web.Response:
        """Return a part."""
        response = await super().handle(request, stream, sequence, part_num)
        return cast(web.Response, _shift_response_timestamps(response, stream, sequence))


class YandexHlsSegmentView(HlsSegmentView):
    """View to serve a segment."""

    url = _ROUTE_PREFIX + r"/segment/{sequence:\d+}.m4s"
    name = "api:yandex_smart_home:hls:segment"

    @override
    async def handle(self, request: web.Request, stream: Stream, sequence: str, part_num: str) -> web.StreamResponse:
        """Return a segment."""
        response = await super().handle(request, stream, sequence, part_num)
        return _shift_response_timestamps(response, stream, sequence)


@callback
def async_register_hls_views(hass: HomeAssistant) -> None:
    """Register HLS views."""
    hass.http.register_view(YandexHlsMasterPlaylistView())
    hass.http.register_view(YandexHlsPlaylistView())
    hass.http.register_view(YandexHlsInitView())
    hass.http.register_view(YandexHlsPartView())
    hass.http.register_view(YandexHlsSegmentView())
