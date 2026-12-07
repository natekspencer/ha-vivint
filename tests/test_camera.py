"""Tests for the Vivint camera."""

from __future__ import annotations

import asyncio
import copy
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from vivintpy.devices.camera import Camera as VivintCamera

from custom_components.vivint.camera import VivintCameraEntity
from homeassistant.components.camera import DynamicStreamSettings
from homeassistant.components.camera.const import DATA_CAMERA_PREFS, DATA_COMPONENT
from homeassistant.components.stream import Stream
from homeassistant.const import STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import MockConfigEntry, setup_integration
from .conftest import CAMERA_ID

try:
    from pytest_homeassistant.common import async_fire_time_changed
except ImportError:  # Home Assistant < 2026.11
    from pytest_homeassistant_custom_component.common import async_fire_time_changed


async def _setup_camera(
    hass: HomeAssistant,
) -> tuple[MockConfigEntry, VivintCameraEntity, VivintCamera]:
    """Set up the camera platform and return the entry, entity and device."""
    entry = await setup_integration(hass, [Platform.CAMERA])
    entity_id = er.async_get(hass).async_get_entity_id(
        Platform.CAMERA, "vivint", "1-70"
    )
    assert entity_id
    camera = hass.data[DATA_COMPONENT].get_entity(entity_id)
    assert isinstance(camera, VivintCameraEntity)
    return entry, camera, camera.device


def _mock_stream(preload: bool) -> MagicMock:
    """Return a mock stream that records the preload setting when stopped."""
    stream = MagicMock(spec=Stream)
    stream.dynamic_stream_settings = DynamicStreamSettings(preload_stream=preload)
    stream.preload_when_stopped = []

    async def stop() -> None:
        stream.preload_when_stopped.append(
            stream.dynamic_stream_settings.preload_stream
        )

    stream.stop.side_effect = stop
    return stream


async def test_unload_stops_preloaded_stream(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test unloading stops the camera's stream, even when it is preloaded."""
    entry, camera, _ = await _setup_camera(hass)
    camera.stream = stream = _mock_stream(preload=True)
    shared_settings = stream.dynamic_stream_settings

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert stream.preload_when_stopped == [False]
    assert camera.stream is None
    # The shared settings keep the user's preference for the next entity
    assert shared_settings.preload_stream is True


GET_IMAGE = "custom_components.vivint.camera.async_get_image"


def _poll_camera_online(mock_api: MagicMock, online: bool) -> None:
    """Make Vivint's polled data report the camera online or offline."""
    system = mock_api.get_system_data.side_effect(None)
    devices = system["system"]["par"][0]["d"]
    next(d for d in devices if d["_id"] == CAMERA_ID)["ol"] = online
    mock_api.get_system_data.side_effect = lambda _: copy.deepcopy(system)


async def _go_offline(hass: HomeAssistant, device: VivintCamera) -> None:
    """Report the camera offline and wait for its stream to be checked."""
    device.handle_pubnub_message({"ol": False})
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_offline_camera_is_unavailable_without_a_stream(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test an offline camera whose stream fails is unavailable without a stream."""
    _, camera, device = await _setup_camera(hass)
    assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE
    camera.stream = stream = _mock_stream(preload=False)

    with patch(GET_IMAGE, return_value=None) as get_image:
        await _go_offline(hass, device)
    get_image.assert_awaited_once()

    assert hass.states.get(camera.entity_id).state == STATE_UNAVAILABLE
    assert stream.preload_when_stopped == [False]
    assert camera.stream is None
    assert await camera.stream_source() is None
    assert await camera.async_create_stream() is None
    with patch(GET_IMAGE) as get_image:
        assert await camera.async_camera_image() is None
    get_image.assert_not_called()


async def test_offline_camera_with_a_working_stream_stays_available(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test a camera reported offline stays available if its stream plays."""
    _, camera, device = await _setup_camera(hass)
    camera.stream = stream = _mock_stream(preload=False)

    with patch(GET_IMAGE, return_value=b"frame"):
        await _go_offline(hass, device)
        assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE
        assert camera.stream is stream
        assert await camera.stream_source()
        assert await camera.async_camera_image() == b"frame"
    stream.stop.assert_not_called()


@pytest.mark.parametrize(
    ("image", "available"),
    [(b"frame", True), (None, False), (OSError("ffmpeg failed"), False)],
)
async def test_camera_offline_at_startup_is_checked(
    hass: HomeAssistant,
    mock_api: MagicMock,
    image: bytes | Exception | None,
    available: bool,
) -> None:
    """Test a camera reported offline at startup is available only if it plays."""
    _poll_camera_online(mock_api, False)

    with patch(GET_IMAGE, side_effect=[image]) as get_image:
        _, camera, _ = await _setup_camera(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    get_image.assert_awaited_once()
    state = hass.states.get(camera.entity_id).state
    assert (state != STATE_UNAVAILABLE) is available


class _Clock:
    """Move time forward and run whatever timers were due."""

    def __init__(self, hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
        self.hass = hass
        self.freezer = freezer

    async def advance(self, delta: timedelta) -> None:
        """Move time forward and run whatever was due."""
        self.freezer.tick(delta)
        async_fire_time_changed(self.hass)
        await self.hass.async_block_till_done(wait_background_tasks=True)


async def test_offline_camera_stream_retried_with_backoff(
    hass: HomeAssistant, mock_api: MagicMock, freezer: FrozenDateTimeFactory
) -> None:
    """Test an offline camera's stream is retried from 5 minutes up to daily."""
    _, camera, device = await _setup_camera(hass)
    _poll_camera_online(mock_api, False)
    clock = _Clock(hass, freezer)
    minutes = [5, 10, 20, 40, 80, 160, 320, 640, 1280, 1440, 1440]

    with patch(GET_IMAGE, return_value=None) as get_image:
        await _go_offline(hass, device)
        for delay in minutes:
            get_image.reset_mock()
            await clock.advance(timedelta(minutes=delay - 1))
            get_image.assert_not_called()
            await clock.advance(timedelta(minutes=1))
            get_image.assert_awaited_once()

    assert hass.states.get(camera.entity_id).state == STATE_UNAVAILABLE

    # Once the stream plays the camera is available and the retries stop
    with patch(GET_IMAGE, return_value=b"frame") as get_image:
        await clock.advance(timedelta(days=1))
        get_image.assert_awaited_once()
        assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE
        await clock.advance(timedelta(days=2))
        get_image.assert_awaited_once()


async def test_offline_retry_cancelled_and_reset_when_back_online(
    hass: HomeAssistant, mock_api: MagicMock, freezer: FrozenDateTimeFactory
) -> None:
    """Test coming back online cancels the retry and resets its backoff."""
    _, _, device = await _setup_camera(hass)
    _poll_camera_online(mock_api, False)
    clock = _Clock(hass, freezer)

    with patch(GET_IMAGE, return_value=None) as get_image:
        await _go_offline(hass, device)
        await clock.advance(timedelta(minutes=5))
        assert get_image.await_count == 2  # The next try is in 10 minutes

        _poll_camera_online(mock_api, True)
        device.handle_pubnub_message({"ol": True})
        await hass.async_block_till_done(wait_background_tasks=True)
        await clock.advance(timedelta(days=2))
        assert get_image.await_count == 2

        # Going offline again starts the backoff over at 5 minutes
        _poll_camera_online(mock_api, False)
        await _go_offline(hass, device)
        assert get_image.await_count == 3
        await clock.advance(timedelta(minutes=5))
        assert get_image.await_count == 4


async def test_offline_retry_cancelled_on_unload(
    hass: HomeAssistant, mock_api: MagicMock, freezer: FrozenDateTimeFactory
) -> None:
    """Test unloading cancels the next try of an offline camera's stream."""
    entry, _, device = await _setup_camera(hass)
    clock = _Clock(hass, freezer)

    with patch(GET_IMAGE, return_value=None) as get_image:
        await _go_offline(hass, device)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await clock.advance(timedelta(days=2))
    get_image.assert_awaited_once()


async def test_stale_offline_check_is_discarded(
    hass: HomeAssistant, mock_api: MagicMock, freezer: FrozenDateTimeFactory
) -> None:
    """Test a check from an earlier offline report can't override a newer one."""
    _, camera, device = await _setup_camera(hass)
    _poll_camera_online(mock_api, False)
    clock = _Clock(hass, freezer)
    release_first_check = asyncio.Event()
    results: list[bytes | None] = [b"frame"]

    async def get_image(**_: object) -> bytes | None:
        if not release_first_check.is_set():
            await release_first_check.wait()
            return None
        return results.pop(0) if results else None

    with patch(GET_IMAGE, side_effect=get_image) as get_image_mock:
        # The first check hangs while the camera flaps online and offline again
        device.handle_pubnub_message({"ol": False})
        await hass.async_block_till_done()
        device.handle_pubnub_message({"ol": True})
        release_first_check.set()
        device.handle_pubnub_message({"ol": False})
        await hass.async_block_till_done(wait_background_tasks=True)

        # The second check found a frame, and the first one's failure is ignored
        assert get_image_mock.await_count == 2
        assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE
        await clock.advance(timedelta(days=2))
        assert get_image_mock.await_count == 2


@pytest.mark.parametrize("image", [b"frame", None])
async def test_offline_check_discarded_after_entity_removal(
    hass: HomeAssistant,
    mock_api: MagicMock,
    freezer: FrozenDateTimeFactory,
    image: bytes | None,
) -> None:
    """Test a check still running when the entity is removed has no effect."""
    _, camera, device = await _setup_camera(hass)
    await hass.data[DATA_CAMERA_PREFS].async_update(
        camera.entity_id, preload_stream=True
    )
    _poll_camera_online(mock_api, False)
    clock = _Clock(hass, freezer)
    release_check = asyncio.Event()

    async def get_image(**_: object) -> bytes | None:
        await release_check.wait()
        return image

    with (
        patch(GET_IMAGE, side_effect=get_image) as get_image_mock,
        patch.object(camera, "async_create_stream", AsyncMock()) as create_stream,
    ):
        device.handle_pubnub_message({"ol": False})
        await hass.async_block_till_done()
        er.async_get(hass).async_remove(camera.entity_id)
        await hass.async_block_till_done()
        release_check.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        await clock.advance(timedelta(days=2))

    get_image_mock.assert_awaited_once()
    create_stream.assert_not_called()


async def test_preload_start_discarded_when_offline_during_creation(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test a stream created as the camera goes offline is stopped, not started."""
    _, camera, device = await _setup_camera(hass)
    await hass.data[DATA_CAMERA_PREFS].async_update(
        camera.entity_id, preload_stream=True
    )
    _poll_camera_online(mock_api, False)
    with patch(GET_IMAGE, return_value=None):
        await _go_offline(hass, device)

    release_creation = asyncio.Event()
    new_stream = _mock_stream(preload=True)
    new_stream.start = AsyncMock()

    async def create_stream() -> MagicMock:
        await release_creation.wait()
        camera.stream = new_stream
        return new_stream

    with (
        patch(GET_IMAGE, return_value=None),
        patch.object(camera, "async_create_stream", side_effect=create_stream),
    ):
        _poll_camera_online(mock_api, True)
        device.handle_pubnub_message({"ol": True})
        await hass.async_block_till_done()
        _poll_camera_online(mock_api, False)
        device.handle_pubnub_message({"ol": False})
        release_creation.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    new_stream.start.assert_not_called()
    assert new_stream.preload_when_stopped == [False]
    assert camera.stream is None


async def test_preloaded_stream_restarts_when_back_online(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test a preloaded stream stops while offline and restarts once back."""
    _, camera, device = await _setup_camera(hass)
    await hass.data[DATA_CAMERA_PREFS].async_update(
        camera.entity_id, preload_stream=True
    )
    camera.stream = stream = _mock_stream(preload=True)

    with patch(GET_IMAGE, return_value=None):
        await _go_offline(hass, device)
    assert stream.preload_when_stopped == [False]

    new_stream = _mock_stream(preload=True)
    new_stream.start = AsyncMock()
    with patch.object(
        camera, "async_create_stream", AsyncMock(return_value=new_stream)
    ):
        device.handle_pubnub_message({"ol": True})
        await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE
    new_stream.add_provider.assert_called_once_with("hls")
    new_stream.start.assert_awaited_once()


async def test_stream_not_restarted_when_back_online_without_preload(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test coming back online leaves the stream for the frontend to open."""
    _, camera, device = await _setup_camera(hass)

    with patch(GET_IMAGE, return_value=None):
        await _go_offline(hass, device)
    with patch.object(camera, "async_create_stream", AsyncMock()) as create:
        device.handle_pubnub_message({"ol": True})
        await hass.async_block_till_done(wait_background_tasks=True)

    create.assert_not_called()


async def test_hd_and_sd_entities(hass: HomeAssistant, mock_api: MagicMock) -> None:
    """Test each camera has an HD entity and an SD entity that's disabled."""
    entry = await setup_integration(hass, [Platform.CAMERA])
    registry = er.async_get(hass)

    hd = registry.async_get(
        registry.async_get_entity_id(Platform.CAMERA, "vivint", "1-70")
    )
    sd = registry.async_get(
        registry.async_get_entity_id(Platform.CAMERA, "vivint", "1-70-sd")
    )
    assert hd and sd
    assert hd.entity_id == "camera.doorbell"
    assert hd.disabled_by is None
    assert sd.entity_id == "camera.doorbell_sd"
    assert sd.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get("camera.doorbell_sd") is None

    registry.async_update_entity(sd.entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get("camera.doorbell").name == "Doorbell"
    assert hass.states.get("camera.doorbell_sd").name == "Doorbell SD"
    cameras = {
        entity_id: hass.data[DATA_COMPONENT].get_entity(entity_id)
        for entity_id in ("camera.doorbell", "camera.doorbell_sd")
    }
    hd_source = await cameras["camera.doorbell"].stream_source()
    sd_source = await cameras["camera.doorbell_sd"].stream_source()
    assert hd_source and hd_source.endswith("/Video-70")
    assert sd_source and sd_source.endswith("/Video-70_SD")
