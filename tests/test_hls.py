from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
import json
import struct
from typing import cast
from unittest.mock import patch

from aiohttp import ClientSession, WSMessage, WSMsgType
from homeassistant.components.camera import DynamicStreamSettings
from homeassistant.components.stream import DOMAIN as STREAM_DOMAIN, Stream, StreamSettings
from homeassistant.components.stream.const import ATTR_STREAMS, HLS_PROVIDER
from homeassistant.components.stream.core import Part, Segment
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.yandex_smart_home.cloud_stream import CloudStreamManager
from custom_components.yandex_smart_home.hls import shift_timestamps

from .test_cloud_stream import MockSession

URL = "/api/yandex_smart_home/hls/abc"
START_TIME = datetime(2026, 12, 28, 12, 0, 0, 500000, tzinfo=UTC)
VIDEO, AUDIO = 1, 2
TIMESCALES = {VIDEO: 90000, AUDIO: 48000}


def box(name: str, *content: bytes) -> bytes:
    body = b"".join(content)
    return struct.pack(">I4s", len(body) + 8, name.encode()) + body


def mock_init(version: int = 0) -> bytes:
    times = bytes([version, 0, 0, 0]) + bytes(16 if version else 8)
    traks = [
        box(
            "trak",
            box("tkhd", times, struct.pack(">I", track_id), bytes(8)),
            box("mdia", box("mdhd", times, struct.pack(">I", timescale), bytes(8))),
        )
        for track_id, timescale in TIMESCALES.items()
    ]
    return box("ftyp", b"mp42") + box("moov", box("mvhd", bytes(100)), *traks)


def mock_fragment(video: float, audio: float) -> bytes:
    trafs = [
        box(
            "traf",
            box("tfhd", bytes(4), struct.pack(">I", track_id), bytes(4)),
            box("tfdt", b"\x01\x00\x00\x00", struct.pack(">Q", round(timestamp * TIMESCALES[track_id]))),
            box("trun", bytes(12)),
        )
        for track_id, timestamp in ((VIDEO, video), (AUDIO, audio))
    ]
    return box("moof", box("mfhd", bytes(8)), *trafs) + box("mdat", b"moof traf tfdt")


def shifted(video: float, audio: float) -> bytes:
    return mock_fragment(video + START_TIME.timestamp(), audio + START_TIME.timestamp())


def add_segment(stream: Stream, sequence: int, parts: list[bytes], stream_id: int = 0, init: bytes = b"") -> Segment:
    segment = Segment(sequence, init or mock_init(), stream_id, START_TIME, [], duration=len(parts))
    segment.parts = [Part(1, True, data) for data in parts]
    stream.outputs()[HLS_PROVIDER]._async_put(segment)
    return segment


@pytest.fixture(name="stream")
async def stream_fixture(hass: HomeAssistant) -> AsyncGenerator[Stream]:
    settings = StreamSettings(
        ll_hls=True, min_segment_duration=6, part_target_duration=1, hls_advance_part_limit=3, hls_part_timeout=0.1
    )
    stream = Stream(hass, "test", {}, settings, DynamicStreamSettings())
    stream.access_token = "abc"
    hass.data[STREAM_DOMAIN] = {ATTR_STREAMS: [stream]}
    provider = stream.add_provider(HLS_PROVIDER)
    with patch.object(stream, "start"):
        yield stream
    provider.idle_timer.clear()


@pytest.mark.parametrize("version", [0, 1])
async def test_hls_shift_timestamps(stream: Stream, version: int) -> None:
    parts = [mock_fragment(0, 0.25), mock_fragment(1, 1.25)]
    segment = add_segment(stream, 0, parts, init=mock_init(version))

    # part from the middle of the segment may be requested first
    assert shift_timestamps(stream, segment, parts[1]) == shifted(1, 1.25)
    assert shift_timestamps(stream, segment, parts[0]) == shifted(0, 0.25)
    assert shift_timestamps(stream, segment, b"".join(parts)) == shifted(0, 0.25) + shifted(1, 1.25)
    assert shift_timestamps(stream, segment, bytes(16)) == bytes(16)


async def test_hls_shift_timestamps_same_offset(stream: Stream) -> None:
    data = mock_fragment(0, 0)
    assert shift_timestamps(stream, add_segment(stream, 0, [data]), data) == shifted(0, 0)

    # start time in HA drifts from media timestamps, it should not lead to gaps
    data = mock_fragment(6, 6)
    assert shift_timestamps(stream, add_segment(stream, 1, [data]), data) == shifted(6, 6)

    # source was reconnected, timestamps start from zero
    data = mock_fragment(0, 0)
    assert shift_timestamps(stream, add_segment(stream, 2, [data], stream_id=1), data) == shifted(0, 0)


async def test_hls_shift_timestamps_reopened_stream(stream: Stream) -> None:
    data = mock_fragment(0, 0)
    assert shift_timestamps(stream, add_segment(stream, 0, [data]), data) == shifted(0, 0)

    # stream was stopped and started again: the same object and stream_id, timestamps start from zero
    stream.access_token = "def"
    segment = add_segment(stream, 0, [data])
    segment.start_time = START_TIME + timedelta(minutes=5)
    assert shift_timestamps(stream, segment, data) == shifted(300, 300)
    assert shift_timestamps(stream, segment, mock_fragment(1, 1)) == shifted(301, 301)


@pytest.mark.usefixtures("hass_platform_direct")
async def test_hls_views(stream: Stream, hass_client_no_auth: ClientSessionGenerator) -> None:
    client = await hass_client_no_auth()
    for sequence in range(2):
        start = sequence * 2
        add_segment(stream, sequence, [mock_fragment(start, start), mock_fragment(start + 1, start + 1)])

    with patch("homeassistant.components.stream.hls.get_codec_string", return_value="avc1.64001e"):
        response = await client.get(f"{URL}/master_playlist.m3u8", headers={"Origin": "https://yastatic.net"})
    assert response.status == HTTPStatus.OK
    assert response.headers["Access-Control-Allow-Origin"] == "https://yastatic.net"
    assert (await response.text()).splitlines()[-1] == "playlist.m3u8"

    response = await client.get(f"{URL}/playlist.m3u8")
    assert response.status == HTTPStatus.OK
    playlist = await response.text()
    assert 'URI="init.mp4"' in playlist
    assert "./segment/0.m4s" in playlist
    assert "./segment/1.1.m4s" in playlist

    response = await client.get(f"{URL}/init.mp4")
    assert await response.read() == mock_init()

    response = await client.get(f"{URL}/segment/0.m4s")
    assert await response.read() == shifted(0, 0) + shifted(1, 1)

    response = await client.get(f"{URL}/segment/1.1.m4s")
    assert await response.read() == shifted(3, 3)

    for path in ("segment/5.m4s", "segment/5.0.m4s"):
        assert (await client.get(f"{URL}/{path}")).status == HTTPStatus.NOT_FOUND
    assert (await client.get("/api/yandex_smart_home/hls/def/playlist.m3u8")).status == HTTPStatus.NOT_FOUND


async def test_hls_cloud_stream(hass: HomeAssistant, stream: Stream, aioclient_mock: AiohttpClientMocker) -> None:
    add_segment(stream, 0, [mock_fragment(0, 0), mock_fragment(1, 1)])
    requests = [{"view": "segment", "sequence": "0"}, {"view": "part", "sequence": "0", "part_num": "1"}]
    session = MockSession(
        aioclient_mock, msg=[WSMessage(type=WSMsgType.TEXT, extra=None, data=json.dumps(r)) for r in requests]
    )
    cloud_stream = CloudStreamManager(hass, stream, cast(ClientSession, session))
    cloud_stream._running_stream_id = "abc"
    await cloud_stream._async_connect()

    assert session.ws
    assert [message.split(b"\r\n", 1)[1] for message in session.ws.send_queue] == [
        shifted(0, 0) + shifted(1, 1),
        shifted(1, 1),
    ]
