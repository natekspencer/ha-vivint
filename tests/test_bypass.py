"""Tests for the Vivint sensor bypass switch."""

from __future__ import annotations

import copy
from unittest.mock import MagicMock

import pytest
from vivintpy.devices.alarm_panel import DEVICE_DISCOVERED, AlarmPanel
from vivintpy.devices.wireless_sensor import WirelessSensor
from vivintpy.enums import SensorType, ZoneBypass

from custom_components.vivint.const import DOMAIN
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import PANEL_ID, MockConfigEntry, setup_integration
from .conftest import CAMERA_ID, SENSOR_ID, SWITCH_ID, SYSTEM

PARTITION_ID = SYSTEM["system"]["par"][0]["parid"]


def bypass_entity_id(hass: HomeAssistant) -> str | None:
    """Return the entity id of the sensor's bypass switch, if it has one."""
    return er.async_get(hass).async_get_entity_id(
        Platform.SWITCH, DOMAIN, f"{PANEL_ID}-{SENSOR_ID}-bypass"
    )


def report_sensor(mock_api: MagicMock, **data: object) -> None:
    """Change the sensor's data in what the API reports."""
    system = copy.deepcopy(SYSTEM)
    devices = system["system"]["par"][0]["d"]
    next(device for device in devices if device["_id"] == SENSOR_ID).update(data)
    mock_api.get_system_data.side_effect = lambda _: copy.deepcopy(system)


def alarm_panel(entry: MockConfigEntry) -> AlarmPanel:
    """Return the alarm panel of the set up entry."""
    (system,) = entry.runtime_data.account.systems
    (panel,) = system.alarm_panels
    return panel


@pytest.mark.parametrize(
    ("bypass", "state"),
    [
        (ZoneBypass.UNBYPASSED, STATE_OFF),
        (ZoneBypass.FORCE_BYPASSED, STATE_ON),
        (ZoneBypass.MANUALLY_BYPASSED, STATE_ON),
    ],
)
async def test_bypass_state(
    hass: HomeAssistant, mock_api: MagicMock, bypass: ZoneBypass, state: str
) -> None:
    """The switch is on when the panel bypassed the sensor, by hand or forced."""
    report_sensor(mock_api, b=bypass.value)
    await setup_integration(hass, [Platform.SWITCH])

    assert hass.states.get(bypass_entity_id(hass)).state == state


async def test_bypass_follows_the_panel(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """The switch changes when the panel reports a new bypass status."""
    entry = await setup_integration(hass, [Platform.SWITCH])
    sensor = next(
        device for device in alarm_panel(entry).devices if device.id == SENSOR_ID
    )

    sensor.handle_pubnub_message({"b": ZoneBypass.MANUALLY_BYPASSED.value})
    await hass.async_block_till_done()
    assert hass.states.get(bypass_entity_id(hass)).state == STATE_ON

    sensor.handle_pubnub_message({"b": ZoneBypass.UNBYPASSED.value})
    await hass.async_block_till_done()
    assert hass.states.get(bypass_entity_id(hass)).state == STATE_OFF


@pytest.mark.parametrize(
    ("service", "bypass"), [(SERVICE_TURN_ON, True), (SERVICE_TURN_OFF, False)]
)
async def test_bypass_turn_on_off(
    hass: HomeAssistant, mock_api: MagicMock, service: str, bypass: bool
) -> None:
    """Turning the switch on bypasses the sensor and turning it off unbypasses it."""
    await setup_integration(hass, [Platform.SWITCH])

    await hass.services.async_call(
        SWITCH_DOMAIN,
        service,
        {ATTR_ENTITY_ID: bypass_entity_id(hass)},
        blocking=True,
    )

    mock_api.set_sensor_state.assert_awaited_once_with(
        PANEL_ID, PARTITION_ID, SENSOR_ID, bypass
    )


@pytest.mark.parametrize(
    "sensor_type",
    [
        SensorType.CARBON_MONOXIDE,
        SensorType.FIRE,
        SensorType.FIRE_WITH_VERIFICATION,
        SensorType.REPEATER,
        SensorType.UNUSED,
    ],
)
async def test_no_bypass_for_zones_that_cannot_be_bypassed(
    hass: HomeAssistant, mock_api: MagicMock, sensor_type: SensorType
) -> None:
    """Life-safety zones, unused zones and repeaters don't get a bypass switch."""
    report_sensor(mock_api, set=sensor_type.value)
    await setup_integration(hass, [Platform.SWITCH])

    assert bypass_entity_id(hass) is None


async def test_bypass_of_a_sensor_found_after_setup(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """A sensor added while Home Assistant runs gets its switch.

    The system has no other switch at setup, so this also checks the platform
    listens for new devices when it set up no entities.
    """
    system = copy.deepcopy(SYSTEM)
    devices = system["system"]["par"][0]["d"]
    sensor_data = next(device for device in devices if device["_id"] == SENSOR_ID)
    devices[:] = [
        device
        for device in devices
        if device["_id"] not in (SENSOR_ID, SWITCH_ID, CAMERA_ID)
    ]
    mock_api.get_system_data.side_effect = lambda _: copy.deepcopy(system)
    entry = await setup_integration(hass, [Platform.SWITCH])
    assert not er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)

    panel = alarm_panel(entry)
    panel.emit(DEVICE_DISCOVERED, {"device": WirelessSensor(sensor_data, panel)})
    await hass.async_block_till_done()

    entity_id = bypass_entity_id(hass)
    assert entity_id
    assert hass.states.get(entity_id).state == STATE_OFF
