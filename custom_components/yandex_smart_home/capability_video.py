"""Implement the Yandex Smart Home video_stream capabilities."""

from __future__ import annotations

from typing import TYPE_CHECKING, override

from homeassistant.components import camera
from homeassistant.components.camera import CameraEntityFeature, StreamType, get_camera_from_entity_id
from homeassistant.components.stream import Stream
from homeassistant.core import Context
from homeassistant.helpers import network
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import DOMAIN
from .capability import STATE_CAPABILITIES_REGISTRY, ActionOnlyCapabilityMixin, StateCapability
from .cloud_stream import CloudStreamManager
from .helpers import APIError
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
            stream_url = f"{external_url}{endpoint_url}"

        return GetStreamInstanceActionResultValue(stream_url=stream_url, protocol="hls")

    async def _async_request_stream(self, entity_id: str) -> Stream:
        # loaded on demand: the package depends on HA stream internals, if they change only cameras break
        from .stream import HLS_AUDIO_PROVIDER, async_get_stream, async_register_views

        async_register_views(self._hass)

        component: YandexSmartHome = self._hass.data[DOMAIN]
        camera_entity = get_camera_from_entity_id(self._hass, entity_id)
        stream = await async_get_stream(self._hass, component.streams, camera_entity)

        if not stream:
            raise APIError(
                ResponseCode.NOT_SUPPORTED_IN_CURRENT_MODE, f"{entity_id} does not support play stream service"
            )

        stream.add_provider(StreamType.HLS)
        # separate audio rendition, must exist before the first audio segment is flushed
        stream.add_provider(HLS_AUDIO_PROVIDER)
        await stream.start()

        # generates stream.access_token, CloudStreamManager and HLS views rely on it
        stream.endpoint_url(StreamType.HLS)

        return stream


STATE_CAPABILITIES_REGISTRY.register(VideoStreamCapability)
