"""The Vivint integration."""

import logging
import os

from aiohttp import ClientResponseError
from aiohttp.client_exceptions import ClientConnectorError
from vivintpy.devices import VivintDevice
from vivintpy.devices.alarm_panel import DEVICE_DELETED, DEVICE_DISCOVERED
from vivintpy.devices.camera import DOORBELL_DING, MOTION_DETECTED, Camera
from vivintpy.devices.thermostat import Thermostat
from vivintpy.devices.wireless_sensor import WirelessSensor
from vivintpy.enums import CapabilityCategoryType
from vivintpy.exceptions import (
    VivintSkyApiAuthenticationError,
    VivintSkyApiError,
    VivintSkyApiMfaRequiredError,
)

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    ATTR_DEVICE_ID,
    ATTR_DOMAIN,
    CONF_PASSWORD,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import (
    config_validation as cv,
    device_registry,
    entity_registry as er,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.typing import ConfigType

from .const import (
    CAMERA_SD_UNIQUE_ID_SUFFIX,
    CONF_HD_STREAM,
    CONF_REFRESH_TOKEN,
    CONF_RTSP_STREAM,
    CONF_RTSP_URL_LOGGING,
    DATA_PLAYBACKS,
    DOMAIN,
    EVENT_TYPE,
    RTSP_STREAM_DIRECT,
    RTSP_STREAM_EXTERNAL,
    RTSP_STREAM_INTERNAL,
)
from .hub import VivintHub, get_device_id
from .services import async_setup_services

type VivintConfigEntry = ConfigEntry[VivintHub]


_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.ALARM_CONTROL_PANEL,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.EVENT,
    Platform.LIGHT,
    Platform.LOCK,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]

ATTR_TYPE = "type"

STREAM_MIGRATION_MAP = {
    "0": RTSP_STREAM_DIRECT,
    "1": RTSP_STREAM_INTERNAL,
    "2": RTSP_STREAM_EXTERNAL,
}


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Vivint integration."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: VivintConfigEntry) -> bool:
    """Set up Vivint from a config entry."""
    loaded_options = entry.options

    async def async_reload_on_options_change(
        hass: HomeAssistant, entry: VivintConfigEntry
    ) -> None:
        """Reload for new options, and not for the tokens saved to the entry."""
        if entry.options != loaded_options:
            await hass.config_entries.async_reload(entry.entry_id)

    @callback
    def async_save_refresh_token(token: str) -> None:
        """Save a new refresh token right away, as the old one no longer works."""
        hass.config_entries.async_update_entry(
            entry, data=entry.data | {CONF_REFRESH_TOKEN: token}
        )

    undo_listener = entry.add_update_listener(async_reload_on_options_change)

    hub = VivintHub(hass, entry.data, undo_listener, async_save_refresh_token)
    entry.runtime_data = hub
    entry.async_on_unload(hub.disconnect)

    try:
        await hub.login(load_devices=True, subscribe_for_realtime_updates=True)
    except (VivintSkyApiMfaRequiredError, VivintSkyApiAuthenticationError) as ex:
        raise ConfigEntryAuthFailed(ex) from ex
    except (VivintSkyApiError, ClientResponseError, ClientConnectorError) as ex:
        raise ConfigEntryNotReady(ex) from ex

    dev_reg = device_registry.async_get(hass)

    @callback
    def async_on_device_discovered(device: VivintDevice) -> None:
        if getattr(device, "battery_level", None) is not None:
            async_dispatcher_send(hass, f"{DOMAIN}_{entry.entry_id}_add_sensor", device)
        if isinstance(device, WirelessSensor):
            for platform in (Platform.BINARY_SENSOR, Platform.SELECT, Platform.SWITCH):
                async_dispatcher_send(
                    hass, f"{DOMAIN}_{entry.entry_id}_add_{platform}", device
                )
        if isinstance(device, Thermostat):
            for platform in (Platform.BINARY_SENSOR, Platform.CLIMATE):
                async_dispatcher_send(
                    hass, f"{DOMAIN}_{entry.entry_id}_add_{platform}", device
                )

    @callback
    def async_on_device_deleted(device: VivintDevice) -> None:
        _LOGGER.debug("Device deleted: %s", device)
        device = dev_reg.async_get_device_by_identifier(
            get_device_id(device), entry.entry_id
        )
        if device:
            dev_reg.async_remove_device(device.id)

    @callback
    def async_on_device_event(event_type: str, viv_device: VivintDevice) -> None:
        """Relay Vivint device event to hass."""
        device = dev_reg.async_get_device_by_identifier(
            get_device_id(viv_device), entry.entry_id
        )
        hass.bus.async_fire(
            EVENT_TYPE,
            {
                ATTR_TYPE: event_type,
                ATTR_DOMAIN: DOMAIN,
                ATTR_DEVICE_ID: device.id,
            },
        )

    for system in hub.account.systems:
        for alarm_panel in system.alarm_panels:
            entry.async_on_unload(
                alarm_panel.on(
                    DEVICE_DISCOVERED,
                    lambda event: async_on_device_discovered(event["device"]),
                )
            )
            entry.async_on_unload(
                alarm_panel.on(
                    DEVICE_DELETED,
                    lambda event: async_on_device_deleted(event["device"]),
                )
            )
            for device in alarm_panel.get_devices([Camera]):
                entry.async_on_unload(
                    device.on(
                        MOTION_DETECTED,
                        lambda event: async_on_device_event(
                            MOTION_DETECTED, event["device"]
                        ),
                    )
                )
                if CapabilityCategoryType.DOORBELL in device.capabilities:
                    entry.async_on_unload(
                        device.on(
                            DOORBELL_DING,
                            lambda event: async_on_device_event(
                                DOORBELL_DING, event["device"]
                            ),
                        )
                    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Check for devices that no longer exist and remove them
    stored_devices = device_registry.async_entries_for_config_entry(
        dev_reg, entry.entry_id
    )
    known_identifiers = _known_identifiers(hub)

    # Devices that are in the device registry that are not known by the hub can be
    # removed, apart from thermostats of the climate service: it may just be down,
    # and it reports the ones that are deleted while running
    for device in stored_devices:
        if not device.identifiers & known_identifiers and not _from_climate_service(
            device
        ):
            dev_reg.async_remove_device(device.id)

    async def _async_disconnect(ev: Event) -> None:
        """Disconnect when Home Assistant stops."""
        await hub.disconnect()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_disconnect)
    )

    return True


def _known_identifiers(hub: VivintHub) -> set[tuple[str, str]]:
    """Return the device registry identifiers of the devices the hub knows."""
    alarm_panels = [
        alarm_panel
        for system in hub.account.systems
        for alarm_panel in system.alarm_panels
    ]
    return {
        get_device_id(device)
        for device in alarm_panels
        + [device for alarm_panel in alarm_panels for device in alarm_panel.devices]
    }


def _from_climate_service(device: device_registry.DeviceEntry) -> bool:
    """Return True for a thermostat of the climate service, whose id is a URN."""
    return any(
        domain == DOMAIN and not identifier.split("-", 1)[-1].isdigit()
        for domain, identifier in device.identifiers
    )


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: VivintConfigEntry,
    device: device_registry.DeviceEntry,
) -> bool:
    """Allow removing a device that is no longer on the account."""
    # without a loaded account, every device would look missing
    if entry.state is not ConfigEntryState.LOADED:
        return False
    return not device.identifiers & _known_identifiers(entry.runtime_data)


async def async_unload_entry(hass: HomeAssistant, entry: VivintConfigEntry) -> bool:
    """Unload config entry."""
    # a playback streams through the connection that is closing
    playbacks = hass.data.get(DATA_PLAYBACKS, {})
    for token in [t for t, p in playbacks.items() if p.entry_id == entry.entry_id]:
        del playbacks[token]
    await entry.runtime_data.disconnect()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_migrate_entry(hass: HomeAssistant, entry: VivintConfigEntry) -> bool:
    """Migrate old entry."""
    _LOGGER.debug(
        "Migrating configuration from version %s.%s", entry.version, entry.minor_version
    )

    if entry.version > 1:
        # This means the user has downgraded from a future version
        return False

    if entry.version == 1:
        if entry.minor_version < 2:
            for filename in (".vivintpy_cache.pickle", ".vivintpy_cache_1.pickle"):
                try:
                    os.remove(hass.config.path(filename))
                except Exception:  # noqa: BLE001,S110
                    pass

            hass.config_entries.async_update_entry(entry, minor_version=2)

        if entry.minor_version < 3:
            options = {**entry.options}
            if (stream := str(options.get(CONF_RTSP_STREAM))) in STREAM_MIGRATION_MAP:
                options[CONF_RTSP_STREAM] = STREAM_MIGRATION_MAP[stream]
            hass.config_entries.async_update_entry(
                entry, minor_version=3, options=options
            )

        if entry.minor_version < 4:
            data = {k: v for k, v in entry.data.items() if k != CONF_PASSWORD}
            hass.config_entries.async_update_entry(entry, minor_version=4, data=data)

        if entry.minor_version < 5:
            options = {**entry.options}
            if not options.pop(CONF_HD_STREAM, True):
                _migrate_sd_cameras(hass, entry)
            hass.config_entries.async_update_entry(
                entry, minor_version=5, options=options
            )

        if entry.minor_version < 6:
            # Every stream source is now tried in turn, so there's none to choose
            options = {k: v for k, v in entry.options.items() if k != CONF_RTSP_STREAM}
            hass.config_entries.async_update_entry(
                entry, minor_version=6, options=options
            )

        if entry.minor_version < 7:
            # Stream URLs are now returned by the get_stream_urls action
            options = {
                k: v for k, v in entry.options.items() if k != CONF_RTSP_URL_LOGGING
            }
            hass.config_entries.async_update_entry(
                entry, minor_version=7, options=options
            )

    _LOGGER.debug(
        "Migration to version %s.%s successful",
        entry.version,
        entry.minor_version,
    )

    return True


def _migrate_sd_cameras(hass: HomeAssistant, entry: VivintConfigEntry) -> None:
    """Keep the camera entities of an entry that streamed in SD on the SD stream.

    Each camera now has an HD and an SD entity. The existing entities become the SD
    ones, so their entity ids and automations keep working, and the new HD ones are
    added disabled, as the SD ones are for everyone else.
    """
    registry = er.async_get(hass)
    for registry_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        unique_id = registry_entry.unique_id
        if (
            registry_entry.domain != "camera"
            or registry_entry.platform != DOMAIN
            or unique_id.endswith(CAMERA_SD_UNIQUE_ID_SUFFIX)
        ):
            continue
        sd_unique_id = unique_id + CAMERA_SD_UNIQUE_ID_SUFFIX
        if registry.async_get_entity_id("camera", DOMAIN, sd_unique_id):
            continue
        registry.async_update_entity(
            registry_entry.entity_id, new_unique_id=sd_unique_id
        )
        name = registry_entry.original_name or registry_entry.entity_id.split(".")[1]
        registry.async_get_or_create(
            "camera",
            DOMAIN,
            unique_id,
            config_entry=entry,
            device_id=registry_entry.device_id,
            disabled_by=er.RegistryEntryDisabler.INTEGRATION,
            suggested_object_id=f"{name} HD",
        )
