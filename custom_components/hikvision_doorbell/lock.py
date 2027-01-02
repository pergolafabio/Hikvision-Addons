"""Lock platform for Hikvision Doorbell (door relays and indoor COM/A0 relays)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HikvisionConfigEntry
from .entity import HikvisionDoorbellEntity
from .hub import DoorbellHub

PARALLEL_UPDATES = 1


class HikvisionDoorLock(HikvisionDoorbellEntity, LockEntity):
    """Lock entity controlling a momentary door output relay."""

    def __init__(self, hub: DoorbellHub, door_id: int) -> None:
        super().__init__(hub, f"door_lock_{door_id}", f"Door {door_id + 1} lock")
        self._door_id = door_id

    @property
    def is_locked(self) -> bool:
        return not self._hub.door_states.get(self._door_id, False)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._hub.door_attributes.get(self._door_id, {})

    async def async_unlock(self, **kwargs: Any) -> None:
        await self._async_run_action(self._hub.async_unlock_door(self._door_id))

    async def async_lock(self, **kwargs: Any) -> None:
        self._hub.set_door_locked(self._door_id)


class HikvisionComLock(HikvisionDoorbellEntity, LockEntity):
    """Lock entity controlling an indoor station COM / A0 relay."""

    def __init__(self, hub: DoorbellHub, com_id: int) -> None:
        super().__init__(hub, f"com_lock_{com_id}", f"Com {com_id + 1} lock")
        self._com_id = com_id

    @property
    def is_locked(self) -> bool:
        return not self._hub.com_states.get(self._com_id, False)

    async def async_unlock(self, **kwargs: Any) -> None:
        await self._async_run_action(self._hub.async_set_com(self._com_id, True))

    async def async_lock(self, **kwargs: Any) -> None:
        await self._async_run_action(self._hub.async_set_com(self._com_id, False))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell lock entities."""
    hub: DoorbellHub = entry.runtime_data
    entities: list[LockEntity] = [
        HikvisionDoorLock(hub, door_id) for door_id in range(hub.num_doors)
    ]

    if hub.is_indoor:
        entities.extend(HikvisionComLock(hub, com_id) for com_id in range(hub.num_coms))

    if entities:
        async_add_entities(entities)
