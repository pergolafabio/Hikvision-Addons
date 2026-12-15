"""Text platform for Hikvision Doorbell."""

from __future__ import annotations

from typing import Any

from homeassistant.components.text import TextEntity, TextMode
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import HikvisionConfigEntry
from .entity import HikvisionDoorbellEntity
from .hub import DoorbellHub

PARALLEL_UPDATES = 1


class HikvisionIsapiText(HikvisionDoorbellEntity, TextEntity):
    """Execute raw ISAPI commands via text entity (METHOD URL [BODY])."""

    _attr_native_max = 255

    def __init__(self, hub: DoorbellHub) -> None:
        super().__init__(hub, "isapi_request", "ISAPI request")

    @property
    def native_value(self) -> str:
        return self._hub.isapi_request

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._hub.isapi_attributes

    async def async_set_value(self, value: str) -> None:
        await self._async_run_action(self._hub.async_call_isapi_command(value))


class HikvisionRestoredDraftText(HikvisionDoorbellEntity, RestoreEntity, TextEntity):
    """Restorable text input for indoor notice drafts and broadcast audio path."""

    _attr_native_max = 255

    def __init__(
        self,
        hub: DoorbellHub,
        unique_suffix: str,
        name: str,
        attr_name: str,
        *,
        icon: str | None = None,
    ) -> None:
        super().__init__(hub, unique_suffix, name, icon=icon)
        self._attr_name_on_hub = attr_name

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state and last_state.state not in ("unknown", "unavailable"):
            setattr(self._hub, self._attr_name_on_hub, last_state.state)

    @property
    def native_value(self) -> str:
        return getattr(self._hub, self._attr_name_on_hub, "")

    async def async_set_value(self, value: str) -> None:
        setattr(self._hub, self._attr_name_on_hub, value)
        self.async_write_ha_state()


class HikvisionUserText(HikvisionDoorbellEntity, TextEntity):
    """Text field in User Management (Name or Badge numbers)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_max = 255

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
    def native_value(self) -> str:
        return self._hub.user_manager.form.get(self._key, "") if self._hub.user_manager else ""

    async def async_set_value(self, value: str) -> None:
        if self._hub.user_manager:
            self._hub.user_manager.set_text_field(self._key, value)


class HikvisionPasswordValueText(HikvisionDoorbellEntity, TextEntity):
    """Masked password input for Door Password Management."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = TextMode.PASSWORD
    _attr_native_max = 32

    def __init__(self, hub: DoorbellHub) -> None:
        super().__init__(
            hub,
            "new_door_password",
            "Passwords - New door password",
            device_info=hub.passwords_device_info,
            icon="mdi:form-textbox-password",
        )

    @property
    def native_value(self) -> str:
        return self._hub.user_manager.masked_password_display if self._hub.user_manager else ""

    async def async_set_value(self, value: str) -> None:
        if self._hub.user_manager:
            self._hub.user_manager.set_password_value(value)


class HikvisionPasswordRemarksText(HikvisionDoorbellEntity, TextEntity):
    """Remarks/alias input for Door Password Management."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_max = 64

    def __init__(self, hub: DoorbellHub) -> None:
        super().__init__(
            hub,
            "password_remarks",
            "Passwords - Remarks",
            device_info=hub.passwords_device_info,
            icon="mdi:note-text",
        )

    @property
    def native_value(self) -> str:
        return (
            self._hub.user_manager.password_form.get("remarks", "")
            if self._hub.user_manager
            else ""
        )

    async def async_set_value(self, value: str) -> None:
        if self._hub.user_manager:
            self._hub.user_manager.set_password_remarks(value)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell text entities."""
    hub: DoorbellHub = entry.runtime_data
    entities: list[TextEntity] = [HikvisionIsapiText(hub)]

    if hub.is_indoor:
        entities.extend(
            [
                HikvisionRestoredDraftText(hub, "notice_text", "Notice text", "notice_text"),
                HikvisionRestoredDraftText(hub, "notice_image", "Notice JPEG", "notice_image"),
                HikvisionRestoredDraftText(
                    hub,
                    "broadcast_audio_path",
                    "Broadcast Audio Path",
                    "broadcast_audio_path",
                    icon="mdi:format-text",
                ),
            ]
        )

    um = hub.user_manager
    if um is not None:
        if um.users_supported:
            entities.extend(
                [
                    HikvisionUserText(hub, "name", "Name", "mdi:account"),
                    HikvisionUserText(
                        hub,
                        "card_no",
                        "Badge numbers (comma-separated)",
                        "mdi:card-account-details",
                    ),
                ]
            )
        if um.passwords_supported:
            entities.extend(
                [
                    HikvisionPasswordValueText(hub),
                    HikvisionPasswordRemarksText(hub),
                ]
            )

    async_add_entities(entities)
