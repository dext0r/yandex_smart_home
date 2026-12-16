"""Implement the Yandex Smart Home video_stream capabilities."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Final, cast, override

from homeassistant.components import camera
from homeassistant.components.camera import CameraEntityFeature, StreamType, get_camera_from_entity_id
from homeassistant.components.stream import Stream
from homeassistant.components.stream.hls import HlsStreamOutput
from homeassistant.core import Context
from homeassistant.helpers import network
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import DOMAIN
from .capability import STATE_CAPABILITIES_REGISTRY, ActionOnlyCapabilityMixin, StateCapability
from .cloud_stream import CloudStreamManager
from .helpers import APIError, async_wait_for_playable_hls, hls_track_summary
from .schema import (
    CapabilityType,
    GetStreamInstanceActionResultValue,
    GetStreamInstanceActionState,
    ResponseCode,
    VideoStreamCapabilityInstance,
    VideoStreamCapabilityParameters,
)

if TYPE_CHECKING:
    from . import YandexSmartHome

_LOGGER = logging.getLogger(__name__)

KEEP_WARM_INTERVAL: Final = 15
KEEP_WARM_DURATION: Final = 30 * 60
START_STREAM_TIMEOUT: Final = 2.5


class VideoStreamCapability(ActionOnlyCapabilityMixin, StateCapability[GetStreamInstanceActionState]):
    """Capability to stream from cameras."""

    type = CapabilityType.VIDEO_STREAM
    instance = VideoStreamCapabilityInstance.GET_STREAM

    @property
    def supported(self) -> bool:
        """Test if the capability is supported."""
        return self.state.domain == camera.DOMAIN and bool(self._state_features & CameraEntityFeature.STREAM)

    @property
    def parameters(self) -> VideoStreamCapabilityParameters:
        """Return parameters for a devices request."""
        return VideoStreamCapabilityParameters(protocols=["hls"])

    @override
    async def set_instance_state(
        self, context: Context, state: GetStreamInstanceActionState
    ) -> GetStreamInstanceActionResultValue:
        """Change capability instance state."""
        component: YandexSmartHome = self._hass.data[DOMAIN]
        entity_id = self.state.entity_id
        stream = await self._async_request_stream(entity_id)

        if self._entry_data.use_cloud_stream:
            cloud_stream = component.cloud_streams.get(entity_id)
            if not cloud_stream:
                cloud_stream = CloudStreamManager(self._hass, stream, async_get_clientsession(self._hass))
                component.cloud_streams[entity_id] = cloud_stream

            await cloud_stream.async_start()
            stream_url = cloud_stream.stream_url
            if not stream_url:
                raise APIError(ResponseCode.NOT_SUPPORTED_IN_CURRENT_MODE, "Failed to start stream")
        else:
            try:
                external_url = network.get_url(self._hass, allow_internal=False)
            except network.NoURLAvailableError:
                raise APIError(
                    ResponseCode.NOT_SUPPORTED_IN_CURRENT_MODE,
                    "Missing Home Assistant external URL. Have you set external URLs in Configuration -> General?",
                )

            endpoint_url = stream.endpoint_url(StreamType.HLS)
            token = endpoint_url.rsplit("/", 2)[1]
            stream_url = f"{external_url}/api/{DOMAIN}/hls/{token}/master.m3u8"
            self._schedule_stream_keep_warm(component, stream)

        return GetStreamInstanceActionResultValue(stream_url=stream_url, protocol="hls")

    def _schedule_stream_keep_warm(self, component: YandexSmartHome, stream: Stream) -> None:
        """Schedule a task that keeps the issued stream URL alive."""
        entity_id = self.state.entity_id
        if (task := component.stream_keep_warm_tasks.get(entity_id)) and not task.done():
            task.cancel()
        component.stream_keep_warm_tasks[entity_id] = self._hass.async_create_background_task(
            _keep_stream_warm(stream),
            name=f"yandex_smart_home_stream_keep_warm_{entity_id}",
        )

    async def _async_request_stream(self, entity_id: str) -> Stream:
        camera_entity = get_camera_from_entity_id(self._hass, self.state.entity_id)
        stream = await camera_entity.async_create_stream()

        if not stream:
            raise APIError(
                ResponseCode.NOT_SUPPORTED_IN_CURRENT_MODE, f"{entity_id} does not support play stream service"
            )

        stream.add_provider(StreamType.HLS)

        await stream.start()

        if not await async_wait_for_playable_hls(stream, START_STREAM_TIMEOUT):
            if not stream.available:
                _LOGGER.error("Stream for %s is unavailable", entity_id)
                raise APIError(ResponseCode.DEVICE_UNREACHABLE, f"Camera stream for {entity_id} is unavailable")

            provider = cast(HlsStreamOutput, stream.outputs().get(StreamType.HLS))
            track_summary = hls_track_summary(provider) if provider is not None else "no HLS output"
            _LOGGER.warning(
                "Stream for %s did not produce a playable HLS playlist within %.1f seconds: %s",
                entity_id,
                START_STREAM_TIMEOUT,
                track_summary,
            )

        stream.endpoint_url(StreamType.HLS)

        return stream


async def _keep_stream_warm(stream: Stream) -> None:
    """Keep the stream URL issued by ``get_stream`` alive.

    The Yandex platform caches the stream URL and reuses it for a long time,
    while Home Assistant resets the stream access token shortly after the
    last viewer disconnects. Waking the HLS provider output on an interval
    keeps the token and the stream worker alive.
    """
    loop = asyncio.get_running_loop()
    end = loop.time() + KEEP_WARM_DURATION
    try:
        while loop.time() < end:
            await asyncio.sleep(KEEP_WARM_INTERVAL)
            if (provider := stream.outputs().get(StreamType.HLS)) is None:
                break
            provider.idle_timer.awake()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Stream keep-warm failed", exc_info=True)


STATE_CAPABILITIES_REGISTRY.register(VideoStreamCapability)
