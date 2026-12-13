"""Binary sensor platform for Hikvision Doorbell."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HikvisionConfigEntry
from .entity import HikvisionDoorbellEntity
from .hub import DoorbellHub

PARALLEL_UPDATES = 1


class HikvisionMotionBinarySensor(HikvisionDoorbellEntity, BinarySensorEntity):
    """Outdoor station motion binary sensor (auto-resets after 15s)."""

    _attr_device_class = BinarySensorDeviceClass.MOTION

    def __init__(self, hub: DoorbellHub) -> None:
        super().__init__(hub, "motion", "Motion")

    @property
    def is_on(self) -> bool:
        return self._hub.motion_detected

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._hub.motion_attributes


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell binary sensors."""
    hub: DoorbellHub = entry.runtime_data
    if not hub.is_indoor:
        async_add_entities([HikvisionMotionBinarySensor(hub)])
