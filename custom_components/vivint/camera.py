"""Support for Vivint cameras."""

from __future__ import annotations

from collections.abc import Coroutine
from dataclasses import replace
from datetime import datetime, timedelta
import logging
import shlex
import time
from typing import Any

from vivintpy.devices.camera import Camera as VivintCamera, RtspUrlType
from vivintpy.entity import UPDATE

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.camera.prefs import get_dynamic_camera_stream_settings
from homeassistant.components.ffmpeg import async_get_image
from homeassistant.components.stream import Stream
from homeassistant.const import Platform
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, format_mac
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later

from . import VivintConfigEntry
from .const import (
    CAMERA_SD_UNIQUE_ID_SUFFIX,
    DOMAIN,
    PREFERRED_STREAM_SOURCE,
    RTSP_STREAM_DIRECT,
    RTSP_STREAM_EXTERNAL,
    RTSP_STREAM_INTERNAL,
    SIGNAL_PREFERRED_STREAM_SOURCE,
)
from .hub import VivintEntity, VivintHub

_LOGGER = logging.getLogger(__name__)


def _ffmpeg_input(url: str) -> str:
    """Return ffmpeg's input arguments for a stream URL.

    ffmpeg reads RTSP over UDP by default, which doesn't get through NAT (Docker,
    for one). Read it over TCP like the stream worker and go2rtc do.
    """
    return f"-rtsp_transport tcp -i {shlex.quote(url)}"


# The sources a stream is opened from, in the order they're tried after the
# camera's preferred one
SOURCE_NAMES = {
    RtspUrlType.LOCAL: RTSP_STREAM_DIRECT,
    RtspUrlType.PANEL: RTSP_STREAM_INTERNAL,
    RtspUrlType.EXTERNAL: RTSP_STREAM_EXTERNAL,
}


# The sources a camera can try before the others. Direct is already tried first.
PREFERABLE_SOURCES = (RtspUrlType.PANEL, RtspUrlType.EXTERNAL)


def camera_key(device: VivintCamera) -> str:
    """Return the key that ties a camera to its preferred source select."""
    return f"{device.alarm_panel.id}-{device.id}"


def get_preferred_source(
    hass: HomeAssistant, device: VivintCamera
) -> RtspUrlType | None:
    """Return the source a camera tries first, or None to use the usual order.

    It's kept in the entity registry options of the camera's select, so it goes
    with the select when the camera is removed.
    """
    registry = er.async_get(hass)
    unique_id = f"{camera_key(device)}-{PREFERRED_STREAM_SOURCE}"
    if not (
        (entity_id := registry.async_get_entity_id(Platform.SELECT, DOMAIN, unique_id))
        and (entry := registry.async_get(entity_id))
    ):
        return None
    name = entry.options.get(DOMAIN, {}).get(PREFERRED_STREAM_SOURCE)
    return next((s for s in PREFERABLE_SOURCES if SOURCE_NAMES[s] == name), None)


# How long to wait before trying the stream of an offline camera again, doubling
# after each failed try
OFFLINE_RETRY_MIN = timedelta(minutes=5)
OFFLINE_RETRY_MAX = timedelta(hours=24)

ATTR_STREAM_SOURCE = "stream_source"

# The least time between checks of the sources after a failed snapshot or stream
SOURCE_CHECK_INTERVAL = 60
# How often a camera streaming from a fallback checks its earlier sources again
FALLBACK_RECHECK_INTERVAL = timedelta(hours=1)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VivintConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Vivint cameras using config entry."""
    entities = []
    hub: VivintHub = entry.runtime_data

    for system in hub.account.systems:
        for alarm_panel in system.alarm_panels:
            for device in alarm_panel.devices:
                if isinstance(device, VivintCamera):
                    # The SD stream is disabled by default, so it's only opened
                    # for those who enable it
                    entities.extend(
                        VivintCameraEntity(
                            device=device,
                            hub=hub,
                            hd_stream=hd_stream,
                        )
                        for hd_stream in (True, False)
                    )

    if not entities:
        return

    async_add_entities(entities)


class VivintCameraEntity(VivintEntity, Camera):
    """Vivint camera entity."""

    device: VivintCamera

    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(
        self,
        device: VivintCamera,
        hub: VivintHub,
        hd_stream: bool = True,
    ) -> None:
        """Initialize a Vivint camera."""
        super().__init__(
            device=device,
            hub=hub,
            connections={(CONNECTION_NETWORK_MAC, format_mac(device.mac_address))},
        )
        Camera.__init__(self)

        self.__hd_stream = hd_stream
        self._attr_entity_registry_enabled_default = hd_stream
        self.__last_image: bytes | None = None
        self.__was_online = device.is_online
        # Set when Vivint reports the camera offline but its stream still plays
        self.__reachable_while_offline = False
        self.__offline_retry_delay = OFFLINE_RETRY_MIN
        self.__cancel_offline_retry: CALLBACK_TYPE | None = None
        # Bumped whenever the camera goes online or offline, or is removed, so
        # stream work started before that can't apply its stale result
        self.__online_generation = 0
        # The source the stream is opened from: the first the camera has, until a
        # check finds it doesn't play
        self.__source: RtspUrlType | None = None
        self.__checking_source = False
        # Set when a forced check is asked for while another check runs
        self.__recheck_source = False
        self.__removed = False
        self.__last_source_check: float | None = None
        self.__cancel_fallback_recheck: CALLBACK_TYPE | None = None
        self.__preferred_source: RtspUrlType | None = None
        # Bumped whenever the preferred source changes, so a check can tell that
        # it changed while it ran, even if it changed back
        self.__preference_changes = 0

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
        self.async_on_remove(self._cancel_fallback_recheck)
        self.__preferred_source = get_preferred_source(self.hass, self.device)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_PREFERRED_STREAM_SOURCE.format(camera_key(self.device)),
                self._handle_preferred_source,
            )
        )
        if self.__was_online:
            self._create_task(self._async_check_source(force=True))
        else:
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
            self._create_task(self._async_check_source(force=True))
        else:
            self._create_task(self._async_check_offline_camera())

    @callback
    def _handle_preferred_source(self) -> None:
        """Check the sources again, starting with the newly preferred one.

        An offline camera whose stream doesn't play is already tried again later,
        in the new order.
        """
        preferred = get_preferred_source(self.hass, self.device)
        if preferred == self.__preferred_source:
            return
        self.__preferred_source = preferred
        self.__preference_changes += 1
        self._create_task(self._async_check_source(force=True))

    def _create_task(self, target: Coroutine[Any, Any, None]) -> None:
        """Run a task that is cancelled if the config entry unloads first."""
        self.hub.coordinator.config_entry.async_create_background_task(
            self.hass, target, f"{self.entity_id} stream check"
        )

    async def _async_check_offline_camera(self) -> None:
        """Try the stream of a camera Vivint reports offline before giving up on it.

        Vivint can report a camera offline while its stream still plays, so the
        camera stays available if a frame can be read from it.
        """
        generation = self.__online_generation
        preference_changes = self.__preference_changes
        try:
            image = await self._async_find_source()
        except Exception:
            _LOGGER.debug("Could not check the stream of %s", self.name, exc_info=True)
            image = None  # Tried again later, like a stream that doesn't play
        if generation != self.__online_generation:
            return  # The camera went online or offline while its stream was checked
        if image:
            _LOGGER.info(
                "%s is reported offline, but its stream still plays", self.name
            )
            self.__last_image = image
            self.__reachable_while_offline = True
            self.async_write_ha_state()
            if preference_changes != self.__preference_changes:
                # The sources may have been tried in an order that's no longer chosen
                self._create_task(self._async_check_source(force=True))
            await self._async_start_preloaded_stream()
            return
        await self._async_offline_stream_failed()

    async def _async_offline_stream_failed(self) -> None:
        """Make a camera reported offline unavailable, and try its stream later."""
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

    async def _async_check_source(self, force: bool = False) -> None:
        """Move the stream to the first source that plays, if it can choose one.

        The camera's preferred source is tried first, if it has one, then the others
        in order: direct, internal, then external. Unless forced, they're checked
        at most once every SOURCE_CHECK_INTERVAL seconds. A camera Vivint reports
        offline is checked too while its stream plays. If none of its sources
        plays, it's unavailable and tried again later, as by its offline check.
        """
        now = time.monotonic()
        if self.__checking_source:
            # The running check may be stale by the time it ends, as when the
            # camera goes offline and back online, so run a forced one after it
            self.__recheck_source |= force
            return
        if not self._is_streamable or (
            not force
            and self.__last_source_check is not None
            and now - self.__last_source_check < SOURCE_CHECK_INTERVAL
        ):
            return
        self.__checking_source = True
        # Set before the lookup, so lookups that fail are limited too
        self.__last_source_check = now
        generation = self.__online_generation
        # A camera reported offline stays available only while a source plays, so
        # its sources are tried even when it has only one
        offline = not self.device.is_online
        played = False
        try:
            urls = await self._async_source_urls()
            if generation != self.__online_generation:
                return  # Stale: the camera went online or offline, or is removed
            self._use_first_source(urls)
            if offline:
                played = await self._async_find_source(urls) is not None
            elif len(urls) > 1:  # with only one source there's nothing to choose
                await self._async_find_source(urls)
        except Exception:
            _LOGGER.debug(
                "Could not check the stream sources of %s", self.name, exc_info=True
            )
        finally:
            self.__checking_source = False
            if self.__recheck_source and not self.__removed:
                self.__recheck_source = False
                self._create_task(self._async_check_source(force=True))
        if offline and not played and generation == self.__online_generation:
            await self._async_offline_stream_failed()

    async def _async_find_source(
        self, urls: list[tuple[RtspUrlType, str]] | None = None
    ) -> bytes | None:
        """Use the first source a frame can be read from, and return that frame."""
        generation = self.__online_generation
        if urls is None:
            urls = await self._async_source_urls()
        for source, url in urls:
            image = await self._async_get_image(url)
            if generation != self.__online_generation:
                return None  # Stale: the camera went online or offline, or is removed
            if image:
                self.__last_image = image
                self._use_source(source, url, first=urls[0][0])
                return image
            _LOGGER.debug(
                "%s doesn't stream from the %s source", self.name, SOURCE_NAMES[source]
            )
        return None

    async def _async_get_image(self, url: str) -> bytes | None:
        """Return a frame from a stream URL, or None if it doesn't play."""
        try:
            return await async_get_image(
                hass=self.hass, input_source=_ffmpeg_input(url)
            )
        except Exception:
            _LOGGER.debug("Could not read a frame from %s", self.name, exc_info=True)
            return None

    @callback
    def _use_source(self, source: RtspUrlType, url: str, first: RtspUrlType) -> None:
        """Stream from a source, moving the stream if it's open."""
        self._schedule_fallback_recheck(source != first)
        if source == self.__source:
            # The source's URL can change, as when the panel's address does
            if (stream := self.stream) and stream.source != url:
                stream.update_source(url)
            return
        if source != first:
            _LOGGER.info(
                "%s doesn't stream from the %s source, using the %s source",
                self.name,
                SOURCE_NAMES[first],
                SOURCE_NAMES[source],
            )
        elif self.__source is not None:
            _LOGGER.info(
                "%s streams from the %s source again", self.name, SOURCE_NAMES[source]
            )
        self.__source = source
        self.async_write_ha_state()
        if stream := self.stream:
            stream.update_source(url)

    @callback
    def _schedule_fallback_recheck(self, on_fallback: bool) -> None:
        """Check the earlier sources hourly while streaming from a fallback."""
        if not on_fallback or self.__removed:
            self._cancel_fallback_recheck()
        elif not self.__cancel_fallback_recheck:
            self.__cancel_fallback_recheck = async_call_later(
                self.hass, FALLBACK_RECHECK_INTERVAL, self._recheck_fallback
            )

    @callback
    def _recheck_fallback(self, _: datetime) -> None:
        """Check whether an earlier source than the fallback plays again."""
        self.__cancel_fallback_recheck = async_call_later(
            self.hass, FALLBACK_RECHECK_INTERVAL, self._recheck_fallback
        )
        self._create_task(self._async_check_source(force=True))

    @callback
    def _cancel_fallback_recheck(self) -> None:
        """Stop checking the earlier sources, if a fallback was in use."""
        if self.__cancel_fallback_recheck:
            self.__cancel_fallback_recheck()
            self.__cancel_fallback_recheck = None

    async def async_get_stream_urls(self) -> dict[str, Any]:
        """Return the URL of each of the stream's sources, and the one it uses."""
        urls = dict(await self._async_source_urls())
        # A source that's gone is replaced by the first, as _use_first_source does
        source = self.__source if self.__source in urls else next(iter(urls), None)
        return {
            ATTR_STREAM_SOURCE: None if source is None else SOURCE_NAMES[source],
            "urls": {name: urls.get(type_) for type_, name in SOURCE_NAMES.items()},
        }

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return which source the stream is opened from."""
        if self.__source is None:
            return {}
        return {ATTR_STREAM_SOURCE: SOURCE_NAMES[self.__source]}

    async def async_create_stream(self) -> Stream | None:
        """Create the stream, checking the sources if it stops playing."""
        if stream := await super().async_create_stream():
            stream.set_update_callback(self._handle_stream_update)
        return stream

    @callback
    def _handle_stream_update(self) -> None:
        """Update the state, and check the sources if the stream doesn't play."""
        self.async_write_ha_state()
        if (stream := self.stream) and not stream.available:
            self._create_task(self._async_check_source())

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
        urls = await self._async_source_urls()
        self._use_first_source(urls)
        return next((url for source, url in urls if source == self.__source), None)

    @callback
    def _use_first_source(self, urls: list[tuple[RtspUrlType, str]]) -> None:
        """Stream from the camera's first source, until a check finds another.

        An open stream moves if its source is gone or its source's URL changed,
        as when the panel's address does.
        """
        url = next((url for source, url in urls if source == self.__source), None)
        if url is None:
            if not urls:
                return
            self.__source, url = urls[0]
            self.async_write_ha_state()
        # An earlier source can be added, making the current one a fallback
        self._schedule_fallback_recheck(self.__source != urls[0][0])
        if (stream := self.stream) and stream.source != url:
            stream.update_source(url)

    async def _async_source_urls(self) -> list[tuple[RtspUrlType, str]]:
        """Return the URLs of the camera's sources, in the order they're tried."""
        await self.device.alarm_panel.get_panel_credentials()
        urls = []
        # The preferred source first; sorting keeps the others in their order
        preferred = self.__preferred_source
        for source in sorted(SOURCE_NAMES, key=lambda source: source != preferred):
            try:
                url = self.device.get_rtsp_access_url(source, self.__hd_stream)
            except (KeyError, IndexError):
                url = None  # The camera doesn't have this source
            if url:
                urls.append((source, url))
        return urls

    async def async_will_remove_from_hass(self) -> None:
        """Stop the stream worker when the entity is removed.

        Home Assistant only stops streams at shutdown, so without this a reload
        leaves the old worker reconnecting to its stream URL in the background.
        """
        await super().async_will_remove_from_hass()
        self.__removed = True
        self.__online_generation += 1  # Discard any stream check still running
        await self._async_stop_stream()

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a frame from the camera stream."""
        if not (source := await self.stream_source()):
            return self.__last_image
        image = None
        try:
            image = await async_get_image(
                hass=self.hass,
                input_source=_ffmpeg_input(source),
                width=width,
                height=height,
            )
        except:  # pylint:disable=bare-except  # noqa: E722
            _LOGGER.debug("Could not retrieve latest image for %s", self.name)
        if image:
            self.__last_image = image
        else:
            self._create_task(self._async_check_source())

        return self.__last_image
