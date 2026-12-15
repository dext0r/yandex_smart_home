import asyncio
from collections.abc import Coroutine, Generator
import json
from typing import Any, Self, cast, override
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientConnectionError, ClientSession, ClientWebSocketResponse, WSMessage, WSMsgType
from aiohttp.web import Response
from homeassistant.components.camera import DynamicStreamSettings
from homeassistant.components.stream import Stream, StreamSettings
from homeassistant.components.stream.hls import HlsMasterPlaylistView
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
import yarl

from custom_components.yandex_smart_home.cloud_stream import CloudStreamManager, WebRequest
from tests.test_capability_video import MockStreamOutput


class MockWSConnection(ClientWebSocketResponse):
    def __init__(self, url: str, **kwargs: Any) -> None:
        self.url = url
        self.msg = kwargs.get("msg", []) or []
        self.send_queue: list[Any] = []

        self._close_code: int | None = kwargs.get("ws_close_code")

    def __aiter__(self) -> Self:
        return self

    def __anext__(self) -> Any:
        return self._async_next_msg()

    async def _async_next_msg(self) -> Any:
        try:
            return self.msg.pop(0)
        except IndexError:
            raise StopAsyncIteration

    async def close(self, *_: Any, **__: Any) -> bool:
        return True

    @override
    async def send_bytes(self, data: Any, compress: int | None = None) -> None:
        self.send_queue.append(data)


class MockSession:
    def __init__(
        self, aioclient: AiohttpClientMocker, ws_close_code: int | None = None, msg: list[WSMessage] | None = None
    ) -> None:
        self.aioclient = aioclient
        self.ws: MockWSConnection | None = None
        self.ws_close_code = ws_close_code
        self.msg: list[WSMessage] = msg or []

    async def ws_connect(self, *args: Any, **kwargs: Any) -> MockWSConnection:
        kwargs["ws_close_code"] = self.ws_close_code
        kwargs["msg"] = self.msg
        self.ws = MockWSConnection(*args, **kwargs)
        return self.ws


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
        return "/foo"

    @override
    def add_provider(self, fmt: str, timeout: int | None = None) -> MockStreamOutput:
        return MockStreamOutput()


@pytest.fixture(autouse=True, name="mock_call_later")
def mock_call_later_fixture() -> Generator[AsyncMock]:
    with patch("custom_components.yandex_smart_home.cloud_stream.async_call_later") as mock_call_later:
        yield mock_call_later


async def test_cloud_stream_connect(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    session = MockSession(aioclient_mock)
    stream = MockStream(hass)
    cloud_stream = CloudStreamManager(hass, stream, cast(ClientSession, session))

    with (
        patch.object(hass.loop, "create_task") as mock_async_create_task,
        patch("custom_components.yandex_smart_home.cloud_stream.WAIT_FOR_CONNECTION_TIMEOUT", 0.1),
    ):
        await cloud_stream.async_start()
        assert cloud_stream._ws is None
        mock_async_create_task.assert_not_called()

    stream.access_token = "foo"

    with (
        patch.object(cloud_stream, "_async_connect"),
        patch("custom_components.yandex_smart_home.cloud_stream.WAIT_FOR_CONNECTION_TIMEOUT", 0.1),
    ):
        await cloud_stream.async_start()
        assert not cloud_stream._connected.is_set()
        assert cloud_stream.stream_url == "https://stream.yaha-cloud.ru/foo/master_playlist.m3u8"

    with patch("custom_components.yandex_smart_home.cloud_stream.WAIT_FOR_CONNECTION_TIMEOUT", 1):
        await cloud_stream.async_start()
        assert cloud_stream._connected.is_set()


async def test_cloud_stream_connect_task_reuse(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    session = MockSession(aioclient_mock)
    stream = MockStream(hass)
    stream.access_token = "foo"
    cloud_stream = CloudStreamManager(hass, stream, cast(ClientSession, session))

    created: list[asyncio.Task[None]] = []
    original_create_task = hass.loop.create_task

    def counting_create_task(coro: Coroutine[Any, Any, None], **kwargs: Any) -> asyncio.Task[None]:
        task = original_create_task(coro, **kwargs)
        created.append(task)
        return task

    async def slow_connect(*_args: Any) -> None:
        await asyncio.sleep(10)
        cloud_stream._connected.set()

    with (
        patch.object(cloud_stream, "_async_connect", slow_connect),
        patch.object(hass.loop, "create_task", side_effect=counting_create_task),
        patch("custom_components.yandex_smart_home.cloud_stream.WAIT_FOR_CONNECTION_TIMEOUT", 0.1),
    ):
        await cloud_stream.async_start()
        assert len(created) == 1

        # A second start while the connection is in flight must not spawn another connection task.
        await cloud_stream.async_start()
        assert len(created) == 1
        assert cloud_stream._connect_task is created[0]

        # A changed stream token must cancel the in-flight connection task.
        stream.access_token = "bar"
        await cloud_stream.async_start()
        assert len(created) == 2
        assert created[0].cancelled()

        for task in created:
            task.cancel()
        await asyncio.gather(*created, return_exceptions=True)


async def test_cloud_stream_try_reconnect(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog: pytest.LogCaptureFixture
) -> None:
    session = MockSession(aioclient_mock)
    stream = MockStream(hass)
    cloud_stream = CloudStreamManager(hass, stream, cast(ClientSession, session))

    with patch.object(session, "ws_connect") as mock_ws_connect:
        await cloud_stream._async_connect()

        mock_ws_connect.assert_not_called()

    cloud_stream._running_stream_id = "foo"

    with (
        patch.object(session, "ws_connect", side_effect=Exception()),
        patch.object(cloud_stream, "_try_reconnect", return_value=None) as mock_reconnect,
    ):
        await cloud_stream._async_connect()

        mock_reconnect.assert_called_once()

    caplog.clear()
    with (
        patch.object(session, "ws_connect", side_effect=ClientConnectionError()),
        patch.object(cloud_stream, "_try_reconnect", return_value=None) as mock_reconnect,
    ):
        await cloud_stream._async_connect()
        mock_reconnect.assert_called_once()
        assert caplog.messages[-1] == "Failed to connect to Yandex Smart Home cloud"

    session = MockSession(aioclient_mock, ws_close_code=1000)
    stream = MockStream(hass)
    cloud_stream = CloudStreamManager(hass, stream, cast(ClientSession, session))
    cloud_stream._running_stream_id = "foo"

    caplog.clear()
    with patch("custom_components.yandex_smart_home.cloud_stream.async_call_later") as mock_reconnect:
        await cloud_stream._async_connect()
        mock_reconnect.assert_called_once()
        assert caplog.messages[-1] == "Trying to reconnect in 2 seconds"


async def test_cloud_stream_keepalive(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_call_later: AsyncMock
) -> None:
    session = MockSession(aioclient_mock)
    stream = MockStream(hass)
    stream.access_token = "foo"
    unsub_connect_mock = MagicMock()
    unsub_keepalive_mock = MagicMock()
    cloud_stream = CloudStreamManager(hass, stream, cast(ClientSession, session))
    cloud_stream._running_stream_id = "foo"
    cloud_stream._unsub_connect = unsub_connect_mock
    cloud_stream._ws = MockWSConnection(url="foo")

    await cloud_stream._async_keepalive()
    mock_call_later.assert_called_once()

    mock_call_later.reset_mock()
    stream.access_token = None

    cloud_stream._unsub_keepalive = unsub_keepalive_mock
    await cloud_stream._async_keepalive()
    mock_call_later.assert_not_called()
    assert not cloud_stream._connected.is_set()
    assert cloud_stream._ws is None
    assert cloud_stream._unsub_connect is None  # type: ignore[unreachable]
    assert cloud_stream._unsub_keepalive is None
    unsub_connect_mock.assert_called_once()
    unsub_keepalive_mock.assert_called_once()


async def test_cloud_stream_handle_requests(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    requests = [{"view": "master_playlist"}]
    stream = MockStream(hass)
    session = MockSession(
        aioclient_mock, msg=[WSMessage(type=WSMsgType.TEXT, extra=None, data=json.dumps(r)) for r in requests]
    )
    cloud_stream = CloudStreamManager(hass, stream, cast(ClientSession, session))
    cloud_stream._running_stream_id = "foo"
    with patch.object(HlsMasterPlaylistView, "get", return_value=Response(body=b"master")):
        await cloud_stream._async_connect()

    assert session.ws
    assert session.ws.send_queue == [b'{"status_code":200,"headers":{}}\r\nmaster']


async def test_cloud_stream_web_request(hass: HomeAssistant) -> None:
    r = WebRequest(hass, yarl.URL("/test?foo=bar"))
    assert r.query == {"foo": "bar"}
