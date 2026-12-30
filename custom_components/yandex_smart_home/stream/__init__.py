"""Yandex-specific HLS streams built on top of the Home Assistant stream integration.

Why this exists: Yandex player expects `tfdt` (baseMediaDecodeTime) in fMP4 fragments to carry absolute time,
while HA's muxer starts timestamps from zero. So the Yandex streams are muxed with `output_ts_offset` set to
the stream start time. That requires own container options, hence a separate Stream
and a custom muxer.

HA has no extension points for muxing: `StreamMuxer` is created inside `stream_worker()`, which is called from
`Stream._run_worker()`. So `YandexStream` overrides `_run_worker()` and runs a copy of `stream_worker()` that
uses `YandexStreamMuxer`. HA's own streams are not affected.

Modules `worker` and `muxer` import `av` and are loaded lazily from the stream worker thread only.

The package depends on HA stream internals, so the rest of the integration must import it lazily (on a stream
request) or under TYPE_CHECKING only: if HA changes incompatibly, only camera streams break.
"""

from .hls import async_register_views  # also registers the audio stream provider
from .const import HLS_AUDIO_PROVIDER
from .stream import YandexStream, async_get_stream

__all__ = ["HLS_AUDIO_PROVIDER", "YandexStream", "async_get_stream", "async_register_views"]
