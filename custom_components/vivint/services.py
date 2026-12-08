"""Actions of the Vivint integration."""

from __future__ import annotations

from datetime import datetime, timedelta

from aiohttp import ClientError
from vivintpy.devices.camera import Camera as VivintCamera
from vivintpy.exceptions import SpaceMonkeyError, VivintSkyApiError
import voluptuous as vol

from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components.camera import DATA_COMPONENT as CAMERA_DATA_COMPONENT
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

from .const import CAMERA_SD_UNIQUE_ID_SUFFIX, DOMAIN
from .media_source import (
    PLAYBACK_URL,
    _find_dvr,
    async_segments_between,
    create_playback,
    segment_path,
)

SERVICE_GET_RECORDING = "get_recording"
SERVICE_GET_STREAM_URLS = "get_stream_urls"
ATTR_START = "start"
ATTR_END = "end"

# Each segment is about 12 seconds, so a day is about 7,200 of them
MAX_SPAN = timedelta(hours=24)

GET_RECORDING_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): cv.entity_id,
        vol.Required(ATTR_START): cv.datetime,
        vol.Required(ATTR_END): cv.datetime,
    }
)


GET_STREAM_URLS_SCHEMA = vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_id})


def _as_utc(value: datetime) -> datetime:
    """Return the time in UTC, taking a time without a time zone as local time."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_utc(value)


def _base_url(hass: HomeAssistant) -> str:
    """Return Home Assistant's local URL, or "" to return paths.

    External URLs are never used, so links that need no sign-in aren't handed out
    for an address that may be reachable from the internet.
    """
    try:
        return get_url(hass, allow_cloud=False, allow_external=False)
    except NoURLAvailableError:
        return ""


def _camera_entry(
    hass: HomeAssistant, entity_id: str
) -> tuple[er.RegistryEntry, ConfigEntry]:
    """Return a Vivint camera's registry entry and its loaded config entry."""
    registry_entry = er.async_get(hass).async_get(entity_id)
    if (
        registry_entry is None
        or registry_entry.platform != DOMAIN
        or registry_entry.domain != "camera"
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="not_a_vivint_camera",
            translation_placeholders={"entity_id": entity_id},
        )
    entry = hass.config_entries.async_get_entry(registry_entry.config_entry_id or "")
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="not_loaded"
        )
    return registry_entry, entry


async def _async_get_recording(call: ServiceCall) -> ServiceResponse:
    """Return the DVR segments a camera recorded between two times.

    Each segment comes with its start time and a URL that can be fetched without
    credentials until `expires`, so tools like ffmpeg can read the footage.
    """
    hass = call.hass
    entity_id: str = call.data[ATTR_ENTITY_ID]
    start = _as_utc(call.data[ATTR_START])
    end = _as_utc(call.data[ATTR_END])
    if end <= start:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="end_before_start"
        )
    if end - start > MAX_SPAN:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="span_too_long",
            translation_placeholders={
                "hours": str(int(MAX_SPAN.total_seconds() // 3600))
            },
        )

    # Footage is as sensitive as the camera itself: only users who may see the
    # camera can get it
    if call.context.user_id:
        user = await hass.auth.async_get_user(call.context.user_id)
        if user is None:
            raise UnknownUser(context=call.context)
        if not user.permissions.check_entity(entity_id, POLICY_READ):
            raise Unauthorized(
                context=call.context, entity_id=entity_id, permission=POLICY_READ
            )

    registry_entry, entry = _camera_entry(hass, entity_id)

    # Camera entities are identified by "<panel id>-<device id>", with a suffix for
    # the SD stream; the device id is also the camera's id on the DVR
    unique_id = registry_entry.unique_id.removesuffix(CAMERA_SD_UNIQUE_ID_SUFFIX)
    for system in entry.runtime_data.account.systems:
        camera = next(
            (
                device
                for panel in system.alarm_panels
                for device in panel.devices
                if isinstance(device, VivintCamera)
                and f"{panel.id}-{device.id}" == unique_id
            ),
            None,
        )
        if camera is not None:
            break
    else:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="not_a_vivint_camera",
            translation_placeholders={"entity_id": entity_id},
        )

    panel_id = str(system.id)
    dvr = _find_dvr(hass, entry.entry_id, panel_id)
    if dvr is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_dvr",
            translation_placeholders={"entity_id": entity_id},
        )

    try:
        parts = await async_segments_between(
            hass, dvr, entry.entry_id, panel_id, camera.id, start, end
        )
    except SpaceMonkeyError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="dvr_error",
            translation_placeholders={"error": str(err)},
        ) from err
    # the entry may have unloaded while the DVR was answering
    if _find_dvr(hass, entry.entry_id, panel_id) is None:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="not_loaded"
        )
    if not parts:
        return {"playlist": None, "expires": None, "segments": []}

    token, playback = create_playback(hass, entry.entry_id, panel_id, camera.id, parts)
    base = _base_url(hass)
    return {
        "playlist": base + PLAYBACK_URL.format(token=token),
        "expires": playback.expires.isoformat(),
        "segments": [
            {
                "start": segment.start.isoformat(),
                "end": segment.end.isoformat(),
                "duration": segment.duration,
                "url": base + segment_path(token, recording, segment),
            }
            for recording, segments in parts
            for segment in segments
        ],
    }


async def _async_get_stream_urls(call: ServiceCall) -> ServiceResponse:
    """Return the URL of each of a camera's stream sources, and the one it uses.

    The URLs hold the credentials of the panel, so only admins may get them.
    """
    # Imported here to avoid an import cycle through __init__
    from .camera import VivintCameraEntity

    hass = call.hass
    entity_id: str = call.data[ATTR_ENTITY_ID]
    registry_entry, _ = _camera_entry(hass, entity_id)
    camera = hass.data[CAMERA_DATA_COMPONENT].get_entity(entity_id)
    if not isinstance(camera, VivintCameraEntity):
        # Not loaded: disabled, or no longer reported by the panel
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="camera_disabled"
            if registry_entry.disabled_by
            else "camera_not_loaded",
            translation_placeholders={"entity_id": entity_id},
        )
    try:
        return await camera.async_get_stream_urls()
    except (VivintSkyApiError, ClientError, TimeoutError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="stream_urls_error",
            # A timeout has no message of its own
            translation_placeholders={"error": str(err) or type(err).__name__},
        ) from err


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions of the integration."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_RECORDING,
        _async_get_recording,
        schema=GET_RECORDING_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_GET_STREAM_URLS,
        _async_get_stream_urls,
        schema=GET_STREAM_URLS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
