"""Select platform for Hikvision Doorbell."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HikvisionConfigEntry
from .entity import HikvisionDoorbellEntity
from .hub import DoorbellHub

PARALLEL_UPDATES = 1


class HikvisionBacklightModeSelect(HikvisionDoorbellEntity, SelectEntity):
    """Select outdoor station backlight mode (on/off/auto)."""

    _attr_options = ["on", "off", "auto"]

    def __init__(self, hub: DoorbellHub) -> None:
        super().__init__(hub, "backlight_mode_select", "Backlight Mode", icon="mdi:brightness-4")

    @property
    def current_option(self) -> str | None:
        return self._hub.backlight_mode

    async def async_select_option(self, option: str) -> None:
        await self._async_run_action(self._hub.async_set_backlight_mode(option))


class HikvisionUserSelect(HikvisionDoorbellEntity, SelectEntity):
    """Select an existing user or 'New user' in User Management."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub: DoorbellHub) -> None:
        super().__init__(
            hub,
            "users_user",
            "Users - Select user",
            device_info=hub.users_device_info,
            icon="mdi:account-search",
        )

    @property
    def options(self) -> list[str]:
        return list(self._hub.user_manager.user_options) if self._hub.user_manager else []

    @property
    def current_option(self) -> str | None:
        return self._hub.user_manager.selected_user if self._hub.user_manager else None

    async def async_select_option(self, option: str) -> None:
        if self._hub.user_manager:
            await self._async_run_action(
                self._hub.async_run_sdk(self._hub.user_manager.load_user, option, True)
            )


class HikvisionPasswordSlotSelect(HikvisionDoorbellEntity, SelectEntity):
    """Select a public door password slot in Door Password Management."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hub: DoorbellHub) -> None:
        super().__init__(
            hub,
            "password_slot",
            "Passwords - Select door password",
            device_info=hub.passwords_device_info,
            icon="mdi:form-textbox-password",
        )

    @property
    def options(self) -> list[str]:
        return list(self._hub.user_manager.password_options) if self._hub.user_manager else []

    @property
    def current_option(self) -> str | None:
        return self._hub.user_manager.selected_password_slot if self._hub.user_manager else None

    async def async_select_option(self, option: str) -> None:
        if self._hub.user_manager:
            await self._async_run_action(
                self._hub.async_run_sdk(
                    self._hub.user_manager.load_password_slot, option, True
                )
            )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell select entities."""
    hub: DoorbellHub = entry.runtime_data
    entities: list[SelectEntity] = []

    if not hub.is_indoor:
        entities.append(HikvisionBacklightModeSelect(hub))

    um = hub.user_manager
    if um is not None:
        if um.users_supported:
            entities.append(HikvisionUserSelect(hub))
        if um.passwords_supported:
            entities.append(HikvisionPasswordSlotSelect(hub))

    async_add_entities(entities)
