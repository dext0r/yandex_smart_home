"""Stream worker for Yandex streams (imports av, load lazily).

`stream_worker` is a copy of `homeassistant/components/stream/worker.py::stream_worker` (HA 2026.9).
Differences:
- it creates `YandexStreamMuxer` instead of `StreamMuxer` (HA has no way to pass a muxer class),
  audio is split into a separate rendition by the muxer itself;
- no keyframe converter (it's for still images from camera.stream, nobody requests them from this stream);
- no diagnostics (they are shown only for camera.stream);
- no LL-HLS settings override for HLS sources (LL-HLS is always disabled);
- logs startup timings (debug).
When HA is updated, compare it with the original (and `Stream._run_worker` too, see `YandexStream._run_worker`).
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

import av
from homeassistant.components.stream.const import AUDIO_CODECS
from homeassistant.components.stream.exceptions import StreamEndedError, StreamWorkerError
from homeassistant.components.stream.worker import (
    PeekIterator,
    TimestampValidator,
    closing_stream_worker,
    get_audio_bitstream_filter,
    is_keyframe,
    redact_av_error_string,
    repair_initial_missing_dts,
    try_open_stream,
)

from .muxer import YandexStreamMuxer

if TYPE_CHECKING:
    from threading import Event

    from homeassistant.components.stream.core import StreamSettings
    from homeassistant.components.stream.worker import StreamState

_LOGGER = logging.getLogger(__name__)


def stream_worker(
    source: str,
    pyav_options: dict[str, str],
    stream_settings: StreamSettings,
    stream_state: StreamState,
    quit_event: Event,
) -> None:
    """Handle consuming streams (copy of HA stream_worker with YandexStreamMuxer)."""
    started_at = time.monotonic()

    if av.library_versions["libavformat"][0] >= 59 and "stimeout" in pyav_options:
        # the stimeout option was renamed to timeout as of ffmpeg 5.0
        pyav_options["timeout"] = pyav_options["stimeout"]
        del pyav_options["stimeout"]
    container = try_open_stream(source, pyav_options)
    try:
        video_stream = container.streams.video[0]
    except (KeyError, IndexError) as ex:
        raise StreamWorkerError("Stream has no video") from ex
    try:
        audio_stream = container.streams.audio[0]
    except (KeyError, IndexError):
        audio_stream = None
    if audio_stream and audio_stream.name not in AUDIO_CODECS:
        audio_stream = None
    # Some audio streams do not have a profile and throw errors when remuxing
    if audio_stream and audio_stream.profile is None:
        audio_stream = None
    _LOGGER.debug(
        "Stream opened in %.3fs: format=%s, video=%s, audio=%s",
        time.monotonic() - started_at,
        container.format.name,
        video_stream.name,
        audio_stream.name if audio_stream else None,
    )

    dts_validator = TimestampValidator(
        int(1 / video_stream.time_base),  # type: ignore[operator]
        int(1 / audio_stream.time_base) if audio_stream else 1,  # type: ignore[operator]
    )
    unvalidated_packets = PeekIterator(container.demux((video_stream, audio_stream)))
    container_packets = PeekIterator(filter(dts_validator.is_valid, unvalidated_packets))

    def is_video(packet: av.Packet) -> Any:
        """Return true if the packet is for the video stream."""
        return packet.stream.type == "video"

    # Have to work around two problems with RTSP feeds in ffmpeg
    # 1 - first frame has bad pts/dts https://trac.ffmpeg.org/ticket/5018
    # 2 - seeking can be problematic https://trac.ffmpeg.org/ticket/7815
    #
    # Use a peeking iterator to peek into the start of the stream, ensuring
    # everything looks good, then go back to the start when muxing below.
    try:
        repair_initial_missing_dts(unvalidated_packets)
        # Get the required bitstream filter
        audio_bsf = get_audio_bitstream_filter(container_packets.peek(), audio_stream)
        _LOGGER.debug("Audio bitstream filter detected at %.3fs: %s", time.monotonic() - started_at, audio_bsf)
        # Advance to the first keyframe for muxing, then rewind so the muxing
        # loop below can consume.
        first_keyframe = next(filter(lambda pkt: is_keyframe(pkt) and is_video(pkt), container_packets))
        # Deal with problem #1 above (bad first packet pts/dts) by recalculating
        # using pts/dts from second packet. Use the peek iterator to advance
        # without consuming from container_packets. Skip over the first keyframe
        # then use the duration from the second video packet to adjust dts.
        next_video_packet = next(filter(is_video, container_packets.peek()))
        # Since the is_valid filter has already been applied before the following
        # adjustment, it does not filter out the case where the duration below is
        # 0 and both the first_keyframe and next_video_packet end up with the same
        # dts. Use "or 1" to deal with this.
        assert next_video_packet.dts is not None
        start_dts = next_video_packet.dts - (next_video_packet.duration or 1)
        first_keyframe.dts = first_keyframe.pts = start_dts
        _LOGGER.debug("First keyframe received at %.3fs", time.monotonic() - started_at)
    except StreamWorkerError:
        container.close()
        raise
    except StopIteration as ex:
        container.close()
        raise StreamEndedError("Stream ended; no additional packets") from ex
    except av.FFmpegError as ex:
        container.close()
        raise StreamWorkerError(
            f"Error demuxing stream while finding first packet ({redact_av_error_string(ex)})"
        ) from ex

    muxer = YandexStreamMuxer(
        stream_state.hass,
        video_stream,
        audio_stream,
        audio_bsf,
        stream_state,
        stream_settings,
        started_at=started_at,
    )
    muxer.reset(start_dts)

    with closing_stream_worker(container, muxer):
        # Mux the first keyframe, then proceed through the rest of the packets
        try:
            muxer.mux_packet(first_keyframe)
        except av.FFmpegError as ex:
            raise StreamWorkerError(f"Error muxing first keyframe ({redact_av_error_string(ex)})") from ex

        while not quit_event.is_set():
            try:
                packet = next(container_packets)
            except StreamWorkerError:
                raise
            except StopIteration as ex:
                raise StreamEndedError("Stream ended; no additional packets") from ex
            except av.FFmpegError as ex:
                raise StreamWorkerError(f"Error demuxing stream ({redact_av_error_string(ex)})") from ex

            try:
                muxer.mux_packet(packet)
            except av.FFmpegError as ex:
                raise StreamWorkerError(f"Error muxing stream ({redact_av_error_string(ex)})") from ex
