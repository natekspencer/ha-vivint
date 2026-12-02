"""Diagnostics support for Vivint."""

from __future__ import annotations

from typing import Any

from vivintpy.const import AlarmPanelAttribute
from vivintpy.devices import VivintDevice

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import VivintConfigEntry
from .const import CONF_DISARM_CODE, CONF_REFRESH_TOKEN

TO_REDACT = {
    CONF_DISARM_CODE,
    CONF_REFRESH_TOKEN,
    "caip",  # camera IP address
    "ceu",  # camera cloud stream URL
    "ceus",
    "ciu",  # camera panel stream URL
    "cius",
    "cmac",  # camera MAC address
    "e",  # email
    "password",
    "pmac",  # panel MAC address
    "pswd",
    "title",  # the account email
    "ser",  # serial number
    "ser32",
    "ucl",  # user code list
    "un",  # username
    "username",
}


def _device_diagnostics(device: VivintDevice) -> dict[str, Any]:
    """Return the diagnostics for a single device."""
    return {
        "class": type(device).__name__,
        "data": async_redact_data(device.data, TO_REDACT),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: VivintConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    hub = entry.runtime_data
    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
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
                            TO_REDACT,
                        ),
                        "devices": [_device_diagnostics(d) for d in panel.devices],
                    }
                    for panel in system.alarm_panels
                ]
            }
            for system in hub.account.systems
        ],
    }
