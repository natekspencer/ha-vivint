"""Test the actions of the Vivint integration."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from vivintpy.devices.camera import Camera as VivintCamera

from custom_components.vivint import services
from custom_components.vivint.const import DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from . import MockConfigEntry

try:
    from pytest_homeassistant.common import MockUser
except ImportError:  # Home Assistant < 2026.11
    from pytest_homeassistant_custom_component.common import MockUser
from .test_media_source import (
    CAMERA_ID,
    PANEL_ID,
    RECORDING_START,
    SEGMENT_BYTES,
    SEGMENT_SECONDS,
    FakeDvr,
)

try:
    from pytest_homeassistant.typing import ClientSessionGenerator
except ImportError:  # Home Assistant < 2026.11
    from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

BASE_URL = "http://homeassistant.local:8123"
# an hour inside the fake DVR's recording, on a segment boundary
HOUR_START = RECORDING_START + timedelta(minutes=30)


@pytest.fixture(name="dvr")
def dvr_fixture() -> FakeDvr:
    """Return the fake DVR."""
    return FakeDvr()


@pytest.fixture(name="camera_entity")
async def camera_entity_fixture(hass: HomeAssistant, dvr: FakeDvr) -> str:
    """Set up a loaded entry with a DVR camera and return the camera's entity id."""
    await hass.config.async_set_time_zone("America/Chicago")
    await hass.config.async_update(internal_url=BASE_URL)
    assert await async_setup_component(hass, "http", {})
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)

    camera = MagicMock(spec=VivintCamera)
    camera.id = CAMERA_ID
    panel = SimpleNamespace(id=PANEL_ID, devices=[MagicMock(), camera])
    system = SimpleNamespace(id=PANEL_ID, dvr=dvr, alarm_panels=[panel])
    entry.runtime_data = SimpleNamespace(
        account=SimpleNamespace(systems=[system]), disconnect=AsyncMock()
    )
    entry.mock_state(hass, ConfigEntryState.LOADED)
    services.async_setup_services(hass)

    return (
        er.async_get(hass)
        .async_get_or_create(
            "camera", DOMAIN, f"{PANEL_ID}-{CAMERA_ID}", config_entry=entry
        )
        .entity_id
    )


async def _get_recording(
    hass: HomeAssistant, context: Context | None = None, **data
) -> dict:
    """Call the action and return its response."""
    return await hass.services.async_call(
        DOMAIN,
        services.SERVICE_GET_RECORDING,
        data,
        blocking=True,
        context=context,
        return_response=True,
    )


async def test_get_recording(
    hass: HomeAssistant, camera_entity: str, hass_client_no_auth: ClientSessionGenerator
) -> None:
    """Test the segments of an hour come with their start times and working links."""
    response = await _get_recording(
        hass,
        entity_id=camera_entity,
        start=HOUR_START.isoformat(),
        end=(HOUR_START + timedelta(hours=1)).isoformat(),
    )

    segments = response["segments"]
    assert len(segments) == 3600 // SEGMENT_SECONDS
    assert segments[0]["start"] == HOUR_START.isoformat()
    assert segments[0]["duration"] == SEGMENT_SECONDS
    assert segments[-1]["end"] == (HOUR_START + timedelta(hours=1)).isoformat()
    assert all(s["url"].startswith(f"{BASE_URL}/api/vivint/dvr/") for s in segments)
    assert datetime.fromisoformat(response["expires"]) > datetime.now(UTC)

    # the links work without credentials, like the media browser's playback
    client = await hass_client_no_auth()
    playlist = await client.get(response["playlist"].removeprefix(BASE_URL))
    assert playlist.status == 200
    assert (await playlist.text()).count("#EXTINF") == len(segments)
    segment = await client.get(segments[0]["url"].removeprefix(BASE_URL))
    assert segment.status == 200
    assert await segment.read() == SEGMENT_BYTES


async def test_get_recording_takes_times_without_a_zone_as_local(
    hass: HomeAssistant, camera_entity: str
) -> None:
    """Test a time without a time zone is in Home Assistant's time zone."""
    local = HOUR_START.astimezone(dt_util.get_default_time_zone()).replace(tzinfo=None)

    response = await _get_recording(
        hass,
        entity_id=camera_entity,
        start=local.isoformat(),
        end=(local + timedelta(minutes=1)).isoformat(),
    )

    assert [s["start"] for s in response["segments"]] == [
        (HOUR_START + timedelta(seconds=n * SEGMENT_SECONDS)).isoformat()
        for n in range(5)
    ]


async def test_get_recording_of_the_sd_camera(
    hass: HomeAssistant, camera_entity: str
) -> None:
    """Test the camera's SD entity gets the same recording as its HD one."""
    registry = er.async_get(hass)
    sd_entity = registry.async_get_or_create(
        "camera",
        DOMAIN,
        f"{PANEL_ID}-{CAMERA_ID}-sd",
        config_entry=hass.config_entries.async_get_entry(
            registry.async_get(camera_entity).config_entry_id
        ),
    ).entity_id
    span = {
        "start": HOUR_START.isoformat(),
        "end": (HOUR_START + timedelta(minutes=1)).isoformat(),
    }

    sd = await _get_recording(hass, entity_id=sd_entity, **span)
    hd = await _get_recording(hass, entity_id=camera_entity, **span)

    assert sd["segments"]
    # each call has its own links, so only the segments' times are compared
    assert [s["start"] for s in sd["segments"]] == [s["start"] for s in hd["segments"]]


async def test_get_recording_includes_segments_overlapping_the_edges(
    hass: HomeAssistant, camera_entity: str
) -> None:
    """Test segments that only partly fall in the span are included."""
    response = await _get_recording(
        hass,
        entity_id=camera_entity,
        start=(HOUR_START + timedelta(seconds=6)).isoformat(),
        end=(HOUR_START + timedelta(seconds=18)).isoformat(),
    )

    assert [s["start"] for s in response["segments"]] == [
        HOUR_START.isoformat(),
        (HOUR_START + timedelta(seconds=SEGMENT_SECONDS)).isoformat(),
    ]


async def test_get_recording_without_footage(
    hass: HomeAssistant, camera_entity: str
) -> None:
    """Test a span the DVR has no footage for returns no segments."""
    start = RECORDING_START - timedelta(days=1)

    response = await _get_recording(
        hass,
        entity_id=camera_entity,
        start=start.isoformat(),
        end=(start + timedelta(hours=1)).isoformat(),
    )

    assert response == {"playlist": None, "expires": None, "segments": []}


async def test_get_recording_returns_paths_without_a_url(
    hass: HomeAssistant, camera_entity: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test links are paths if Home Assistant doesn't know its own URL."""
    monkeypatch.setattr(
        services, "get_url", MagicMock(side_effect=services.NoURLAvailableError)
    )

    response = await _get_recording(
        hass,
        entity_id=camera_entity,
        start=HOUR_START.isoformat(),
        end=(HOUR_START + timedelta(minutes=1)).isoformat(),
    )

    assert response["playlist"].startswith("/api/vivint/dvr/")
    assert response["segments"][0]["url"].startswith("/api/vivint/dvr/")


async def test_get_recording_never_uses_the_external_url(
    hass: HomeAssistant, camera_entity: str
) -> None:
    """Test links use the local address, not the external URL, when no internal URL is set."""
    await hass.config.async_update(
        internal_url=None, external_url="https://vivint.example.com"
    )

    response = await _get_recording(
        hass,
        entity_id=camera_entity,
        start=HOUR_START.isoformat(),
        end=(HOUR_START + timedelta(minutes=1)).isoformat(),
    )

    urls = [response["playlist"], *(s["url"] for s in response["segments"])]
    assert not any("vivint.example.com" in url for url in urls)


async def test_get_recording_for_users_who_may_see_the_camera(
    hass: HomeAssistant,
    camera_entity: str,
    hass_admin_user: MockUser,
    hass_read_only_user: MockUser,
) -> None:
    """Test admins and users whose policy includes the camera get its footage."""
    hass_read_only_user.mock_policy({"entities": {"entity_ids": {camera_entity: True}}})
    for user in (hass_admin_user, hass_read_only_user):
        response = await _get_recording(
            hass,
            Context(user_id=user.id),
            entity_id=camera_entity,
            start=HOUR_START.isoformat(),
            end=(HOUR_START + timedelta(minutes=1)).isoformat(),
        )
        assert response["segments"]


async def test_get_recording_for_users_who_may_not_see_the_camera(
    hass: HomeAssistant,
    camera_entity: str,
    dvr: FakeDvr,
    hass_read_only_user: MockUser,
) -> None:
    """Test users whose policy excludes the camera, or unknown users, are refused."""
    hass_read_only_user.mock_policy({"entities": {"entity_ids": {"light.x": True}}})
    dvr.fail = True  # a DVR lookup would raise a different error
    data = {
        "entity_id": camera_entity,
        "start": HOUR_START.isoformat(),
        "end": (HOUR_START + timedelta(minutes=1)).isoformat(),
    }

    with pytest.raises(Unauthorized):
        await _get_recording(hass, Context(user_id=hass_read_only_user.id), **data)
    with pytest.raises(UnknownUser):
        await _get_recording(hass, Context(user_id="no-such-user"), **data)


@pytest.mark.parametrize(
    ("start", "end", "key"),
    [
        (HOUR_START, HOUR_START, "end_before_start"),
        (HOUR_START, HOUR_START - timedelta(hours=1), "end_before_start"),
        (HOUR_START, HOUR_START + timedelta(hours=25), "span_too_long"),
    ],
)
async def test_get_recording_invalid_span(
    hass: HomeAssistant, camera_entity: str, start: datetime, end: datetime, key: str
) -> None:
    """Test spans that end before they start, or are too long, are rejected."""
    with pytest.raises(ServiceValidationError) as err:
        await _get_recording(
            hass, entity_id=camera_entity, start=start.isoformat(), end=end.isoformat()
        )
    assert err.value.translation_key == key


async def test_get_recording_of_an_entity_that_is_not_a_vivint_camera(
    hass: HomeAssistant, camera_entity: str
) -> None:
    """Test other entities, and Vivint cameras the system doesn't have, are rejected."""
    registry = er.async_get(hass)
    entry_id = registry.async_get(camera_entity).config_entry_id
    others = [
        "camera.unknown",
        registry.async_get_or_create("camera", "demo", "cam").entity_id,
        registry.async_get_or_create(
            "camera",
            DOMAIN,
            f"{PANEL_ID}-999",
            config_entry=hass.config_entries.async_get_entry(entry_id),
        ).entity_id,
    ]
    for entity_id in others:
        with pytest.raises(ServiceValidationError) as err:
            await _get_recording(
                hass,
                entity_id=entity_id,
                start=HOUR_START.isoformat(),
                end=(HOUR_START + timedelta(hours=1)).isoformat(),
            )
        assert err.value.translation_key == "not_a_vivint_camera"


async def test_get_recording_of_an_unloaded_entry(
    hass: HomeAssistant, camera_entity: str
) -> None:
    """Test a camera of an entry that isn't loaded is rejected."""
    entry_id = er.async_get(hass).async_get(camera_entity).config_entry_id
    hass.config_entries.async_get_entry(entry_id).mock_state(
        hass, ConfigEntryState.NOT_LOADED
    )

    with pytest.raises(ServiceValidationError) as err:
        await _get_recording(
            hass,
            entity_id=camera_entity,
            start=HOUR_START.isoformat(),
            end=(HOUR_START + timedelta(hours=1)).isoformat(),
        )
    assert err.value.translation_key == "not_loaded"


async def test_get_recording_of_a_system_without_a_dvr(
    hass: HomeAssistant, camera_entity: str
) -> None:
    """Test a camera of a system without a DVR is rejected."""
    entry_id = er.async_get(hass).async_get(camera_entity).config_entry_id
    entry = hass.config_entries.async_get_entry(entry_id)
    entry.runtime_data.account.systems[0].dvr = None

    with pytest.raises(ServiceValidationError) as err:
        await _get_recording(
            hass,
            entity_id=camera_entity,
            start=HOUR_START.isoformat(),
            end=(HOUR_START + timedelta(hours=1)).isoformat(),
        )
    assert err.value.translation_key == "no_dvr"


async def test_get_recording_when_the_dvr_fails(
    hass: HomeAssistant, camera_entity: str, dvr: FakeDvr
) -> None:
    """Test a DVR that can't be reached is an error."""
    dvr.fail = True

    with pytest.raises(HomeAssistantError) as err:
        await _get_recording(
            hass,
            entity_id=camera_entity,
            start=HOUR_START.isoformat(),
            end=(HOUR_START + timedelta(hours=1)).isoformat(),
        )
    assert err.value.translation_key == "dvr_error"


async def test_get_recording_when_the_entry_unloads_meanwhile(
    hass: HomeAssistant, camera_entity: str, dvr: FakeDvr
) -> None:
    """Test no links are handed out if the entry unloaded while the DVR answered."""
    entry_id = er.async_get(hass).async_get(camera_entity).config_entry_id
    entry = hass.config_entries.async_get_entry(entry_id)
    get_recordings = dvr.get_recordings

    async def unload_meanwhile(camera_id: int):
        recordings = await get_recordings(camera_id)
        entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
        return recordings

    dvr.get_recordings = unload_meanwhile  # type: ignore[method-assign]

    with pytest.raises(HomeAssistantError) as err:
        await _get_recording(
            hass,
            entity_id=camera_entity,
            start=HOUR_START.isoformat(),
            end=(HOUR_START + timedelta(hours=1)).isoformat(),
        )
    assert err.value.translation_key == "not_loaded"


async def test_action_is_registered_on_setup(hass: HomeAssistant) -> None:
    """Test setting up the integration registers its actions."""
    assert await async_setup_component(hass, DOMAIN, {})

    assert hass.services.has_service(DOMAIN, services.SERVICE_GET_RECORDING)
