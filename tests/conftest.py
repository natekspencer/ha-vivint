"""Fixtures for Vivint tests."""

from __future__ import annotations

from collections.abc import Generator
import copy
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from vivintpy.enums import (
    CapabilityCategoryType as Category,
    CapabilityType as Capability,
    DeviceType,
    EquipmentCode,
    EquipmentType,
    FeatureType,
    SensorType,
)

from homeassistant.core import HomeAssistant

from . import PANEL_ID, REFRESH_TOKEN, MockConfigEntry, setup_integration

PANEL_DEVICE_ID = 10
SENSOR_ID = 20
LOCK_ID = 30
GARAGE_DOOR_ID = 40
SWITCH_ID = 50
DIMMER_ID = 51
THERMOSTAT_ID = 60
CAMERA_ID = 70

AUTH_USER: dict[str, Any] = {
    "u": {
        "_id": "user-id",
        "mbc": "broadcast-channel",
        "system": [{"panid": PANEL_ID, "sn": "Home", "ad": True}],
    }
}

SYSTEM: dict[str, Any] = {
    "system": {
        "panid": PANEL_ID,
        "u": [],
        "par": [
            {
                "panid": PANEL_ID,
                "parid": 1,
                "s": 0,
                "d": [
                    {
                        "_id": PANEL_DEVICE_ID,
                        "panid": PANEL_ID,
                        "t": DeviceType.PANEL.value,
                        "n": "Panel",
                        "pant": 1,
                        "csv": "1.0.0",
                        "sus": "Idle",
                        "can_reboot": True,
                        "wifi_ap_mac": "02:00:00:00:00:01",
                        "iccid": "0000000000000000000",
                        "mdn": "5550000000",
                        "public_ip": "192.0.2.1",
                        "wisd": "Example Wi-Fi",
                        "mpv": {"serial_number": "0000000000"},
                    },
                    {
                        "_id": SENSOR_ID,
                        "panid": PANEL_ID,
                        "t": DeviceType.WIRELESS_SENSOR.value,
                        "n": "Front Door",
                        "ser": 1001,
                        "ec": EquipmentCode.DW11_THIN_DOOR_WINDOW.value,
                        "eqt": EquipmentType.CONTACT.value,
                        "set": SensorType.EXIT_ENTRY_1.value,
                        "s": False,
                        "b": 0,
                        "ta": False,
                        "bl": 90,
                        "che": True,
                        "ch": 1,
                    },
                    {
                        "_id": LOCK_ID,
                        "panid": PANEL_ID,
                        "t": DeviceType.DOOR_LOCK.value,
                        "n": "Front Lock",
                        "s": True,
                        "ol": True,
                        "b": 0,
                        "ta": False,
                        "bl": 80,
                    },
                    {
                        "_id": GARAGE_DOOR_ID,
                        "panid": PANEL_ID,
                        "t": DeviceType.GARAGE_DOOR.value,
                        "n": "Garage",
                        "s": 1,
                        "ol": True,
                    },
                    {
                        "_id": SWITCH_ID,
                        "panid": PANEL_ID,
                        "t": DeviceType.BINARY_SWITCH.value,
                        "n": "Outlet",
                        "s": False,
                        "val": 0,
                        "ol": True,
                    },
                    {
                        "_id": DIMMER_ID,
                        "panid": PANEL_ID,
                        "t": DeviceType.MULTI_LEVEL_SWITCH.value,
                        "n": "Dimmer",
                        "s": True,
                        "val": 50,
                        "ol": True,
                    },
                    {
                        "_id": THERMOSTAT_ID,
                        "panid": PANEL_ID,
                        "t": DeviceType.THERMOSTAT.value,
                        "n": "Hallway",
                        "val": 21.0,
                        "hmdt": 40,
                        "csp": 24.0,
                        "hsp": 19.0,
                        "maxt": 30.0,
                        "mint": 10.0,
                        "fm": 0,
                        "om": 3,
                        "os": 0,
                        "caca": [
                            {
                                "t": Category.THERMOSTAT.value,
                                "ca": [Capability.FAN15_MINUTE.value],
                            }
                        ],
                    },
                    {
                        "_id": CAMERA_ID,
                        "panid": PANEL_ID,
                        "t": DeviceType.CAMERA.value,
                        "act": "vivint_dbc350_camera_device",
                        "n": "Doorbell",
                        "cmac": "aa:bb:cc:dd:ee:ff",
                        "cda": False,
                        "ciu": ["rtsp://192.168.1.2:8554/Video-70"],
                        "cius": ["rtsp://192.168.1.2:8554/Video-70_SD"],
                        "ceu": ["rtsp://v.vivint.example:5544/1/Video-70"],
                        "ceus": ["rtsp://v.vivint.example:5544/1/Video-70_SD"],
                        "camera_internal_tls_url": [
                            "rtsps://192-168-1-2.1234.device.vivint.example:8332/Video-70"
                        ],
                        "camera_internal_tls_url_sd": [
                            "rtsps://192-168-1-2.1234.device.vivint.example:8332/Video-70_SD"
                        ],
                        "cia": "https://192.168.1.2:8557/Audio-70",
                        "ceah": {"X-Destination-Host": "10.0.0.1:8555"},
                        "stg": {
                            "analytics_opt_in_audit": [
                                {
                                    "value": True,
                                    "user": {"_id": "user-1", "n": "Jane Doe"},
                                }
                            ]
                        },
                        "sv": "2.0.0",
                        "ol": True,
                        "cex": False,
                        "cpri": False,
                        "deter_on_duty": False,
                        "fea": {FeatureType.DETER.value: True},
                        "caca": [
                            {
                                "t": Category.CAMERA.value,
                                "ca": [
                                    Capability.CHIME_EXTENDER.value,
                                    Capability.PRIVACY_MODE.value,
                                    Capability.REBOOT_CAMERA.value,
                                ],
                            },
                            {"t": Category.DOORBELL.value, "ca": []},
                        ],
                    },
                ],
            }
        ],
    }
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable custom integrations in all tests."""


@pytest.fixture(autouse=True)
def mock_camera_frames() -> Generator[MagicMock]:
    """Read no frames from camera streams, instead of running ffmpeg.

    Cameras read a frame to check which stream source plays. Tests that need
    frames patch this again.
    """
    with patch(
        "custom_components.vivint.camera.async_get_image", return_value=None
    ) as get_image:
        yield get_image


@pytest.fixture
def mock_pubnub() -> Generator[MagicMock]:
    """Mock the PubNub client used for realtime updates."""
    with patch("vivintpy.account.PubNubAsyncio", autospec=True) as pubnub_cls:
        yield pubnub_cls.return_value


@pytest.fixture
def mock_api(mock_pubnub: MagicMock) -> Generator[MagicMock]:
    """Mock the Vivint API client, keeping the real account and device classes."""
    with patch("vivintpy.account.VivintSkyApi", autospec=True) as api_cls:
        api = api_cls.return_value
        api.tokens = {"refresh_token": REFRESH_TOKEN}
        api.connect.side_effect = lambda password=None: copy.deepcopy(AUTH_USER)
        api.get_authuser_data.side_effect = lambda: copy.deepcopy(AUTH_USER)
        api.get_system_data.side_effect = lambda _: copy.deepcopy(SYSTEM)
        api.get_system_update.return_value = {}
        yield api


@pytest.fixture
async def init_integration(hass: HomeAssistant, mock_api: MagicMock) -> MockConfigEntry:
    """Set up the Vivint integration with all platforms."""
    return await setup_integration(hass)
