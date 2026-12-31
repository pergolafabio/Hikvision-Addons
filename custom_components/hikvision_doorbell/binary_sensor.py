"""Binary sensor platform for Hikvision Doorbell."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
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


class HikvisionExtensionConnectedBinarySensor(HikvisionDoorbellEntity, BinarySensorEntity):
    """Connectivity sensor showing whether the virtual indoor extension is SIP-registered."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: DoorbellHub) -> None:
        super().__init__(
            hub,
            "indoor_ext_connected",
            "Connected",
            device_info=hub.extension_device_info,
            always_available=True,
        )

    @property
    def is_on(self) -> bool:
        ext = self._hub.indoor_extension
        return bool(ext.connected) if ext is not None else False

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        ext = self._hub.indoor_extension
        return ext.status_attributes if ext is not None else {}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell binary sensors."""
    hub: DoorbellHub = entry.runtime_data
    entities: list[BinarySensorEntity] = []
    if not hub.is_indoor:
        entities.append(HikvisionMotionBinarySensor(hub))
    if hub.indoor_extension is not None:
        entities.append(HikvisionExtensionConnectedBinarySensor(hub))
    if entities:
        async_add_entities(entities)
