"""HLS views for Yandex streams.

HA's master/media playlist views wait for two segments before responding (in LL-HLS mode the last one is
still being written). Without LL-HLS a segment becomes available only when it is complete, so waiting for
the second one just delays the first playlist by a whole segment. These views respond as soon as the first
segment is complete.

There is no LL-HLS (Yandex player doesn't support it), so there are no part views and no blocking playlist
requests (`_HLS_msn`/`_HLS_part` are ignored).

Init/segment views are the same as in HA, they only have own URLs so that relative URLs in the
playlists keep pointing to our views in the direct connection mode.

Audio views serve the separate audio rendition (see `AudioSegmentMuxer`), the master playlist references it
with `#EXT-X-MEDIA` only when there is an audio segment for its video segment (i.e. the stream really has audio). URLs are relative to the master playlist:
    audio/playlist.m3u8, audio/init.mp4, audio/segment/{sequence}.m4s

All views serve `YandexStream` only.

The audio rendition has own stream output (provider `HLS_AUDIO_PROVIDER`), it is registered on import of this module.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, cast, override

from aiohttp import web
from homeassistant.components.stream.const import FORMAT_CONTENT_TYPE, HLS_PROVIDER
from homeassistant.components.stream.core import PROVIDERS, StreamView
from homeassistant.components.stream.fmp4utils import get_codec_string
from homeassistant.components.stream.hls import (
    HlsInitView,
    HlsMasterPlaylistView,
    HlsPlaylistView,
    HlsSegmentView,
    HlsStreamOutput,
)

from .const import DATA_VIEWS_REGISTERED, HLS_AUDIO_PROVIDER
from .stream import YandexStream

if TYPE_CHECKING:
    from homeassistant.components.stream import Stream
    from homeassistant.components.stream.core import Segment, StreamOutput
    from homeassistant.core import HomeAssistant


@PROVIDERS.register(HLS_AUDIO_PROVIDER)
class HlsAudioStreamOutput(HlsStreamOutput):
    """HLS output for the separate audio rendition.

    Video segments are put into all stream outputs (including this one), so only audio segments are accepted.
    """

    @property
    @override
    def name(self) -> str:
        """Return provider name."""
        return HLS_AUDIO_PROVIDER

    @override
    def put(self, segment: Segment) -> None:
        """Store output (audio segments only)."""
        # segments are produced by the muxer, so it is already loaded (it imports av, must not be imported here)
        from .muxer import AudioSegment  # noqa: PLC0415

        if isinstance(segment, AudioSegment):
            super().put(segment)


def audio_outputs(outputs: list[StreamOutput]) -> list[StreamOutput]:
    """Return outputs for audio segments."""
    return [output for output in outputs if isinstance(output, HlsAudioStreamOutput)]


def _ensure_yandex_stream(stream: Stream) -> None:
    if not isinstance(stream, YandexStream):
        raise web.HTTPNotFound


async def _async_wait_first_segment(track: StreamOutput) -> Segment | None:
    """Wait for the first complete segment."""
    if not track.sequences and not await track.recv():
        return None

    segment = track.get_segment(track.sequences[-1])
    while segment and not segment.complete:
        # duration is set right after the segment is put, just in case
        if not await track.part_recv(timeout=track.stream_settings.hls_part_timeout):
            return None

    return segment


class YandexHlsMasterPlaylistView(HlsMasterPlaylistView):
    """Master playlist that is available after the first segment."""

    url = r"/api/yandex_smart_home/hls/{token:[a-f0-9]+}/master_playlist.m3u8"
    name = "api:yandex_smart_home:hls:master_playlist"

    @staticmethod
    def _bandwidth(segment: Segment) -> int:
        return round(segment.data_size_with_init * 8 / segment.duration * 1.2)

    @classmethod
    def render_segment(cls, segment: Segment, audio_segment: Segment | None = None) -> str:
        """Render M3U8 file based on the segment (and the audio rendition segment)."""
        if not audio_segment:
            lines = [
                "#EXTM3U",
                f'#EXT-X-STREAM-INF:BANDWIDTH={cls._bandwidth(segment)},CODECS="{get_codec_string(segment.init)}"',
                "playlist.m3u8",
            ]
            return "\n".join(lines) + "\n"

        bandwidth = cls._bandwidth(segment) + cls._bandwidth(audio_segment)
        codecs = f"{get_codec_string(segment.init)},{get_codec_string(audio_segment.init)}"
        lines = [
            "#EXTM3U",
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Audio",DEFAULT=YES,AUTOSELECT=YES,URI="audio/playlist.m3u8"',
            f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},CODECS="{codecs}",AUDIO="audio"',
            "playlist.m3u8",
        ]
        return "\n".join(lines) + "\n"

    @override
    async def handle(self, request: web.Request, stream: Stream, sequence: str, part_num: str) -> web.Response:
        """Return m3u8 playlist."""
        _ensure_yandex_stream(stream)
        track = stream.add_provider(HLS_PROVIDER)
        # must exist before the first audio segment is flushed
        audio_track = stream.add_provider(HLS_AUDIO_PROVIDER)
        await stream.start()

        if not (segment := await _async_wait_first_segment(track)):
            return web.HTTPNotFound()

        # audio segments are put before video ones with the same sequence, so no need to wait
        audio_segment = audio_track.get_segment(segment.sequence)
        if audio_segment and not audio_segment.complete:
            audio_segment = None

        response = web.Response(
            body=self.render_segment(segment, audio_segment).encode("utf-8"),
            headers={"Content-Type": FORMAT_CONTENT_TYPE[HLS_PROVIDER]},
        )
        response.enable_compression(web.ContentCoding.gzip)
        return response


class YandexHlsPlaylistView(HlsPlaylistView):
    """Media playlist that is available after the first segment."""

    url = r"/api/yandex_smart_home/hls/{token:[a-f0-9]+}/playlist.m3u8"
    name = "api:yandex_smart_home:hls:playlist"

    @override
    async def handle(self, request: web.Request, stream: Stream, sequence: str, part_num: str) -> web.Response:
        """Return m3u8 playlist."""
        _ensure_yandex_stream(stream)
        track = cast(HlsStreamOutput, stream.add_provider(HLS_PROVIDER))
        await stream.start()

        if not await _async_wait_first_segment(track):
            return self.not_found(False, track.target_duration)

        response = web.Response(
            body=self.render(track).encode("utf-8"),
            headers={"Content-Type": FORMAT_CONTENT_TYPE[HLS_PROVIDER]},
        )
        response.enable_compression(web.ContentCoding.gzip)
        return response


class YandexHlsInitView(HlsInitView):
    """HLS init.mp4."""

    url = r"/api/yandex_smart_home/hls/{token:[a-f0-9]+}/init.mp4"
    name = "api:yandex_smart_home:hls:init"

    @override
    async def handle(self, request: web.Request, stream: Stream, sequence: str, part_num: str) -> web.Response:
        """Return init.mp4."""
        _ensure_yandex_stream(stream)
        return await super().handle(request, stream, sequence, part_num)


class YandexHlsSegmentView(HlsSegmentView):
    """HLS segment."""

    url = r"/api/yandex_smart_home/hls/{token:[a-f0-9]+}/segment/{sequence:\d+}.m4s"
    name = "api:yandex_smart_home:hls:segment"

    @override
    async def handle(self, request: web.Request, stream: Stream, sequence: str, part_num: str) -> web.StreamResponse:
        """Return a segment."""
        _ensure_yandex_stream(stream)
        return await super().handle(request, stream, sequence, part_num)


class YandexHlsAudioPlaylistView(HlsPlaylistView):
    """Media playlist of the audio rendition."""

    url = r"/api/yandex_smart_home/hls/{token:[a-f0-9]+}/audio/playlist.m3u8"
    name = "api:yandex_smart_home:hls:audio_playlist"

    @override
    async def handle(self, request: web.Request, stream: Stream, sequence: str, part_num: str) -> web.Response:
        """Return m3u8 playlist."""
        _ensure_yandex_stream(stream)
        track = cast(HlsStreamOutput, stream.add_provider(HLS_AUDIO_PROVIDER))
        await stream.start()

        if not await _async_wait_first_segment(track):
            return self.not_found(False, track.target_duration)

        response = web.Response(
            body=self.render(track).encode("utf-8"),
            headers={"Content-Type": FORMAT_CONTENT_TYPE[HLS_PROVIDER]},
        )
        response.enable_compression(web.ContentCoding.gzip)
        return response


class YandexHlsAudioInitView(HlsInitView):
    """init.mp4 of the audio rendition."""

    url = r"/api/yandex_smart_home/hls/{token:[a-f0-9]+}/audio/init.mp4"
    name = "api:yandex_smart_home:hls:audio_init"

    @override
    async def handle(self, request: web.Request, stream: Stream, sequence: str, part_num: str) -> web.Response:
        """Return init.mp4."""
        _ensure_yandex_stream(stream)
        track = stream.add_provider(HLS_AUDIO_PROVIDER)
        if not (segments := track.get_segments()) or not (body := segments[0].init):
            return web.HTTPNotFound()

        return web.Response(body=body, headers={"Content-Type": "audio/mp4"})


class YandexHlsAudioSegmentView(HlsSegmentView):
    """Segment of the audio rendition."""

    url = r"/api/yandex_smart_home/hls/{token:[a-f0-9]+}/audio/segment/{sequence:\d+}.m4s"
    name = "api:yandex_smart_home:hls:audio_segment"

    @override
    async def handle(self, request: web.Request, stream: Stream, sequence: str, part_num: str) -> web.StreamResponse:
        """Return a segment."""
        _ensure_yandex_stream(stream)
        track = stream.add_provider(HLS_AUDIO_PROVIDER)
        track.idle_timer.awake()
        # the segment may not be put yet
        if not (
            (segment := track.get_segment(int(sequence)))
            or (
                await track.part_recv(timeout=track.stream_settings.hls_part_timeout)
                and (segment := track.get_segment(int(sequence)))
            )
        ):
            return web.Response(body=None, status=HTTPStatus.NOT_FOUND)

        return web.Response(body=segment.get_data(), headers={"Content-Type": "video/iso.segment"})


# view name (path relative to the master playlist without extension) -> view, used by the cloud stream manager
VIEWS: dict[str, type[StreamView]] = {
    "master_playlist": YandexHlsMasterPlaylistView,
    "playlist": YandexHlsPlaylistView,
    "init": YandexHlsInitView,
    "segment": YandexHlsSegmentView,
    "audio/playlist": YandexHlsAudioPlaylistView,
    "audio/init": YandexHlsAudioInitView,
    "audio/segment": YandexHlsAudioSegmentView,
}


def async_register_views(hass: HomeAssistant) -> None:
    """Register HLS views for Yandex streams.

    Called from `capability_video` on the first stream request, not on the integration setup (http.py), because
    this package depends on HA stream internals: importing it on setup would break the whole integration if HA
    changes them incompatibly, while this way only camera streams break. Registering views after HA start is
    fine: HA keeps the router unfrozen for that (see `HomeAssistantHTTP.start`).

    Views can't be unregistered, so they are registered once per HA run (the flag is in hass.data, not in the
    config entry data) and survive the integration reload.
    """
    if hass.data.get(DATA_VIEWS_REGISTERED):
        return

    for view in VIEWS.values():
        hass.http.register_view(view())

    hass.data[DATA_VIEWS_REGISTERED] = True
