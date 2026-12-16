"""The Yandex Smart Home HTTP interface."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
import contextlib
from datetime import UTC, datetime, timedelta
import hashlib
from itertools import pairwise
import logging
import math
import re
import statistics
import struct
from typing import TYPE_CHECKING, Any, Final, TypeVar, cast

from aiohttp.hdrs import ACCESS_CONTROL_ALLOW_ORIGIN
from aiohttp.web import (
    Application,
    HTTPNotFound,
    HTTPServiceUnavailable,
    Request,
    Response,
    StreamResponse,
    json_response,
)
from homeassistant.components.http import KEY_HASS, KEY_HASS_REFRESH_TOKEN_ID, HomeAssistantView
from homeassistant.components.stream import (
    DOMAIN as STREAM_DOMAIN,
    Stream,
    const as stream_const,
    hls as stream_hls,
)
from homeassistant.components.stream.const import ATTR_SETTINGS, ATTR_STREAMS, HLS_PROVIDER
from homeassistant.components.stream.core import Part, Segment, StreamSettings
from homeassistant.components.stream.fmp4utils import transform_init
from homeassistant.components.stream.hls import HlsMasterPlaylistView, HlsPlaylistView, HlsStreamOutput
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir, network

from . import DOMAIN, handlers
from .const import ISSUE_ID_MISSING_INTEGRATION
from .helpers import RequestData, SmartHomePlatform, async_wait_for_playable_hls, hls_track_summary

if TYPE_CHECKING:
    from . import YandexSmartHome

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T", bound="YandexSmartHomeView")

_PLAYER_ORIGIN: Final = "https://yastatic.net"
_PLAYER_HOSTS: Final = {"yandex.ru", "yandex.net", "yandex.com", "ya.ru", "yastatic.net"}
_PLAYER_HOST_SUFFIXES: Final = (".yandex.ru", ".yandex.net", ".yandex.com", ".ya.ru", ".yastatic.net")
_HLS_URL_PREFIX = "/api/hls/"
_YANDEX_HLS_URL_PREFIX = f"/api/{DOMAIN}/hls/"
_HLS_PLAYLIST_WAIT_TIMEOUT: Final = 5.0
_STREAM_SEGMENT_RETENTION: Final = 20
_SEGMENT_BODY_CACHE_LIMIT: Final = 32
_RECENT_PTS_LIMIT: Final = 512
_YANDEX_HLS_VERSION: Final = "fmp4-exact-v57-latency1"
_YANDEX_HLS_PLAYLIST_SEGMENT_LIMIT: Final = 3
_YANDEX_HLS_TARGET_DURATION: Final = 5
_YANDEX_HLS_TARGET_LATENCY: Final = 18.0
_YANDEX_HLS_MIN_SEGMENT_DURATION: Final = 1.4
_YANDEX_HLS_PART_TARGET_DURATION: Final = 0.7
_YANDEX_HLS_HLS_ADVANCE_PART_LIMIT: Final = 5
_YANDEX_HLS_HLS_PART_TIMEOUT: Final = 1.0
_INIT_TRACK_INFO_CACHE_LIMIT: Final = 16
_init_track_info_cache: dict[bytes, dict[int, tuple[int, bool]]] = {}
_YANDEX_HLS_FAST_PART_LIMIT: Final = 12
_YANDEX_HLS_FAST_PART_FUTURE_SLACK: Final = 0.3
_YANDEX_HLS_FAST_PART_MAX_AGE: Final = 1.0
_YANDEX_HLS_FAST_PART_MAX_WAIT: Final = 5.5
_YANDEX_HLS_FAST_PART_MIN_IMPROVEMENT: Final = 1.0
_YANDEX_HLS_FAST_PART_INGEST_DELAY: Final = 0.35
_YANDEX_HLS_FAST_PART_LATE_WAIT: Final = 2.5
_YANDEX_HLS_FAST_PART_WAIT_COOLDOWN: Final = 3.0
_fast_part_last_part_start: dict[str, datetime] = {}


async def _log_request(request: Request) -> None:
    """Log the request."""
    if body := await request.text():
        _LOGGER.debug(f"Request: {request.url} ({request.method} data: {body})")
    else:
        _LOGGER.debug(f"Request: {request.url} ({request.method})")


def _player_origin_for_request(request: Request) -> str:
    """Return the Yandex player origin that is allowed to read HLS responses."""
    origin = request.headers.get("Origin")
    if origin and origin.lower().startswith("https://"):
        host = origin[8:].split("/", 1)[0].lower()
        if host in _PLAYER_HOSTS or host.endswith(_PLAYER_HOST_SUFFIXES):
            return origin
    return _PLAYER_ORIGIN


def _prune_fast_part_last_part_start(hass: HomeAssistant) -> None:
    """Drop fast-part playback state for stream tokens that no longer exist."""
    active_tokens = {
        stream.access_token
        for stream in hass.data.get(STREAM_DOMAIN, {}).get(ATTR_STREAMS, [])
    }
    for stale_token in list(_fast_part_last_part_start):
        if stale_token not in active_tokens:
            del _fast_part_last_part_start[stale_token]


def _range_response(body: bytes, request: Request, headers: dict[str, str]) -> Response:
    """Serve a body with HTTP Range support for Yandex HLS assets."""
    headers = {**headers, "Accept-Ranges": "bytes"}
    range_header = request.headers.get("Range")
    if not range_header:
        return Response(body=body, headers=headers)

    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
    total = len(body)
    if match is None:
        return Response(status=416, headers={**headers, "Content-Range": f"bytes */{total}"})

    start_text, end_text = match.groups()
    if not start_text and not end_text:
        return Response(status=416, headers={**headers, "Content-Range": f"bytes */{total}"})

    if not start_text:
        suffix_length = int(end_text)
        if suffix_length == 0:
            return Response(status=416, headers={**headers, "Content-Range": f"bytes */{total}"})
        start = max(0, total - suffix_length)
        end = total - 1
    else:
        start = int(start_text)
        end = int(end_text) if end_text else total - 1

    if start >= total or start > end:
        return Response(status=416, headers={**headers, "Content-Range": f"bytes */{total}"})

    end = min(end, total - 1)
    return Response(
        status=206,
        body=body[start : end + 1],
        headers={**headers, "Content-Range": f"bytes {start}-{end}/{total}"},
    )


def _resolution_from_init(init: bytes | None) -> tuple[int, int] | None:
    """Return the first video width/height from an fMP4 init segment."""
    if not isinstance(init, bytes):
        return None
    search_from = 0
    while True:
        index = init.find(b"stsd", search_from)
        if index == -1:
            return None
        entry_start = index + 12
        if entry_start + 36 <= len(init):
            _, entry_type = struct.unpack(">I4s", init[entry_start : entry_start + 8])
            if entry_type in {b"avc1", b"hvc1", b"hev1", b"mp4v"}:
                width, height = struct.unpack(">HH", init[entry_start + 32 : entry_start + 36])
                if width and height:
                    return width, height
        search_from = index + 4


def _mp4_boxes(data: bytes | bytearray, start: int, end: int) -> list[tuple[int, bytes, int]]:
    """Return the top-level MP4 boxes inside a byte range."""
    boxes: list[tuple[int, bytes, int]] = []
    pos = start
    while pos + 8 <= end:
        size, box_type = struct.unpack(">I4s", data[pos : pos + 8])
        if size == 0:
            size = end - pos
        elif size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack(">Q", data[pos + 8 : pos + 16])[0]
        if size < 8 or pos + size > end:
            break
        boxes.append((pos, box_type, size))
        pos += size
    return boxes


def _set_mp4_full_box_flags(data: bytearray, box_start: int, flags: int) -> None:
    """Rewrite the 24-bit flags of an MP4 full box."""
    data[box_start + 9 : box_start + 12] = struct.pack(">I", flags & 0x00FFFFFF)[1:]


def _sanitize_fragment_boxes(data: bytearray) -> None:
    """Normalize fMP4 fragment boxes that strict CMAF players may reject."""
    for moof_start, moof_type, moof_size in _mp4_boxes(data, 0, len(data)):
        if moof_type != b"moof":
            continue
        for traf_start, traf_type, traf_size in _mp4_boxes(data, moof_start + 8, moof_start + moof_size):
            if traf_type != b"traf":
                continue
            for box_start, box_type, box_size in _mp4_boxes(data, traf_start + 8, traf_start + traf_size):
                if box_type == b"tfhd" and box_size >= 16:
                    flags = int.from_bytes(data[box_start + 9 : box_start + 12], "big")
                    _set_mp4_full_box_flags(data, box_start, flags & 0x2003B)
                elif box_type == b"trun" and box_size >= 16:
                    data[box_start + 8] = 0
                    flags = int.from_bytes(data[box_start + 9 : box_start + 12], "big")
                    _set_mp4_full_box_flags(data, box_start, flags & 0x0F05)


def _set_fragment_sequence(data: bytearray, sequence: int) -> None:
    """Align the fMP4 fragment sequence number with the HLS segment number."""
    for moof_start, moof_type, moof_size in _mp4_boxes(data, 0, len(data)):
        if moof_type != b"moof":
            continue
        for mfhd_start, mfhd_type, mfhd_size in _mp4_boxes(data, moof_start + 8, moof_start + moof_size):
            if mfhd_type == b"mfhd" and mfhd_size >= 16:
                data[mfhd_start + 12 : mfhd_start + 16] = struct.pack(">I", sequence & 0xFFFFFFFF)


def _sanitize_init_boxes(init: bytes) -> bytes:
    """Normalize fMP4 init boxes that strict CMAF players may reject."""
    top_level = _mp4_boxes(init, 0, len(init))
    moov_index = next((index for index, (_, box_type, _) in enumerate(top_level) if box_type == b"moov"), None)
    if moov_index is None:
        return init
    moov_start, _, moov_size = top_level[moov_index]
    moov_children = _mp4_boxes(init, moov_start + 8, moov_start + moov_size)
    rebuilt_children: list[bytes] = []
    changed = False
    for child_start, child_type, child_size in moov_children:
        child_body = init[child_start : child_start + child_size]
        if child_type != b"mvex":
            rebuilt_children.append(child_body)
            continue
        rebuilt_trex: list[bytes] = []
        for trex_start, trex_type, trex_size in _mp4_boxes(init, child_start + 8, child_start + child_size):
            trex_body = init[trex_start : trex_start + trex_size]
            if trex_type != b"trex" or len(trex_body) < 12:
                rebuilt_trex.append(trex_body)
                continue
            flags = int.from_bytes(trex_body[9:12], "big")
            if len(trex_body) != 32 or flags:
                changed = True
            sanitized_trex = bytearray(trex_body[:32].ljust(32, b"\x00"))
            sanitized_trex[0:4] = struct.pack(">I", 32)
            _set_mp4_full_box_flags(sanitized_trex, 0, 0)
            rebuilt_trex.append(bytes(sanitized_trex))
        new_mvex_size = 8 + sum(len(item) for item in rebuilt_trex)
        if new_mvex_size != child_size:
            changed = True
        rebuilt_children.append(struct.pack(">I4s", new_mvex_size, b"mvex") + b"".join(rebuilt_trex))
    if not changed:
        return init
    new_moov_size = 8 + sum(len(item) for item in rebuilt_children)
    return (
        init[:moov_start]
        + struct.pack(">I4s", new_moov_size, b"moov")
        + b"".join(rebuilt_children)
        + init[moov_start + moov_size :]
    )


def _init_track_info(init: bytes) -> dict[int, tuple[int, bool]]:
    """Map fMP4 track ids to their timescale and audio flag."""
    track_info: dict[int, tuple[int, bool]] = {}
    for moov_start, _, moov_size in _mp4_boxes(init, 0, len(init)):
        if init[moov_start + 4 : moov_start + 8] != b"moov":
            continue
        for trak_start, _, trak_size in _mp4_boxes(init, moov_start + 8, moov_start + moov_size):
            track_id: int | None = None
            timescale = 0
            is_audio = False
            for child_start, child_type, child_size in _mp4_boxes(init, trak_start + 8, trak_start + trak_size):
                if child_type == b"tkhd" and child_size >= 20:
                    track_id_offset = child_start + 28 if init[child_start + 8] == 1 else child_start + 20
                    track_id = struct.unpack(">I", init[track_id_offset : track_id_offset + 4])[0]
            for mdia_start, mdia_type, mdia_size in _mp4_boxes(init, trak_start + 8, trak_start + trak_size):
                if mdia_type != b"mdia":
                    continue
                for grandchild_start, grandchild_type, grandchild_size in _mp4_boxes(
                    init, mdia_start + 8, mdia_start + mdia_size
                ):
                    if grandchild_type == b"mdhd" and grandchild_size >= 24:
                        mdhd_version = init[grandchild_start + 8]
                        timescale_offset = grandchild_start + (28 if mdhd_version == 1 else 20)
                        if timescale_offset + 4 <= len(init):
                            timescale = struct.unpack(">I", init[timescale_offset : timescale_offset + 4])[0]
                    elif grandchild_type == b"minf":
                        for stbl_start, stbl_type, stbl_size in _mp4_boxes(
                            init, grandchild_start + 8, grandchild_start + grandchild_size
                        ):
                            if stbl_type != b"stbl":
                                continue
                            for stsd_start, stsd_type, stsd_size in _mp4_boxes(
                                init, stbl_start + 8, stbl_start + stbl_size
                            ):
                                if stsd_type != b"stsd" or stsd_size < 24:
                                    continue
                                _, sample_type = struct.unpack(">I4s", init[stsd_start + 16 : stsd_start + 24])
                                is_audio = sample_type in {b"mp4a", b"alac", b"aac "}
            if track_id is not None and timescale:
                track_info[track_id] = (timescale, is_audio)
    return track_info


def _init_track_info_cached(init: bytes) -> dict[int, tuple[int, bool]]:
    """Return parsed fMP4 track info with a small process-local cache."""
    key = hashlib.blake2b(init, digest_size=16).digest()
    track_info = _init_track_info_cache.get(key)
    if track_info is None:
        track_info = _init_track_info(init)
        if len(_init_track_info_cache) >= _INIT_TRACK_INFO_CACHE_LIMIT:
            _init_track_info_cache.pop(next(iter(_init_track_info_cache)), None)
        _init_track_info_cache[key] = track_info
    return track_info


def _trun_sample_fields(trun_start: int, count: int, flags: int) -> tuple[list[int], list[int]]:
    """Return the offsets of sample-duration and sample-CTO fields in a trun box."""
    durations: list[int] = []
    ctos: list[int] = []
    if not flags & 0x100 and not flags & 0x800:
        return durations, ctos
    pos = trun_start + 16
    if flags & 0x1:
        pos += 4
    if flags & 0x4:
        pos += 4
    for _ in range(count):
        if flags & 0x100:
            durations.append(pos)
            pos += 4
        if flags & 0x200:
            pos += 4
        if flags & 0x400:
            pos += 4
        if flags & 0x800:
            ctos.append(pos)
            pos += 4
    return durations, ctos


def _scale_durations(values: list[int], target: int) -> list[int]:
    """Scale sample durations so their sum matches the target while preserving shape."""
    if not values:
        return []
    total = sum(values)
    if total <= 0:
        base, extra = divmod(target, len(values))
        return [base + (1 if index < extra else 0) for index in range(len(values))]
    scaled = [max(1, round(value * target / total)) for value in values]
    while sum(scaled) > target and any(value > 1 for value in scaled):
        index = max((index for index, value in enumerate(scaled) if value > 1), key=lambda index: scaled[index])
        scaled[index] -= 1
    while sum(scaled) < target:
        index = max(range(len(scaled)), key=lambda index: (values[index], scaled[index]))
        scaled[index] += 1
    return scaled


def _tfdt_value(data: bytes | bytearray, traf_start: int, traf_size: int) -> int | None:
    """Return the tfdt base media decode time value from a traf box."""
    for child_start, child_type, child_size in _mp4_boxes(data, traf_start + 8, traf_start + traf_size):
        if child_type == b"tfdt" and child_size >= 16:
            version = data[child_start + 8]
            offset = child_start + 12
            size = 8 if version == 1 else 4
            if offset + size <= len(data):
                return int.from_bytes(data[offset : offset + size], "big")
    return None


def _set_tfdt_value(data: bytearray, traf_start: int, traf_size: int, value: int) -> bool:
    """Rewrite the tfdt base media decode time value inside a traf box."""
    if value < 0:
        return False
    for child_start, child_type, child_size in _mp4_boxes(data, traf_start + 8, traf_start + traf_size):
        if child_type == b"tfdt" and child_size >= 16:
            version = data[child_start + 8]
            offset = child_start + 12
            size = 8 if version == 1 else 4
            if offset + size <= len(data) and value < 1 << (size * 8):
                data[offset : offset + size] = value.to_bytes(size, "big", signed=False)
                return True
    return False


def _set_tfhd_default_duration(
    data: bytearray,
    tfhd_start: int,
    tfhd_size: int,
    track_id: int,
    count: int,
    target: int,
) -> bool:
    """Normalize a tfhd default sample duration for tracks that omit trun durations."""
    del tfhd_size
    flags = int.from_bytes(data[tfhd_start + 9 : tfhd_start + 12], "big")
    pos = tfhd_start + 12
    if pos + 4 > len(data):
        return False
    existing_id = struct.unpack(">I", data[pos : pos + 4])[0]
    pos += 4
    if existing_id != track_id:
        return False
    if flags & 0x0001:
        pos += 8
    if flags & 0x0002:
        pos += 4
    if not flags & 0x0008 or count <= 0 or target <= 0:
        return False
    if pos + 4 > len(data):
        return False
    default_duration = struct.unpack(">I", data[pos : pos + 4])[0]
    if default_duration <= 0:
        return False
    total = default_duration * count
    if total == target:
        return False
    data[pos : pos + 4] = struct.pack(">I", max(1, round(target / count)))
    return True


def _dedupe_video_pts(
    data: bytearray,
    traf_start: int,
    traf_size: int,
    timescale: int,
    trun_start: int,
    count: int,
    duration_offsets: list[int],
    cto_offsets: list[int],
    recent_pts: deque[int],
) -> None:
    """Nudge repeated video PTS values by one tick so MSE does not discard the frame."""
    del timescale, trun_start
    if count <= 0 or len(duration_offsets) != count or len(cto_offsets) != count:
        return
    tfdt = _tfdt_value(data, traf_start, traf_size)
    if tfdt is None:
        return
    durations = [struct.unpack(">I", data[offset : offset + 4])[0] for offset in duration_offsets]
    seen: set[int] = set(recent_pts)
    dts = tfdt
    for cto_offset, sample_duration in zip(cto_offsets, durations, strict=True):
        original_cto = struct.unpack(">i", data[cto_offset : cto_offset + 4])[0]
        pts = dts + original_cto
        while pts in seen:
            pts += 1
        delta = pts - (dts + original_cto)
        if delta:
            data[cto_offset : cto_offset + 4] = struct.pack(">i", original_cto + delta)
        seen.add(pts)
        recent_pts.append(pts)
        dts += sample_duration


def _fix_segment_sample_durations(
    segment: bytes,
    init: bytes | None,
    duration: float,
    start_time: datetime | None = None,
    use_wall_clock: bool = False,
    recent_pts: deque[int] | None = None,
) -> bytes:
    """Rescale fMP4 sample durations and normalize segment timestamps for MSE players."""
    if not segment or not isinstance(init, bytes) or not init or duration <= 0:
        return segment
    track_info = _init_track_info_cached(init)
    if not track_info:
        return segment
    data = bytearray(segment)
    base_seconds: float | None = None
    if start_time is not None and use_wall_clock:
        base_seconds = max(0.0, start_time.timestamp())
    tfdt_entries: list[tuple[int, int, int, int, int]] = []
    for moof_start, _, moof_size in _mp4_boxes(data, 0, len(data)):
        if data[moof_start + 4 : moof_start + 8] != b"moof":
            continue
        for traf_start, _, traf_size in _mp4_boxes(data, moof_start + 8, moof_start + moof_size):
            track_id: int | None = None
            for child_start, child_type, _ in _mp4_boxes(data, traf_start + 8, traf_start + traf_size):
                if child_type == b"tfhd" and child_start + 16 <= len(data):
                    track_id = struct.unpack(">I", data[child_start + 12 : child_start + 16])[0]
            if track_id is None or track_id not in track_info:
                continue
            timescale, _ = track_info[track_id]
            if not timescale:
                continue
            tfdt = _tfdt_value(data, traf_start, traf_size)
            if base_seconds is not None and tfdt is not None:
                tfdt_entries.append((traf_start, traf_size, track_id, timescale, tfdt))
    if base_seconds is not None and tfdt_entries:
        for traf_start, traf_size, _, timescale, _ in tfdt_entries:
            _set_tfdt_value(data, traf_start, traf_size, round(base_seconds * timescale))
    for moof_start, _, moof_size in _mp4_boxes(data, 0, len(data)):
        if data[moof_start + 4 : moof_start + 8] != b"moof":
            continue
        for traf_start, _, traf_size in _mp4_boxes(data, moof_start + 8, moof_start + moof_size):
            track_id = None
            trun_start: int | None = None
            tfhd_start: int | None = None
            tfhd_size = 0
            for child_start, child_type, child_size in _mp4_boxes(data, traf_start + 8, traf_start + traf_size):
                if child_type == b"tfhd" and child_start + 16 <= len(data):
                    track_id = struct.unpack(">I", data[child_start + 12 : child_start + 16])[0]
                    tfhd_start = child_start
                    tfhd_size = child_size
                elif child_type == b"trun" and child_start + 16 <= len(data):
                    trun_start = child_start
            if track_id is None or trun_start is None or track_id not in track_info:
                continue
            flags = int.from_bytes(data[trun_start + 9 : trun_start + 12], "big")
            count = struct.unpack(">I", data[trun_start + 12 : trun_start + 16])[0]
            if count <= 0:
                continue
            timescale, _ = track_info[track_id]
            if not timescale:
                continue
            target = round(duration * timescale)
            duration_offsets, cto_offsets = _trun_sample_fields(trun_start, count, flags)
            if duration_offsets:
                total = sum(struct.unpack(">I", data[offset : offset + 4])[0] for offset in duration_offsets)
                if target > 0 and total != target:
                    values = [struct.unpack(">I", data[offset : offset + 4])[0] for offset in duration_offsets]
                    for offset, value in zip(duration_offsets, _scale_durations(values, target), strict=True):
                        data[offset : offset + 4] = struct.pack(">I", value)
                if cto_offsets and recent_pts is not None and not track_info[track_id][1]:
                    _dedupe_video_pts(
                        data,
                        traf_start,
                        traf_size,
                        timescale,
                        trun_start,
                        count,
                        duration_offsets,
                        cto_offsets,
                        recent_pts,
                    )
            elif tfhd_start is not None:
                _set_tfhd_default_duration(data, tfhd_start, tfhd_size, track_id, count, target)
    return bytes(data)


@callback
def async_register_http(hass: HomeAssistant, component: YandexSmartHome) -> None:
    """Register HTTP views for Yandex Smart Home."""
    _extend_stream_segment_retention()
    _register_player_cors(hass.http.app)
    hass.http.register_view(YandexHlsPlaylistView())
    hass.http.register_view(YandexHlsInitView())
    hass.http.register_view(YandexHlsSegmentView())
    hass.http.register_view(YandexHlsPartView())
    hass.http.register_view(YandexSmartHomeUnauthorizedView(component))
    return hass.http.register_view(YandexSmartHomeAPIView(component))


@callback
def _register_player_cors(app: Application) -> None:
    """Force the player CORS header on /api/hls/* responses.

    Real HA starts the HTTP server (freezing the app) before this integration
    sets up, so ``on_response_prepare`` may already be frozen. aiohttp's
    ``Signal`` is a ``FrozenList`` with no ``unfreeze()`` and C-level
    internals, so when frozen we swap in a new frozen signal that carries the
    existing handlers plus ours.
    """
    signal = app.on_response_prepare
    if not signal.frozen:
        signal.append(_player_cors_on_response_prepare)
        _LOGGER.debug("Player CORS listener registered for %s* URLs", _HLS_URL_PREFIX)
        return

    replacement = type(signal)(app)
    for handler in signal:
        replacement.append(handler)
    replacement.append(_player_cors_on_response_prepare)
    replacement.freeze()
    app._on_response_prepare = replacement
    _LOGGER.warning("Player CORS listener registered on a frozen HTTP app for %s* URLs", _HLS_URL_PREFIX)


async def _player_cors_on_response_prepare(request: Request, response: StreamResponse) -> None:
    """Force the Access-Control-Allow-Origin value required by the Yandex video player."""
    if request.path.startswith(_HLS_URL_PREFIX) or request.path.startswith(_YANDEX_HLS_URL_PREFIX):
        response.headers[ACCESS_CONTROL_ALLOW_ORIGIN] = _player_origin_for_request(request)
        response.headers.setdefault("Vary", "Origin")
        response.headers["Access-Control-Allow-Credentials"] = "true"
        if request.method == "OPTIONS":
            response.headers["Access-Control-Allow-Methods"] = "GET, HEAD, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = (
                request.headers.get("Access-Control-Request-Headers")
                or "Origin, Content-Type, Accept, Range, X-Requested-With"
            )
            response.headers["Access-Control-Max-Age"] = "86400"


def async_http_request(  # noqa: UP047
    func: Callable[[_T, HomeAssistant, Request, RequestData], Awaitable[Response]],
) -> Callable[[_T, Request], Coroutine[Any, Any, Response]]:
    """Decorate an async function to handle authorized HTTP requests."""

    async def decorator(self: _T, request: Request) -> Response:
        """Decorate."""
        await _log_request(request)

        hass: HomeAssistant = request.app[KEY_HASS]
        context = self.context(request)

        refresh_token = hass.auth.async_get_refresh_token(request[KEY_HASS_REFRESH_TOKEN_ID])
        assert refresh_token is not None

        platform = SmartHomePlatform.from_client_id(refresh_token.client_id or "")
        if not platform:
            _LOGGER.error(f"Request from unsupported platform, client_id: {refresh_token.client_id}")
            raise HTTPServiceUnavailable

        entry_data = self._component.get_direct_connection_entry_data(platform, refresh_token.user.id)
        if not entry_data and len(hass.config_entries.async_entries(DOMAIN)) == 1:
            # backward compatibility
            entry_data = self._component.get_direct_connection_entry_data(platform, None)

        issue_id = f"{ISSUE_ID_MISSING_INTEGRATION}_{platform}_{refresh_token.user.id}"
        if not entry_data:
            _LOGGER.error(
                f"Failed to find Yandex Smart Home integration for request "
                f"from {platform} (user {refresh_token.user.name})"
            )
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_ID_MISSING_INTEGRATION,
                translation_placeholders={
                    "platform": platform,
                    "username": refresh_token.user.name or refresh_token.user.id,
                },
            )
            raise HTTPServiceUnavailable

        ir.async_delete_issue(hass, DOMAIN, issue_id)

        data = RequestData(
            entry_data=entry_data,
            context=context,
            platform=platform,
            request_user_id=context.user_id,
            request_id=request.headers.get("X-Request-Id"),
        )
        if entry_data.skill:
            data.request_user_id = entry_data.skill.user_id

        return await func(self, hass, request, data)

    return decorator


def _find_stream(hass: HomeAssistant, token: str) -> Stream | None:
    """Find the HA stream that matches an HLS access token."""
    streams: list[Stream] = hass.data.get(STREAM_DOMAIN, {}).get(ATTR_STREAMS, [])
    return next((item for item in streams if item.access_token == token), None)


def _extend_stream_segment_retention() -> None:
    """Keep more fMP4 segments available for players that refresh the live playlist slowly."""
    for module in (stream_const, stream_hls):
        if int(getattr(module, "MAX_SEGMENTS", 0)) < _STREAM_SEGMENT_RETENTION:
            setattr(module, "MAX_SEGMENTS", _STREAM_SEGMENT_RETENTION)  # noqa: B010
        if int(getattr(module, "NUM_PLAYLIST_SEGMENTS", 0)) < _STREAM_SEGMENT_RETENTION:
            setattr(module, "NUM_PLAYLIST_SEGMENTS", _STREAM_SEGMENT_RETENTION)  # noqa: B010


def _ll_hls_stream_settings(hass: HomeAssistant) -> StreamSettings:
    """Return LL-HLS stream settings for Yandex low-latency playback."""
    settings = hass.data.get(STREAM_DOMAIN, {}).get(ATTR_SETTINGS)
    if isinstance(settings, StreamSettings) and settings.ll_hls:
        return settings
    return StreamSettings(
        ll_hls=True,
        min_segment_duration=_YANDEX_HLS_MIN_SEGMENT_DURATION,
        part_target_duration=_YANDEX_HLS_PART_TARGET_DURATION,
        hls_advance_part_limit=_YANDEX_HLS_HLS_ADVANCE_PART_LIMIT,
        hls_part_timeout=_YANDEX_HLS_HLS_PART_TIMEOUT,
    )


async def _ensure_ll_hls_stream(stream: Stream) -> None:
    """Force the stream into LL-HLS mode before Yandex starts consuming it."""
    with contextlib.suppress(Exception):
        if stream._stream_settings.ll_hls:
            return
        new_settings = _ll_hls_stream_settings(stream.hass)
        stream._stream_settings = new_settings
        for provider in stream.outputs().values():
            provider.stream_settings = new_settings
        if stream._thread is not None and stream._thread.is_alive():
            await stream._stop()


class YandexSmartHomeView(HomeAssistantView):
    def __init__(self, component: YandexSmartHome):
        self._component = component


class YandexHlsPlaylistView(HomeAssistantView):
    """Serve a Yandex-friendly HLS playlist without waiting for a full HA live window."""

    url = rf"/api/{DOMAIN}/hls/{{token:[a-f0-9]+}}/master.m3u8"
    extra_urls = [
        rf"/api/{DOMAIN}/hls/{{token:[a-f0-9]+}}/playlist.m3u8",
    ]
    name = f"api:{DOMAIN}:hls:playlist"
    requires_auth = False

    def __init__(self) -> None:
        super().__init__()
        self._fast_part_sequences: dict[str, dict[tuple[int, int, int], int]] = {}
        self._fast_part_next_sequence: dict[str, int] = {}
        self._fast_part_wait_cooldown: dict[str, float] = {}

    def _prune_fast_part_state(self, hass: HomeAssistant) -> None:
        """Drop synthetic fast-part sequence state for stream tokens that no longer exist."""
        _prune_fast_part_last_part_start(hass)
        active_tokens = {
            stream.access_token
            for stream in hass.data.get(STREAM_DOMAIN, {}).get(ATTR_STREAMS, [])
        }
        for state in (
            self._fast_part_sequences,
            self._fast_part_next_sequence,
            self._fast_part_wait_cooldown,
        ):
            for stale_token in list(state):
                if stale_token not in active_tokens:
                    del state[stale_token]

    def _reset_fast_part_sequences(self, token: str) -> None:
        """Reset synthetic fast-part sequence state without clearing diagnostic history."""
        self._fast_part_sequences.pop(token, None)
        self._fast_part_next_sequence.pop(token, None)
        self._fast_part_wait_cooldown.pop(token, None)
        _fast_part_last_part_start.pop(token, None)

    @staticmethod
    def _fast_part_entries(track: HlsStreamOutput) -> list[tuple[Segment, int, Part, datetime, float]]:
        """Return the latest contiguous parts as ordinary segment entries."""
        try:
            segments = list(track.get_segments())
        except (TypeError, AttributeError):
            return []
        if not segments:
            return []
        stream_ids = [getattr(segment, "stream_id", 0) for segment in segments]
        if all(isinstance(stream_id, int) for stream_id in stream_ids):
            latest_stream_id = max(stream_ids)
            selected = [
                segment
                for segment, stream_id in zip(segments, stream_ids, strict=True)
                if stream_id == latest_stream_id
            ]
        else:
            selected = segments
        entries: list[tuple[Segment, int, Part, datetime, float]] = []
        for segment in selected:
            parts = getattr(segment, "parts", None)
            start_time = getattr(segment, "start_time", None)
            if not isinstance(parts, list) or not parts or start_time is None:
                continue
            offset = 0.0
            for part_num, part in enumerate(parts):
                duration = float(getattr(part, "duration", 0.0) or 0.0)
                if duration <= 0.0 or not getattr(part, "data", None):
                    continue
                entries.append(
                    (
                        segment,
                        part_num,
                        part,
                        start_time + timedelta(seconds=offset),
                        duration,
                    )
                )
                offset += duration
        return entries

    @staticmethod
    def _fast_part_is_playable_start(start: datetime) -> bool:
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        return (datetime.now(UTC) - start).total_seconds() >= -_YANDEX_HLS_FAST_PART_FUTURE_SLACK

    @classmethod
    def _fast_part_keyframe_indices(
        cls,
        entries: list[tuple[Segment, int, Part, datetime, float]],
    ) -> list[int]:
        return [index for index, (_, _, part, _, _) in enumerate(entries) if part.has_keyframe]

    @classmethod
    def _fast_part_latest_keyframe_index(cls, entries: list[tuple[Segment, int, Part, datetime, float]]) -> int:
        keyframe_indices = cls._fast_part_keyframe_indices(entries)
        if not keyframe_indices:
            return -1
        playable = [index for index in keyframe_indices if cls._fast_part_is_playable_start(entries[index][3])]
        return max(playable or keyframe_indices)

    @classmethod
    def _fast_part_window(
        cls,
        entries: list[tuple[Segment, int, Part, datetime, float]],
        include_previous: bool = False,
    ) -> list[tuple[Segment, int, Part, datetime, float]]:
        """Return the newest playable part window with enough context for a clean segment boundary."""
        if not entries:
            return []
        latest = cls._fast_part_latest_keyframe_index(entries)
        if latest < 0:
            return []
        if latest < len(entries) - _YANDEX_HLS_FAST_PART_LIMIT:
            return []
        start = latest
        if include_previous:
            previous = max(
                (index for index in cls._fast_part_keyframe_indices(entries) if index < latest),
                default=None,
            )
            if previous is not None and len(entries) - previous <= _YANDEX_HLS_FAST_PART_LIMIT:
                start = previous
        window = entries[start:]
        filtered: list[tuple[Segment, int, Part, datetime, float]] = []
        for entry in window:
            if cls._fast_part_is_playable_start(entry[3]):
                filtered.append(entry)
            else:
                break
        return filtered or window

    @classmethod
    def _fast_part_current_start(cls, entries: list[tuple[Segment, int, Part, datetime, float]]) -> datetime | None:
        index = cls._fast_part_latest_keyframe_index(entries)
        if index < 0:
            return None
        return entries[index][3]

    @staticmethod
    def _recent_keyframe_interval(
        entries: list[tuple[Segment, int, Part, datetime, float]],
    ) -> float | None:
        """Return the recent keyframe interval from fast-part start times."""
        starts = [part_start for _, _, part, part_start, _ in entries if part.has_keyframe]
        intervals = [
            seconds
            for previous, current in pairwise(starts)
            if (seconds := (current - previous).total_seconds()) > 0.0
        ]
        intervals = [seconds for seconds in intervals if 0.5 <= seconds <= 30.0]
        if not intervals:
            return None
        return statistics.median(intervals)

    async def _maybe_wait_for_fresh_keyframe(self, track: HlsStreamOutput, token: str) -> None:
        """Wait briefly for a newer keyframe when the current fast-part start is stale."""
        if _fast_part_last_part_start.get(token) is not None:
            return
        loop = asyncio.get_running_loop()

        entries = self._fast_part_entries(track)
        window = self._fast_part_window(entries)
        if not window:
            return
        current_start = self._fast_part_current_start(entries)
        if current_start is None:
            return
        if current_start.tzinfo is None:
            current_start = current_start.replace(tzinfo=UTC)
        now = datetime.now(UTC)
        current_age = (now - current_start).total_seconds()

        if current_age < -_YANDEX_HLS_FAST_PART_FUTURE_SLACK:
            wait_budget = min(
                _YANDEX_HLS_FAST_PART_MAX_WAIT + _YANDEX_HLS_FAST_PART_INGEST_DELAY,
                -current_age + _YANDEX_HLS_FAST_PART_INGEST_DELAY,
            )
            if wait_budget > 0.0:
                _LOGGER.debug(
                    "Yandex HLS fast-part future keyframe wait: token=%s age=%.3f budget=%.3f",
                    token[:8],
                    current_age,
                    wait_budget,
                )
                poll_deadline = loop.time() + wait_budget
                while (remaining := poll_deadline - loop.time()) > 0:
                    with contextlib.suppress(TimeoutError):
                        await track.part_recv(timeout=min(0.05, remaining))
                    fresh_start = self._fast_part_current_start(self._fast_part_entries(track))
                    if fresh_start is not None and self._fast_part_is_playable_start(fresh_start):
                        return

        cooldown_until = self._fast_part_wait_cooldown.get(token)
        if cooldown_until is not None and loop.time() < cooldown_until:
            return

        if current_age < _YANDEX_HLS_FAST_PART_MAX_AGE:
            self._fast_part_wait_cooldown[token] = loop.time() + _YANDEX_HLS_FAST_PART_WAIT_COOLDOWN
            return
        interval = self._recent_keyframe_interval(entries)
        if interval is None:
            fallback_interval = max(
                float(getattr(window[0][0], "duration", 0.0) or 0.0),
                sum(float(duration) for *_, duration in window),
                current_age,
            )
            if fallback_interval < 0.5:
                self._fast_part_wait_cooldown[token] = loop.time() + _YANDEX_HLS_FAST_PART_WAIT_COOLDOWN
                return
            interval = fallback_interval
        next_start = current_start + timedelta(seconds=interval)
        delta = (next_start - now).total_seconds()
        if delta >= 0.0:
            wait_budget = delta + _YANDEX_HLS_FAST_PART_INGEST_DELAY
        else:
            wait_budget = -delta + _YANDEX_HLS_FAST_PART_INGEST_DELAY
        wait_budget = max(wait_budget, _YANDEX_HLS_FAST_PART_LATE_WAIT)
        wait_budget = min(wait_budget, _YANDEX_HLS_FAST_PART_MAX_WAIT + _YANDEX_HLS_FAST_PART_INGEST_DELAY)
        expected_new_age = max(0.0, wait_budget - (delta + _YANDEX_HLS_FAST_PART_INGEST_DELAY))
        if current_age - expected_new_age < _YANDEX_HLS_FAST_PART_MIN_IMPROVEMENT:
            self._fast_part_wait_cooldown[token] = loop.time() + _YANDEX_HLS_FAST_PART_WAIT_COOLDOWN
            return

        self._fast_part_wait_cooldown[token] = loop.time() + _YANDEX_HLS_FAST_PART_WAIT_COOLDOWN
        _LOGGER.debug(
            "Yandex HLS fast-part keyframe wait: token=%s age=%.3f interval=%.3f delta=%.3f budget=%.3f",
            token[:8],
            current_age,
            interval,
            delta,
            wait_budget,
        )
        poll_deadline = loop.time() + wait_budget
        while (remaining := poll_deadline - loop.time()) > 0:
            with contextlib.suppress(TimeoutError):
                await track.part_recv(timeout=min(0.05, remaining))
            fresh_start = self._fast_part_current_start(self._fast_part_entries(track))
            if fresh_start is not None and fresh_start > current_start:
                return

    def _current_fast_part_keyframe_age(self, track: HlsStreamOutput) -> float | None:
        """Return the age of the newest playable fast-part keyframe start."""
        start = self._fast_part_current_start(self._fast_part_entries(track))
        if start is None:
            return None
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        return (datetime.now(UTC) - start).total_seconds()

    def _render_fast_parts_playlist(self, track: HlsStreamOutput, token: str, external_url: str) -> str:
        """Render parts as a non-LL HLS playlist for players that do not fetch parts."""
        entries = self._fast_part_entries(track)
        latest_start = self._fast_part_current_start(entries)
        last_part_start = _fast_part_last_part_start.get(token)
        include_previous = (
            last_part_start is not None
            and latest_start is not None
            and last_part_start < latest_start
        )
        window = self._fast_part_window(entries, include_previous)
        if not window:
            return ""

        sequence_map = self._fast_part_sequences.setdefault(token, {})
        next_sequence = self._fast_part_next_sequence.get(token, 0)
        window_keys = [(segment.stream_id, segment.sequence, part_num) for segment, part_num, *_ in window]
        first_sequence: int | None = None
        for index, key in enumerate(window_keys):
            sequence = sequence_map.get(key)
            if sequence is not None:
                first_sequence = sequence - index
                break
        if first_sequence is None:
            first_sequence = next_sequence

        assigned: dict[tuple[int, int, int], int] = {}
        last_sequence = first_sequence - 1
        for index, key in enumerate(window_keys):
            sequence = first_sequence + index
            assigned[key] = sequence
            sequence_map[key] = sequence
            last_sequence = sequence
        next_sequence = max(next_sequence, last_sequence + 1)

        for stale_key in [key for key in sequence_map if key not in window_keys]:
            del sequence_map[stale_key]
        self._fast_part_sequences[token] = sequence_map
        self._fast_part_next_sequence[token] = next_sequence

        base_url = f"{external_url.rstrip('/')}{_YANDEX_HLS_URL_PREFIX}{token}"
        first_sequence = assigned[(window[0][0].stream_id, window[0][0].sequence, window[0][1])]
        target_duration = max(1, math.ceil(max(duration for *_, duration in window)))
        latest_index = self._fast_part_latest_keyframe_index(window)
        start_offset = sum(duration for *_, duration in window[:latest_index]) if latest_index > 0 else 0.0
        offset_text = "0" if start_offset == 0.0 else f"{start_offset:.3f}"
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:6",
            f'#EXT-X-MAP:URI="{base_url}/init.mp4"',
            f"#EXT-X-TARGETDURATION:{target_duration}",
            f"#EXT-X-MEDIA-SEQUENCE:{first_sequence}",
            f"#EXT-X-DISCONTINUITY-SEQUENCE:{window[0][0].stream_id}",
            f"#EXT-X-START:TIME-OFFSET={offset_text},PRECISE=NO",
        ]
        for segment, part_num, _part, part_start, duration in window:
            lines.append(
                "#EXT-X-PROGRAM-DATE-TIME:"
                + part_start.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
                + "Z"
            )
            lines.append(f"#EXTINF:{duration:.3f},")
            lines.append(f"{base_url}/segment/{segment.sequence}.{part_num}.m4s")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _playlist_full_sequences(playlist: str) -> list[int]:
        """Return full segment sequence numbers in playlist order."""
        sequences: list[int] = []
        for line in playlist.splitlines():
            match = re.search(r"/segment/(\d+)\.m4s$", line)
            if match is not None:
                sequences.append(int(match.group(1)))
        return sequences

    @staticmethod
    def _latest_contiguous_run(sequences: list[int]) -> set[int]:
        """Return the newest run of contiguous sequence numbers."""
        if not sequences:
            return set()
        runs: list[list[int]] = [[sequences[0]]]
        for sequence in sequences[1:]:
            if sequence == runs[-1][-1] + 1:
                runs[-1].append(sequence)
            else:
                runs.append([sequence])
        return set(runs[-1])

    @staticmethod
    def _render_low_latency_playlist(track: HlsStreamOutput, token: str, external_url: str) -> str:
        """Render an LL-HLS media playlist with absolute part and segment URLs."""
        segments = list(track.get_segments())
        if not segments:
            return ""
        selected = segments[-(_YANDEX_HLS_PLAYLIST_SEGMENT_LIMIT + 1) :]
        if selected[-1].complete and len(selected) > _YANDEX_HLS_PLAYLIST_SEGMENT_LIMIT:
            selected = selected[-_YANDEX_HLS_PLAYLIST_SEGMENT_LIMIT:]
        selected = [
            segment
            for segment in selected
            if segment.sequence
            in YandexHlsPlaylistView._latest_contiguous_run([item.sequence for item in selected])
        ]
        if not selected or not any(segment.parts for segment in selected):
            return ""

        stream_settings = getattr(track, "stream_settings", None)
        part_target = float(getattr(stream_settings, "part_target_duration", 0.0) or 0.0)
        if part_target <= 0.0:
            part_target = 1.0
        start_offset = float(getattr(stream_const, "EXT_X_START_LL_HLS", 2.0)) * part_target
        try:
            min_segment_duration = float(getattr(stream_settings, "min_segment_duration", 0.0) or 0.0)
        except (TypeError, ValueError):
            min_segment_duration = 0.0
        target_duration = max(
            (
                min_segment_duration,
                part_target,
                *(float(segment.duration or 0.0) for segment in selected if segment.complete),
            )
        )
        if target_duration <= 0.0:
            target_duration = part_target * _YANDEX_HLS_PLAYLIST_SEGMENT_LIMIT

        base_url = f"{external_url.rstrip('/')}{_YANDEX_HLS_URL_PREFIX}{token}"
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:6",
            "#EXT-X-INDEPENDENT-SEGMENTS",
            f'#EXT-X-MAP:URI="{base_url}/init.mp4"',
            f"#EXT-X-TARGETDURATION:{max(1, math.ceil(target_duration))}",
            f"#EXT-X-MEDIA-SEQUENCE:{selected[0].sequence}",
            f"#EXT-X-PART-INF:PART-TARGET={part_target:.3f}",
            f"#EXT-X-SERVER-CONTROL:CAN-BLOCK-RELOAD=NO,PART-HOLD-BACK={2 * part_target:.3f}",
            f"#EXT-X-START:TIME-OFFSET=-{start_offset:.3f},PRECISE=YES",
        ]

        last_stream_id: int | None = None
        for segment in selected:
            if last_stream_id is not None and segment.stream_id != last_stream_id:
                lines.append("#EXT-X-DISCONTINUITY")
            if segment.parts:
                for part_num, part in enumerate(segment.parts):
                    independent = ",INDEPENDENT=YES" if part.has_keyframe else ""
                    lines.append(
                        f"#EXT-X-PART:DURATION={float(part.duration or 0.0):.3f},"
                        f'URI="{base_url}/segment/{segment.sequence}.{part_num}.m4s"{independent}'
                    )
            if segment.complete:
                lines.append(
                    "#EXT-X-PROGRAM-DATE-TIME:"
                    + segment.start_time.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
                    + "Z"
                )
                lines.append(f"#EXTINF:{float(segment.duration or 0.0):.3f},")
                lines.append(f"{base_url}/segment/{segment.sequence}.m4s")
            last_stream_id = segment.stream_id

        last_segment = selected[-1]
        if last_segment.complete:
            hint_sequence = last_segment.sequence + 1
            hint_part = 0
        else:
            hint_sequence = last_segment.sequence
            hint_part = len(last_segment.parts)
        lines.append(
            f'#EXT-X-PRELOAD-HINT:TYPE=PART,URI="{base_url}/segment/{hint_sequence}.{hint_part}.m4s"'
        )
        return "\n".join(lines) + "\n"

    def _render_media_playlist(
        self,
        track: HlsStreamOutput,
        token: str,
        external_url: str,
    ) -> str:
        """Render a Yandex-compatible media playlist with absolute segment URLs."""
        stream_settings = getattr(track, "stream_settings", None)
        fast_parts_playlist = self._render_fast_parts_playlist(track, token, external_url)
        if fast_parts_playlist and "/segment/" in fast_parts_playlist:
            return fast_parts_playlist

        if bool(getattr(stream_settings, "ll_hls", False)):
            low_latency_playlist = YandexHlsPlaylistView._render_low_latency_playlist(
                track,
                token,
                external_url,
            )
            if low_latency_playlist and "/segment/" in low_latency_playlist:
                return low_latency_playlist
        playlist = HlsPlaylistView.render(track)
        base_url = f"{external_url.rstrip('/')}{_YANDEX_HLS_URL_PREFIX}{token}"
        playlist = playlist.replace("./segment/", f"{base_url}/segment/")
        playlist = playlist.replace('#EXT-X-MAP:URI="init.mp4"', f'#EXT-X-MAP:URI="{base_url}/init.mp4"')

        complete_sequences: set[int] | None = None
        with contextlib.suppress(Exception):
            complete_sequences = {segment.sequence for segment in track.get_segments() if segment.complete}
        allowed_sequences: set[int] | None = None
        first_allowed: int | None = None
        if complete_sequences is not None:
            candidates = [
                sequence
                for sequence in YandexHlsPlaylistView._playlist_full_sequences(playlist)
                if sequence in complete_sequences
            ]
            allowed_sequences = YandexHlsPlaylistView._latest_contiguous_run(candidates)
            if allowed_sequences:
                allowed_sequences = set(sorted(allowed_sequences)[-(_YANDEX_HLS_PLAYLIST_SEGMENT_LIMIT):])
                first_allowed = min(allowed_sequences)

        if allowed_sequences is not None:
            filtered: list[str] = []
            pending: list[str] = []
            for line in playlist.splitlines():
                if line.startswith(("#EXTINF:", "#EXT-X-PROGRAM-DATE-TIME:")):
                    pending.append(line)
                    continue
                if line.endswith(".m4s"):
                    sequence_match = re.search(r"/segment/(\d+)\.m4s$", line)
                    if sequence_match is not None and int(sequence_match.group(1)) in allowed_sequences:
                        filtered.extend(pending)
                        filtered.append(line)
                    pending = []
                    continue
                pending = []
                filtered.append(line)
            playlist = "\n".join(filtered) + "\n"

        lines: list[str] = []
        playlist_duration = 0.0
        max_segment_duration = 0.0
        for line in playlist.splitlines():
            if line.startswith(
                (
                    "#EXT-X-PART:",
                    "#EXT-X-PART-INF:",
                    "#EXT-X-SERVER-CONTROL:",
                    "#EXT-X-PRELOAD-HINT:",
                    "#EXT-X-START:",
                    "#EXT-X-DISCONTINUITY-SEQUENCE:",
                )
            ):
                continue
            if line.startswith("#EXT-X-VERSION:"):
                lines.append("#EXT-X-VERSION:6")
            elif line.startswith("#EXT-X-MEDIA-SEQUENCE:") and first_allowed is not None:
                lines.append(f"#EXT-X-MEDIA-SEQUENCE:{first_allowed}")
            elif line.startswith("#EXT-X-TARGETDURATION:"):
                lines.append(line)
            elif line.startswith("#EXTINF:"):
                with contextlib.suppress(ValueError):
                    segment_duration = float(line.split(":", 1)[1].split(",", 1)[0])
                    playlist_duration += segment_duration
                    max_segment_duration = max(max_segment_duration, segment_duration)
                lines.append(line)
            else:
                lines.append(line)

        target_duration = max(_YANDEX_HLS_TARGET_DURATION, math.ceil(max_segment_duration))
        target_line = f"#EXT-X-TARGETDURATION:{target_duration}"
        lines = [target_line if line.startswith("#EXT-X-TARGETDURATION:") else line for line in lines]

        if not any(line.startswith("#EXT-X-START:") for line in lines):
            start_offset = max(0.0, playlist_duration - _YANDEX_HLS_TARGET_LATENCY)
            if playlist_duration > 0.0:
                start_offset = min(start_offset, max(0.0, playlist_duration - 0.001))
            start_text = "0" if start_offset <= 0.0 else f"{start_offset:.3f}"
            insert_at = next(
                (
                    index
                    for index, line in enumerate(lines)
                    if line.startswith(("#EXTINF:", "#EXT-X-PROGRAM-DATE-TIME:"))
                ),
                len(lines),
            )
            lines.insert(insert_at, f"#EXT-X-START:TIME-OFFSET={start_text},PRECISE=NO")

        return "\n".join(lines) + "\n"

    @staticmethod
    def _render_master_playlist(track: HlsStreamOutput, media_url: str) -> str | None:
        """Render a master playlist that points to the Yandex media playlist."""
        resolution = None
        with contextlib.suppress(Exception):
            resolution = _resolution_from_init(getattr(track.get_segment(track.sequences[-2]), "init", None))

        master_playlist = HlsMasterPlaylistView.render(track)
        if not master_playlist:
            return None

        lines = master_playlist.splitlines()
        if not any(line.startswith("#EXT-X-PROGRAM-ID:") for line in lines):
            lines.insert(1, "#EXT-X-PROGRAM-ID:1")
        if resolution:
            width, height = resolution
            lines = [
                line.replace("#EXT-X-STREAM-INF:", f"#EXT-X-STREAM-INF:RESOLUTION={width}x{height},", 1)
                if line.startswith("#EXT-X-STREAM-INF:")
                else line
                for line in lines
            ]

        return "\n".join(lines).replace("playlist.m3u8", media_url) + "\n"

    async def get(self, request: Request, token: str) -> Response:
        """Return the current HLS playlist for the stream token."""
        hass: HomeAssistant = request.app[KEY_HASS]

        stream_data = hass.data.get(STREAM_DOMAIN, {})
        streams: list[Stream] = stream_data.get(ATTR_STREAMS, [])
        stream = next((item for item in streams if item.access_token == token), None)
        if stream is None:
            self._prune_fast_part_state(hass)
            _LOGGER.warning("Yandex HLS playlist 404: stream not found for token %s", token[:8])
            return HTTPNotFound()

        self._prune_fast_part_state(hass)
        await _ensure_ll_hls_stream(stream)
        await stream.start()
        track = cast(HlsStreamOutput, stream.add_provider(HLS_PROVIDER))
        track.idle_timer.awake()

        if not await async_wait_for_playable_hls(stream, _HLS_PLAYLIST_WAIT_TIMEOUT):
            _LOGGER.warning(
                "Yandex HLS playlist %d: no playable HLS data for token %s: %s",
                503 if stream.available else 404,
                token[:8],
                hls_track_summary(track),
            )
            return HTTPNotFound() if not stream.available else HTTPServiceUnavailable()

        if not track.get_segments():
            _LOGGER.warning("Yandex HLS playlist 404: HLS track became empty for token %s", token[:8])
            return HTTPNotFound()

        try:
            external_url = network.get_url(hass, allow_internal=False).rstrip("/")
        except network.NoURLAvailableError:
            external_url = f"{request.url.scheme}://{request.host}"
        preview = request.query.get("preview") == "1"
        is_master = request.path.endswith("/master.m3u8")
        if is_master:
            self._reset_fast_part_sequences(token)
        if not is_master:
            await self._maybe_wait_for_fresh_keyframe(track, token)
        media_url = f"{external_url}{_YANDEX_HLS_URL_PREFIX}{token}/playlist.m3u8"
        if preview:
            media_url += "?preview=1"
        loop = asyncio.get_running_loop()
        render_started = loop.time()
        master_playlist = self._render_master_playlist(track, media_url)

        if request.path.endswith("/master.m3u8"):
            if master_playlist is None:
                playlist = self._render_media_playlist(track, token, external_url)
                playlist_kind = "media-fallback"
            else:
                playlist = master_playlist
                playlist_kind = "master"
        else:
            playlist = self._render_media_playlist(track, token, external_url)
            playlist_kind = "media-preview" if preview else "media"
        playlist_render_seconds = loop.time() - render_started

        if playlist_kind in {"media", "media-fallback", "media-preview"} and "/segment/" not in playlist:
            _LOGGER.warning(
                "Yandex HLS playlist 503: no complete HLS segment for token %s: %s",
                token[:8],
                hls_track_summary(track),
            )
            return HTTPServiceUnavailable()

        _LOGGER.debug("Yandex HLS %s 200 for token %s: %d playlist bytes", playlist_kind, token[:8], len(playlist))

        headers = {
            "Content-Type": "application/x-mpegurl",
            "Cache-Control": "no-store, no-cache, max-age=0",
            "X-Yandex-Hls-Version": _YANDEX_HLS_VERSION,
            "Access-Control-Expose-Headers": (
                "X-Yandex-Hls-Version, X-Yandex-Hls-Playlist-Sequence, "
                "X-Yandex-Hls-Mode, X-Yandex-Hls-Current-Keyframe-Age, "
                "X-Yandex-Hls-Playlist-Render-Time, X-Yandex-Hls-Parts-Ready"
            ),
            ACCESS_CONTROL_ALLOW_ORIGIN: _player_origin_for_request(request),
        }
        playlist_sequence = next(
            (line.rsplit(":", 1)[1] for line in playlist.splitlines() if line.startswith("#EXT-X-MEDIA-SEQUENCE:")),
            None,
        )
        if playlist_sequence is not None:
            headers["X-Yandex-Hls-Playlist-Sequence"] = playlist_sequence
        if "#EXT-X-PART:" in playlist:
            mode = "ll-hls"
        elif re.search(r"/segment/\d+\.\d+\.m4s", playlist):
            mode = "fast-parts"
        else:
            mode = "non-ll"
        headers["X-Yandex-Hls-Mode"] = mode
        if (keyframe_age := self._current_fast_part_keyframe_age(track)) is not None:
            headers["X-Yandex-Hls-Current-Keyframe-Age"] = f"{keyframe_age:.3f}"
        headers["X-Yandex-Hls-Playlist-Render-Time"] = f"{playlist_render_seconds:.6f}"
        latest_segment = track.get_segments()[-1]
        headers["X-Yandex-Hls-Parts-Ready"] = str(len(getattr(latest_segment, "parts", []) or []))

        return Response(body=playlist.encode("utf-8"), headers=headers)


class YandexHlsInitView(HomeAssistantView):
    """Serve the fMP4 init segment through the Yandex HLS URL space."""

    url = rf"/api/{DOMAIN}/hls/{{token:[a-f0-9]+}}/init.mp4"
    name = f"api:{DOMAIN}:hls:init"
    requires_auth = False

    def __init__(self) -> None:
        super().__init__()
        self._init_bodies: dict[str, tuple[str, bytes]] = {}

    def _prune_init_cache(self, hass: HomeAssistant) -> None:
        """Drop cached init bodies for stream tokens that no longer exist."""
        active_tokens = {
            stream.access_token
            for stream in hass.data.get(STREAM_DOMAIN, {}).get(ATTR_STREAMS, [])
        }
        for stale_token in list(self._init_bodies):
            if stale_token not in active_tokens:
                del self._init_bodies[stale_token]

    async def get(self, request: Request, token: str) -> Response:
        """Return init.mp4 for the stream token."""
        hass: HomeAssistant = request.app[KEY_HASS]
        self._prune_init_cache(hass)
        stream = _find_stream(hass, token)
        if stream is None:
            _LOGGER.warning("Yandex HLS init 404: stream not found for token %s", token[:8])
            return HTTPNotFound()

        await _ensure_ll_hls_stream(stream)
        await stream.start()
        track = cast(HlsStreamOutput, stream.add_provider(HLS_PROVIDER))
        track.idle_timer.awake()
        if not (segments := track.get_segments()) or not (body := segments[0].init):
            _LOGGER.warning("Yandex HLS init 404: no init segment for token %s", token[:8])
            return HTTPNotFound()

        init_key = (
            f"{hashlib.blake2b(body, digest_size=16).hexdigest()}:"
            f"{stream.dynamic_stream_settings.orientation}"
        )
        cached_init = self._init_bodies.get(token)
        if cached_init is not None and cached_init[0] == init_key:
            init_body = cached_init[1]
        else:
            init_body = _sanitize_init_boxes(transform_init(body, stream.dynamic_stream_settings.orientation))
            self._init_bodies[token] = (init_key, init_body)
            if len(self._init_bodies) > _SEGMENT_BODY_CACHE_LIMIT:
                self._init_bodies.pop(next(iter(self._init_bodies)), None)
        return _range_response(
            init_body,
            request,
            {
                "Content-Type": "video/mp4",
                "Cache-Control": "no-store, no-cache, max-age=0",
                ACCESS_CONTROL_ALLOW_ORIGIN: _player_origin_for_request(request),
            },
        )


class YandexHlsSegmentView(HomeAssistantView):
    """Serve fMP4 segments with Yandex-compatible audio timing."""

    url = rf"/api/{DOMAIN}/hls/{{token:[a-f0-9]+}}/segment/{{sequence:\d+}}.m4s"
    name = f"api:{DOMAIN}:hls:segment"
    requires_auth = False

    def __init__(self) -> None:
        super().__init__()
        self._segment_bodies: dict[str, dict[tuple[int, int, float | None], bytes]] = {}
        self._recent_pts: dict[str, deque[int]] = {}

    def _prune_token_state(self, hass: HomeAssistant) -> None:
        """Drop cached segment state for stream tokens that no longer exist."""
        stream_data = hass.data.get(STREAM_DOMAIN, {})
        streams: list[Stream] = stream_data.get(ATTR_STREAMS, [])
        active_tokens = {stream.access_token for stream in streams}
        for state in (self._segment_bodies, self._recent_pts):
            for stale_token in list(state):
                if stale_token not in active_tokens:
                    del state[stale_token]

    async def get(self, request: Request, token: str, sequence: str) -> Response:
        """Return a single fMP4 segment for the stream token."""
        hass: HomeAssistant = request.app[KEY_HASS]
        stream = _find_stream(hass, token)
        if stream is None:
            self._prune_token_state(hass)
            _LOGGER.warning("Yandex HLS segment 404: stream not found for token %s", token[:8])
            return HTTPNotFound()

        self._prune_token_state(hass)
        await _ensure_ll_hls_stream(stream)
        await stream.start()
        track = cast(HlsStreamOutput, stream.add_provider(HLS_PROVIDER))
        track.idle_timer.awake()
        segment = track.get_segment(int(sequence))
        fallback_sequence: int | None = None
        if segment is None:
            with contextlib.suppress(Exception):
                available = [
                    item
                    for item in track.get_segments()
                    if item.complete and item.start_time is not None and item.get_data()
                ]
                if available and int(sequence) < available[0].sequence:
                    segment = available[0]
                    fallback_sequence = available[0].sequence
                    _LOGGER.warning(
                        "Yandex HLS segment fallback: requested %s missing, serving first available %s for token %s",
                        sequence,
                        fallback_sequence,
                        token[:8],
                    )
        if segment is None:
            with contextlib.suppress(Exception):
                await track.part_recv(timeout=track.stream_settings.hls_part_timeout)
            segment = track.get_segment(int(sequence))
        if segment is None:
            with contextlib.suppress(Exception):
                available = [
                    item
                    for item in track.get_segments()
                    if item.complete and item.start_time is not None and item.get_data()
                ]
                if available and int(sequence) < available[0].sequence:
                    segment = available[0]
                    fallback_sequence = available[0].sequence
                    _LOGGER.warning(
                        "Yandex HLS segment fallback: requested %s missing, serving first available %s for token %s",
                        sequence,
                        fallback_sequence,
                        token[:8],
                    )
        if segment is None:
            _LOGGER.warning("Yandex HLS segment 404: segment %s missing for token %s", sequence, token[:8])
            return HTTPNotFound()

        raw = segment.get_data()
        duration = float(segment.duration or 0.0)
        start_time: datetime | None = segment.start_time
        sequence_int = int(sequence)

        cache = self._segment_bodies.setdefault(token, {})
        cache_key = (
            sequence_int,
            len(raw),
            start_time.timestamp() if start_time is not None else None,
        )
        body = cache.get(cache_key)
        sanitize_seconds = 0.0
        if body is None:
            loop = asyncio.get_running_loop()
            sanitize_started = loop.time()
            recent_pts = self._recent_pts.setdefault(token, deque(maxlen=_RECENT_PTS_LIMIT))
            fixed_body = bytearray(
                _fix_segment_sample_durations(
                    raw,
                    segment.init,
                    duration,
                    start_time,
                    start_time is not None,
                    recent_pts,
                )
            )
            _set_fragment_sequence(fixed_body, int(segment.sequence))
            _sanitize_fragment_boxes(fixed_body)
            body = bytes(fixed_body)
            sanitize_seconds = loop.time() - sanitize_started
            cache[cache_key] = body
            if len(cache) > _SEGMENT_BODY_CACHE_LIMIT:
                cache.pop(next(iter(cache)))
        headers = {
            "Content-Type": "video/iso.segment",
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store, no-cache, max-age=0",
            "X-Yandex-Hls-Version": _YANDEX_HLS_VERSION,
            "Access-Control-Expose-Headers": (
                "X-Yandex-Hls-Version, X-Yandex-Hls-Segment-Fallback, X-Yandex-Hls-Sanitize-Time"
            ),
            ACCESS_CONTROL_ALLOW_ORIGIN: _player_origin_for_request(request),
        }
        if fallback_sequence is not None:
            headers["X-Yandex-Hls-Segment-Fallback"] = f"requested={sequence};actual={fallback_sequence}"
        headers["X-Yandex-Hls-Sanitize-Time"] = f"{sanitize_seconds:.6f}"

        return _range_response(body, request, headers)


class YandexHlsPartView(HomeAssistantView):
    """Serve LL-HLS fMP4 parts with Yandex-compatible timing."""

    url = rf"/api/{DOMAIN}/hls/{{token:[a-f0-9]+}}/segment/{{sequence:\d+}}.{{part_num:\d+}}.m4s"
    name = f"api:{DOMAIN}:hls:part"
    requires_auth = False

    def __init__(self) -> None:
        super().__init__()
        self._part_bodies: dict[str, dict[tuple[int, int, int, float | None], bytes]] = {}
        self._recent_pts: dict[str, deque[int]] = {}

    def _prune_token_state(self, hass: HomeAssistant) -> None:
        """Drop cached part state for stream tokens that no longer exist."""
        _prune_fast_part_last_part_start(hass)
        stream_data = hass.data.get(STREAM_DOMAIN, {})
        streams: list[Stream] = stream_data.get(ATTR_STREAMS, [])
        active_tokens = {stream.access_token for stream in streams}
        for state in (self._part_bodies, self._recent_pts):
            for stale_token in list(state):
                if stale_token not in active_tokens:
                    del state[stale_token]

    async def get(self, request: Request, token: str, sequence: str, part_num: str) -> Response:
        """Return a single LL-HLS fMP4 part for the stream token."""
        hass: HomeAssistant = request.app[KEY_HASS]
        stream = _find_stream(hass, token)
        if stream is None:
            self._prune_token_state(hass)
            _LOGGER.warning("Yandex HLS part 404: stream not found for token %s", token[:8])
            return HTTPNotFound()

        self._prune_token_state(hass)
        await _ensure_ll_hls_stream(stream)
        await stream.start()
        track = cast(HlsStreamOutput, stream.add_provider(HLS_PROVIDER))
        track.idle_timer.awake()
        sequence_int = int(sequence)
        part_int = int(part_num)
        segment = track.get_segment(sequence_int)
        if segment is None:
            with contextlib.suppress(Exception):
                await track.part_recv(timeout=track.stream_settings.hls_part_timeout)
            segment = track.get_segment(sequence_int)
        if segment is None or part_int >= len(segment.parts):
            _LOGGER.warning(
                "Yandex HLS part 404: segment %s part %s missing for token %s",
                sequence,
                part_num,
                token[:8],
            )
            return HTTPNotFound()

        part = segment.parts[part_int]
        raw = part.data
        duration = float(part.duration or 0.0)
        if duration <= 0.0:
            duration = float(track.stream_settings.part_target_duration or 1.0)
        part_start: datetime = segment.start_time + timedelta(
            seconds=sum(float(item.duration or 0.0) for item in segment.parts[:part_int])
        )
        if part_start.tzinfo is None:
            part_start = part_start.replace(tzinfo=UTC)
        part_age = (datetime.now(UTC) - part_start).total_seconds()
        existing_start = _fast_part_last_part_start.get(token)
        if existing_start is None or part_start > existing_start:
            _fast_part_last_part_start[token] = part_start

        cache = self._part_bodies.setdefault(token, {})
        cache_key = (sequence_int, part_int, len(raw), part_start.timestamp())
        body = cache.get(cache_key)
        sanitize_seconds = 0.0
        if body is None:
            loop = asyncio.get_running_loop()
            sanitize_started = loop.time()
            recent_pts = self._recent_pts.setdefault(token, deque(maxlen=_RECENT_PTS_LIMIT))
            fixed_body = bytearray(
                _fix_segment_sample_durations(
                    raw,
                    segment.init,
                    duration,
                    part_start,
                    True,
                    recent_pts,
                )
            )
            _set_fragment_sequence(fixed_body, sequence_int * 1000 + part_int)
            _sanitize_fragment_boxes(fixed_body)
            body = bytes(fixed_body)
            sanitize_seconds = loop.time() - sanitize_started
            cache[cache_key] = body
            if len(cache) > _SEGMENT_BODY_CACHE_LIMIT:
                cache.pop(next(iter(cache)))

        return _range_response(
            body,
            request,
            {
                "Content-Type": "video/iso.segment",
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-store, no-cache, max-age=0",
                "X-Yandex-Hls-Version": _YANDEX_HLS_VERSION,
                "Access-Control-Expose-Headers": (
                    "X-Yandex-Hls-Version, X-Yandex-Hls-Part-Age, X-Yandex-Hls-Sanitize-Time"
                ),
                ACCESS_CONTROL_ALLOW_ORIGIN: _player_origin_for_request(request),
                "X-Yandex-Hls-Part-Age": f"{part_age:.3f}",
                "X-Yandex-Hls-Sanitize-Time": f"{sanitize_seconds:.6f}",
            },
        )


class YandexSmartHomeUnauthorizedView(YandexSmartHomeView):
    """View to handle Yandex Smart Home unauthorized HTTP requests."""

    url = f"/api/{DOMAIN}/v1.0"
    extra_urls = [
        url + "/ping",
    ]
    name = f"api:{DOMAIN}:unauthorized"
    requires_auth = False

    @staticmethod
    async def head(request: Request) -> Response:
        """Handle Yandex Smart Home HEAD requests."""
        await _log_request(request)
        return Response(status=200)

    @staticmethod
    async def get(request: Request) -> Response:
        """Handle Yandex Smart Home GET requests."""
        await _log_request(request)
        return Response(text="Yandex Smart Home", status=200)


class YandexSmartHomeAPIView(YandexSmartHomeView):
    """View to handle Yandex Smart Home HTTP requests."""

    url = f"/api/{DOMAIN}/v1.0"
    extra_urls = [
        url + "/user/unlink",
        url + "/user/devices",
        url + "/user/devices/query",
        url + "/user/devices/action",
    ]
    name = f"api:{DOMAIN}"
    requires_auth = True

    async def _async_handle_request(self, hass: HomeAssistant, request: Request, data: RequestData) -> Response:
        """Handle Yandex Smart Home requests."""
        assert self.url is not None
        result = await handlers.async_handle_request(
            hass, data, action=request.path.replace(self.url, "", 1), payload=await request.text()
        )
        response = json_response(text=result.as_json())
        _LOGGER.debug(f"Response: {response.text}")

        return response

    @async_http_request
    async def post(self, hass: HomeAssistant, request: Request, data: RequestData) -> Response:
        """Handle Yandex Smart Home POST requests."""
        return await self._async_handle_request(hass, request, data)

    @async_http_request
    async def get(self, hass: HomeAssistant, request: Request, data: RequestData) -> Response:
        """Handle Yandex Smart Home GET requests."""
        return await self._async_handle_request(hass, request, data)
