"""Button platform for Hikvision Doorbell."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HikvisionConfigEntry
from .entity import HikvisionDoorbellEntity
from .hub import DoorbellHub

PARALLEL_UPDATES = 1


class HikvisionDoorbellButton(HikvisionDoorbellEntity, ButtonEntity):
    """Generic async button backed by DoorbellHub."""

    def __init__(
        self,
        hub: DoorbellHub,
        unique_suffix: str,
        name: str,
        press_fn: Callable[[], Awaitable[Any]],
        *,
        attrs_fn: Callable[[], dict[str, Any]] | None = None,
        device_info: DeviceInfo | None = None,
        icon: str | None = None,
        device_class: ButtonDeviceClass | None = None,
        entity_category: EntityCategory | None = None,
    ) -> None:
        super().__init__(hub, unique_suffix, name, device_info=device_info, icon=icon)
        self._press_fn = press_fn
        self._attrs_fn = attrs_fn
        if device_class is not None:
            self._attr_device_class = device_class
        if entity_category is not None:
            self._attr_entity_category = entity_category

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        return self._attrs_fn() if self._attrs_fn else None

    async def async_press(self) -> None:
        await self._async_run_action(self._press_fn())


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell buttons."""
    hub: DoorbellHub = entry.runtime_data
    async def _press_take_snapshot() -> None:
        data = await hub.async_take_snapshot()
        if not data:
            raise HomeAssistantError(f"Failed to capture snapshot from {hub.config.name}")

    entities: list[ButtonEntity] = []
    if not hub.is_standalone_extension:
        entities.extend(
            [
                HikvisionDoorbellButton(
                    hub,
                    "reboot",
                    "Reboot",
                    hub.async_reboot,
                    device_class=ButtonDeviceClass.RESTART,
                ),
                HikvisionDoorbellButton(
                    hub,
                    "reject_call",
                    "Reject call",
                    lambda: hub.async_call_signal("reject", 3),
                    icon="mdi:phone-cancel",
                ),
                HikvisionDoorbellButton(
                    hub,
                    "hangup_call",
                    "Hangup call",
                    lambda: hub.async_call_signal("hangUp", 5),
                    icon="mdi:phone-cancel",
                ),
                HikvisionDoorbellButton(
                    hub,
                    "answer_call",
                    "Answer call",
                    lambda: hub.async_call_signal("answer", 2),
                    icon="mdi:phone-check",
                ),
                HikvisionDoorbellButton(
                    hub,
                    "caller_info",
                    "Caller info",
                    hub.async_caller_info,
                    attrs_fn=lambda: hub.caller_info_attributes,
                    icon="mdi:phone-log",
                ),
                HikvisionDoorbellButton(
                    hub,
                    "call_status",
                    "Call status",
                    hub.async_call_status,
                    attrs_fn=lambda: hub.call_status_attributes,
                    icon="mdi:phone-log",
                ),
                HikvisionDoorbellButton(
                    hub,
                    "take_snapshot",
                    "Take Snapshot",
                    _press_take_snapshot,
                    icon="mdi:camera",
                ),
            ]
        )

    if hub.is_indoor and not hub.is_standalone_extension:
        if hub.config.scenes:
            entities.extend(
                [
                    HikvisionDoorbellButton(
                        hub, "at_home", "At home", lambda: hub.async_set_scene("atHome"), icon="mdi:shield-home"
                    ),
                    HikvisionDoorbellButton(
                        hub, "go_out", "Go out", lambda: hub.async_set_scene("goOut"), icon="mdi:shield-lock"
                    ),
                    HikvisionDoorbellButton(
                        hub, "go_to_bed", "Go to bed", lambda: hub.async_set_scene("goToBed"), icon="mdi:shield-moon"
                    ),
                    HikvisionDoorbellButton(
                        hub, "custom", "Custom", lambda: hub.async_set_scene("custom"), icon="mdi:shield-star"
                    ),
                    HikvisionDoorbellButton(
                        hub, "setupAlarm", "Alarm on", lambda: hub.async_set_alarm_control("setupAlarm"), icon="mdi:alarm"
                    ),
                    HikvisionDoorbellButton(
                        hub, "closeAlarm", "Alarm off", lambda: hub.async_set_alarm_control("closeAlarm"), icon="mdi:alarm-off"
                    ),
                ]
            )

        entities.extend(
            [
                HikvisionDoorbellButton(
                    hub, "send_notice", "Send notice", hub.async_send_notice, icon="mdi:message-text"
                ),
                HikvisionDoorbellButton(
                    hub, "call_on", "Call On", hub.async_call_on, icon="mdi:bell-ring"
                ),
                HikvisionDoorbellButton(
                    hub, "call_off", "Call Off", hub.async_call_off, icon="mdi:bell-off"
                ),
                HikvisionDoorbellButton(
                    hub, "broadcast_on", "Broadcast On", hub.async_broadcast_on, icon="mdi:bell-ring"
                ),
                HikvisionDoorbellButton(
                    hub, "broadcast_off", "Broadcast Off", hub.async_broadcast_off, icon="mdi:bell-off"
                ),
            ]
        )

    um = hub.user_manager
    if um is not None:
        if um.users_supported:
            entities.extend(
                [
                    HikvisionDoorbellButton(
                        hub,
                        "users_save",
                        "Users - Save user",
                        lambda: hub.async_run_sdk(um.save_user, True),
                        device_info=hub.users_device_info,
                        icon="mdi:content-save",
                        entity_category=EntityCategory.CONFIG,
                    ),
                    HikvisionDoorbellButton(
                        hub,
                        "users_delete",
                        "Users - Delete user",
                        lambda: hub.async_run_sdk(um.delete_user, True),
                        device_info=hub.users_device_info,
                        icon="mdi:account-remove",
                        entity_category=EntityCategory.CONFIG,
                    ),
                    HikvisionDoorbellButton(
                        hub,
                        "users_refresh",
                        "Users - Refresh users",
                        lambda: hub.async_run_sdk(um.refresh_users, True),
                        device_info=hub.users_device_info,
                        icon="mdi:refresh",
                        entity_category=EntityCategory.CONFIG,
                    ),
                ]
            )
        if um.passwords_supported:
            entities.extend(
                [
                    HikvisionDoorbellButton(
                        hub,
                        "refresh_passwords",
                        "Passwords - Refresh door password status",
                        lambda: hub.async_run_sdk(um.refresh_password_status, True),
                        device_info=hub.passwords_device_info,
                        icon="mdi:refresh",
                        entity_category=EntityCategory.CONFIG,
                    ),
                    HikvisionDoorbellButton(
                        hub,
                        "save_door_password",
                        "Passwords - Save door password",
                        lambda: hub.async_run_sdk(um.save_password_slot, True),
                        device_info=hub.passwords_device_info,
                        icon="mdi:content-save",
                        entity_category=EntityCategory.CONFIG,
                    ),
                    HikvisionDoorbellButton(
                        hub,
                        "delete_door_password",
                        "Passwords - Delete door password",
                        lambda: hub.async_run_sdk(um.delete_password_slot, True),
                        device_info=hub.passwords_device_info,
                        icon="mdi:delete",
                        entity_category=EntityCategory.CONFIG,
                    ),
                ]
            )

    ext = hub.indoor_extension
    if ext is not None:
        entities.extend(
            [
                HikvisionDoorbellButton(
                    hub,
                    "indoor_ext_answer_call",
                    "Answer call",
                    ext.async_answer,
                    device_info=hub.extension_device_info,
                    icon="mdi:phone-check",
                ),
                HikvisionDoorbellButton(
                    hub,
                    "indoor_ext_reject_call",
                    "Reject call",
                    ext.async_reject,
                    device_info=hub.extension_device_info,
                    icon="mdi:phone-cancel",
                ),
                HikvisionDoorbellButton(
                    hub,
                    "indoor_ext_hangup_call",
                    "Hangup call",
                    ext.async_hangup,
                    device_info=hub.extension_device_info,
                    icon="mdi:phone-hangup",
                ),
                HikvisionDoorbellButton(
                    hub,
                    "indoor_ext_reregister",
                    "Re-register",
                    ext.async_reregister,
                    device_info=hub.extension_device_info,
                    icon="mdi:refresh",
                    entity_category=EntityCategory.CONFIG,
                ),
            ]
        )

    async_add_entities(entities)
