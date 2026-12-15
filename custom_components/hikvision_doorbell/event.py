"""Event platform for Hikvision Doorbell."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HikvisionConfigEntry
from .const import EVENT_ENTITIES
from .entity import HikvisionDoorbellEntity
from .hub import DoorbellHub, signal_event_fired

PARALLEL_UPDATES = 1

_DEVICE_CLASS_MAP: dict[str, EventDeviceClass] = {
    "doorbell": EventDeviceClass.DOORBELL,
    "motion": EventDeviceClass.MOTION,
}


class HikvisionDoorbellEventEntity(HikvisionDoorbellEntity, EventEntity):
    """Native HA EventEntity for each Hikvision event category."""

    def __init__(
        self,
        hub: DoorbellHub,
        category: str,
        name: str,
        device_class: str | None,
        event_types: list[str],
    ) -> None:
        super().__init__(hub, f"event_{category}", name)
        self._category = category
        self._attr_event_types = list(event_types)
        if device_class and device_class in _DEVICE_CLASS_MAP:
            self._attr_device_class = _DEVICE_CLASS_MAP[device_class]

    async def async_added_to_hass(self) -> None:
        await EventEntity.async_added_to_hass(self)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_event_fired(self._hub.entry_id, self._category),
                self._handle_event,
            )
        )

    @callback
    def _handle_event(self, event_type: str, attributes: dict[str, Any]) -> None:
        if event_type not in self._attr_event_types:
            self._attr_event_types = [*self._attr_event_types, event_type]
        self._trigger_event(event_type, attributes)
        self.async_write_ha_state()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell event entities."""
    hub: DoorbellHub = entry.runtime_data
    entities = [
        HikvisionDoorbellEventEntity(hub, category, name, device_class, event_types)
        for category, (name, device_class, event_types) in EVENT_ENTITIES.items()
    ]
    async_add_entities(entities)
