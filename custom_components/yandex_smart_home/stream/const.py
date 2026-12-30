"""Constants for Yandex streams."""

from homeassistant.util.hass_dict import HassKey

DATA_VIEWS_REGISTERED: HassKey[bool] = HassKey("yandex_smart_home_hls_views_registered")

# Stream provider (output) name for the audio rendition.
# Audio is always served as a separate rendition: Yandex player on iOS doesn't play muxed audio.
HLS_AUDIO_PROVIDER = "yandex_hls_audio"

# Segments are cut on the first keyframe after this duration, so the real duration depends on the camera GOP
SEGMENT_DURATION = 2.0
SEGMENT_DURATION_ADJUSTER = 0.1

# Options for fMP4 segment containers (video and audio), the same as in HA muxer without LL-HLS
CONTAINER_OPTIONS: dict[str, str] = {
    "movflags": (
        "frag_custom+empty_moov+default_base_moof"
        "+frag_discont+negative_cts_offsets"
        "+skip_trailer+delay_moov+separate_moof"
    ),
    # sometimes the first segment begins with negative timestamps
    "avoid_negative_ts": "make_non_negative",
}

# number of first segments to log timings for
LOG_TIMINGS_SEGMENTS = 3
