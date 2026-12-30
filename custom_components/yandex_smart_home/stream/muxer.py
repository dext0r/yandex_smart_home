"""Muxers for Yandex streams (imports av, load lazily).

`YandexStreamMuxer` produces video-only segments, audio (if any) goes to `AudioSegmentMuxer` as a separate
rendition: Yandex player on iOS doesn't play muxed audio. Audio segments are cut on the video segment boundaries,
so they have the same sequence numbers, start times and durations.

Both containers use the same `output_ts_offset` (stream start time): Yandex expects absolute time in `tfdt`,
see the package docstring, and players sync the renditions by it.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from io import BytesIO
import logging
import time
from typing import TYPE_CHECKING, cast, override

import av
import av.audio
import av.container
from homeassistant.components.stream.const import SEGMENT_CONTAINER_FORMAT
from homeassistant.components.stream.core import Part, Segment
from homeassistant.components.stream.fmp4utils import read_init
from homeassistant.components.stream.worker import StreamMuxer
from homeassistant.util import dt as dt_util

from .const import CONTAINER_OPTIONS, LOG_TIMINGS_SEGMENTS
from .hls import audio_outputs

if TYPE_CHECKING:
    import datetime

    from homeassistant.components.stream.worker import StreamState
    from homeassistant.components.stream.core import StreamSettings
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class AudioSegment(Segment):
    """Audio-only segment of the separate audio rendition."""


def open_segment_container(
    memory_file: BytesIO,
    sequence: int,
    stream_start_time: datetime.datetime,
    **extra_options: str,
) -> av.container.OutputContainer:
    """Open a fMP4 container for a segment."""
    container_options = {
        **CONTAINER_OPTIONS,
        # Yandex expects absolute time in tfdt, must be the same for video and audio
        "output_ts_offset": str(stream_start_time.timestamp()),
        "fragment_index": str(sequence + 1),
        **extra_options,
    }
    _LOGGER.debug("Container options: %s", container_options)

    return av.open(memory_file, mode="w", format=SEGMENT_CONTAINER_FORMAT, container_options=container_options)


class YandexStreamMuxer(StreamMuxer):
    """StreamMuxer that produces video-only segments and passes audio to `AudioSegmentMuxer`."""

    def __init__(
        self,
        hass: HomeAssistant,
        video_stream: av.VideoStream,
        audio_stream: av.audio.AudioStream | None,
        audio_bsf: str | None,
        stream_state: StreamState,
        stream_settings: StreamSettings,
        *,
        started_at: float | None = None,
    ) -> None:
        """Initialize the muxer.

        started_at: time.monotonic() of the stream worker start, used for timing logs.
        """
        # audio is never muxed with video
        super().__init__(hass, video_stream, None, None, stream_state, stream_settings)
        self._stream_start_time = dt_util.utcnow()
        self._started_at = started_at if started_at is not None else time.monotonic()
        self._segments_logged = 0
        self._audio_muxer = (
            AudioSegmentMuxer(hass, audio_stream, audio_bsf, stream_state, self._stream_start_time)
            if audio_stream
            else None
        )

    @override
    def reset(self, video_dts: int) -> None:
        """Initialize a new stream segment."""
        super().reset(video_dts)

        if self._audio_muxer:
            self._audio_muxer.reset(self._stream_state.sequence)

    @override
    def mux_packet(self, packet: av.Packet) -> None:
        """Mux a packet to the appropriate output stream."""
        if self._audio_muxer and packet.stream == self._audio_muxer.input_stream:
            self._audio_muxer.mux_packet(packet)
            return

        super().mux_packet(packet)

    @override
    def flush(self, packet: av.Packet, last_part: bool) -> None:
        """Output a part from the most recent bytes in the memory_file."""
        if not last_part:
            super().flush(packet, last_part)
            return

        # without LL-HLS a segment is written (and becomes available to HLS views) only on the last part flush
        sequence = self._stream_state.sequence
        assert packet.dts is not None
        duration = float((packet.dts - self._segment_start_dts) * packet.time_base)
        if self._audio_muxer:
            # The audio segment is flushed (and put to the outputs) before the video one with the same sequence,
            # so when a video segment is available it's already known whether it has audio.
            self._audio_muxer.flush(self._start_time, duration)

        super().flush(packet, last_part)

        if self._segments_logged >= LOG_TIMINGS_SEGMENTS or not _LOGGER.isEnabledFor(logging.DEBUG):
            return

        self._segments_logged += 1
        _LOGGER.debug(
            "Segment %d (%.3fs) is ready at %.3fs",
            sequence,
            duration,
            time.monotonic() - self._started_at,
        )

    @override
    def close(self) -> None:
        """Close stream buffer."""
        try:
            super().close()
        finally:
            if self._audio_muxer:
                self._audio_muxer.close()

    @override
    def make_new_av(
        self,
        memory_file: BytesIO,
        sequence: int,
        input_vstream: av.VideoStream,
        input_astream: av.audio.AudioStream | None,
    ) -> tuple[av.container.OutputContainer, av.VideoStream, av.audio.AudioStream | None]:
        """Make a new av OutputContainer and add the video stream (audio is muxed separately)."""
        assert input_vstream.time_base is not None

        container = open_segment_container(
            memory_file,
            sequence,
            self._stream_start_time,
            video_track_timescale=str(int(1 / input_vstream.time_base)),
        )
        output_vstream = cast(av.VideoStream, self._add_stream_from_template(container, input_vstream))

        return container, output_vstream, None


class AudioSegmentMuxer:
    """Mux audio packets into audio-only segments, segment boundaries are driven by `YandexStreamMuxer`."""

    def __init__(
        self,
        hass: HomeAssistant,
        audio_stream: av.audio.AudioStream,
        audio_bsf: str | None,
        stream_state: StreamState,
        stream_start_time: datetime.datetime,
    ) -> None:
        """Initialize the muxer."""
        self._hass = hass
        self._input_stream = audio_stream
        self._audio_bsf = audio_bsf
        self._stream_state = stream_state
        self._stream_start_time = stream_start_time

        self._sequence = -1
        self._memory_file: BytesIO | None = None
        self._av_output: av.container.OutputContainer | None = None
        self._output_stream: av.audio.AudioStream | None = None
        self._bsf_context: av.BitStreamFilterContext | None = None
        self._has_data = False

    @property
    def input_stream(self) -> av.audio.AudioStream:
        """Return the input audio stream."""
        return self._input_stream

    def reset(self, sequence: int) -> None:
        """Start a new audio segment."""
        self._sequence = sequence
        self._memory_file = BytesIO()
        self._av_output = open_segment_container(self._memory_file, sequence, self._stream_start_time)
        self._output_stream = cast(
            av.audio.AudioStream,
            StreamMuxer._add_stream_from_template(self._av_output, self._input_stream),
        )
        if self._audio_bsf:
            self._bsf_context = av.BitStreamFilterContext(self._audio_bsf, self._input_stream)
        self._has_data = False

    def mux_packet(self, packet: av.Packet) -> None:
        """Mux an audio packet."""
        assert self._av_output is not None
        assert self._output_stream is not None

        packets = self._bsf_context.filter(packet) if self._bsf_context else [packet]
        for audio_packet in packets:
            audio_packet.stream = self._output_stream
            self._av_output.mux(audio_packet)
            self._has_data = True

    def flush(self, start_time: datetime.datetime, duration: float) -> None:
        """Close the current audio segment and put it to the audio outputs."""
        assert self._av_output is not None
        assert self._memory_file is not None

        memory_file, self._memory_file = self._memory_file, None
        av_output, self._av_output = self._av_output, None
        try:
            av_output.close()
            if not self._has_data:
                _LOGGER.debug("Audio segment %d has no packets, skipping", self._sequence)
                return

            memory_file.seek(0)
            init = read_init(memory_file)
            data = memory_file.read()
        finally:
            memory_file.close()

        segment = AudioSegment(
            sequence=self._sequence,
            stream_id=self._stream_state.stream_id,
            init=init,
            _stream_outputs=audio_outputs(self._stream_state.outputs),
            start_time=start_time,
        )
        self._hass.loop.call_soon_threadsafe(
            segment.async_add_part,
            Part(duration=duration, has_keyframe=True, data=data),
            duration,
        )

    def close(self) -> None:
        """Close the current audio segment without output."""
        try:
            if self._av_output:
                with contextlib.suppress(av.FFmpegError):
                    self._av_output.close()
        finally:
            if self._memory_file:
                self._memory_file.close()
            self._av_output = None
            self._memory_file = None
