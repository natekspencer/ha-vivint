"""Tests for entity actions that the Vivint service refuses or fails."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientConnectionError
import grpc
import pytest
from vivintpy.const import AlarmPanelAttribute
from vivintpy.enums import ArmedState
from vivintpy.exceptions import (
    VivintSkyApiAuthenticationError,
    VivintSkyApiError,
    VivintSkyGrpcError,
)
from vivintpy.proto import security_pb2

from custom_components.vivint.const import CONF_DISARM_CODE, DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.config_validation import SCRIPT_SCHEMA
from homeassistant.helpers.script import Script, async_validate_actions_config

from . import PANEL_ID, MockConfigEntry, setup_integration

REFUSED = VivintSkyApiError("The security service refused")
RPC_ERROR = grpc.aio.AioRpcError(
    grpc.StatusCode.UNAVAILABLE, grpc.aio.Metadata(), grpc.aio.Metadata(), "no route"
)


def get_entity_id(hass: HomeAssistant, platform: Platform, unique_id: str) -> str:
    """Return the entity id of a Vivint entity."""
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id is not None
    return entity_id


def get_panel(entry: MockConfigEntry) -> Any:
    """Return the alarm panel."""
    return entry.runtime_data.account.systems[0].alarm_panels[0]


async def call_alarm(hass: HomeAssistant, service: str, **data: Any) -> None:
    """Call an alarm panel action."""
    await hass.services.async_call(
        Platform.ALARM_CONTROL_PANEL,
        service,
        {
            ATTR_ENTITY_ID: get_entity_id(
                hass, Platform.ALARM_CONTROL_PANEL, str(PANEL_ID)
            ),
            **data,
        },
        blocking=True,
    )


@pytest.mark.parametrize(
    ("platform", "unique_id", "service", "data", "method"),
    [
        ("alarm_control_panel", "1", "alarm_arm_home", {}, "arm_security"),
        ("alarm_control_panel", "1", "alarm_arm_away", {}, "arm_security"),
        ("alarm_control_panel", "1", "alarm_disarm", {}, "disarm_security"),
        ("alarm_control_panel", "1", "alarm_trigger", {}, "trigger_alarm"),
        ("button", "1-reboot", "press", {}, "reboot_panel"),
        ("button", "1-70-reboot", "press", {}, "reboot_camera"),
        ("climate", "1-60", "set_fan_mode", {"fan_mode": "on"}, "set_thermostat_state"),
        (
            "climate",
            "1-60",
            "set_hvac_mode",
            {"hvac_mode": "off"},
            "set_thermostat_state",
        ),
        (
            "climate",
            "1-60",
            "set_temperature",
            {"target_temp_low": 15, "target_temp_high": 28},
            "set_thermostat_state",
        ),
        ("cover", "1-40", "open_cover", {}, "open_garage_door"),
        ("cover", "1-40", "close_cover", {}, "close_garage_door"),
        ("light", "1-51", "turn_on", {}, "set_switch_state"),
        ("light", "1-51", "turn_off", {}, "set_switch_state"),
        ("lock", "1-30", "lock", {}, "set_lock_state"),
        ("lock", "1-30", "unlock", {}, "set_lock_state"),
        (
            "select",
            "1-20-chime",
            "select_option",
            {"option": "piano"},
            "set_sensor_chime",
        ),
        ("switch", "1-20-bypass", "turn_on", {}, "set_sensor_state"),
        ("switch", "1-20-bypass", "turn_off", {}, "set_sensor_state"),
        ("switch", "1-50-is_on", "turn_on", {}, "set_switch_state"),
        ("switch", "1-50-is_on", "turn_off", {}, "set_switch_state"),
        ("switch", "1-70-privacy_mode", "turn_on", {}, "set_camera_privacy_mode"),
    ],
)
async def test_failed_action(
    hass: HomeAssistant,
    mock_api: MagicMock,
    init_integration: MockConfigEntry,
    platform: Platform,
    unique_id: str,
    service: str,
    data: dict[str, Any],
    method: str,
) -> None:
    """Test a failed request of any entity action is a Home Assistant error."""
    request = getattr(mock_api, method)
    request.side_effect = VivintSkyApiError("boom")
    if platform == Platform.COVER:
        mock_api.get_garage_doors.side_effect = VivintSkyApiError("boom")

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            platform,
            service,
            {ATTR_ENTITY_ID: get_entity_id(hass, platform, unique_id), **data},
            blocking=True,
        )

    assert err.value.translation_key == "action_error"
    assert err.value.translation_placeholders["error"] == "boom"


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (ClientConnectionError("offline"), "offline"),
        (TimeoutError(), "TimeoutError"),
        (RPC_ERROR, "no route"),
    ],
)
async def test_error_types(
    hass: HomeAssistant,
    mock_api: MagicMock,
    init_integration: MockConfigEntry,
    error: Exception,
    message: str,
) -> None:
    """Test errors that don't come from vivintpy itself are covered too."""
    mock_api.trigger_alarm.side_effect = error

    with pytest.raises(HomeAssistantError) as err:
        await call_alarm(hass, "alarm_trigger")

    assert err.value.translation_key == "action_error"
    assert err.value.translation_placeholders["error"] == message


def set_service_state(mock_api: MagicMock, state: int) -> None:
    """Set the state that the security service reports."""
    mock_api.get_security_state.return_value = security_pb2.GetSecurityStateResponse(
        vendor_device_id="fake-id", security_state=state
    )


@pytest.mark.parametrize(
    ("service", "method", "state"),
    [
        ("alarm_arm_home", "arm_security", security_pb2.SECURITY_STATE_ARMED_STAY),
        ("alarm_arm_away", "arm_security", security_pb2.SECURITY_STATE_ARMED_AWAY),
        ("alarm_disarm", "disarm_security", security_pb2.SECURITY_STATE_DISARMED),
    ],
)
async def test_refused_when_already_in_the_state(
    hass: HomeAssistant,
    mock_api: MagicMock,
    init_integration: MockConfigEntry,
    service: str,
    method: str,
    state: int,
) -> None:
    """Test a refusal is accepted if the service confirms the requested state."""
    set_service_state(mock_api, state)
    request = getattr(mock_api, method)
    request.side_effect = REFUSED

    await call_alarm(hass, service)

    request.assert_awaited_once()


async def test_refused_disarm_while_armed(
    hass: HomeAssistant, mock_api: MagicMock, init_integration: MockConfigEntry
) -> None:
    """Test a refused disarm is an error if the service says the panel is armed.

    Home Assistant showing the panel as disarmed doesn't change that.
    """
    set_service_state(mock_api, security_pb2.SECURITY_STATE_ARMED_STAY)
    mock_api.disarm_security.side_effect = REFUSED

    with pytest.raises(HomeAssistantError):
        await call_alarm(hass, "alarm_disarm")


@pytest.mark.parametrize(
    ("state", "error"),
    [
        (security_pb2.SECURITY_STATE_DISARMED, REFUSED),
        (security_pb2.SECURITY_STATE_ARMED_AWAY, REFUSED),
        (security_pb2.SECURITY_STATE_ARMING_STAY_IN_EXIT_DELAY, REFUSED),
        (
            security_pb2.SECURITY_STATE_ARMED_STAY,
            VivintSkyApiAuthenticationError("signed out"),
        ),
        (
            security_pb2.SECURITY_STATE_ARMED_STAY,
            VivintSkyGrpcError("ArmSecurity", grpc.StatusCode.UNAVAILABLE, None),
        ),
        (security_pb2.SECURITY_STATE_ARMED_STAY, TimeoutError()),
    ],
)
async def test_arm_failures_that_are_raised(
    hass: HomeAssistant,
    mock_api: MagicMock,
    init_integration: MockConfigEntry,
    state: int,
    error: Exception,
) -> None:
    """Test a refusal in another state, or a request that failed, is an error.

    Home Assistant showing the panel as armed doesn't change that.
    """
    get_panel(init_integration).update_data(
        {AlarmPanelAttribute.STATE: ArmedState.ARMED_STAY.value}
    )
    set_service_state(mock_api, state)
    mock_api.arm_security.side_effect = error

    with pytest.raises(HomeAssistantError):
        await call_alarm(hass, "alarm_arm_home")


@pytest.mark.parametrize("partition_id", [1, 2])
async def test_rejected_token_on_the_armed_states_endpoint(
    hass: HomeAssistant,
    mock_api: MagicMock,
    init_integration: MockConfigEntry,
    partition_id: int,
) -> None:
    """Test a rejected token is an error, though it's raised like a refusal."""
    get_panel(init_integration).update_data(
        {
            AlarmPanelAttribute.STATE: ArmedState.ARMED_STAY.value,
            AlarmPanelAttribute.PARTITION_ID: partition_id,
        }
    )
    mock_api.get_security_state.side_effect = [
        VivintSkyGrpcError("GetSecurityState", code, None)
        for code in (grpc.StatusCode.UNIMPLEMENTED, grpc.StatusCode.UNAUTHENTICATED)
    ]
    mock_api.set_alarm_state.side_effect = VivintSkyApiError("Unauthorized")

    with pytest.raises(HomeAssistantError) as err:
        await call_alarm(hass, "alarm_arm_home")

    assert err.value.translation_placeholders["error"] == "Unauthorized"
    mock_api.set_alarm_state.assert_awaited_once()


async def test_script_continues_on_error(
    hass: HomeAssistant, mock_api: MagicMock, init_integration: MockConfigEntry
) -> None:
    """Test a script with continue_on_error goes on after a refused device action.

    Home Assistant converts unexpected errors of `action` steps itself, but not
    those of device actions.
    """
    mock_api.arm_security.side_effect = REFUSED
    after = AsyncMock()
    hass.services.async_register("test", "after", after)
    entity = er.async_get(hass).async_get(
        get_entity_id(hass, Platform.ALARM_CONTROL_PANEL, str(PANEL_ID))
    )
    assert entity is not None
    sequence = await async_validate_actions_config(
        hass,
        SCRIPT_SCHEMA(
            [
                {
                    "device_id": entity.device_id,
                    "domain": Platform.ALARM_CONTROL_PANEL,
                    "entity_id": entity.id,
                    "type": "arm_home",
                    "continue_on_error": True,
                },
                {"action": "test.after"},
            ]
        ),
    )

    await Script(hass, sequence, "test", "script").async_run(context=Context())
    await hass.async_block_till_done()

    mock_api.arm_security.assert_awaited_once()
    after.assert_awaited_once()


@pytest.mark.parametrize("data", [{}, {"code": "4321"}])
async def test_disarm_with_a_wrong_code(
    hass: HomeAssistant, mock_api: MagicMock, data: dict[str, str]
) -> None:
    """Test a missing or wrong disarm code is an error, and nothing is sent."""
    await setup_integration(
        hass, [Platform.ALARM_CONTROL_PANEL], options={CONF_DISARM_CODE: "1234"}
    )

    with pytest.raises(ServiceValidationError) as err:
        await call_alarm(hass, "alarm_disarm", **data)

    assert err.value.translation_key == "invalid_disarm_code"
    mock_api.disarm_security.assert_not_awaited()


async def test_disarm_with_the_code(hass: HomeAssistant, mock_api: MagicMock) -> None:
    """Test the configured code disarms the panel."""
    await setup_integration(
        hass, [Platform.ALARM_CONTROL_PANEL], options={CONF_DISARM_CODE: "1234"}
    )

    await call_alarm(hass, "alarm_disarm", code="1234")

    mock_api.disarm_security.assert_awaited_once()
