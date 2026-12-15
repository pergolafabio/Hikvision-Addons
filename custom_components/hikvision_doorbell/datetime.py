"""DateTime platform for Hikvision Doorbell (User validity start/end)."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HikvisionConfigEntry
from .entity import HikvisionDoorbellEntity
from .hub import DoorbellHub

PARALLEL_UPDATES = 1


class HikvisionUserDateTime(HikvisionDoorbellEntity, DateTimeEntity):
    """Native HA DateTimeEntity for user validity start/end."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub: DoorbellHub, key: str, label: str, icon: str) -> None:
        super().__init__(
            hub,
            f"users_{key}",
            f"Users - {label}",
            device_info=hub.users_device_info,
            icon=icon,
        )
        self._key = key

    @property
    def native_value(self) -> datetime | None:
        return (
            self._hub.user_manager.get_datetime_field(self._key)
            if self._hub.user_manager
            else None
        )

    async def async_set_value(self, value: datetime) -> None:
        if self._hub.user_manager:
            self._run_sync_action(self._hub.user_manager.set_datetime_field, self._key, value)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell datetime entities."""
    hub: DoorbellHub = entry.runtime_data
    um = hub.user_manager
    if um is not None and um.users_supported:
        async_add_entities(
            [
                HikvisionUserDateTime(
                    hub,
                    "valid_from",
                    "Valid from (when not always valid)",
                    "mdi:calendar-start",
                ),
                HikvisionUserDateTime(
                    hub,
                    "valid_until",
                    "Valid until (when not always valid)",
                    "mdi:calendar-end",
                ),
            ]
        )
