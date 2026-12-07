"""Support for Vivint cameras."""

from __future__ import annotations

from collections.abc import Coroutine
from dataclasses import replace
from datetime import datetime, timedelta
import logging
from typing import Any

from vivintpy.devices.camera import Camera as VivintCamera, RtspUrlType
from vivintpy.entity import UPDATE

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.camera.prefs import get_dynamic_camera_stream_settings
from homeassistant.components.ffmpeg import async_get_image
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, format_mac
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later

from . import VivintConfigEntry
from .const import (
    CAMERA_SD_UNIQUE_ID_SUFFIX,
    CONF_RTSP_STREAM,
    CONF_RTSP_URL_LOGGING,
    DEFAULT_RTSP_STREAM,
    DEFAULT_RTSP_URL_LOGGING,
    RTSP_STREAM_DIRECT,
    RTSP_STREAM_EXTERNAL,
    RTSP_STREAM_INTERNAL,
)
from .hub import VivintEntity, VivintHub

_LOGGER = logging.getLogger(__name__)

RTSP_STREAM_URL_TYPE_MAP = {
    RTSP_STREAM_DIRECT: RtspUrlType.LOCAL,
    RTSP_STREAM_INTERNAL: RtspUrlType.PANEL,
    RTSP_STREAM_EXTERNAL: RtspUrlType.EXTERNAL,
}

# How long to wait before trying the stream of an offline camera again, doubling
# after each failed try
OFFLINE_RETRY_MIN = timedelta(minutes=5)
OFFLINE_RETRY_MAX = timedelta(hours=24)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VivintConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Vivint cameras using config entry."""
    entities = []
    hub: VivintHub = entry.runtime_data

    rtsp_stream = RTSP_STREAM_URL_TYPE_MAP.get(
        entry.options.get(CONF_RTSP_STREAM, DEFAULT_RTSP_STREAM)
    )
    rtsp_url_logging = entry.options.get(
        CONF_RTSP_URL_LOGGING, DEFAULT_RTSP_URL_LOGGING
    )

    for system in hub.account.systems:
        for alarm_panel in system.alarm_panels:
            for device in alarm_panel.devices:
                if isinstance(device, VivintCamera):
                    if rtsp_url_logging:
                        await log_rtsp_urls(device)

                    # The SD stream is disabled by default, so it's only opened
                    # for those who enable it
                    entities.extend(
                        VivintCameraEntity(
                            device=device,
                            hub=hub,
                            hd_stream=hd_stream,
                            rtsp_stream=rtsp_stream,
                        )
                        for hd_stream in (True, False)
                    )

    if not entities:
        return

    async_add_entities(entities)


async def log_rtsp_urls(device: VivintCamera) -> None:
    """Logs the rtsp urls of a Vivint camera."""
    _LOGGER.info(
        "%s rtsp urls:\n  direct hd: %s\n  direct sd: %s\n  internal hd: %s\n  internal sd: %s\n  external hd: %s\n  external sd: %s",
        device.name,
        await device.get_direct_rtsp_url(hd=True),
        await device.get_direct_rtsp_url(hd=False),
        await device.get_rtsp_url(internal=True, hd=True),
        await device.get_rtsp_url(internal=True, hd=False),
        await device.get_rtsp_url(internal=False, hd=True),
        await device.get_rtsp_url(internal=False, hd=False),
    )


class VivintCameraEntity(VivintEntity, Camera):
    """Vivint camera entity."""

    device: VivintCamera

    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(
        self,
        device: VivintCamera,
        hub: VivintHub,
        hd_stream: bool = True,
        rtsp_stream: RtspUrlType = RtspUrlType.LOCAL,
    ) -> None:
        """Initialize a Vivint camera."""
        super().__init__(
            device=device,
            hub=hub,
            connections={(CONNECTION_NETWORK_MAC, format_mac(device.mac_address))},
        )
        Camera.__init__(self)

        self.__hd_stream = hd_stream
        self.__rtsp_stream = rtsp_stream
        self._attr_entity_registry_enabled_default = hd_stream
        self.__last_image = None
        self.__was_online = device.is_online
        # Set when Vivint reports the camera offline but its stream still plays
        self.__reachable_while_offline = False
        self.__offline_retry_delay = OFFLINE_RETRY_MIN
        self.__cancel_offline_retry: CALLBACK_TYPE | None = None
        # Bumped whenever the camera goes online or offline, or is removed, so
        # stream work started before that can't apply its stale result
        self.__online_generation = 0

    @property
    def unique_id(self) -> str:
        """Return a unique ID."""
        unique_id = f"{self.device.alarm_panel.id}-{self.device.id}"
        return unique_id if self.__hd_stream else unique_id + CAMERA_SD_UNIQUE_ID_SUFFIX

    @property
    def name(self) -> str:
        """Return the name of the camera, marking the SD stream."""
        return self.device.name if self.__hd_stream else f"{self.device.name} SD"

    @property
    def available(self) -> bool:
        """Return True if the camera is online, or its stream still plays."""
        return super().available and self._is_streamable

    @property
    def _is_streamable(self) -> bool:
        """Return True if the camera's stream should be opened."""
        return self.device.is_online or self.__reachable_while_offline

    async def async_added_to_hass(self) -> None:
        """Watch the camera going offline and coming back online."""
        await super().async_added_to_hass()
        self.async_on_remove(self.device.on(UPDATE, self._handle_online_change))
        self.async_on_remove(self._cancel_offline_retry)
        if not self.__was_online:
            self._create_task(self._async_check_offline_camera())

    def _handle_online_change(self, _: dict) -> None:
        """Check an offline camera's stream and restart a preloaded one when back."""
        if (is_online := self.device.is_online) == self.__was_online:
            return
        self.__was_online = is_online
        self.__online_generation += 1
        self._cancel_offline_retry()
        self.__offline_retry_delay = OFFLINE_RETRY_MIN
        if is_online:
            self.__reachable_while_offline = False
            self._create_task(self._async_start_preloaded_stream())
        else:
            self._create_task(self._async_check_offline_camera())

    def _create_task(self, target: Coroutine[Any, Any, None]) -> None:
        """Run a task that is cancelled if the config entry unloads first."""
        self.hub.coordinator.config_entry.async_create_background_task(
            self.hass, target, f"{self.entity_id} online change"
        )

    async def _async_check_offline_camera(self) -> None:
        """Try the stream of a camera Vivint reports offline before giving up on it.

        Vivint can report a camera offline while its stream still plays, so the
        camera stays available if a frame can be read from it.
        """
        generation = self.__online_generation
        image = None
        try:
            if url := await self._async_stream_url():
                image = await async_get_image(hass=self.hass, input_source=url)
        except Exception:
            _LOGGER.debug("Could not check the stream of %s", self.name, exc_info=True)
        if generation != self.__online_generation:
            return  # The camera went online or offline while its stream was checked
        if image:
            _LOGGER.info(
                "%s is reported offline, but its stream still plays", self.name
            )
            self.__last_image = image
            self.__reachable_while_offline = True
            self.async_write_ha_state()
            await self._async_start_preloaded_stream()
            return
        delay = self.__offline_retry_delay
        _LOGGER.debug(
            "%s is offline and its stream doesn't play, trying again in %s",
            self.name,
            delay,
        )
        self.__offline_retry_delay = min(delay * 2, OFFLINE_RETRY_MAX)
        self.__cancel_offline_retry = async_call_later(
            self.hass, delay, self._retry_offline_check
        )
        self.__reachable_while_offline = False
        self.async_write_ha_state()
        await self._async_stop_stream()

    @callback
    def _retry_offline_check(self, _: datetime) -> None:
        """Try the stream of the offline camera again."""
        self.__cancel_offline_retry = None
        self._create_task(self._async_check_offline_camera())

    @callback
    def _cancel_offline_retry(self) -> None:
        """Cancel the next try of the offline camera's stream, if any."""
        if self.__cancel_offline_retry:
            self.__cancel_offline_retry()
            self.__cancel_offline_retry = None

    async def _async_start_preloaded_stream(self) -> None:
        """Start the stream if the user preloads it and it isn't running.

        Home Assistant only starts preloaded streams once, when it starts.
        """
        if self.stream:
            return
        generation = self.__online_generation
        settings = await get_dynamic_camera_stream_settings(self.hass, self.entity_id)
        if not settings.preload_stream or not (
            stream := await self.async_create_stream()
        ):
            return
        if generation != self.__online_generation:
            # The camera went offline or was removed while the stream was created
            if stream is self.stream:
                await self._async_stop_stream()
            return
        stream.add_provider("hls")
        await stream.start()

    async def _async_stop_stream(self) -> None:
        """Stop the stream worker, even if the stream is preloaded."""
        if stream := self.stream:
            self.stream = None
            # A preloaded stream ignores stop(). The settings object is shared with
            # the camera's next stream, so turn preload off on a copy.
            stream.dynamic_stream_settings = replace(
                stream.dynamic_stream_settings, preload_stream=False
            )
            await stream.stop()

    async def stream_source(self) -> str | None:
        """Return the source of the stream, or None if the camera is unreachable."""
        if not self._is_streamable:
            return None
        return await self._async_stream_url()

    async def _async_stream_url(self) -> str | None:
        """Return the stream URL, whether or not the camera is reported online."""
        await self.device.alarm_panel.get_panel_credentials()
        url = self.device.get_rtsp_access_url(self.__rtsp_stream, self.__hd_stream)
        if not url and self.__rtsp_stream == RtspUrlType.LOCAL:
            url = self.device.get_rtsp_access_url(RtspUrlType.PANEL, self.__hd_stream)
        return url

    async def async_will_remove_from_hass(self) -> None:
        """Stop the stream worker when the entity is removed.

        Home Assistant only stops streams at shutdown, so without this a reload
        leaves the old worker reconnecting to its stream URL in the background.
        """
        await super().async_will_remove_from_hass()
        self.__online_generation += 1  # Discard any stream check still running
        await self._async_stop_stream()

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a frame from the camera stream."""
        if not (source := await self.stream_source()):
            return self.__last_image
        try:
            if image := await async_get_image(
                hass=self.hass,
                input_source=source,
                width=width,
                height=height,
            ):
                self.__last_image = image
        except:  # pylint:disable=bare-except  # noqa: E722
            _LOGGER.debug("Could not retrieve latest image for %s", self.name)

        return self.__last_image
