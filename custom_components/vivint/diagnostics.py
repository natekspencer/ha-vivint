"""Diagnostics support for Vivint."""

from __future__ import annotations

from typing import Any

from vivintpy.const import AlarmPanelAttribute
from vivintpy.devices import VivintDevice

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from . import VivintConfigEntry
from .const import CONF_DISARM_CODE, CONF_REFRESH_TOKEN

# async_redact_data matches keys at any depth, so each part of the diagnostics gets
# only the keys that belong to it, to keep unrelated fields of the same name.
ENTRY_TO_REDACT = {
    CONF_DISARM_CODE,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    CONF_USERNAME,
    "title",  # the account email
    "unique_id",
}
DEVICE_TO_REDACT = {
    "_id",  # device id, or the panel id for the panel itself
    "battserial",  # panel battery serial number
    "caip",  # camera IP address
    "camera_internal_tls_url",  # camera panel TLS stream URL, with IP and device host
    "camera_internal_tls_url_sd",
    "ceah",  # camera cloud audio headers, with a destination IP address
    "ceu",  # camera cloud stream URL
    "ceus",
    "cetu",  # camera cloud tunnel stream URL
    "cetus",
    "cia",  # camera panel audio URL, with IP address
    "ciu",  # camera panel stream URL
    "cius",
    "cmac",  # camera MAC address
    "cou",  # camera panel stream URL
    "cous",
    "cssid",  # camera Wi-Fi network name
    "iccid",  # panel SIM card id
    "iiccid",
    "last_known_ip_address",  # camera IP address
    "mac_address",  # network device MAC address
    "mdn",  # panel cellular phone number
    "modem_serial_number",  # panel modem IMEI
    "mseri",
    "panid",  # panel id
    "parid",  # partition id
    "pmac",  # panel MAC address
    "pswd",  # camera password
    "public_ip",  # panel public IP address
    "ser",  # serial number
    "ser32",
    "serial_alnum",  # panel serial number
    "serial_number",
    "ssid",  # network module Wi-Fi network name
    "ucl",  # user code list
    "un",  # camera username
    "user",  # user name and id in camera settings audit entries
    "uuid",  # camera/network device id, which can contain its MAC address
    "wifi_ap_mac",  # panel Wi-Fi MAC address
    "wisd",  # panel Wi-Fi network name
}


def _device_diagnostics(device: VivintDevice) -> dict[str, Any]:
    """Return the diagnostics for a single device."""
    return {
        "class": type(device).__name__,
        "data": async_redact_data(device.data, DEVICE_TO_REDACT),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: VivintConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    hub = entry.runtime_data
    return {
        "entry": async_redact_data(entry.as_dict(), ENTRY_TO_REDACT),
        "systems": [
            {
                "alarm_panels": [
                    {
                        "data": async_redact_data(
                            {
                                k: v
                                for k, v in panel.data.items()
                                if k != AlarmPanelAttribute.DEVICES
                            },
                            DEVICE_TO_REDACT,
                        ),
                        "devices": [_device_diagnostics(d) for d in panel.devices],
                    }
                    for panel in system.alarm_panels
                ]
            }
            for system in hub.account.systems
        ],
    }
