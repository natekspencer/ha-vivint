"""Tests for the Vivint diagnostics."""

from __future__ import annotations

from custom_components.vivint.diagnostics import async_get_config_entry_diagnostics
from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant

from . import MockConfigEntry
from .conftest import SENSOR_ID


async def test_diagnostics(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test diagnostics include raw device data with identifiers redacted."""
    panel_device = init_integration.runtime_data.account.systems[0].alarm_panels[0]
    sensor_device = next(d for d in panel_device.devices if d.id == SENSOR_ID)
    # Keys only redacted in the entry are kept in device data
    sensor_device.data.update({"title": "Sensor title", "e": 1})

    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    entry = diagnostics["entry"]
    for key in ("title", "unique_id"):
        assert entry[key] == REDACTED, key
    for key in ("refresh_token", "username"):
        assert entry["data"][key] == REDACTED, key

    panel = diagnostics["systems"][0]["alarm_panels"][0]
    for key in ("panid", "parid"):
        assert panel["data"][key] == REDACTED, key
    assert "d" not in panel["data"]

    devices = {device["data"]["n"]: device for device in panel["devices"]}
    for device in devices.values():
        assert device["data"]["_id"] == REDACTED
        assert device["data"]["panid"] == REDACTED

    sensor = devices["Front Door"]
    assert sensor["class"] == "WirelessSensor"
    assert sensor["data"]["ser"] == REDACTED
    assert sensor["data"]["eqt"] is not None
    assert sensor["data"]["title"] == "Sensor title"
    assert sensor["data"]["e"] == 1

    panel_data = devices["Panel"]["data"]
    for key in ("wifi_ap_mac", "iccid", "mdn", "public_ip", "wisd"):
        assert panel_data[key] == REDACTED, key
    assert panel_data["mpv"]["serial_number"] == REDACTED

    camera = devices["Doorbell"]["data"]
    for key in (
        "cmac",
        "ciu",
        "cius",
        "ceu",
        "ceus",
        "camera_internal_tls_url",
        "camera_internal_tls_url_sd",
        "cia",
        "ceah",
    ):
        assert camera[key] == REDACTED, key
    assert camera["stg"]["analytics_opt_in_audit"][0]["user"] == REDACTED
    assert camera["stg"]["analytics_opt_in_audit"][0]["value"] is True
