"""Constants for the Vivint integration."""

DOMAIN = "vivint"
EVENT_TYPE = f"{DOMAIN}_event"

# playlists handed to players, keyed by token
DATA_PLAYBACKS = f"{DOMAIN}_dvr_playbacks"

# Camera stream sources, in the order they're tried
RTSP_STREAM_DIRECT = "direct"
RTSP_STREAM_INTERNAL = "internal"
RTSP_STREAM_EXTERNAL = "external"

CONF_MFA = "code"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_DISARM_CODE = "disarm_code"
# Replaced by an SD camera entity next to the HD one; only read to migrate entries
CONF_HD_STREAM = "hd_stream"
# Replaced by trying every stream source in turn; only read to migrate entries
CONF_RTSP_STREAM = "rtsp_stream"
# Replaced by the get_stream_urls action; only read to migrate entries
CONF_RTSP_URL_LOGGING = "rtsp_url_logging"

# The key of a camera's preferred source select, and of the source in its entity
# registry options
PREFERRED_STREAM_SOURCE = "preferred_stream_source"
# Sent when a camera's preferred source changes, formatted with its camera key
SIGNAL_PREFERRED_STREAM_SOURCE = f"{DOMAIN}_{{}}_preferred_stream_source"

# Added to a camera's unique id for the entity that streams it in SD
CAMERA_SD_UNIQUE_ID_SUFFIX = "-sd"
