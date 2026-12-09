"""Tests for the Vivint sensor chime select."""

from __future__ import annotations

import copy
from unittest.mock import MagicMock

import pytest
from vivintpy.enums import SensorChime

from custom_components.vivint.const import DOMAIN
from homeassistant.components.select import (
    ATTR_OPTION,
    ATTR_OPTIONS,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNKNOWN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import PANEL_ID, setup_integration
from .conftest import SENSOR_ID, SYSTEM


def chime_entity_id(hass: HomeAssistant) -> str:
    """Return the entity id of the sensor's chime select."""
    entity_id = er.async_get(hass).async_get_entity_id(
        Platform.SELECT, DOMAIN, f"{PANEL_ID}-{SENSOR_ID}-chime"
    )
    assert entity_id is not None
    return entity_id


def sensor_data(mock_api: MagicMock, **data: object) -> None:
    """Change the data the API reports for the sensor, removing keys set to None."""
    system = copy.deepcopy(SYSTEM)
    sensor = next(
        device
        for device in system["system"]["par"][0]["d"]
        if device["_id"] == SENSOR_ID
    )
    sensor.update(data)
    for key in [key for key, value in data.items() if value is None]:
        del sensor[key]
    mock_api.get_system_data.side_effect = lambda _: copy.deepcopy(system)


@pytest.mark.parametrize(
    ("data", "state"),
    [
        ({"che": True, "ch": SensorChime.PIANO.value}, "piano"),
        ({"che": False, "ch": SensorChime.PIANO.value}, "none"),
        ({"che": True, "ch": 99}, STATE_UNKNOWN),
    ],
)
async def test_chime_state(
    hass: HomeAssistant, mock_api: MagicMock, data: dict, state: str
) -> None:
    """The select shows none when the chime is off, or else its sound."""
    sensor_data(mock_api, **data)
    await setup_integration(hass, [Platform.SELECT])

    assert hass.states.get(chime_entity_id(hass)).state == state


async def test_chime_options(hass: HomeAssistant, mock_api: MagicMock) -> None:
    """None comes first, then the sounds in the Vivint app's order."""
    await setup_integration(hass, [Platform.SELECT])

    options = hass.states.get(chime_entity_id(hass)).attributes[ATTR_OPTIONS]
    assert options == [
        "none",
        "traditional_doorbell",
        "elevator_doorbell",
        "insight",
        "low_double",
        "piano",
        "sparkle",
        "high_double",
        "melody",
        "missile_warning",
        "trip_wire",
        "intruder_alert",
    ]


async def test_no_chime(hass: HomeAssistant, mock_api: MagicMock) -> None:
    """A sensor that doesn't report its chime gets no chime select."""
    sensor_data(mock_api, che=None, ch=None)
    entry = await setup_integration(hass, [Platform.SELECT])

    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert not [entity for entity in entities if entity.translation_key == "chime"]


@pytest.mark.parametrize(
    ("option", "chime"),
    [("none", None), ("missile_warning", SensorChime.MISSILE_WARNING.value)],
)
async def test_select_chime(
    hass: HomeAssistant, mock_api: MagicMock, option: str, chime: int | None
) -> None:
    """None turns the chime off, and a sound turns it on with that sound."""
    await setup_integration(hass, [Platform.SELECT])

    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: chime_entity_id(hass), ATTR_OPTION: option},
        blocking=True,
    )

    mock_api.set_sensor_chime.assert_awaited_once_with(PANEL_ID, SENSOR_ID, chime)
