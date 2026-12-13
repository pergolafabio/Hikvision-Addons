"""Switch platform for Hikvision Doorbell."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HikvisionConfigEntry
from .entity import HikvisionDoorbellEntity
from .hub import DoorbellHub
from .user_manager import LOCK_LABELS, USER_LOCK_LABELS

PARALLEL_UPDATES = 1


class HikvisionDoorSwitch(HikvisionDoorbellEntity, SwitchEntity):
    """Momentary switch for a door output relay."""

    def __init__(self, hub: DoorbellHub, door_id: int) -> None:
        super().__init__(hub, f"door_relay_{door_id}", f"Door {door_id + 1} relay")
        self._door_id = door_id

    @property
    def is_on(self) -> bool:
        return self._hub.door_states.get(self._door_id, False)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._hub.door_attributes.get(self._door_id, {})

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_run_action(self._hub.async_unlock_door(self._door_id))

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._hub.door_states[self._door_id] = False
        self.async_write_ha_state()


class HikvisionComSwitch(HikvisionDoorbellEntity, SwitchEntity):
    """Switch for indoor station COM relay."""

    def __init__(self, hub: DoorbellHub, com_id: int) -> None:
        super().__init__(hub, f"com_relay_{com_id}", f"Com {com_id + 1} relay")
        self._com_id = com_id

    @property
    def is_on(self) -> bool:
        return self._hub.com_states.get(self._com_id, False)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_run_action(self._hub.async_set_com(self._com_id, True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_run_action(self._hub.async_set_com(self._com_id, False))


class HikvisionMotionDetectionSwitch(HikvisionDoorbellEntity, SwitchEntity):
    """Enable/disable motion detection on outdoor stations."""

    def __init__(self, hub: DoorbellHub) -> None:
        super().__init__(hub, "motion_detection", "Motion detection", icon="mdi:motion-sensor")

    @property
    def is_on(self) -> bool | None:
        return self._hub.motion_detection_enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_run_action(self._hub.async_set_motion_detection(True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_run_action(self._hub.async_set_motion_detection(False))


class HikvisionUserAlwaysValidSwitch(HikvisionDoorbellEntity, SwitchEntity):
    """Toggle Always valid for the selected user form."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub: DoorbellHub) -> None:
        super().__init__(
            hub,
            "users_always_valid",
            "Users - Always valid",
            device_info=hub.users_device_info,
            icon="mdi:calendar-check",
        )

    @property
    def is_on(self) -> bool:
        return bool(self._hub.user_manager and self._hub.user_manager.always_valid)

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self._hub.user_manager:
            self._hub.user_manager.set_always_valid(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._hub.user_manager:
            self._hub.user_manager.set_always_valid(False)


class HikvisionUserLockSwitch(HikvisionDoorbellEntity, SwitchEntity):
    """Mutually exclusive Lock 1 / Lock 2 switch for user management."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub: DoorbellHub, door_id: str, label: str) -> None:
        super().__init__(
            hub,
            f"users_lock_{door_id}",
            f"Users - {label}",
            device_info=hub.users_device_info,
            icon="mdi:lock",
        )
        self._door_id = door_id

    @property
    def is_on(self) -> bool:
        return bool(
            self._hub.user_manager and self._hub.user_manager.user_locks.get(self._door_id, False)
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self._hub.user_manager:
            self._hub.user_manager.set_user_lock(self._door_id, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._hub.user_manager:
            self._hub.user_manager.set_user_lock(self._door_id, False)


class HikvisionPasswordLockSwitch(HikvisionDoorbellEntity, SwitchEntity):
    """Mutually exclusive Lock 1 / Lock 2 switch for door password management."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub: DoorbellHub, lock_id: str, label: str) -> None:
        super().__init__(
            hub,
            f"password_lock_{lock_id}",
            f"Passwords - {label}",
            device_info=hub.passwords_device_info,
            icon="mdi:lock",
        )
        self._lock_id = lock_id

    @property
    def is_on(self) -> bool:
        return bool(
            self._hub.user_manager
            and self._hub.user_manager.password_locks.get(self._lock_id, False)
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self._hub.user_manager:
            self._hub.user_manager.set_password_lock(self._lock_id, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._hub.user_manager:
            self._hub.user_manager.set_password_lock(self._lock_id, False)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell switches."""
    hub: DoorbellHub = entry.runtime_data
    entities: list[SwitchEntity] = [
        HikvisionDoorSwitch(hub, door_id) for door_id in range(hub.num_doors)
    ]

    if hub.is_indoor:
        entities.extend(HikvisionComSwitch(hub, com_id) for com_id in range(hub.num_coms))

    if not hub.is_indoor and hub.motion_detection_enabled is not None:
        entities.append(HikvisionMotionDetectionSwitch(hub))

    um = hub.user_manager
    if um is not None:
        if um.users_supported:
            entities.append(HikvisionUserAlwaysValidSwitch(hub))
            for door_id, label in USER_LOCK_LABELS.items():
                entities.append(HikvisionUserLockSwitch(hub, door_id, label))
        if um.passwords_supported:
            for lock_id, label in LOCK_LABELS.items():
                entities.append(HikvisionPasswordLockSwitch(hub, lock_id, label))

    async_add_entities(entities)
