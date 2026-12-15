from datetime import UTC, datetime, timedelta
from http import HTTPStatus
import struct
from unittest.mock import Mock, patch

from aiohttp.hdrs import ACCESS_CONTROL_ALLOW_ORIGIN
from aiohttp.web import Request, Response
from homeassistant import core
from homeassistant.auth.models import Credentials
from homeassistant.components import demo
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.stream.hls import HlsStreamOutput
from homeassistant.const import CONF_ID, CONF_PLATFORM, CONF_TOKEN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entityfilter import CONF_INCLUDE_ENTITIES
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.yandex_smart_home import DOMAIN
from custom_components.yandex_smart_home.config_flow import ConfigFlowHandler
from custom_components.yandex_smart_home.const import (
    CONF_CONNECTION_TYPE,
    CONF_FILTER,
    CONF_FILTER_SOURCE,
    CONF_SKILL,
    CONF_USER_ID,
    ConnectionType,
    EntityFilterSource,
)
from custom_components.yandex_smart_home.helpers import SmartHomePlatform
from custom_components.yandex_smart_home.http import (
    YandexHlsPlaylistView,
    _fast_part_last_part_start,
    _player_cors_on_response_prepare,
    _sanitize_fragment_boxes,
    _sanitize_init_boxes,
    _set_fragment_sequence,
    _set_tfdt_value,
)

from . import REQ_ID

CLIENT_ID_YANDEX = "https://social.yandex.net"
CLIENT_ID_VK = "https://vc.go.mail.ru"


@pytest.fixture
async def hass_access_token_yandex(
    hass: HomeAssistant, hass_admin_user: MockUser, hass_admin_credential: Credentials
) -> str:
    refresh_token = await hass.auth.async_create_refresh_token(
        hass_admin_user, CLIENT_ID_YANDEX, credential=hass_admin_credential
    )
    return hass.auth.async_create_access_token(refresh_token)


async def test_http_anonymous_views(
    hass_platform_direct: HomeAssistant, aiohttp_client: ClientSessionGenerator
) -> None:
    http_client = await aiohttp_client(hass_platform_direct.http.app)
    response = await http_client.head("/api/yandex_smart_home/v1.0")
    assert response.status == HTTPStatus.OK

    response = await http_client.get("/api/yandex_smart_home/v1.0/ping")
    assert response.status == HTTPStatus.OK
    assert await response.text() == "Yandex Smart Home"


async def test_http_unauthorized(hass_platform_direct: HomeAssistant, aiohttp_client: ClientSessionGenerator) -> None:
    http_client = await aiohttp_client(hass_platform_direct.http.app)

    response = await http_client.get("/api/yandex_smart_home/v1.0/user/unlink")
    assert response.status == HTTPStatus.UNAUTHORIZED


@pytest.mark.usefixtures("hass_platform_direct")
async def test_http_unknown_platform(hass_client: ClientSessionGenerator, caplog: pytest.LogCaptureFixture) -> None:
    http_client = await hass_client()
    response = await http_client.post("/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID})
    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert caplog.messages[-2] == "Request from unsupported platform, client_id: https://example.com/app"


async def test_http_config_entry_selection(
    hass_platform: HomeAssistant,
    hass_client: ClientSessionGenerator,
    caplog: pytest.LogCaptureFixture,
    issue_registry: ir.IssueRegistry,
) -> None:
    hass = hass_platform

    await async_setup_component(hass, DOMAIN, {})

    user_foo = MockUser(name="User Foo").add_to_hass(hass)
    http_client_foo = await hass_client(
        hass.auth.async_create_access_token(await hass.auth.async_create_refresh_token(user_foo, CLIENT_ID_YANDEX))
    )

    user_bar = MockUser(name="User Bar").add_to_hass(hass)
    http_client_bar = await hass_client(
        hass.auth.async_create_access_token(await hass.auth.async_create_refresh_token(user_bar, CLIENT_ID_YANDEX))
    )

    user_baz = MockUser(name="User Baz").add_to_hass(hass)
    http_client_baz = await hass_client(
        hass.auth.async_create_access_token(await hass.auth.async_create_refresh_token(user_baz, CLIENT_ID_YANDEX))
    )

    caplog.clear()
    response = await http_client_foo.get("/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID})
    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert caplog.messages[-2] == "Failed to find Yandex Smart Home integration for request from yandex (user User Foo)"
    assert issue_registry.async_get_issue(DOMAIN, f"missing_integration_yandex_{user_foo.id}") is not None

    entry_foo = MockConfigEntry(
        domain=DOMAIN,
        version=ConfigFlowHandler.VERSION,
        data={CONF_CONNECTION_TYPE: ConnectionType.DIRECT, CONF_PLATFORM: SmartHomePlatform.YANDEX},
        options={
            CONF_FILTER_SOURCE: EntityFilterSource.CONFIG_ENTRY,
            CONF_FILTER: {CONF_INCLUDE_ENTITIES: ["light.kitchen"]},
            CONF_SKILL: {
                CONF_USER_ID: user_foo.id,
                CONF_ID: "foo",
                CONF_TOKEN: "token",
            },
        },
    )
    entry_foo.add_to_hass(hass)
    await hass.config_entries.async_setup(entry_foo.entry_id)
    response = await http_client_foo.get("/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID})
    assert response.status == HTTPStatus.OK
    assert (await response.json())["payload"]["user_id"] == user_foo.id
    assert [d["id"] for d in (await response.json())["payload"]["devices"]] == ["light.kitchen"]
    assert issue_registry.async_get_issue(DOMAIN, f"missing_integration_yandex_{user_foo.id}") is None

    # fallback to another user config entry
    response = await http_client_bar.get("/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID})
    assert response.status == HTTPStatus.OK
    assert (await response.json())["payload"]["user_id"] == user_foo.id

    entry_baz = MockConfigEntry(
        domain=DOMAIN,
        version=ConfigFlowHandler.VERSION,
        data={CONF_CONNECTION_TYPE: ConnectionType.DIRECT, CONF_PLATFORM: SmartHomePlatform.YANDEX},
        options={
            CONF_FILTER_SOURCE: EntityFilterSource.CONFIG_ENTRY,
            CONF_FILTER: {CONF_INCLUDE_ENTITIES: ["sensor.outside_temp"]},
            CONF_SKILL: {
                CONF_USER_ID: user_baz.id,
                CONF_ID: "foo",
                CONF_TOKEN: "token",
            },
        },
    )
    entry_baz.add_to_hass(hass)
    await hass.config_entries.async_setup(entry_baz.entry_id)

    # two entry, strict selection
    response = await http_client_bar.get("/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID})
    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert issue_registry.async_get_issue(DOMAIN, f"missing_integration_yandex_{user_bar.id}") is not None

    response = await http_client_baz.get("/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID})
    assert response.status == HTTPStatus.OK
    assert (await response.json())["payload"]["user_id"] == user_baz.id
    assert [d["id"] for d in (await response.json())["payload"]["devices"]] == ["sensor.outside_temp"]


async def test_http_config_entry_selection_multiplatform(
    hass_platform: HomeAssistant,
    hass_client: ClientSessionGenerator,
    caplog: pytest.LogCaptureFixture,
    issue_registry: ir.IssueRegistry,
) -> None:
    hass = hass_platform

    await async_setup_component(hass, DOMAIN, {})

    user_yandex = MockUser(name="User Yandex").add_to_hass(hass)
    http_client_yandex = await hass_client(
        hass.auth.async_create_access_token(await hass.auth.async_create_refresh_token(user_yandex, CLIENT_ID_YANDEX))
    )

    user_vk = MockUser(name="User VK").add_to_hass(hass)
    http_client_vk = await hass_client(
        hass.auth.async_create_access_token(await hass.auth.async_create_refresh_token(user_vk, CLIENT_ID_VK))
    )

    caplog.clear()
    response = await http_client_yandex.get(
        "/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID}
    )
    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert (
        caplog.messages[-2] == "Failed to find Yandex Smart Home integration for request from yandex (user User Yandex)"
    )
    assert issue_registry.async_get_issue(DOMAIN, f"missing_integration_yandex_{user_yandex.id}") is not None

    caplog.clear()
    response = await http_client_vk.get("/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID})
    assert response.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert caplog.messages[-2] == "Failed to find Yandex Smart Home integration for request from vk (user User VK)"
    assert issue_registry.async_get_issue(DOMAIN, f"missing_integration_vk_{user_vk.id}") is not None

    entry_yandex = MockConfigEntry(
        domain=DOMAIN,
        version=ConfigFlowHandler.VERSION,
        data={CONF_CONNECTION_TYPE: ConnectionType.DIRECT, CONF_PLATFORM: SmartHomePlatform.YANDEX},
        options={
            CONF_FILTER_SOURCE: EntityFilterSource.CONFIG_ENTRY,
            CONF_FILTER: {CONF_INCLUDE_ENTITIES: ["light.kitchen"]},
            CONF_SKILL: {
                CONF_USER_ID: user_yandex.id,
                CONF_ID: "foo",
                CONF_TOKEN: "token",
            },
        },
    )
    entry_yandex.add_to_hass(hass)
    await hass.config_entries.async_setup(entry_yandex.entry_id)
    response = await http_client_yandex.get(
        "/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID}
    )
    assert response.status == HTTPStatus.OK
    assert (await response.json())["payload"]["user_id"] == user_yandex.id
    assert [d["id"] for d in (await response.json())["payload"]["devices"]] == ["light.kitchen"]
    assert issue_registry.async_get_issue(DOMAIN, f"missing_integration_yandex_{user_yandex.id}") is None

    entry_vk = MockConfigEntry(
        domain=DOMAIN,
        version=ConfigFlowHandler.VERSION,
        data={CONF_CONNECTION_TYPE: ConnectionType.DIRECT, CONF_PLATFORM: SmartHomePlatform.VK},
        options={
            CONF_FILTER_SOURCE: EntityFilterSource.CONFIG_ENTRY,
            CONF_FILTER: {CONF_INCLUDE_ENTITIES: ["sensor.outside_temp"]},
            CONF_SKILL: {
                CONF_USER_ID: user_vk.id,
                CONF_ID: "foo",
            },
        },
    )
    entry_vk.add_to_hass(hass)
    await hass.config_entries.async_setup(entry_vk.entry_id)
    response = await http_client_vk.get("/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID})
    assert response.status == HTTPStatus.OK
    assert (await response.json())["payload"]["user_id"] == user_vk.id
    assert [d["id"] for d in (await response.json())["payload"]["devices"]] == ["sensor.outside_temp"]
    assert issue_registry.async_get_issue(DOMAIN, f"missing_integration_vk_{user_vk.id}") is None


async def test_http_config_entry_no_skill(
    hass_platform: HomeAssistant,
    hass_client: ClientSessionGenerator,
) -> None:
    hass = hass_platform

    await async_setup_component(hass, DOMAIN, {})

    user_foo = MockUser(name="User Foo").add_to_hass(hass)
    http_client_foo = await hass_client(
        hass.auth.async_create_access_token(await hass.auth.async_create_refresh_token(user_foo, CLIENT_ID_YANDEX))
    )

    user_bar = MockUser(name="User Bar").add_to_hass(hass)
    http_client_bar = await hass_client(
        hass.auth.async_create_access_token(await hass.auth.async_create_refresh_token(user_bar, CLIENT_ID_YANDEX))
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=ConfigFlowHandler.VERSION,
        data={CONF_CONNECTION_TYPE: ConnectionType.DIRECT, CONF_PLATFORM: SmartHomePlatform.YANDEX},
        options={CONF_FILTER_SOURCE: EntityFilterSource.YAML},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)

    response = await http_client_foo.get("/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID})
    assert response.status == HTTPStatus.OK
    assert (await response.json())["payload"]["user_id"] == user_foo.id
    response = await http_client_bar.get("/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID})
    assert response.status == HTTPStatus.OK
    assert (await response.json())["payload"]["user_id"] == user_bar.id


@pytest.mark.usefixtures("hass_platform_direct")
async def test_http_user_unlink(hass_client: ClientSessionGenerator, hass_access_token_yandex: str) -> None:
    http_client = await hass_client(hass_access_token_yandex)
    response = await http_client.post("/api/yandex_smart_home/v1.0/user/unlink", headers={"X-Request-Id": REQ_ID})
    assert response.status == HTTPStatus.OK
    assert await response.json() == {"request_id": REQ_ID}


@pytest.mark.usefixtures("hass_platform_direct")
async def test_http_user_devices(
    hass_client: ClientSessionGenerator,
    hass_access_token_yandex: str,
    hass_admin_user: MockUser,
) -> None:
    http_client = await hass_client(hass_access_token_yandex)
    response = await http_client.get("/api/yandex_smart_home/v1.0/user/devices", headers={"X-Request-Id": REQ_ID})

    assert response.status == HTTPStatus.OK
    assert await response.json() == {
        "request_id": REQ_ID,
        "payload": {
            "user_id": hass_admin_user.id,
            "devices": [
                {
                    "id": "sensor.outside_temp",
                    "name": "Температура за бортом",
                    "type": "devices.types.sensor.climate",
                    "properties": [
                        {
                            "type": "devices.properties.float",
                            "retrievable": True,
                            "reportable": True,
                            "parameters": {"instance": "temperature", "unit": "unit.temperature.celsius"},
                        }
                    ],
                    "device_info": {
                        "model": "sensor.outside_temp",
                    },
                },
                {
                    "id": "binary_sensor.front_door",
                    "name": "Front Door",
                    "type": "devices.types.sensor.open",
                    "properties": [
                        {
                            "type": "devices.properties.event",
                            "retrievable": True,
                            "reportable": True,
                            "parameters": {
                                "instance": "open",
                                "events": [{"value": "opened"}, {"value": "closed"}],
                            },
                        }
                    ],
                    "device_info": {
                        "model": "binary_sensor.front_door",
                    },
                },
                {
                    "id": "light.kitchen",
                    "name": "Kitchen Light",
                    "type": "devices.types.light",
                    "capabilities": [
                        {
                            "type": "devices.capabilities.color_setting",
                            "retrievable": True,
                            "reportable": True,
                            "parameters": {"color_model": "rgb", "temperature_k": {"min": 1500, "max": 6500}},
                        },
                        {"type": "devices.capabilities.on_off", "retrievable": True, "reportable": True},
                        {
                            "type": "devices.capabilities.range",
                            "retrievable": True,
                            "reportable": True,
                            "parameters": {
                                "instance": "brightness",
                                "random_access": True,
                                "range": {"min": 1.0, "max": 100.0, "precision": 1.0},
                                "unit": "unit.percent",
                            },
                        },
                    ],
                    "device_info": {
                        "model": "light.kitchen",
                    },
                },
            ],
        },
    }


@pytest.mark.usefixtures("hass_platform_direct")
async def test_http_user_devices_query(
    hass_client: ClientSessionGenerator,
    hass_access_token_yandex: str,
) -> None:
    http_client = await hass_client(hass_access_token_yandex)
    response = await http_client.post(
        "/api/yandex_smart_home/v1.0/user/devices/query",
        json={"devices": [{"id": "sensor.outside_temp"}]},
        headers={"X-Request-Id": REQ_ID},
    )
    assert response.status == HTTPStatus.OK
    assert await response.json() == {
        "request_id": REQ_ID,
        "payload": {
            "devices": [
                {
                    "id": "sensor.outside_temp",
                    "properties": [
                        {"type": "devices.properties.float", "state": {"instance": "temperature", "value": 15.6}}
                    ],
                }
            ]
        },
    }

    response = await http_client.post(
        "/api/yandex_smart_home/v1.0/user/devices/query",
        json={"devices": [{"id": "sensor.not_existed"}]},
        headers={"X-Request-Id": REQ_ID},
    )
    assert response.status == HTTPStatus.OK
    assert await response.json() == {
        "request_id": REQ_ID,
        "payload": {"devices": [{"id": "sensor.not_existed", "error_code": "DEVICE_UNREACHABLE"}]},
    }


async def test_http_user_devices_action(
    hass_platform_direct: HomeAssistant,
    hass_client: ClientSessionGenerator,
    hass_access_token_yandex: str,
) -> None:
    hass = hass_platform_direct

    with patch(
        "homeassistant.components.demo.COMPONENTS_WITH_CONFIG_ENTRY_DEMO_PLATFORM",
        [Platform.SWITCH],
    ):
        await async_setup_component(hass, core.DOMAIN, {})
        await async_setup_component(hass, demo.DOMAIN, {})
        await hass.async_block_till_done()

    state = hass.states.get("switch.ac")
    assert state is not None
    assert state.state == "off"

    http_client = await hass_client(hass_access_token_yandex)

    payload = {
        "payload": {
            "devices": [
                {
                    "id": "switch.ac",
                    "capabilities": [
                        {"type": "devices.capabilities.on_off", "state": {"instance": "on", "value": True}}
                    ],
                }
            ]
        }
    }
    response = await http_client.post(
        "/api/yandex_smart_home/v1.0/user/devices/action", json=payload, headers={"X-Request-Id": REQ_ID}
    )
    assert response.status == HTTPStatus.OK
    assert await response.json() == {
        "request_id": REQ_ID,
        "payload": {
            "devices": [
                {
                    "id": "switch.ac",
                    "capabilities": [
                        {
                            "type": "devices.capabilities.on_off",
                            "state": {"instance": "on", "action_result": {"status": "DONE"}},
                        }
                    ],
                }
            ]
        },
    }

    await hass.async_block_till_done()
    state = hass.states.get("switch.ac")
    assert state is not None
    assert state.state == "on"


class _HlsTestView(HomeAssistantView):
    url = "/api/hls/test/master_playlist.m3u8"
    name = "api:yandex_smart_home:test_hls"
    requires_auth = False

    @staticmethod
    async def get(_request: Request) -> Response:
        return Response(text="#EXTM3U")


async def test_http_player_cors_forces_origin(
    hass_platform_direct: HomeAssistant, aiohttp_client: ClientSessionGenerator
) -> None:
    hass = hass_platform_direct
    hass.http.register_view(_HlsTestView())

    http_client = await aiohttp_client(hass.http.app)

    response = await http_client.get("/api/hls/test/master_playlist.m3u8", headers={"Origin": "https://home.yandex.ru"})
    assert response.status == HTTPStatus.OK
    assert response.headers[ACCESS_CONTROL_ALLOW_ORIGIN] == "https://home.yandex.ru"

    response = await http_client.get("/api/hls/test/master_playlist.m3u8")
    assert response.status == HTTPStatus.OK
    assert response.headers[ACCESS_CONTROL_ALLOW_ORIGIN] == "https://yastatic.net"

    response = await http_client.get(
        "/api/hls/test/master_playlist.m3u8",
        headers={"Origin": "https://example.com"},
    )
    assert response.status == HTTPStatus.OK
    assert response.headers[ACCESS_CONTROL_ALLOW_ORIGIN] == "https://yastatic.net"


async def test_player_cors_on_response_prepare() -> None:
    request = Mock(spec=Request)
    request.path = "/api/hls/token/master_playlist.m3u8"
    request.headers = {"Origin": "https://home.yandex.ru"}
    response = Response()
    await _player_cors_on_response_prepare(request, response)
    assert response.headers[ACCESS_CONTROL_ALLOW_ORIGIN] == "https://home.yandex.ru"

    request.headers = {"Origin": "https://example.com"}
    response = Response()
    await _player_cors_on_response_prepare(request, response)
    assert response.headers[ACCESS_CONTROL_ALLOW_ORIGIN] == "https://yastatic.net"

    request.path = "/api/yandex_smart_home/hls/token/playlist.m3u8"
    request.headers = {}
    response = Response()
    await _player_cors_on_response_prepare(request, response)
    assert response.headers[ACCESS_CONTROL_ALLOW_ORIGIN] == "https://yastatic.net"

    request.path = "/api/yandex_smart_home/v1.0/user/devices"
    response = Response(headers={ACCESS_CONTROL_ALLOW_ORIGIN: "https://example.com"})
    await _player_cors_on_response_prepare(request, response)
    assert response.headers[ACCESS_CONTROL_ALLOW_ORIGIN] == "https://example.com"


async def test_http_player_cors_forces_origin_when_app_frozen(
    hass: HomeAssistant, aiohttp_client: ClientSessionGenerator
) -> None:
    """The player CORS header must be added even when the HTTP app is already frozen.

    Real HA starts the HTTP server (freezing the app) before third-party
    integrations set up, so ``async_register_http`` runs on a frozen app.
    """
    await async_setup_component(hass, "http", {})
    app = hass.http.app
    # Mirror HA's server.start(): the router stays mutable, everything else freezes.
    app._router.freeze = lambda: None  # type: ignore[method-assign]
    app.freeze()
    assert app.frozen

    await async_setup_component(hass, DOMAIN, {})

    hass.http.register_view(_HlsTestView())
    http_client = await aiohttp_client(hass.http.app)

    response = await http_client.get("/api/hls/test/master_playlist.m3u8")
    assert response.status == HTTPStatus.OK
    assert response.headers[ACCESS_CONTROL_ALLOW_ORIGIN] == "https://yastatic.net"


async def test_http_yandex_hls_playlist_unknown_token(
    hass_platform_direct: HomeAssistant, aiohttp_client: ClientSessionGenerator
) -> None:
    hass = hass_platform_direct
    hass.http.register_view(YandexHlsPlaylistView())

    http_client = await aiohttp_client(hass.http.app)

    response = await http_client.get(
        "/api/yandex_smart_home/hls/0123/playlist.m3u8",
        headers={"Origin": "https://home.yandex.ru"},
    )
    assert response.status == HTTPStatus.NOT_FOUND
    assert response.headers[ACCESS_CONTROL_ALLOW_ORIGIN] == "https://home.yandex.ru"


async def test_http_yandex_hls_master_playlist_adds_program_id() -> None:
    sample = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,CODECS="avc1"\nplaylist.m3u8\n'
    with patch("custom_components.yandex_smart_home.http.HlsMasterPlaylistView.render", return_value=sample):
        master_playlist = YandexHlsPlaylistView._render_master_playlist(
            Mock(spec=HlsStreamOutput),
            "https://example.com/api/yandex_smart_home/hls/token/playlist.m3u8",
        )

    assert master_playlist is not None
    assert master_playlist.startswith("#EXTM3U\n#EXT-X-PROGRAM-ID:1\n")
    assert master_playlist.endswith("https://example.com/api/yandex_smart_home/hls/token/playlist.m3u8\n")


async def test_http_yandex_hls_master_playlist_adds_resolution() -> None:
    sample = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,CODECS="avc1"\nplaylist.m3u8\n'
    track = Mock(spec=HlsStreamOutput)
    track.sequences = [0, 1]
    track.get_segment.return_value = Mock(init=b"")
    with (
        patch("custom_components.yandex_smart_home.http.HlsMasterPlaylistView.render", return_value=sample),
        patch("custom_components.yandex_smart_home.http._resolution_from_init", return_value=(640, 736)),
    ):
        master_playlist = YandexHlsPlaylistView._render_master_playlist(
            track,
            "https://example.com/api/yandex_smart_home/hls/token/playlist.m3u8",
        )

    assert master_playlist is not None
    assert '#EXT-X-STREAM-INF:RESOLUTION=640x736,BANDWIDTH=1,CODECS="avc1"' in master_playlist


async def test_http_yandex_hls_playlist_strips_ll_hls() -> None:
    sample = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:6\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXT-X-PART-INF:PART-TARGET=0.500\n"
        "#EXT-X-SERVER-CONTROL:CAN-BLOCK-RELOAD=YES,PART-HOLD-BACK=1.000\n"
        "#EXT-X-START:TIME-OFFSET=-9.420,PRECISE=YES\n"
        "#EXT-X-PROGRAM-DATE-TIME:2026-12-07T20:31:07.787Z\n"
        "#EXTINF:1.000,\n"
        "./segment/1.m4s\n"
        '#EXT-X-PART:DURATION=0.500,URI="./segment/1.0.m4s",INDEPENDENT=YES\n'
        '#EXT-X-PRELOAD-HINT:TYPE=PART,URI="./segment/1.1.m4s"\n'
    )
    track = Mock(spec=HlsStreamOutput)
    track.stream_settings = Mock(ll_hls=False)
    view = YandexHlsPlaylistView()
    with patch("custom_components.yandex_smart_home.http.HlsPlaylistView.render", return_value=sample):
        playlist = view._render_media_playlist(
            track,
            "token",
            "https://example.com",
        )

    assert "#EXT-X-VERSION:6" in playlist
    assert "#EXT-X-PART" not in playlist
    assert "#EXT-X-SERVER-CONTROL" not in playlist
    assert "#EXT-X-PRELOAD-HINT" not in playlist
    assert '#EXT-X-MAP:URI="https://example.com/api/yandex_smart_home/hls/token/init.mp4"' in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/1.m4s" in playlist
    assert "#EXT-X-START:TIME-OFFSET=0,PRECISE=NO" in playlist
    assert "#EXT-X-PROGRAM-DATE-TIME:2026-12-07T20:31:07.787Z" in playlist


async def test_http_yandex_hls_playlist_fixes_target_duration() -> None:
    sample = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:4\n"
        "#EXT-X-TARGETDURATION:5\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:5.280,\n"
        "./segment/1.m4s\n"
    )
    track = Mock(spec=HlsStreamOutput)
    track.stream_settings = Mock(ll_hls=False)
    view = YandexHlsPlaylistView()
    with patch("custom_components.yandex_smart_home.http.HlsPlaylistView.render", return_value=sample):
        playlist = view._render_media_playlist(
            track,
            "token",
            "https://example.com",
        )

    assert "#EXT-X-TARGETDURATION:6" in playlist
    assert "#EXTINF:5.280," in playlist


async def test_http_yandex_hls_playlist_uses_positive_start_offset() -> None:
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:4",
        "#EXT-X-TARGETDURATION:6",
        '#EXT-X-MAP:URI="init.mp4"',
    ]
    for sequence in range(1, 11):
        lines.extend(["#EXTINF:5.280,", f"./segment/{sequence}.m4s"])
    sample = "\n".join(lines) + "\n"
    track = Mock(spec=HlsStreamOutput)
    track.stream_settings = Mock(ll_hls=False)
    view = YandexHlsPlaylistView()
    with patch("custom_components.yandex_smart_home.http.HlsPlaylistView.render", return_value=sample):
        playlist = view._render_media_playlist(
            track,
            "token",
            "https://example.com",
        )

    assert "#EXT-X-START:TIME-OFFSET=34.800,PRECISE=NO" in playlist


async def test_http_yandex_hls_playlist_keeps_ll_hls() -> None:
    complete = Mock()
    complete.sequence = 1
    complete.stream_id = 1
    complete.complete = True
    complete.duration = 6.0
    complete.start_time = datetime(2026, 12, 13, 12, 0, 6, tzinfo=UTC)
    complete.parts = [
        Mock(duration=1.0, has_keyframe=True),
        Mock(duration=1.0, has_keyframe=False),
    ]
    partial = Mock()
    partial.sequence = 2
    partial.stream_id = 1
    partial.complete = False
    partial.duration = 0.0
    partial.start_time = datetime(2026, 12, 13, 12, 0, 12, tzinfo=UTC)
    partial.parts = [Mock(duration=1.0, has_keyframe=True)]

    track = Mock(spec=HlsStreamOutput)
    track.stream_settings = Mock(ll_hls=True, part_target_duration=1.0, min_segment_duration=6.0)
    track.target_duration = 6.0
    track.get_segments.return_value = [complete, partial]

    playlist = YandexHlsPlaylistView._render_low_latency_playlist(
        track,
        "token",
        "https://example.com",
    )

    assert "#EXT-X-TARGETDURATION:6" in playlist
    assert "#EXT-X-PART-INF:PART-TARGET=1.000" in playlist
    assert "#EXT-X-SERVER-CONTROL:CAN-BLOCK-RELOAD=NO,PART-HOLD-BACK=2.000" in playlist
    assert "#EXT-X-START:TIME-OFFSET=-2.000,PRECISE=YES" in playlist
    assert (
        '#EXT-X-PART:DURATION=1.000,URI="https://example.com/api/yandex_smart_home/hls/token/segment/1.0.m4s",'
        "INDEPENDENT=YES"
    ) in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/1.m4s" in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/2.0.m4s" in playlist
    assert (
        '#EXT-X-PRELOAD-HINT:TYPE=PART,URI="https://example.com/api/yandex_smart_home/hls/token/segment/2.1.m4s"'
    ) in playlist


async def test_http_yandex_hls_playlist_ll_hls_ignores_old_sequence_run() -> None:
    old_one = Mock()
    old_one.sequence = 20
    old_one.stream_id = 0
    old_one.complete = True
    old_one.duration = 5.280
    old_one.start_time = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
    old_one.parts = []
    old_two = Mock()
    old_two.sequence = 21
    old_two.stream_id = 0
    old_two.complete = True
    old_two.duration = 5.280
    old_two.start_time = datetime(2026, 12, 13, 12, 0, 5, tzinfo=UTC)
    old_two.parts = []
    new_zero = Mock()
    new_zero.sequence = 0
    new_zero.stream_id = 0
    new_zero.complete = True
    new_zero.duration = 5.0
    new_zero.start_time = datetime(2026, 12, 13, 12, 0, 10, tzinfo=UTC)
    new_zero.parts = [
        Mock(duration=1.0, has_keyframe=True),
        Mock(duration=1.0, has_keyframe=False),
    ]
    new_one = Mock()
    new_one.sequence = 1
    new_one.stream_id = 0
    new_one.complete = False
    new_one.duration = 0.0
    new_one.start_time = datetime(2026, 12, 13, 12, 0, 15, tzinfo=UTC)
    new_one.parts = [Mock(duration=1.0, has_keyframe=True)]

    track = Mock(spec=HlsStreamOutput)
    track.stream_settings = Mock(ll_hls=True, part_target_duration=1.0, min_segment_duration=2.0)
    track.target_duration = 11.0
    track.get_segments.return_value = [old_one, old_two, new_zero, new_one]

    playlist = YandexHlsPlaylistView._render_low_latency_playlist(
        track,
        "token",
        "https://example.com",
    )

    assert "#EXT-X-MEDIA-SEQUENCE:0" in playlist
    assert "/segment/20.m4s" not in playlist
    assert "/segment/21.m4s" not in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/0.m4s" in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/0.0.m4s" in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/1.0.m4s" in playlist


async def test_http_yandex_hls_playlist_ll_hls_requires_parts() -> None:
    segment = Mock()
    segment.sequence = 1
    segment.stream_id = 0
    segment.complete = True
    segment.duration = 5.280
    segment.start_time = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
    segment.parts = []

    track = Mock(spec=HlsStreamOutput)
    track.stream_settings = Mock(ll_hls=True, part_target_duration=1.0, min_segment_duration=2.0)
    track.get_segments.return_value = [segment]

    assert YandexHlsPlaylistView._render_low_latency_playlist(track, "token", "https://example.com") == ""
async def test_http_yandex_hls_playlist_uses_latest_sequence_run() -> None:
    sample = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:6\n"
        "#EXT-X-TARGETDURATION:6\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXT-X-MEDIA-SEQUENCE:20\n"
        "#EXTINF:5.280,\n"
        "./segment/20.m4s\n"
        "#EXTINF:5.280,\n"
        "./segment/21.m4s\n"
        "#EXTINF:5.000,\n"
        "./segment/0.m4s\n"
        "#EXTINF:5.000,\n"
        "./segment/1.m4s\n"
    )
    segments = []
    for sequence in (20, 21, 0, 1):
        segment = Mock()
        segment.sequence = sequence
        segment.complete = True
        segments.append(segment)

    track = Mock(spec=HlsStreamOutput)
    track.stream_settings = Mock(ll_hls=False)
    track.get_segments.return_value = segments
    view = YandexHlsPlaylistView()
    with patch("custom_components.yandex_smart_home.http.HlsPlaylistView.render", return_value=sample):
        playlist = view._render_media_playlist(
            track,
            "token",
            "https://example.com",
        )

    assert "#EXT-X-MEDIA-SEQUENCE:0" in playlist
    assert "/segment/20.m4s" not in playlist
    assert "/segment/21.m4s" not in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/0.m4s" in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/1.m4s" in playlist


async def test_http_yandex_hls_playlist_uses_fast_parts() -> None:
    def _part(keyframe: bool) -> Mock:
        return Mock(duration=1.0, has_keyframe=keyframe, data=b"part")

    one = Mock()
    one.sequence = 1
    one.stream_id = 1
    one.complete = True
    one.duration = 2.0
    one.start_time = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
    one.parts = [_part(True), _part(False)]

    two = Mock()
    two.sequence = 2
    two.stream_id = 1
    two.complete = False
    two.duration = 0.0
    two.start_time = datetime(2026, 12, 13, 12, 0, 2, tzinfo=UTC)
    two.parts = [_part(True), _part(False)]

    track = Mock(spec=HlsStreamOutput)
    track.stream_settings = Mock(ll_hls=True, part_target_duration=1.0, min_segment_duration=2.0)
    track.get_segments.return_value = [one, two]

    view = YandexHlsPlaylistView()
    playlist = view._render_media_playlist(track, "token", "https://example.com")

    assert "#EXT-X-TARGETDURATION:1" in playlist
    assert "#EXT-X-MEDIA-SEQUENCE:0" in playlist
    assert "#EXT-X-START:TIME-OFFSET=0,PRECISE=NO" in playlist
    assert "#EXT-X-PART" not in playlist
    assert "#EXT-X-SERVER-CONTROL" not in playlist
    assert "#EXT-X-PRELOAD-HINT" not in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/2.0.m4s" in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/2.1.m4s" in playlist
    assert "/segment/1.0.m4s" not in playlist
    assert "/segment/2.m4s" not in playlist

    three = Mock()
    three.sequence = 3
    three.stream_id = 1
    three.complete = False
    three.duration = 0.0
    three.start_time = datetime(2026, 12, 13, 12, 0, 4, tzinfo=UTC)
    three.parts = [_part(True), _part(False)]
    track.get_segments.return_value = [one, two, three]

    playlist = view._render_media_playlist(track, "token", "https://example.com")

    assert "#EXT-X-MEDIA-SEQUENCE:2" in playlist
    assert "#EXT-X-START:TIME-OFFSET=0,PRECISE=NO" in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/3.0.m4s" in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/3.1.m4s" in playlist
    assert "/segment/2.0.m4s" not in playlist


async def test_http_yandex_hls_playlist_fast_parts_includes_previous_keyframe_when_behind() -> None:
    def _part(keyframe: bool) -> Mock:
        return Mock(duration=1.0, has_keyframe=keyframe, data=b"part")

    one = Mock()
    one.sequence = 1
    one.stream_id = 1
    one.complete = True
    one.duration = 2.0
    one.start_time = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
    one.parts = [_part(True), _part(False)]

    two = Mock()
    two.sequence = 2
    two.stream_id = 1
    two.complete = False
    two.duration = 0.0
    two.start_time = datetime(2026, 12, 13, 12, 0, 2, tzinfo=UTC)
    two.parts = [_part(True), _part(False)]

    track = Mock(spec=HlsStreamOutput)
    track.stream_settings = Mock(ll_hls=True, part_target_duration=1.0, min_segment_duration=2.0)
    track.get_segments.return_value = [one, two]

    view = YandexHlsPlaylistView()
    token = "fast-part-behind-token"
    try:
        _fast_part_last_part_start[token] = datetime(2026, 12, 13, 12, 0, 1, tzinfo=UTC)
        playlist = view._render_media_playlist(track, token, "https://example.com")
    finally:
        _fast_part_last_part_start.pop(token, None)

    assert "#EXT-X-MEDIA-SEQUENCE:0" in playlist
    assert "#EXT-X-START:TIME-OFFSET=2.000,PRECISE=NO" in playlist
    assert "/segment/1.0.m4s" in playlist
    assert "/segment/2.0.m4s" in playlist


async def test_http_yandex_hls_playlist_fast_parts_falls_back_without_independent_parts() -> None:
    sample = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:4\n"
        "#EXT-X-TARGETDURATION:5\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:1.000,\n"
        "./segment/1.m4s\n"
    )
    segment = Mock()
    segment.sequence = 1
    segment.stream_id = 1
    segment.complete = True
    segment.duration = 1.0
    segment.start_time = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
    segment.parts = [Mock(duration=1.0, has_keyframe=False, data=b"part")]

    track = Mock(spec=HlsStreamOutput)
    track.stream_settings = Mock(ll_hls=False)
    track.get_segments.return_value = [segment]

    view = YandexHlsPlaylistView()
    with patch("custom_components.yandex_smart_home.http.HlsPlaylistView.render", return_value=sample):
        playlist = view._render_media_playlist(
            track,
            "token",
            "https://example.com",
        )

    assert "/segment/1.0.m4s" not in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/1.m4s" in playlist
    assert "#EXT-X-PART" not in playlist


async def test_http_yandex_hls_playlist_fast_parts_ignores_old_sequence_run() -> None:
    old = Mock()
    old.sequence = 20
    old.stream_id = 0
    old.complete = True
    old.duration = 1.0
    old.start_time = datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC)
    old.parts = [Mock(duration=1.0, has_keyframe=True, data=b"old")]

    one = Mock()
    one.sequence = 0
    one.stream_id = 0
    one.complete = True
    one.duration = 1.0
    one.start_time = datetime(2026, 12, 13, 12, 0, 10, tzinfo=UTC)
    one.parts = [Mock(duration=1.0, has_keyframe=True, data=b"new")]

    two = Mock()
    two.sequence = 1
    two.stream_id = 0
    two.complete = False
    two.duration = 0.0
    two.start_time = datetime(2026, 12, 13, 12, 0, 11, tzinfo=UTC)
    two.parts = [Mock(duration=1.0, has_keyframe=True, data=b"new")]

    track = Mock(spec=HlsStreamOutput)
    track.stream_settings = Mock(ll_hls=True, part_target_duration=1.0, min_segment_duration=2.0)
    track.get_segments.return_value = [old, one, two]

    view = YandexHlsPlaylistView()
    playlist = view._render_media_playlist(track, "token", "https://example.com")

    assert "/segment/20.0.m4s" not in playlist
    assert "https://example.com/api/yandex_smart_home/hls/token/segment/1.0.m4s" in playlist


def _fast_part_test_segment(sequence: int, start_time: datetime, part_count: int = 1) -> Mock:
    segment = Mock()
    segment.sequence = sequence
    segment.stream_id = 1
    segment.complete = True
    segment.duration = float(part_count)
    segment.start_time = start_time
    segment.parts = [
        Mock(duration=1.0, has_keyframe=index == 0, data=b"part") for index in range(part_count)
    ]
    return segment


async def test_http_yandex_hls_fast_parts_does_not_wait_for_recent_keyframe() -> None:
    now = datetime.now(UTC)
    track = Mock(spec=HlsStreamOutput)
    track.get_segments.return_value = [_fast_part_test_segment(1, now - timedelta(seconds=1), 2)]

    async def part_recv(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        msg = "part_recv should not be called"
        raise AssertionError(msg)

    track.part_recv = part_recv
    view = YandexHlsPlaylistView()

    await view._maybe_wait_for_fresh_keyframe(track, "token")


async def test_http_yandex_hls_fast_parts_does_not_wait_for_recent_keyframe_without_interval() -> None:
    now = datetime.now(UTC)
    track = Mock(spec=HlsStreamOutput)
    track.get_segments.return_value = [_fast_part_test_segment(1, now - timedelta(seconds=1.2), 2)]

    async def part_recv(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        msg = "part_recv should not be called"
        raise AssertionError(msg)

    track.part_recv = part_recv
    view = YandexHlsPlaylistView()

    await view._maybe_wait_for_fresh_keyframe(track, "token")


async def test_http_yandex_hls_fast_parts_waits_for_next_keyframe_using_segment_duration() -> None:
    now = datetime.now(UTC)
    current = _fast_part_test_segment(1, now - timedelta(seconds=4), 5)
    fresh = _fast_part_test_segment(2, now, 2)
    track = Mock(spec=HlsStreamOutput)
    track.get_segments.return_value = [current]
    calls = 0

    async def part_recv(*args: object, **kwargs: object) -> bool:
        nonlocal calls
        del args, kwargs
        calls += 1
        track.get_segments.return_value = [current, fresh]
        return True

    track.part_recv = part_recv
    view = YandexHlsPlaylistView()

    await view._maybe_wait_for_fresh_keyframe(track, "token")

    assert calls == 1


async def test_http_yandex_hls_fast_parts_waits_for_fresh_keyframe_even_when_wait_exceeds_current_age() -> None:
    now = datetime.now(UTC)
    current = _fast_part_test_segment(1, now - timedelta(seconds=1.5), 5)
    fresh = _fast_part_test_segment(2, now, 2)
    track = Mock(spec=HlsStreamOutput)
    track.get_segments.return_value = [current]
    calls = 0

    async def part_recv(*args: object, **kwargs: object) -> bool:
        nonlocal calls
        del args, kwargs
        calls += 1
        track.get_segments.return_value = [current, fresh]
        return True

    track.part_recv = part_recv
    view = YandexHlsPlaylistView()

    await view._maybe_wait_for_fresh_keyframe(track, "token")

    assert calls == 1


async def test_http_yandex_hls_fast_parts_waits_for_fresh_keyframe() -> None:
    now = datetime.now(UTC)
    old = _fast_part_test_segment(1, now - timedelta(seconds=9))
    current = _fast_part_test_segment(2, now - timedelta(seconds=4), 2)
    fresh = _fast_part_test_segment(3, now, 2)
    track = Mock(spec=HlsStreamOutput)
    track.get_segments.return_value = [old, current]
    calls = 0

    async def part_recv(*args: object, **kwargs: object) -> bool:
        nonlocal calls
        del args, kwargs
        calls += 1
        track.get_segments.return_value = [old, current, fresh]
        return True

    track.part_recv = part_recv
    view = YandexHlsPlaylistView()

    await view._maybe_wait_for_fresh_keyframe(track, "token")

    assert calls == 1


async def test_http_yandex_hls_fast_parts_waits_for_overdue_keyframe() -> None:
    now = datetime.now(UTC)
    old = _fast_part_test_segment(1, now - timedelta(seconds=11))
    current = _fast_part_test_segment(2, now - timedelta(seconds=5.8), 2)
    fresh = _fast_part_test_segment(3, now - timedelta(seconds=0.5), 2)
    track = Mock(spec=HlsStreamOutput)
    track.get_segments.return_value = [old, current]
    calls = 0

    async def part_recv(*args: object, **kwargs: object) -> bool:
        nonlocal calls
        del args, kwargs
        calls += 1
        track.get_segments.return_value = [old, current, fresh]
        return True

    track.part_recv = part_recv
    view = YandexHlsPlaylistView()

    await view._maybe_wait_for_fresh_keyframe(track, "token")

    assert calls == 1


async def test_http_yandex_hls_fast_parts_does_not_wait_for_far_overdue_keyframe() -> None:
    now = datetime.now(UTC)
    old = _fast_part_test_segment(1, now - timedelta(seconds=16))
    current = _fast_part_test_segment(2, now - timedelta(seconds=11), 2)
    track = Mock(spec=HlsStreamOutput)
    track.get_segments.return_value = [old, current]

    async def part_recv(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        msg = "part_recv should not be called"
        raise AssertionError(msg)

    track.part_recv = part_recv
    view = YandexHlsPlaylistView()

    await view._maybe_wait_for_fresh_keyframe(track, "token")


async def test_http_yandex_hls_fast_parts_skips_wait_during_cooldown() -> None:
    now = datetime.now(UTC)
    old = _fast_part_test_segment(1, now - timedelta(seconds=9))
    current = _fast_part_test_segment(2, now - timedelta(seconds=4), 2)
    track = Mock(spec=HlsStreamOutput)
    track.get_segments.return_value = [old, current]

    async def part_recv(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        msg = "part_recv should not be called"
        raise AssertionError(msg)

    track.part_recv = part_recv
    view = YandexHlsPlaylistView()
    view._fast_part_wait_cooldown["token"] = float("inf")

    await view._maybe_wait_for_fresh_keyframe(track, "token")


async def test_http_yandex_hls_fast_parts_waits_for_future_keyframe_to_become_playable() -> None:
    now = datetime.now(UTC)
    future = _fast_part_test_segment(1, now + timedelta(seconds=2), 2)
    track = Mock(spec=HlsStreamOutput)
    track.get_segments.return_value = [future]
    calls = 0

    async def part_recv(*args: object, **kwargs: object) -> bool:
        nonlocal calls
        del args, kwargs
        calls += 1
        track.get_segments.return_value = [_fast_part_test_segment(1, datetime.now(UTC), 1)]
        return True

    track.part_recv = part_recv
    view = YandexHlsPlaylistView()

    await view._maybe_wait_for_fresh_keyframe(track, "token")

    assert calls == 1


def test_http_yandex_hls_fast_part_window_falls_back_to_previous_playable_keyframe() -> None:
    now = datetime.now(UTC)
    current = _fast_part_test_segment(1, now - timedelta(seconds=4), 5)
    future = _fast_part_test_segment(7, now + timedelta(seconds=3), 2)
    track = Mock(spec=HlsStreamOutput)
    track.get_segments.return_value = [current, future]
    view = YandexHlsPlaylistView()

    window = view._fast_part_window(view._fast_part_entries(track))

    assert window
    assert window[0][3] == current.start_time
    assert all((now - entry[3]).total_seconds() >= -0.3 for entry in window)


def test_http_yandex_hls_fast_part_entries_keeps_latest_stream_segments() -> None:
    now = datetime.now(UTC)
    old = _fast_part_test_segment(1, now - timedelta(seconds=6), 3)
    new = _fast_part_test_segment(7, now - timedelta(seconds=1), 2)
    track = Mock(spec=HlsStreamOutput)
    track.get_segments.return_value = [old, new]
    view = YandexHlsPlaylistView()

    entries = view._fast_part_entries(track)

    assert [segment.sequence for segment, *_ in entries] == [1, 1, 1, 7, 7]


def test_http_yandex_hls_sanitizes_fragment_boxes() -> None:
    tfhd = struct.pack(">I4sB3sI", 16, b"tfhd", 0, b"\x02\x00\x38", 1)
    trun = struct.pack(">I4sB3sI", 16, b"trun", 1, b"\x00\x03\x05", 0)
    traf = struct.pack(">I4s", 8 + len(tfhd) + len(trun), b"traf") + tfhd + trun
    moof = struct.pack(">I4s", 8 + len(traf), b"moof") + traf

    data = bytearray(moof)
    _sanitize_fragment_boxes(data)

    assert data[25:28] == b"\x02\x00\x38"
    assert data[40] == 0
    assert data[41:44] == b"\x00\x03\x05"


def test_http_yandex_hls_sets_fragment_sequence() -> None:
    mfhd = struct.pack(">I4sB3sI", 16, b"mfhd", 0, b"\x00\x00\x00", 7)
    moof = struct.pack(">I4s", 8 + len(mfhd), b"moof") + mfhd

    data = bytearray(moof)
    _set_fragment_sequence(data, 2)

    assert data[20:24] == struct.pack(">I", 2)


def test_http_yandex_hls_keeps_valid_init_boxes() -> None:
    trex = struct.pack(">I4sB3sI", 32, b"trex", 0, b"\x00\x00\x00", 1) + b"\x00" * 16
    mvex = struct.pack(">I4s", 8 + len(trex), b"mvex") + trex
    moov = struct.pack(">I4s", 8 + len(mvex), b"moov") + mvex
    ftyp = struct.pack(">I4sI4s", 16, b"ftyp", 0x0200, b"isom")

    assert _sanitize_init_boxes(ftyp + moov) == ftyp + moov


def test_http_yandex_hls_sanitizes_init_boxes() -> None:
    trex = struct.pack(">I4sB3sI", 40, b"trex", 0, b"\x00\x00\x03", 1) + b"\x00" * 24
    mvex = struct.pack(">I4s", 8 + len(trex), b"mvex") + trex
    moov = struct.pack(">I4s", 8 + len(mvex), b"moov") + mvex
    ftyp = struct.pack(">I4sI4s", 16, b"ftyp", 0x0200, b"isom")

    sanitized = _sanitize_init_boxes(ftyp + moov)

    assert len(sanitized) == len(ftyp) + 8 + 8 + 32
    assert sanitized == (
        ftyp
        + struct.pack(">I4s", 48, b"moov")
        + struct.pack(">I4s", 40, b"mvex")
        + struct.pack(">I4sB3sI", 32, b"trex", 0, b"\x00\x00\x00", 1)
        + b"\x00" * 16
    )


def test_http_yandex_hls_sets_wall_clock_tfdt() -> None:
    tfdt = struct.pack(">I4sB3sQ", 20, b"tfdt", 1, b"\x00\x00\x00", 123456789012345)
    data = bytearray(struct.pack(">I4s", 8 + len(tfdt), b"traf") + tfdt)

    assert _set_tfdt_value(data, 0, len(data), 1797113536955000)
    assert struct.unpack(">Q", data[20:28])[0] == 1797113536955000
