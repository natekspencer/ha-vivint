"""Test thermostats from the Vivint climate service."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import MagicMock

import pytest
from vivintpy.devices.thermostat import Thermostat
from vivintpy.exceptions import VivintSkyApiError, VivintSkyApiRateLimitError
from vivintpy.proto import climate_pb2

from custom_components.vivint.const import DOMAIN
from custom_components.vivint.device_trigger import async_get_vivint_device
from homeassistant.components.binary_sensor import DOMAIN as BINARY_SENSOR_DOMAIN
from homeassistant.components.climate import (
    ATTR_CURRENT_HUMIDITY,
    ATTR_CURRENT_TEMPERATURE,
    ATTR_FAN_MODE,
    ATTR_FAN_MODES,
    ATTR_HVAC_ACTION,
    ATTR_HVAC_MODE,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_FAN_MODE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, STATE_ON, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from . import PANEL_ID, MockConfigEntry, setup_integration

DEVICE_ID = "urn:vivint:google:4000000000000001:device"
UNIQUE_ID = f"{PANEL_ID}-{DEVICE_ID}"
Component = climate_pb2.Component


def make_device(
    mode: int = Component.OperatingModeSetting.COOL,
) -> climate_pb2.ClimateDevice:
    """Return a Nest thermostat that is cooling toward 20 °C."""
    return climate_pb2.ClimateDevice(
        id=DEVICE_ID,
        name="Hallway",
        is_online=True,
        nest_thermostat_device=climate_pb2.NestThermostatDevice(),
        components=[
            climate_pb2.Component(
                id="setpoints",
                setpoints=Component.Setpoints(
                    cool_setpoint=20.0,
                    heat_setpoint=15.5,
                    minimum_temperature=10.0,
                    maximum_temperature=32.2,
                ),
            ),
            climate_pb2.Component(
                id="temperature",
                temperature_detection=Component.TemperatureDetection(
                    current_temperature=21.5
                ),
            ),
            climate_pb2.Component(
                id="humidity",
                humidity_detection=Component.HumidityDetection(value=48),
            ),
            climate_pb2.Component(
                id="fan",
                fan_setting=Component.FanSetting(
                    modes_supported=[
                        Component.FanSetting.AUTO_LOW,
                        Component.FanSetting.SIXTY_MINUTE,
                    ],
                    current_mode=Component.FanSetting.AUTO_LOW,
                ),
            ),
            climate_pb2.Component(
                id="mode",
                operating_mode_setting=Component.OperatingModeSetting(
                    current_mode=mode
                ),
            ),
            climate_pb2.Component(
                id="state",
                operating_state=Component.OperatingState(
                    current_state=Component.OperatingState.COOLING
                ),
            ),
        ],
    )


class ClimateService:
    """The thermostats the mocked API reports, and the changes it is sent."""

    def __init__(self, api: MagicMock) -> None:
        """Take over the climate methods of the mocked API."""
        self.devices = [make_device()]
        self.updates: asyncio.Queue[Any] = asyncio.Queue()
        self.requests: list[tuple[str, Any]] = []
        self.rate_limited = False
        api.get_climate_devices.side_effect = self.get_devices
        api.stream_climate_devices = self.stream
        api.climate_request.side_effect = self.request

    async def get_devices(self, system_id: int) -> list[Any]:
        """Return the thermostats."""
        return list(self.devices)

    async def stream(self, system_id: int) -> AsyncGenerator[Any, None]:
        """List the thermostats, then yield whatever a test queues."""
        yield climate_pb2.GetClimateDevicesStreamingResponse(
            climate_devices=self.devices
        )
        while True:
            yield await self.updates.get()

    async def request(self, method: str, request: Any) -> None:
        """Record a change."""
        if self.rate_limited:
            raise VivintSkyApiRateLimitError("limit")
        self.requests.append((method, request))


@pytest.fixture
def service(mock_api: MagicMock) -> ClimateService:
    """Return the climate service behind the mocked API."""
    return ClimateService(mock_api)


async def set_up(hass: HomeAssistant) -> MockConfigEntry:
    """Set up the climate platform."""
    entry = await setup_integration(hass, [Platform.CLIMATE])
    await hass.async_block_till_done()
    return entry


def entity_id(hass: HomeAssistant) -> str:
    """Return the entity id of the Nest thermostat."""
    result = er.async_get(hass).async_get_entity_id(CLIMATE_DOMAIN, DOMAIN, UNIQUE_ID)
    assert result
    return result


async def call(hass: HomeAssistant, action: str, **data: Any) -> None:
    """Call a climate action on the Nest thermostat."""
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        action,
        {ATTR_ENTITY_ID: entity_id(hass), **data},
        blocking=True,
    )


async def test_state(hass: HomeAssistant, service: ClimateService) -> None:
    """Test the entity reports the thermostat's state."""
    await set_up(hass)

    state = hass.states.get(entity_id(hass))
    assert state.state == HVACMode.COOL
    attributes = state.attributes
    assert attributes[ATTR_CURRENT_TEMPERATURE] == 21.5
    assert attributes[ATTR_CURRENT_HUMIDITY] == 48
    assert attributes[ATTR_HVAC_ACTION] == HVACAction.COOLING
    assert attributes[ATTR_TEMPERATURE] == 20.0
    assert attributes[ATTR_MIN_TEMP] == 10.0
    assert attributes[ATTR_MAX_TEMP] == pytest.approx(32.2)
    assert attributes[ATTR_FAN_MODE] == "auto"
    assert attributes[ATTR_FAN_MODES] == ["auto", "on", "1 hour"]


async def test_set_temperature(hass: HomeAssistant, service: ClimateService) -> None:
    """Test a single target changes the cool set point, unless it barely differs."""
    await set_up(hass)

    await call(hass, SERVICE_SET_TEMPERATURE, **{ATTR_TEMPERATURE: 20.2})
    assert not service.requests

    await call(hass, SERVICE_SET_TEMPERATURE, **{ATTR_TEMPERATURE: 22.0})
    [(method, request)] = service.requests
    assert method == "SetCoolSetpoint"
    assert request.celsius == 22.0


async def test_set_temperature_range_is_sent_together(
    hass: HomeAssistant, service: ClimateService
) -> None:
    """Test a range is sent in one request so the service can check the gap."""
    service.devices = [make_device(Component.OperatingModeSetting.AUTO)]
    await set_up(hass)

    await call(
        hass,
        SERVICE_SET_TEMPERATURE,
        **{ATTR_TARGET_TEMP_LOW: 17.0, ATTR_TARGET_TEMP_HIGH: 23.0},
    )

    [(method, request)] = service.requests
    assert method == "SetTemperatureSetpoints"
    assert (request.heat_celsius, request.cool_celsius) == (17.0, 23.0)


async def test_set_modes(hass: HomeAssistant, service: ClimateService) -> None:
    """Test changing the HVAC and fan modes."""
    await set_up(hass)

    await call(hass, SERVICE_SET_HVAC_MODE, **{ATTR_HVAC_MODE: HVACMode.HEAT})
    await call(hass, SERVICE_SET_FAN_MODE, **{ATTR_FAN_MODE: "1 hour"})

    assert [method for method, _ in service.requests] == [
        "SetOperatingMode",
        "SetFanMode",
    ]
    assert service.requests[0][1].mode == Component.OperatingModeSetting.HEAT
    assert service.requests[1][1].mode == Component.FanSetting.SIXTY_MINUTE


@pytest.mark.parametrize(
    ("action", "data"),
    [
        (SERVICE_SET_TEMPERATURE, {ATTR_TEMPERATURE: 22.0}),
        (SERVICE_SET_HVAC_MODE, {ATTR_HVAC_MODE: HVACMode.HEAT}),
        (SERVICE_SET_FAN_MODE, {ATTR_FAN_MODE: "1 hour"}),
    ],
)
async def test_rate_limit_is_explained(
    hass: HomeAssistant,
    service: ClimateService,
    action: str,
    data: dict[str, Any],
) -> None:
    """Test a change refused for being too frequent raises a readable error."""
    await set_up(hass)
    service.rate_limited = True

    with pytest.raises(HomeAssistantError) as err:
        await call(hass, action, **data)

    assert err.value.translation_key == "rate_limited"


async def test_stream_adds_updates_and_removes_thermostats(
    hass: HomeAssistant, service: ClimateService
) -> None:
    """Test a thermostat that appears after setup gets an entity, and goes again."""
    service.devices = []
    entry = await set_up(hass)
    registry = er.async_get(hass)
    assert not registry.async_get_entity_id(CLIMATE_DOMAIN, DOMAIN, UNIQUE_ID)
    (system,) = entry.runtime_data.account.systems

    # a full listing is what creates a thermostat
    system.update_climate_devices([make_device()], snapshot=True)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id(hass)).state == HVACMode.COOL

    service.updates.put_nowait(
        climate_pb2.GetClimateDevicesStreamingResponse(deleted_device_ids=[DEVICE_ID])
    )
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()
    assert not registry.async_get_entity_id(CLIMATE_DOMAIN, DOMAIN, UNIQUE_ID)


async def test_thermostat_found_after_setup_gets_its_online_sensor(
    hass: HomeAssistant, service: ClimateService
) -> None:
    """Test a thermostat listed after setup gets the online sensor, as at setup."""
    service.devices = []
    entry = await setup_integration(hass, [Platform.BINARY_SENSOR, Platform.CLIMATE])
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    online_id = f"{UNIQUE_ID}-online"
    assert not registry.async_get_entity_id(BINARY_SENSOR_DOMAIN, DOMAIN, online_id)
    (system,) = entry.runtime_data.account.systems

    system.update_climate_devices([make_device()], snapshot=True)
    await hass.async_block_till_done()

    sensor_id = registry.async_get_entity_id(BINARY_SENSOR_DOMAIN, DOMAIN, online_id)
    assert sensor_id
    assert hass.states.get(sensor_id).state == STATE_ON


async def test_device_triggers_find_the_thermostat(
    hass: HomeAssistant, service: ClimateService
) -> None:
    """Test the URN id of a climate thermostat resolves to the device."""
    entry = await set_up(hass)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, UNIQUE_ID), entry.entry_id
    )
    assert device

    found = await async_get_vivint_device(hass, device.id)

    assert isinstance(found, Thermostat)
    assert found.id == DEVICE_ID


async def test_thermostat_arrives_once_the_climate_service_recovers(
    hass: HomeAssistant, mock_api: MagicMock, service: ClimateService
) -> None:
    """Test setup loads without thermostats and adds them when they are listed."""
    mock_api.get_climate_devices.side_effect = VivintSkyApiError("unavailable")
    recovered = asyncio.Event()

    async def late(system_id: int) -> AsyncGenerator[Any, None]:
        await recovered.wait()
        async for response in service.stream(system_id):
            yield response

    mock_api.stream_climate_devices = late

    entry = await set_up(hass)
    assert entry.state is ConfigEntryState.LOADED
    registry = er.async_get(hass)
    assert not registry.async_get_entity_id(CLIMATE_DOMAIN, DOMAIN, UNIQUE_ID)

    recovered.set()
    await asyncio.sleep(0.05)
    await hass.async_block_till_done()

    assert hass.states.get(entity_id(hass)).state == HVACMode.COOL
