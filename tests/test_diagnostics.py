"""Tests for the Vivint diagnostics."""

from __future__ import annotations

from custom_components.vivint.diagnostics import async_get_config_entry_diagnostics
from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant

from . import MockConfigEntry
from .conftest import CAMERA_ID, SENSOR_ID


async def test_diagnostics(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test diagnostics include raw device data with secrets redacted."""
    diagnostics = await async_get_config_entry_diagnostics(hass, init_integration)

    entry = diagnostics["entry"]
    assert entry["title"] == REDACTED
    assert entry["data"]["refresh_token"] == REDACTED
    assert entry["data"]["username"] == REDACTED

    panel = diagnostics["systems"][0]["alarm_panels"][0]
    assert panel["data"]["pmac"] == REDACTED
    assert "d" not in panel["data"]

    devices = {device["data"]["_id"]: device for device in panel["devices"]}
    sensor = devices[SENSOR_ID]
    assert sensor["class"] == "WirelessSensor"
    assert sensor["data"]["ser"] == REDACTED
    assert sensor["data"]["n"] == "Front Door"
    assert sensor["data"]["eqt"] is not None
    camera = devices[CAMERA_ID]["data"]
    for key in ("cmac", "ciu", "cius", "ceu", "ceus"):
        assert camera[key] == REDACTED, key
