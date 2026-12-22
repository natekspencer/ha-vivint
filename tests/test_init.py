"""Tests for the Vivint integration setup."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from aiohttp import ClientResponseError
from aiohttp.client_exceptions import ClientConnectorError
import pytest
from vivintpy.account import Account
from vivintpy.devices.camera import MOTION_DETECTED, Camera
from vivintpy.exceptions import (
    VivintSkyApiAuthenticationError,
    VivintSkyApiError,
    VivintSkyApiMfaRequiredError,
)

from custom_components.vivint import async_remove_config_entry_device
from custom_components.vivint.const import (
    CONF_DISARM_CODE,
    CONF_HD_STREAM,
    CONF_REFRESH_TOKEN,
    CONF_RTSP_STREAM,
    CONF_RTSP_URL_LOGGING,
    DOMAIN,
    EVENT_TYPE,
)
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import (
    ATTR_DEVICE_ID,
    CONF_PASSWORD,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from . import (
    PANEL_ID,
    PASSWORD,
    REFRESH_TOKEN,
    USERNAME,
    MockConfigEntry,
    create_entry,
    setup_integration,
)
from .conftest import LOCK_ID


async def test_setup_and_unload(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_pubnub: MagicMock,
    init_integration: MockConfigEntry,
) -> None:
    """Test setting up and unloading closes every connection."""
    hub = init_integration.runtime_data
    assert init_integration.state is ConfigEntryState.LOADED
    mock_pubnub.subscribe.assert_called_once_with()

    assert await hass.config_entries.async_unload(init_integration.entry_id)
    await hass.async_block_till_done()

    assert init_integration.state is ConfigEntryState.NOT_LOADED
    mock_pubnub.stop.assert_awaited_once_with()
    mock_api.disconnect.assert_awaited_once_with()
    assert hub.session.closed


async def test_unload_removes_stop_listener(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test each unload removes the listener added by its setup."""
    entry = await setup_integration(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    listeners = hass.bus.async_listeners()[EVENT_HOMEASSISTANT_STOP]

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.bus.async_listeners()[EVENT_HOMEASSISTANT_STOP] == listeners


@pytest.mark.parametrize(
    "error",
    [
        VivintSkyApiAuthenticationError("Rejected"),
        VivintSkyApiMfaRequiredError("MFA required"),
    ],
)
async def test_setup_starts_reauth(
    hass: HomeAssistant, mock_api: MagicMock, error: Exception
) -> None:
    """Test authentication failures ask the user to reauthenticate."""
    mock_api.connect.side_effect = error
    entry = create_entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == SOURCE_REAUTH


@pytest.mark.parametrize(
    "error",
    [
        VivintSkyApiError("Unavailable"),
        ClientResponseError(MagicMock(), (), status=500),
        ClientConnectorError(MagicMock(), OSError("Connection failed")),
    ],
)
async def test_setup_retries_on_connection_error(
    hass: HomeAssistant, mock_api: MagicMock, error: Exception
) -> None:
    """Test connection failures retry the setup later."""
    mock_api.connect.side_effect = error
    entry = create_entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize(
    "error",
    [VivintSkyApiAuthenticationError("Rejected"), VivintSkyApiError("Unavailable")],
)
async def test_failed_setup_cleans_up(
    hass: HomeAssistant, mock_api: MagicMock, error: Exception
) -> None:
    """Test a failed setup leaves no session or update listener behind."""
    mock_api.connect.side_effect = error
    entry = create_entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.runtime_data.session.closed
    assert not entry.update_listeners


async def test_removes_stale_devices(hass: HomeAssistant, mock_api: MagicMock) -> None:
    """Test devices no longer on the account are removed on setup."""
    entry = create_entry(hass)
    device_registry = dr.async_get(hass)
    stale = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "1-999")}
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert device_registry.async_get(stale.id) is None
    assert dr.async_entries_for_config_entry(device_registry, entry.entry_id)


async def test_keeps_climate_service_thermostats(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test a climate service thermostat missing at setup is kept.

    The service may be down, and its device's automations would lose it.
    """
    entry = create_entry(hass)
    device_registry = dr.async_get(hass)
    thermostat = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{PANEL_ID}-urn:vivint:google:{PANEL_ID}:fake-device")},
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert device_registry.async_get(thermostat.id) is not None


async def test_only_devices_missing_from_the_account_can_be_removed(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test a device can be removed by hand once it's no longer on the account."""
    device_registry = dr.async_get(hass)
    known = device_registry.async_get_device_by_identifier(
        (DOMAIN, f"{PANEL_ID}-{LOCK_ID}"), init_integration.entry_id
    )
    missing = device_registry.async_get_or_create(
        config_entry_id=init_integration.entry_id,
        identifiers={(DOMAIN, f"{PANEL_ID}-urn:vivint:google:{PANEL_ID}:gone")},
    )
    assert known is not None

    assert not await async_remove_config_entry_device(hass, init_integration, known)
    assert await async_remove_config_entry_device(hass, init_integration, missing)


async def test_no_device_can_be_removed_without_a_loaded_account(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test a failed sign-in or an unload doesn't make every device removable."""
    connect = mock_api.connect.side_effect
    mock_api.connect.side_effect = VivintSkyApiAuthenticationError("Rejected")
    entry = create_entry(hass)
    device_registry = dr.async_get(hass)
    (panel,) = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    missing = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{PANEL_ID}-urn:vivint:google:{PANEL_ID}:gone")},
    )

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not await async_remove_config_entry_device(hass, entry, panel)
    assert not await async_remove_config_entry_device(hass, entry, missing)

    # once the account loads, only what it no longer has can be removed
    mock_api.connect.side_effect = connect
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert not await async_remove_config_entry_device(hass, entry, panel)
    assert await async_remove_config_entry_device(hass, entry, missing)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not await async_remove_config_entry_device(hass, entry, missing)


async def test_camera_motion_fires_event(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test camera motion is relayed to the event bus for device triggers."""
    events: list[Event] = []

    @callback
    def capture(event: Event) -> None:
        events.append(event)

    hass.bus.async_listen(EVENT_TYPE, capture)
    (system,) = init_integration.runtime_data.account.systems
    (camera,) = system.alarm_panels[0].get_devices([Camera])

    camera.emit(MOTION_DETECTED, {})
    await hass.async_block_till_done()

    (event,) = events
    device = dr.async_get(hass).async_get(event.data[ATTR_DEVICE_ID])
    assert device is not None
    assert device.name == camera.name


@pytest.mark.parametrize("minor_version", [1, 5])
async def test_migration_removes_the_rtsp_stream_option(
    hass: HomeAssistant, mock_api: MagicMock, minor_version: int
) -> None:
    """Test old entries move to the current version without the stream option.

    Every stream source is now tried in turn, so there's none to choose.
    """
    entry = create_entry(
        hass,
        minor_version=minor_version,
        options={CONF_RTSP_STREAM: "1", CONF_RTSP_URL_LOGGING: True},
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.minor_version == 7
    assert entry.options == {}


@pytest.mark.parametrize("minor_version", [1, 6])
async def test_migration_removes_the_rtsp_url_logging_option(
    hass: HomeAssistant, mock_api: MagicMock, minor_version: int
) -> None:
    """Test old entries move to the current version without the logging option.

    Stream URLs are now returned by the get_stream_urls action.
    """
    entry = create_entry(
        hass,
        minor_version=minor_version,
        options={CONF_DISARM_CODE: "1234", CONF_RTSP_URL_LOGGING: True},
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.minor_version == 7
    assert entry.options == {CONF_DISARM_CODE: "1234"}


async def test_future_version_fails_migration(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test entries from a newer version of the integration aren't set up."""
    entry = create_entry(hass, version=2)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_migration_removes_the_password(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test a saved password is removed and the refresh token is used to log in."""
    entry = create_entry(
        hass,
        minor_version=3,
        data={
            CONF_USERNAME: USERNAME,
            CONF_PASSWORD: PASSWORD,
            CONF_REFRESH_TOKEN: REFRESH_TOKEN,
        },
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.minor_version == 7
    assert entry.data == {CONF_USERNAME: USERNAME, CONF_REFRESH_TOKEN: REFRESH_TOKEN}
    mock_api.connect.assert_awaited_once_with(None)


def _register_camera(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    """Register the camera entity as an earlier version of the integration did."""
    return (
        er.async_get(hass)
        .async_get_or_create(
            "camera",
            DOMAIN,
            "1-70",
            config_entry=entry,
            suggested_object_id="doorbell",
            original_name="Doorbell",
        )
        .entity_id
    )


async def test_migration_keeps_hd_cameras(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test cameras that streamed in HD keep their entity, with SD added disabled."""
    entry = create_entry(hass, minor_version=4, options={CONF_HD_STREAM: True})
    entity_id = _register_camera(hass, entry)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    assert entry.minor_version == 7
    assert CONF_HD_STREAM not in entry.options
    assert registry.async_get_entity_id("camera", DOMAIN, "1-70") == entity_id
    sd = registry.async_get(registry.async_get_entity_id("camera", DOMAIN, "1-70-sd"))
    assert sd and sd.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(entity_id).name == "Doorbell"


async def test_migration_keeps_sd_cameras_on_sd(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test cameras that streamed in SD keep their entity id on the SD stream."""
    entry = create_entry(hass, minor_version=4, options={CONF_HD_STREAM: False})
    entity_id = _register_camera(hass, entry)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    assert entry.minor_version == 7
    assert CONF_HD_STREAM not in entry.options
    assert registry.async_get_entity_id("camera", DOMAIN, "1-70-sd") == entity_id
    hd = registry.async_get(registry.async_get_entity_id("camera", DOMAIN, "1-70"))
    assert hd
    assert hd.entity_id == "camera.doorbell_hd"
    assert hd.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hd.device_id == registry.async_get(entity_id).device_id
    assert hass.states.get(entity_id).name == "Doorbell SD"
    assert hass.states.get(hd.entity_id) is None


async def test_new_refresh_token_is_saved_without_reloading(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test a rotated token is saved right away and doesn't cause a reload."""
    with patch("custom_components.vivint.hub.Account", wraps=Account) as account_cls:
        entry = await setup_integration(hass)
    save_token = account_cls.call_args.kwargs["on_refresh_token_changed"]

    save_token("new-token")
    await hass.async_block_till_done()

    assert entry.data[CONF_REFRESH_TOKEN] == "new-token"
    assert entry.state is ConfigEntryState.LOADED
    mock_api.connect.assert_awaited_once()


async def test_new_options_reload(hass: HomeAssistant, mock_api: MagicMock) -> None:
    """Test changing the options reloads the integration."""
    entry = await setup_integration(hass)

    hass.config_entries.async_update_entry(entry, options={CONF_DISARM_CODE: "1234"})
    await hass.async_block_till_done()

    assert mock_api.connect.await_count == 2
    assert entry.state is ConfigEntryState.LOADED


async def test_rejected_token_during_an_update_starts_reauth(
    hass: HomeAssistant, mock_api: MagicMock, init_integration: MockConfigEntry
) -> None:
    """Test the user is asked to log in when a running session can't be renewed."""
    mock_api.get_authuser_data.side_effect = VivintSkyApiAuthenticationError("Rejected")

    await init_integration.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == "reauth"
    assert flow["step_id"] == "reauth_confirm"
