"""Constants for the Vivint integration."""

DOMAIN = "vivint"
EVENT_TYPE = f"{DOMAIN}_event"

# playlists handed to players, keyed by token
DATA_PLAYBACKS = f"{DOMAIN}_dvr_playbacks"

RTSP_STREAM_DIRECT = "direct"
RTSP_STREAM_INTERNAL = "internal"
RTSP_STREAM_EXTERNAL = "external"
RTSP_STREAM_TYPES = {
    RTSP_STREAM_DIRECT: "Direct (falls back to internal, then external)",
    RTSP_STREAM_INTERNAL: "Internal (falls back to external)",
    RTSP_STREAM_EXTERNAL: "External",
}

CONF_MFA = "code"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_DISARM_CODE = "disarm_code"
# Replaced by an SD camera entity next to the HD one; only read to migrate entries
CONF_HD_STREAM = "hd_stream"
CONF_RTSP_STREAM = "rtsp_stream"
CONF_RTSP_URL_LOGGING = "rtsp_url_logging"
DEFAULT_RTSP_STREAM = RTSP_STREAM_DIRECT
DEFAULT_RTSP_URL_LOGGING = False

# Added to a camera's unique id for the entity that streams it in SD
CAMERA_SD_UNIQUE_ID_SUFFIX = "-sd"
