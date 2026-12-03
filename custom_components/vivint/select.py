"""Support for Vivint selects."""

from __future__ import annotations

from vivintpy.devices import VivintDevice
from vivintpy.devices.wireless_sensor import WirelessSensor
from vivintpy.enums import SensorChime

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import VivintConfigEntry
from .const import DOMAIN
from .hub import VivintBaseEntity, VivintHub

# the chime is off, as the Vivint app calls it
NO_CHIME = "none"

CHIME = SelectEntityDescription(
    key="chime",
    translation_key="chime",
    entity_category=EntityCategory.CONFIG,
    options=[NO_CHIME]
    + [chime.name.lower() for chime in SensorChime if chime != SensorChime.UNKNOWN],
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VivintConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Vivint selects using config entry."""
    hub: VivintHub = entry.runtime_data

    entities = [
        entity
        for system in hub.account.systems
        for alarm_panel in system.alarm_panels
        for device in alarm_panel.devices
        for entity in sensor_chime_selects(device, hub)
    ]
    if entities:
        async_add_entities(entities)

    @callback
    def async_add_select(device: VivintDevice) -> None:
        """Add the selects of a newly discovered device."""
        if entities := sensor_chime_selects(device, hub):
            async_add_entities(entities)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"{DOMAIN}_{entry.entry_id}_add_select", async_add_select
        )
    )


def sensor_chime_selects(
    device: VivintDevice, hub: VivintHub
) -> list[VivintChimeEntity]:
    """Return the chime select of a wireless sensor that reports its chime."""
    if isinstance(device, WirelessSensor) and device.chime_enabled is not None:
        return [VivintChimeEntity(device=device, hub=hub, entity_description=CHIME)]
    return []


class VivintChimeEntity(VivintBaseEntity, SelectEntity):
    """Whether a Vivint wireless sensor chimes, and with which sound."""

    device: WirelessSensor

    @property
    def current_option(self) -> str | None:
        """Return none if the chime is off, or its sound if that's a known one."""
        if not self.device.chime_enabled:
            return NO_CHIME
        chime = self.device.chime
        if chime is None or chime == SensorChime.UNKNOWN:
            return None
        return chime.name.lower()

    async def async_select_option(self, option: str) -> None:
        """Turn the chime off, or on with the chosen sound."""
        if option == NO_CHIME:
            await self.device.disable_chime()
        else:
            await self.device.set_chime(SensorChime[option.upper()])
