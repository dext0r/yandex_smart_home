import asyncio
import contextlib
from typing import cast, override
from unittest.mock import Mock, patch

from homeassistant.components.camera import Camera, CameraEntityFeature, DynamicStreamSettings, StreamType
from homeassistant.components.stream import Stream, StreamOutput, StreamSettings
from homeassistant.const import ATTR_SUPPORTED_FEATURES, STATE_IDLE
from homeassistant.core import Context, HomeAssistant, State
from homeassistant.core_config import async_process_ha_core_config
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.yandex_smart_home import DOMAIN, YandexSmartHome
from custom_components.yandex_smart_home.capability_video import VideoStreamCapability, _keep_stream_warm
from custom_components.yandex_smart_home.config_flow import ConfigFlowHandler
from custom_components.yandex_smart_home.const import (
    CONF_CLOUD_STREAM,
    CONF_CONNECTION_TYPE,
    CONF_SETTINGS,
    ConnectionType,
)
from custom_components.yandex_smart_home.helpers import APIError
from custom_components.yandex_smart_home.schema import (
    CapabilityType,
    GetStreamInstanceActionState,
    GetStreamInstanceActionStateValue,
    ResponseCode,
    VideoStreamCapabilityInstance,
)

from . import MockConfigEntryData
from .test_capability import assert_no_capabilities, get_exact_one_capability

ACTION_STATE = GetStreamInstanceActionState(
    instance=VideoStreamCapabilityInstance.GET_STREAM,
    value=GetStreamInstanceActionStateValue(protocols=["hls"]),
)


class MockStreamOutput(StreamOutput):
    def __init__(self) -> None:
        pass


class MockStream(Stream):
    def __init__(self, hass: HomeAssistant):
        super().__init__(
            hass,
            "test",
            {},
            StreamSettings(
                ll_hls=True,
                min_segment_duration=0,
                part_target_duration=0,
                hls_advance_part_limit=0,
                hls_part_timeout=0,
            ),
            DynamicStreamSettings(),
        )

    @override
    def endpoint_url(self, fmt: str) -> str:
        return "/foo/master_playlist.m3u8"

    @override
    def add_provider(self, fmt: str, timeout: int | None = None) -> StreamOutput:
        return MockStreamOutput()

    async def start(self) -> None:
        pass


class MockCamera(Camera):
    def camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        pass

    def turn_off(self) -> None:
        pass

    def turn_on(self) -> None:
        pass

    def enable_motion_detection(self) -> None:
        pass

    def disable_motion_detection(self) -> None:
        pass

    async def async_create_stream(self) -> Stream | None:
        return MockStream(self.hass)


class MockCameraUnsupported(MockCamera):
    async def async_create_stream(self) -> Stream | None:
        return None


async def test_capability_video_stream_supported(hass: HomeAssistant, entry_data: MockConfigEntryData) -> None:
    state = State("camera.test", STATE_IDLE, {ATTR_SUPPORTED_FEATURES: CameraEntityFeature.STREAM})
    cap = cast(
        VideoStreamCapability,
        get_exact_one_capability(
            hass, entry_data, state, CapabilityType.VIDEO_STREAM, VideoStreamCapabilityInstance.GET_STREAM
        ),
    )
    assert cap.parameters.model_dump() == {"protocols": ["hls"]}
    assert cap.get_value() is None
    assert cap.retrievable is False
    assert cap.reportable is False

    state = State("camera.no_stream", STATE_IDLE)
    assert_no_capabilities(
        hass, entry_data, state, CapabilityType.VIDEO_STREAM, VideoStreamCapabilityInstance.GET_STREAM
    )


async def test_capability_video_stream_request_stream(hass: HomeAssistant, entry_data: MockConfigEntryData) -> None:
    state = State("camera.test", STATE_IDLE, {ATTR_SUPPORTED_FEATURES: CameraEntityFeature.STREAM})
    cap = VideoStreamCapability(hass, entry_data, state.entity_id, state)

    with patch(
        "custom_components.yandex_smart_home.capability_video.get_camera_from_entity_id",
        return_value=MockCamera(),
    ):
        assert isinstance(await cap._async_request_stream(state.entity_id), MockStream)

    with patch(
        "custom_components.yandex_smart_home.capability_video.get_camera_from_entity_id",
        return_value=MockCameraUnsupported(),
    ):
        with pytest.raises(APIError) as e:
            await cap._async_request_stream(state.entity_id)
        assert e.value.code == ResponseCode.NOT_SUPPORTED_IN_CURRENT_MODE
        assert e.value.message == "camera.test does not support play stream service"


async def test_capability_video_stream_direct(
    hass_platform_direct: HomeAssistant, config_entry_direct: MockConfigEntry
) -> None:
    hass = hass_platform_direct
    entry_data = MockConfigEntryData(hass, entry=config_entry_direct)
    state = State("camera.test", STATE_IDLE, {ATTR_SUPPORTED_FEATURES: CameraEntityFeature.STREAM})

    cap = cast(
        VideoStreamCapability,
        get_exact_one_capability(
            hass, entry_data, state, CapabilityType.VIDEO_STREAM, VideoStreamCapabilityInstance.GET_STREAM
        ),
    )
    stream = MockStream(hass)

    with patch.object(cap, "_async_request_stream", return_value=stream):
        with pytest.raises(APIError) as e:
            await cap.set_instance_state(Context(), ACTION_STATE)
        assert e.value.code == ResponseCode.NOT_SUPPORTED_IN_CURRENT_MODE
        assert (
            e.value.message
            == "Missing Home Assistant external URL. Have you set external URLs in Configuration -> General?"
        )

    await async_process_ha_core_config(hass, {"external_url": "https://example.com"})

    with patch.object(cap, "_async_request_stream", return_value=stream):
        assert (await cap.set_instance_state(Context(), ACTION_STATE)).model_dump() == {
            "protocol": "hls",
            "stream_url": "https://example.com/api/yandex_smart_home/hls/foo/master.m3u8",
        }


@pytest.mark.parametrize("connection_type", [ConnectionType.DIRECT, ConnectionType.CLOUD])
async def test_capability_video_stream_cloud(
    hass_platform_direct: HomeAssistant, connection_type: ConnectionType
) -> None:
    hass = hass_platform_direct
    component: YandexSmartHome = hass.data[DOMAIN]
    entry = MockConfigEntry(
        domain=DOMAIN, version=ConfigFlowHandler.VERSION, data={CONF_CONNECTION_TYPE: connection_type}
    )
    entry_data = MockConfigEntryData(hass, entry=entry, yaml_config={CONF_SETTINGS: {CONF_CLOUD_STREAM: True}})
    state = State("camera.test", STATE_IDLE, {ATTR_SUPPORTED_FEATURES: CameraEntityFeature.STREAM})

    cap = cast(
        VideoStreamCapability,
        get_exact_one_capability(
            hass, entry_data, state, CapabilityType.VIDEO_STREAM, VideoStreamCapabilityInstance.GET_STREAM
        ),
    )
    stream = MockStream(hass)

    with (
        patch.object(cap, "_async_request_stream", return_value=stream),
        patch(
            "custom_components.yandex_smart_home.cloud_stream.CloudStreamManager.async_start"
        ) as mock_start_cloud_stream,
    ):
        with pytest.raises(APIError) as e:
            await cap.set_instance_state(Context(), ACTION_STATE)
        assert e.value.code == ResponseCode.NOT_SUPPORTED_IN_CURRENT_MODE
        assert e.value.message == "Failed to start stream"
        mock_start_cloud_stream.assert_called_once()

        assert len(component.cloud_streams) == 1
        cloud_stream = component.cloud_streams[state.entity_id]
        cloud_stream._running_stream_id = "foo"
        assert (await cap.set_instance_state(Context(), ACTION_STATE)).as_dict() == {
            "protocol": "hls",
            "stream_url": "https://stream.yaha-cloud.ru/foo/master_playlist.m3u8",
        }

        assert component.cloud_streams[state.entity_id] == cloud_stream


async def test_capability_video_stream_keep_warm(
    hass_platform_direct: HomeAssistant, config_entry_direct: MockConfigEntry
) -> None:
    hass = hass_platform_direct
    component: YandexSmartHome = hass.data[DOMAIN]
    entry_data = MockConfigEntryData(hass, entry=config_entry_direct)
    state = State("camera.test", STATE_IDLE, {ATTR_SUPPORTED_FEATURES: CameraEntityFeature.STREAM})

    cap = cast(
        VideoStreamCapability,
        get_exact_one_capability(
            hass, entry_data, state, CapabilityType.VIDEO_STREAM, VideoStreamCapabilityInstance.GET_STREAM
        ),
    )
    stream = MockStream(hass)

    await async_process_ha_core_config(hass, {"external_url": "https://example.com"})

    with (
        patch.object(cap, "_async_request_stream", return_value=stream),
        patch("custom_components.yandex_smart_home.capability_video.KEEP_WARM_INTERVAL", 0.01),
    ):
        await cap.set_instance_state(Context(), ACTION_STATE)
        task = component.stream_keep_warm_tasks[state.entity_id]
        # MockStream has no providers, so the task terminates right away
        await asyncio.wait_for(task, timeout=1)

    assert not task.cancelled()


async def test_capability_video_stream_keep_warm_replaced(
    hass_platform_direct: HomeAssistant, config_entry_direct: MockConfigEntry
) -> None:
    hass = hass_platform_direct
    component: YandexSmartHome = hass.data[DOMAIN]
    entry_data = MockConfigEntryData(hass, entry=config_entry_direct)
    state = State("camera.test", STATE_IDLE, {ATTR_SUPPORTED_FEATURES: CameraEntityFeature.STREAM})

    cap = cast(
        VideoStreamCapability,
        get_exact_one_capability(
            hass, entry_data, state, CapabilityType.VIDEO_STREAM, VideoStreamCapabilityInstance.GET_STREAM
        ),
    )
    stream = MockStream(hass)

    await async_process_ha_core_config(hass, {"external_url": "https://example.com"})

    with (
        patch.object(cap, "_async_request_stream", return_value=stream),
        patch("custom_components.yandex_smart_home.capability_video.KEEP_WARM_INTERVAL", 60),
    ):
        await cap.set_instance_state(Context(), ACTION_STATE)
        previous_task = component.stream_keep_warm_tasks[state.entity_id]
        await cap.set_instance_state(Context(), ACTION_STATE)
        task = component.stream_keep_warm_tasks[state.entity_id]

        assert task is not previous_task
        previous_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await previous_task
        assert previous_task.cancelled()

        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_keep_stream_warm() -> None:
    provider = Mock()
    stream = Mock()
    stream.outputs.return_value = {StreamType.HLS: provider}

    with (
        patch("custom_components.yandex_smart_home.capability_video.KEEP_WARM_INTERVAL", 0.01),
        patch("custom_components.yandex_smart_home.capability_video.KEEP_WARM_DURATION", 0.05),
    ):
        await _keep_stream_warm(cast(Stream, stream))

    assert provider.idle_timer.awake.call_count >= 1


async def test_keep_stream_warm_no_provider() -> None:
    stream = Mock()
    stream.outputs.return_value = {}

    with patch("custom_components.yandex_smart_home.capability_video.KEEP_WARM_INTERVAL", 0.01):
        await _keep_stream_warm(cast(Stream, stream))
