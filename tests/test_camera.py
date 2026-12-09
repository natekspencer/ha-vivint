"""Tests for the Vivint camera."""

from __future__ import annotations

import asyncio
import copy
from datetime import timedelta
import shlex
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockUser, async_fire_time_changed
from vivintpy.devices.camera import Camera as VivintCamera
from vivintpy.exceptions import VivintSkyApiError

from custom_components.vivint.camera import VivintCameraEntity
from custom_components.vivint.const import DOMAIN
from homeassistant.components.camera import DynamicStreamSettings
from homeassistant.components.camera.const import DATA_CAMERA_PREFS, DATA_COMPONENT
from homeassistant.components.select import (
    ATTR_OPTION,
    ATTR_OPTIONS,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.components.stream import Stream
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE, Platform
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity import EntityCategory

from . import MockConfigEntry, setup_integration
from .conftest import CAMERA_ID


async def _setup_camera(
    hass: HomeAssistant,
    mock_api: MagicMock,
    internal: bool = False,
    platforms: list[Platform] | None = None,
    preferred: str | None = None,
) -> tuple[MockConfigEntry, VivintCameraEntity, VivintCamera]:
    """Set up the camera platform and return the entry, entity and device.

    The test camera has no direct stream. Without its internal one it has only
    the external one, so only the tests of falling back see more than one source.
    """
    if not internal:
        system = mock_api.get_system_data.side_effect(None)
        devices = system["system"]["par"][0]["d"]
        camera = next(d for d in devices if d["_id"] == CAMERA_ID)
        del camera["ciu"], camera["cius"]
        mock_api.get_system_data.side_effect = lambda _: copy.deepcopy(system)
    if preferred:
        _save_preferred_source(hass, preferred)
    entry = await setup_integration(hass, platforms or [Platform.CAMERA])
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
    stream.source = None  # Set on Stream instances, so not in the spec
    stream.update_source.side_effect = lambda url: setattr(stream, "source", url)
    stream.dynamic_stream_settings = DynamicStreamSettings(preload_stream=preload)
    stream.preload_when_stopped = []

    async def stop() -> None:
        stream.preload_when_stopped.append(
            stream.dynamic_stream_settings.preload_stream
        )

    stream.stop.side_effect = stop
    return stream


async def _open_stream(camera: VivintCameraEntity) -> MagicMock:
    """Open a mock stream from the camera's current source."""
    source = await camera.stream_source()
    camera.stream = stream = _mock_stream(preload=False)
    stream.source = source
    return stream


async def test_unload_stops_preloaded_stream(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test unloading stops the camera's stream, even when it is preloaded."""
    entry, camera, _ = await _setup_camera(hass, mock_api)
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
    _, camera, device = await _setup_camera(hass, mock_api)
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
    _, camera, device = await _setup_camera(hass, mock_api)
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
        _, camera, _ = await _setup_camera(hass, mock_api)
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
    _, camera, device = await _setup_camera(hass, mock_api)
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
    _, _, device = await _setup_camera(hass, mock_api)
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
    entry, _, device = await _setup_camera(hass, mock_api)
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
    _, camera, device = await _setup_camera(hass, mock_api)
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
    _, camera, device = await _setup_camera(hass, mock_api)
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
    _, camera, device = await _setup_camera(hass, mock_api)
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
    _, camera, device = await _setup_camera(hass, mock_api)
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
    _, camera, device = await _setup_camera(hass, mock_api)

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


# Where the test camera's internal and external streams are
PANEL_STREAM = "192.168.1.2:8554"
PANEL_URL = f"rtsp://{PANEL_STREAM}/Video-70"
EXTERNAL_STREAM = "v.vivint.example"


def _frames_from(*playing: str):
    """Return a fake frame reader that only reads from the given streams."""

    async def get_image(hass: HomeAssistant, input_source: str, **_) -> bytes | None:
        return b"frame" if any(s in input_source for s in playing) else None

    return get_image


async def test_falls_back_to_a_source_that_plays(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the stream uses the next source when the first doesn't play."""
    mock_camera_frames.side_effect = _frames_from(EXTERNAL_STREAM)

    _, camera, _ = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert EXTERNAL_STREAM in await camera.stream_source()
    assert "using the external source" in caplog.text
    assert await camera.async_camera_image() == b"frame"


async def test_keeps_the_first_source_when_none_plays(
    hass: HomeAssistant, mock_api: MagicMock, mock_camera_frames: MagicMock
) -> None:
    """Test the first source is kept when no source plays."""
    _, camera, _ = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert mock_camera_frames.await_count == 2
    assert PANEL_STREAM in await camera.stream_source()


async def test_stream_moves_back_to_the_first_source(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a fallback that stops playing moves back to the first source."""
    mock_camera_frames.side_effect = _frames_from(EXTERNAL_STREAM)
    _, camera, _ = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    stream.available = False
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM)

    freezer.tick(timedelta(seconds=60))
    camera._handle_stream_update()
    await hass.async_block_till_done(wait_background_tasks=True)

    stream.update_source.assert_called_once()
    assert PANEL_STREAM in stream.update_source.call_args.args[0]
    assert "streams from the internal source again" in caplog.text


@pytest.mark.parametrize(
    ("internal", "playing", "source"),
    [
        (False, (), "external"),
        (True, (), "internal"),
        (True, (PANEL_STREAM,), "internal"),
        (True, (EXTERNAL_STREAM,), "external"),
    ],
)
async def test_stream_source_attribute(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    internal: bool,
    playing: tuple[str, ...],
    source: str,
) -> None:
    """Test the camera says which source its stream is opened from."""
    mock_camera_frames.side_effect = _frames_from(*playing)
    _, camera, _ = await _setup_camera(hass, mock_api, internal=internal)
    await hass.async_block_till_done(wait_background_tasks=True)

    state = hass.states.get(camera.entity_id)
    assert state.attributes["stream_source"] == source


async def test_stream_that_stops_playing_moves_to_a_source_that_plays(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a stream that stops playing is moved, at most once a minute."""
    _, camera, _ = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    stream.available = False
    mock_camera_frames.side_effect = _frames_from(EXTERNAL_STREAM)

    # The sources were just checked when the camera was added
    camera._handle_stream_update()
    await hass.async_block_till_done(wait_background_tasks=True)
    stream.update_source.assert_not_called()

    freezer.tick(timedelta(seconds=60))
    camera._handle_stream_update()
    await hass.async_block_till_done(wait_background_tasks=True)

    stream.update_source.assert_called_once()
    assert EXTERNAL_STREAM in stream.update_source.call_args.args[0]


async def test_failed_snapshot_checks_the_sources(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a snapshot that can't be read checks the sources, at most once a minute."""
    _, camera, _ = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    freezer.tick(timedelta(seconds=60))
    mock_camera_frames.reset_mock()

    assert await camera.async_camera_image() is None
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_camera_frames.await_count == 3  # the snapshot, then both sources

    assert await camera.async_camera_image() is None
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_camera_frames.await_count == 4


async def test_frames_are_read_over_tcp(
    hass: HomeAssistant, mock_api: MagicMock, mock_camera_frames: MagicMock
) -> None:
    """Test frames are read over TCP, since UDP doesn't get through NAT."""
    mock_camera_frames.return_value = b"frame"
    _, camera, _ = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    await camera.async_camera_image()

    sources = [c.kwargs["input_source"] for c in mock_camera_frames.await_args_list]
    assert len(sources) == 2  # the source check, then the snapshot
    for source in sources:
        assert shlex.split(source)[:3] == ["-rtsp_transport", "tcp", "-i"]
    assert shlex.split(sources[-1])[3] == await camera.stream_source()


async def test_only_source_is_not_checked(
    hass: HomeAssistant, mock_api: MagicMock, mock_camera_frames: MagicMock
) -> None:
    """Test a camera with only one source doesn't read frames to choose one."""
    await _setup_camera(hass, mock_api)
    await hass.async_block_till_done(wait_background_tasks=True)

    mock_camera_frames.assert_not_called()


async def test_offline_check_retried_after_a_failed_lookup(
    hass: HomeAssistant, mock_api: MagicMock, freezer: FrozenDateTimeFactory
) -> None:
    """Test an offline camera is checked again if its URLs can't be looked up."""
    _poll_camera_online(mock_api, False)
    credentials = {"n": "panel", "pswd": "secret"}
    mock_api.get_panel_credentials.side_effect = [RuntimeError("boom"), credentials]

    with patch(GET_IMAGE, return_value=b"frame") as get_image:
        _, camera, _ = await _setup_camera(hass, mock_api)
        clock = _Clock(hass, freezer)
        await hass.async_block_till_done(wait_background_tasks=True)
        get_image.assert_not_awaited()
        assert hass.states.get(camera.entity_id).state == STATE_UNAVAILABLE

        await clock.advance(timedelta(minutes=5))

    get_image.assert_awaited_once()
    assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE


async def test_forced_check_during_a_check_runs_after_it(
    hass: HomeAssistant, mock_api: MagicMock, mock_camera_frames: MagicMock
) -> None:
    """Test a forced check asked for during another check isn't dropped.

    The running check can be stale when it ends, as when the camera goes offline
    and back online meanwhile.
    """
    release = asyncio.Event()

    async def get_image(hass: HomeAssistant, input_source: str, **_) -> None:
        await release.wait()

    mock_camera_frames.side_effect = get_image
    _, camera, _ = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done()
    assert mock_camera_frames.await_count == 1  # The check at startup waits

    await camera._async_check_source(force=True)
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert mock_camera_frames.await_count == 4  # Both sources, twice


async def test_open_stream_moves_when_its_source_is_gone(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test an open stream moves to the first source left when its own is gone."""
    _, camera, device = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    assert PANEL_STREAM in stream.source

    device.data["ciu"] = []
    url = await camera.stream_source()

    assert EXTERNAL_STREAM in url
    stream.update_source.assert_called_once_with(url)
    assert hass.states.get(camera.entity_id).attributes["stream_source"] == "external"


async def test_open_stream_moves_when_its_url_changes(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test an open stream moves when its source's URL changes."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM)
    _, camera, device = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    stream.available = False

    # The panel moved to another address
    device.data["ciu"] = ["rtsp://192.168.1.9:8554/Video-70"]
    mock_camera_frames.side_effect = _frames_from("192.168.1.9:8554")
    freezer.tick(timedelta(seconds=60))
    camera._handle_stream_update()
    await hass.async_block_till_done(wait_background_tasks=True)

    stream.update_source.assert_called_once()
    assert "192.168.1.9:8554" in stream.update_source.call_args.args[0]
    assert hass.states.get(camera.entity_id).attributes["stream_source"] == "internal"


async def test_open_stream_moves_when_its_only_source_url_changes(
    hass: HomeAssistant, mock_api: MagicMock, freezer: FrozenDateTimeFactory
) -> None:
    """Test an open stream moves when the URL of a camera's only source changes."""
    _, camera, device = await _setup_camera(hass, mock_api)
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    stream.available = False

    device.data["ceu"] = ["rtsp://v2.vivint.example:5544/1/Video-70"]
    freezer.tick(timedelta(seconds=60))
    camera._handle_stream_update()
    await hass.async_block_till_done(wait_background_tasks=True)

    stream.update_source.assert_called_once()
    assert "v2.vivint.example" in stream.update_source.call_args.args[0]


async def test_failed_lookups_are_rate_limited(
    hass: HomeAssistant, mock_api: MagicMock, freezer: FrozenDateTimeFactory
) -> None:
    """Test a stream that stops playing doesn't look up its URLs on every retry."""
    _, camera, device = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    stream.available = False

    freezer.tick(timedelta(seconds=60))
    with patch.object(
        device.alarm_panel, "get_panel_credentials", side_effect=RuntimeError("boom")
    ) as lookup:
        for _ in range(3):
            camera._handle_stream_update()
            await hass.async_block_till_done(wait_background_tasks=True)

    lookup.assert_awaited_once()


async def test_fallback_rechecks_earlier_sources_hourly(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a fallback that plays moves back once an earlier source plays again.

    As when Home Assistant starts before the panel can be reached.
    """
    mock_camera_frames.side_effect = _frames_from(EXTERNAL_STREAM)
    clock = _Clock(hass, freezer)
    _, camera, _ = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    assert EXTERNAL_STREAM in stream.source

    # The panel still can't be reached an hour later
    await clock.advance(timedelta(hours=1))
    stream.update_source.assert_not_called()

    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM)
    await clock.advance(timedelta(hours=1))
    stream.update_source.assert_called_once()
    assert PANEL_STREAM in stream.source

    # Back on its first source, it isn't checked again
    checks = mock_camera_frames.await_count
    await clock.advance(timedelta(hours=1))
    assert mock_camera_frames.await_count == checks


async def test_first_source_is_not_rechecked(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a camera streaming from its first source isn't checked hourly."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM)
    clock = _Clock(hass, freezer)
    await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    checks = mock_camera_frames.await_count

    await clock.advance(timedelta(hours=1))

    assert mock_camera_frames.await_count == checks


async def test_added_earlier_source_is_rechecked_hourly(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a source that becomes a fallback when an earlier one is added."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM)
    clock = _Clock(hass, freezer)
    _, camera, device = await _setup_camera(hass, mock_api)
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    assert EXTERNAL_STREAM in stream.source

    # The panel's stream is added, and stays when the system is next refreshed
    system = mock_api.get_system_data.side_effect(None)
    devices = system["system"]["par"][0]["d"]
    next(d for d in devices if d["_id"] == CAMERA_ID)["ciu"] = [PANEL_URL]
    mock_api.get_system_data.side_effect = lambda _: copy.deepcopy(system)
    device.data["ciu"] = [PANEL_URL]
    assert EXTERNAL_STREAM in await camera.stream_source()
    await clock.advance(timedelta(hours=1))

    assert PANEL_STREAM in stream.source
    assert hass.states.get(camera.entity_id).attributes["stream_source"] == "internal"


async def _get_stream_urls(hass: HomeAssistant, entity_id: str, user: MockUser) -> dict:
    """Call the get_stream_urls action as a user and return its response."""
    return await hass.services.async_call(
        DOMAIN,
        "get_stream_urls",
        {"entity_id": entity_id},
        blocking=True,
        return_response=True,
        context=Context(user_id=user.id),
    )


async def test_get_stream_urls(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    hass_admin_user: MockUser,
) -> None:
    """Test the action returns the URL of each source and the one in use."""
    mock_camera_frames.side_effect = _frames_from(EXTERNAL_STREAM)
    _, camera, _ = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)

    response = await _get_stream_urls(hass, camera.entity_id, hass_admin_user)

    assert response["stream_source"] == "external"
    urls = response["urls"]
    assert urls["direct"] is None  # The test camera has no direct stream
    assert urls["internal"].endswith(f"@{PANEL_STREAM}/Video-70")
    assert urls["external"].endswith(f"@{EXTERNAL_STREAM}:5544/1/Video-70")


async def test_get_stream_urls_of_the_sd_camera(
    hass: HomeAssistant, mock_api: MagicMock, hass_admin_user: MockUser
) -> None:
    """Test the SD camera entity gives the SD stream's URLs, once enabled."""
    entry, _, _ = await _setup_camera(hass, mock_api, internal=True)
    registry = er.async_get(hass)
    sd_entity_id = registry.async_get_entity_id("camera", DOMAIN, "1-70-sd")
    assert sd_entity_id

    with pytest.raises(ServiceValidationError, match="is disabled"):
        await _get_stream_urls(hass, sd_entity_id, hass_admin_user)

    registry.async_update_entity(sd_entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    response = await _get_stream_urls(hass, sd_entity_id, hass_admin_user)

    assert response["urls"]["internal"].endswith(f"@{PANEL_STREAM}/Video-70_SD")


async def test_get_stream_urls_is_for_admins_only(
    hass: HomeAssistant, mock_api: MagicMock, hass_read_only_user: MockUser
) -> None:
    """Test users who aren't admins can't get the URLs, which hold credentials."""
    _, camera, _ = await _setup_camera(hass, mock_api)

    with pytest.raises(Unauthorized):
        await _get_stream_urls(hass, camera.entity_id, hass_read_only_user)


@pytest.mark.parametrize(
    ("error", "message"),
    [(VivintSkyApiError("boom"), "boom"), (TimeoutError(), "TimeoutError")],
)
async def test_get_stream_urls_when_the_lookup_fails(
    hass: HomeAssistant,
    mock_api: MagicMock,
    hass_admin_user: MockUser,
    error: Exception,
    message: str,
) -> None:
    """Test an error is raised if the URLs can't be looked up."""
    _, camera, device = await _setup_camera(hass, mock_api)
    await hass.async_block_till_done(wait_background_tasks=True)

    with (
        patch.object(
            device.alarm_panel,
            "get_panel_credentials",
            side_effect=error,
        ),
        pytest.raises(HomeAssistantError, match=f"could not be looked up: {message}"),
    ):
        await _get_stream_urls(hass, camera.entity_id, hass_admin_user)


async def test_get_stream_urls_names_a_listed_source(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    hass_admin_user: MockUser,
) -> None:
    """Test the source in use is one with a URL, even if its own is gone."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM)
    _, camera, device = await _setup_camera(hass, mock_api, internal=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    device.data["ciu"] = []

    response = await _get_stream_urls(hass, camera.entity_id, hass_admin_user)

    assert response["urls"]["internal"] is None
    assert response["stream_source"] == "external"


async def test_get_stream_urls_of_a_camera_that_is_not_loaded(
    hass: HomeAssistant, mock_api: MagicMock, hass_admin_user: MockUser
) -> None:
    """Test an enabled camera the panel no longer reports isn't called disabled."""
    entry, _, _ = await _setup_camera(hass, mock_api)
    entity_id = (
        er.async_get(hass)
        .async_get_or_create("camera", DOMAIN, "1-99", config_entry=entry)
        .entity_id
    )

    with pytest.raises(ServiceValidationError, match="is not loaded"):
        await _get_stream_urls(hass, entity_id, hass_admin_user)


PREFERRED_SOURCE_UNIQUE_ID = "1-70-preferred_stream_source"


def _save_preferred_source(hass: HomeAssistant, source: str) -> None:
    """Save the test camera's preferred source, as its select does."""
    registry = er.async_get(hass)
    select = registry.async_get_or_create(
        Platform.SELECT, DOMAIN, PREFERRED_SOURCE_UNIQUE_ID
    )
    registry.async_update_entity_options(
        select.entity_id, DOMAIN, {"preferred_stream_source": source}
    )


def _camera_entity_id(hass: HomeAssistant) -> str:
    """Return the entity id of the test camera's HD entity."""
    entity_id = er.async_get(hass).async_get_entity_id(Platform.CAMERA, DOMAIN, "1-70")
    assert entity_id
    return entity_id


def _preferred_source_select(hass: HomeAssistant) -> str:
    """Return the entity id of the test camera's preferred source select."""
    entity_id = er.async_get(hass).async_get_entity_id(
        Platform.SELECT, DOMAIN, PREFERRED_SOURCE_UNIQUE_ID
    )
    assert entity_id
    return entity_id


async def _select_source(hass: HomeAssistant, option: str) -> None:
    """Choose the test camera's preferred source, without waiting for its check."""
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: _preferred_source_select(hass), ATTR_OPTION: option},
        blocking=True,
    )


async def _prefer_source(hass: HomeAssistant, option: str) -> None:
    """Choose the test camera's preferred source, and wait for its check."""
    await _select_source(hass, option)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_preferred_source_select(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test each camera has a select of its preferred source, auto by default."""
    await _setup_camera(hass, mock_api, platforms=[Platform.CAMERA, Platform.SELECT])

    state = hass.states.get(_preferred_source_select(hass))
    assert state.state == "auto"
    # Preferring direct would be the same as auto, as direct is tried first
    assert state.attributes[ATTR_OPTIONS] == ["auto", "internal", "external"]
    entry = er.async_get(hass).async_get(_preferred_source_select(hass))
    assert entry.entity_category is EntityCategory.CONFIG


async def test_preferred_source_is_tried_first(
    hass: HomeAssistant, mock_api: MagicMock, mock_camera_frames: MagicMock
) -> None:
    """Test a camera streams from its saved preferred source when it plays."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)

    _, camera, _ = await _setup_camera(
        hass,
        mock_api,
        internal=True,
        platforms=[Platform.CAMERA, Platform.SELECT],
        preferred="external",
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert EXTERNAL_STREAM in await camera.stream_source()
    assert hass.states.get(camera.entity_id).attributes["stream_source"] == "external"
    assert hass.states.get(_preferred_source_select(hass)).state == "external"


async def test_choosing_a_preferred_source_moves_the_stream(
    hass: HomeAssistant, mock_api: MagicMock, mock_camera_frames: MagicMock
) -> None:
    """Test choosing a preferred source moves the stream without a reload."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)
    entry, camera, _ = await _setup_camera(
        hass, mock_api, internal=True, platforms=[Platform.CAMERA, Platform.SELECT]
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    assert PANEL_STREAM in stream.source

    await _prefer_source(hass, "external")

    assert EXTERNAL_STREAM in stream.source
    assert hass.states.get(_preferred_source_select(hass)).state == "external"
    assert entry.options == {}
    mock_api.connect.assert_awaited_once()  # Not reloaded

    await _prefer_source(hass, "auto")

    assert PANEL_STREAM in stream.source
    assert hass.states.get(_preferred_source_select(hass)).state == "auto"


async def test_preferred_source_is_kept_after_a_reload(
    hass: HomeAssistant, mock_api: MagicMock, mock_camera_frames: MagicMock
) -> None:
    """Test a chosen preferred source is used again after a reload."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)
    entry, _, _ = await _setup_camera(
        hass, mock_api, internal=True, platforms=[Platform.CAMERA, Platform.SELECT]
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    await _prefer_source(hass, "external")

    with patch(
        "custom_components.vivint.PLATFORMS", [Platform.CAMERA, Platform.SELECT]
    ):
        assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    state = hass.states.get(_camera_entity_id(hass))
    assert state.attributes["stream_source"] == "external"
    assert hass.states.get(_preferred_source_select(hass)).state == "external"


async def test_removed_camera_takes_its_preferred_source(
    hass: HomeAssistant, mock_api: MagicMock
) -> None:
    """Test removing a camera's device removes its preferred source with it."""
    _save_preferred_source(hass, "external")
    entry, _, _ = await _setup_camera(
        hass, mock_api, platforms=[Platform.CAMERA, Platform.SELECT]
    )
    registry = er.async_get(hass)
    device_id = registry.async_get(_preferred_source_select(hass)).device_id

    dr.async_get(hass).async_remove_device(device_id)
    await hass.async_block_till_done()

    assert not registry.async_get_entity_id(
        Platform.SELECT, DOMAIN, PREFERRED_SOURCE_UNIQUE_ID
    )
    assert entry.options == {}


async def test_preferred_source_that_does_not_play_is_rechecked_hourly(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a camera falls back from its preferred source until that plays."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM)
    clock = _Clock(hass, freezer)
    _, camera, _ = await _setup_camera(
        hass, mock_api, internal=True, preferred="external"
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    assert PANEL_STREAM in stream.source

    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)
    await clock.advance(timedelta(hours=1))

    assert EXTERNAL_STREAM in stream.source


@pytest.mark.parametrize(
    ("internal", "saved", "stream"),
    [
        # The camera has no internal source
        (False, "internal", EXTERNAL_STREAM),
        # Direct is tried first anyway, so it's not a choice
        (True, "direct", PANEL_STREAM),
        (True, "unknown", PANEL_STREAM),
    ],
)
async def test_preferred_source_that_cannot_be_used_is_ignored(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    internal: bool,
    saved: str,
    stream: str,
) -> None:
    """Test a preferred source the camera lacks, or that isn't a choice, is ignored."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)

    _, camera, _ = await _setup_camera(
        hass,
        mock_api,
        internal=internal,
        platforms=[Platform.CAMERA, Platform.SELECT],
        preferred=saved,
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    assert stream in await camera.stream_source()
    expected = "internal" if saved == "internal" else "auto"
    assert hass.states.get(_preferred_source_select(hass)).state == expected


async def test_preferred_source_moves_the_stream_of_a_camera_reported_offline(
    hass: HomeAssistant, mock_api: MagicMock, mock_camera_frames: MagicMock
) -> None:
    """Test a camera reported offline, whose stream plays, moves to its choice."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)
    _, camera, device = await _setup_camera(
        hass, mock_api, internal=True, platforms=[Platform.CAMERA, Platform.SELECT]
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    _poll_camera_online(mock_api, False)
    await _go_offline(hass, device)
    assert PANEL_STREAM in stream.source

    await _prefer_source(hass, "external")

    assert EXTERNAL_STREAM in stream.source
    assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE


async def test_preferred_source_of_an_unreachable_camera_waits_for_its_retry(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test an offline camera whose stream doesn't play tries its choice later."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)
    clock = _Clock(hass, freezer)
    _, camera, device = await _setup_camera(
        hass, mock_api, internal=True, platforms=[Platform.CAMERA, Platform.SELECT]
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    _poll_camera_online(mock_api, False)
    mock_camera_frames.side_effect = _frames_from()
    await _go_offline(hass, device)
    checks = mock_camera_frames.await_count

    await _prefer_source(hass, "external")
    assert mock_camera_frames.await_count == checks

    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)
    await clock.advance(timedelta(minutes=5))

    assert EXTERNAL_STREAM in await camera.stream_source()
    assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE


async def test_latest_preferred_source_wins_on_a_camera_reported_offline(
    hass: HomeAssistant, mock_api: MagicMock, mock_camera_frames: MagicMock
) -> None:
    """Test a check in the old order can't undo a newer choice.

    The external source is chosen, then auto while the external one is still
    being tried.
    """
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)
    _, camera, device = await _setup_camera(
        hass, mock_api, internal=True, platforms=[Platform.CAMERA, Platform.SELECT]
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    _poll_camera_online(mock_api, False)
    await _go_offline(hass, device)

    external_tried = asyncio.Event()
    release_external = asyncio.Event()

    async def get_image(hass: HomeAssistant, input_source: str, **_) -> bytes:
        if EXTERNAL_STREAM in input_source:
            external_tried.set()
            await release_external.wait()
        return b"frame"

    mock_camera_frames.side_effect = get_image
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: _preferred_source_select(hass), ATTR_OPTION: "external"},
        blocking=True,
    )
    await external_tried.wait()
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: _preferred_source_select(hass), ATTR_OPTION: "auto"},
        blocking=True,
    )
    release_external.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert PANEL_STREAM in stream.source
    assert hass.states.get(camera.entity_id).attributes["stream_source"] == "internal"


async def test_preferred_source_of_a_camera_reported_offline_is_rechecked_hourly(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a camera reported offline moves to its choice once that plays."""
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM)
    clock = _Clock(hass, freezer)
    _, camera, device = await _setup_camera(
        hass, mock_api, internal=True, platforms=[Platform.CAMERA, Platform.SELECT]
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    _poll_camera_online(mock_api, False)
    await _go_offline(hass, device)

    await _prefer_source(hass, "external")
    assert PANEL_STREAM in stream.source

    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)
    await clock.advance(timedelta(hours=1))

    assert EXTERNAL_STREAM in stream.source
    assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE


async def test_preference_changed_and_back_during_an_offline_check(
    hass: HomeAssistant, mock_api: MagicMock, mock_camera_frames: MagicMock
) -> None:
    """Test an offline check checks again if the preference changed while it ran.

    The external source is chosen while the panel's credentials are looked up,
    then auto again while the external source is tried, so the preference is
    the same at both ends of the check.
    """
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)
    _, camera, device = await _setup_camera(
        hass, mock_api, internal=True, platforms=[Platform.CAMERA, Platform.SELECT]
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    stream = await _open_stream(camera)
    _poll_camera_online(mock_api, False)

    looking_up = asyncio.Event()
    release_lookup = asyncio.Event()
    external_tried = asyncio.Event()
    release_external = asyncio.Event()
    lookup = device.alarm_panel.get_panel_credentials

    async def get_panel_credentials(*args, **kwargs) -> dict:
        looking_up.set()
        await release_lookup.wait()
        return await lookup(*args, **kwargs)

    async def get_image(hass: HomeAssistant, input_source: str, **_) -> bytes:
        if EXTERNAL_STREAM in input_source:
            external_tried.set()
            await release_external.wait()
        return b"frame"

    mock_camera_frames.side_effect = get_image
    with patch.object(
        device.alarm_panel, "get_panel_credentials", get_panel_credentials
    ):
        device.handle_pubnub_message({"ol": False})
        await asyncio.wait_for(looking_up.wait(), 5)
        await _select_source(hass, "external")
        release_lookup.set()
        await asyncio.wait_for(external_tried.wait(), 5)
        await _select_source(hass, "auto")
        release_external.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert PANEL_STREAM in stream.source
    assert hass.states.get(camera.entity_id).attributes["stream_source"] == "internal"


async def test_camera_reported_offline_is_unavailable_when_no_source_plays(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a source check of a camera reported offline that finds none playing.

    The camera becomes unavailable, its stream stops, and it's tried again later.
    """
    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)
    clock = _Clock(hass, freezer)
    _, camera, device = await _setup_camera(
        hass, mock_api, internal=True, platforms=[Platform.CAMERA, Platform.SELECT]
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    _poll_camera_online(mock_api, False)
    await _go_offline(hass, device)
    stream = await _open_stream(camera)

    mock_camera_frames.side_effect = _frames_from()
    await _prefer_source(hass, "external")

    assert hass.states.get(camera.entity_id).state == STATE_UNAVAILABLE
    assert camera.stream is None
    stream.stop.assert_awaited_once()

    mock_camera_frames.side_effect = _frames_from(PANEL_STREAM, EXTERNAL_STREAM)
    await clock.advance(timedelta(minutes=5))

    assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE
    assert EXTERNAL_STREAM in await camera.stream_source()


async def test_stream_of_a_camera_reported_offline_that_stops_playing(
    hass: HomeAssistant,
    mock_api: MagicMock,
    mock_camera_frames: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a camera reported offline with one source is checked when it stops.

    Its only source is tried, as nothing else would make it unavailable.
    """
    mock_camera_frames.side_effect = _frames_from(EXTERNAL_STREAM)
    clock = _Clock(hass, freezer)
    _, camera, device = await _setup_camera(hass, mock_api)
    await hass.async_block_till_done(wait_background_tasks=True)
    _poll_camera_online(mock_api, False)
    await _go_offline(hass, device)
    stream = await _open_stream(camera)
    assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE

    mock_camera_frames.side_effect = _frames_from()
    stream.available = False
    freezer.tick(timedelta(seconds=60))
    camera._handle_stream_update()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get(camera.entity_id).state == STATE_UNAVAILABLE
    assert camera.stream is None

    mock_camera_frames.side_effect = _frames_from(EXTERNAL_STREAM)
    await clock.advance(timedelta(minutes=5))

    assert hass.states.get(camera.entity_id).state != STATE_UNAVAILABLE
