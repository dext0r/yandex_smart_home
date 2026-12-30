"""Yandex stream: a separate HA Stream with own settings and muxing."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, override

from homeassistant.components import stream as ha_stream
from homeassistant.components.camera import DynamicStreamSettings
from homeassistant.components.camera.prefs import get_dynamic_camera_stream_settings
from homeassistant.components.stream import Stream
from homeassistant.components.stream.const import (
    ATTR_STREAMS,
    DOMAIN as STREAM_DOMAIN,
    HLS_PROVIDER,
    STREAM_RESTART_INCREMENT,
    STREAM_RESTART_RESET_TIME,
)
from homeassistant.components.stream.core import StreamSettings
from homeassistant.components.stream.exceptions import StreamWorkerError
from homeassistant.exceptions import HomeAssistantError

from .const import SEGMENT_DURATION, SEGMENT_DURATION_ADJUSTER

if TYPE_CHECKING:
    from homeassistant.components.camera import Camera
    from homeassistant.core import HomeAssistant


STREAM_SETTINGS = StreamSettings(
    # Yandex player doesn't support LL-HLS, without it a segment is a single part
    ll_hls=False,
    min_segment_duration=SEGMENT_DURATION - SEGMENT_DURATION_ADJUSTER,
    # LL-HLS only, but required
    part_target_duration=SEGMENT_DURATION,
    hls_advance_part_limit=3,
    # how long segment views wait for a segment that is not ready yet
    hls_part_timeout=SEGMENT_DURATION,
)


class YandexStream(Stream):
    """Stream that runs own stream worker (with Yandex muxer)."""

    @override
    def endpoint_url(self, fmt: str) -> str:
        """Start the stream and returns a url for the output format.

        HLS is served by own views (see .hls), they don't wait for the second segment.
        """
        url = super().endpoint_url(fmt)  # also generates access_token
        if fmt == HLS_PROVIDER:
            return f"/api/yandex_smart_home/hls/{self.access_token}/master_playlist.m3u8"

        return url

    @override
    def _run_worker(self) -> None:
        """Handle consuming streams and restart keepalive streams.

        Copy of `Stream._run_worker` (HA 2026.9) with own `stream_worker` and without diagnostics and keyframe
        converter (see .worker).
        """
        # Keep import here so that we can import stream integration without installing reqs
        from homeassistant.components.stream.worker import StreamState  # noqa: PLC0415

        from .worker import stream_worker  # noqa: PLC0415

        stream_state = StreamState(self.hass, self.outputs, self._diagnostics)
        wait_timeout = 0
        while not self._thread_quit.wait(timeout=wait_timeout):
            start_time = time.time()
            self._set_state(True)
            try:
                stream_worker(
                    self.source,
                    self.pyav_options,
                    self._stream_settings,
                    stream_state,
                    self._thread_quit,
                )
            except StreamWorkerError as err:
                self._logger.error("Error from stream worker: %s", str(err))  # noqa: TRY400

            stream_state.discontinuity()
            if not ha_stream._should_retry() or self._thread_quit.is_set():
                if self._fast_restart_once:
                    # The stream source is updated, restart without any delay and reset the retry
                    # backoff for the new url.
                    wait_timeout = 0
                    self._fast_restart_once = False
                    self._thread_quit.clear()
                    continue
                break

            self._set_state(False)
            # To avoid excessive restarts, wait before restarting. As the required recovery time may be different
            # for different setups, start with trying a short wait_timeout and increase it on each attempt.
            # Reset the wait_timeout after the worker has been up for several minutes
            if time.time() - start_time > STREAM_RESTART_RESET_TIME:
                wait_timeout = 0
            wait_timeout += STREAM_RESTART_INCREMENT
            self._logger.debug(
                "Restarting stream worker in %d seconds: %s",
                wait_timeout,
                ha_stream.redact_credentials(str(self.source)),
            )

        async def worker_finished() -> None:
            # The worker is no longer checking availability of the stream and can no longer track it so
            # mark it as available, otherwise the frontend may not be able to interact with the stream.
            if not self.available:
                self._async_update_state(True)
            # We can call remove_provider() sequentially as the wrapped _stop() function
            # which blocks internally is only called when the last provider is removed.
            for provider in self.outputs().values():
                await self.remove_provider(provider)

        self.hass.create_task(worker_finished())


async def async_get_stream(
    hass: HomeAssistant, streams: dict[str, YandexStream], camera_entity: Camera
) -> YandexStream | None:
    """Return a Yandex stream for the camera, create it if needed.

    The stream is separate from the camera's own stream (camera.stream), so it has own settings and muxing.
    Like HA's own streams, it lives until HA stops and is never removed from hass.data["stream"].
    """
    entity_id = camera_entity.entity_id
    source = await camera_entity.stream_source()
    if not source:
        return None

    if stream := streams.get(entity_id):
        if stream.source != source:
            stream.update_source(source)
        return stream

    if STREAM_DOMAIN not in hass.config.components:
        raise HomeAssistantError("Stream integration is not set up.")

    pyav_options, _ = ha_stream._convert_stream_options(hass, source, camera_entity.stream_options)
    camera_settings = await get_dynamic_camera_stream_settings(hass, entity_id)
    stream = YandexStream(
        hass,
        source,
        pyav_options=pyav_options,
        stream_settings=STREAM_SETTINGS,
        # never preload: the stream must stop when Yandex stops watching
        dynamic_stream_settings=DynamicStreamSettings(orientation=camera_settings.orientation),
        stream_label=f"yandex.{entity_id}",
    )
    hass.data[STREAM_DOMAIN][ATTR_STREAMS].append(stream)
    streams[entity_id] = stream

    return stream
