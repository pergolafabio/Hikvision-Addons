"""Sensor platform for Hikvision Doorbell."""

from __future__ import annotations

from typing import Any, Callable

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HikvisionConfigEntry
from .entity import HikvisionDoorbellEntity
from .hub import DoorbellHub

PARALLEL_UPDATES = 1


class HikvisionDoorbellSensor(HikvisionDoorbellEntity, SensorEntity):
    """Generic push-updated sensor backed by DoorbellHub."""

    def __init__(
        self,
        hub: DoorbellHub,
        unique_suffix: str,
        name: str,
        value_fn: Callable[[], Any],
        *,
        attrs_fn: Callable[[], dict[str, Any]] | None = None,
        device_info: DeviceInfo | None = None,
        icon: str | None = None,
        entity_category: EntityCategory | None = None,
        device_class: SensorDeviceClass | None = None,
        options: list[str] | None = None,
        always_available: bool = False,
    ) -> None:
        super().__init__(
            hub,
            unique_suffix,
            name,
            device_info=device_info,
            icon=icon,
            always_available=always_available,
        )
        self._value_fn = value_fn
        self._attrs_fn = attrs_fn
        if entity_category is not None:
            self._attr_entity_category = entity_category
        if device_class is not None:
            self._attr_device_class = device_class
        if options is not None:
            self._attr_options = options

    @property
    def native_value(self) -> Any:
        return self._value_fn()

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        return self._attrs_fn() if self._attrs_fn else None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell sensors."""
    hub: DoorbellHub = entry.runtime_data
    entities: list[SensorEntity] = []
    if not hub.is_standalone_extension:
        entities.append(
            HikvisionDoorbellSensor(
                hub,
                "call_state",
                "Call state",
                lambda: hub.call_state,
                attrs_fn=lambda: hub.call_attributes,
                icon="mdi:bell",
            )
        )

    if hub.config.online_sensor:
        entities.append(
            HikvisionDoorbellSensor(
                hub,
                "online_state",
                "Online state",
                lambda: hub.online_state,
                icon="mdi:cloud-check",
                entity_category=EntityCategory.DIAGNOSTIC,
                always_available=True,
            )
        )

    if hub.config.scenes and hub.is_indoor:
        entities.append(
            HikvisionDoorbellSensor(
                hub,
                "scene",
                "Scene",
                lambda: hub.scene_state,
                icon="mdi:shield",
            )
        )
        entities.append(
            HikvisionDoorbellSensor(
                hub,
                "alarm",
                "Alarm",
                lambda: hub.alarm_state,
                icon="mdi:alarm-check",
            )
        )

    um = hub.user_manager
    if um is not None:
        if um.users_supported:
            entities.append(
                HikvisionDoorbellSensor(
                    hub,
                    "users_count",
                    "Users - Count",
                    lambda: um.users_count,
                    attrs_fn=lambda: um.users_attributes,
                    device_info=hub.users_device_info,
                    icon="mdi:account-group",
                    entity_category=EntityCategory.DIAGNOSTIC,
                )
            )
            entities.append(
                HikvisionDoorbellSensor(
                    hub,
                    "users_last_result",
                    "Users - Last result",
                    lambda: um.users_last_result,
                    attrs_fn=lambda: um.users_last_result_attrs,
                    device_info=hub.users_device_info,
                    icon="mdi:information-outline",
                    entity_category=EntityCategory.DIAGNOSTIC,
                )
            )
        if um.passwords_supported:
            entities.append(
                HikvisionDoorbellSensor(
                    hub,
                    "door_passwords",
                    "Passwords - Door password status",
                    lambda: um.passwords_count,
                    attrs_fn=lambda: um.passwords_attributes,
                    device_info=hub.passwords_device_info,
                    icon="mdi:form-textbox-password",
                    entity_category=EntityCategory.DIAGNOSTIC,
                )
            )
            entities.append(
                HikvisionDoorbellSensor(
                    hub,
                    "passwords_last_result",
                    "Passwords - Last result",
                    lambda: um.passwords_last_result,
                    attrs_fn=lambda: um.passwords_last_result_attrs,
                    device_info=hub.passwords_device_info,
                    icon="mdi:information-outline",
                    entity_category=EntityCategory.DIAGNOSTIC,
                )
            )

    ext = hub.indoor_extension
    if ext is not None:
        entities.extend(
            [
                HikvisionDoorbellSensor(
                    hub,
                    "indoor_ext_registration",
                    "Registration status",
                    lambda: ext.registration_status,
                    attrs_fn=lambda: ext.status_attributes,
                    device_info=hub.extension_device_info,
                    icon="mdi:phone-check",
                    entity_category=EntityCategory.DIAGNOSTIC,
                    always_available=True,
                ),
                HikvisionDoorbellSensor(
                    hub,
                    "indoor_ext_call_state",
                    "Call state",
                    lambda: ext.call_state,
                    attrs_fn=lambda: ext.call_attributes,
                    device_info=hub.extension_device_info,
                    icon="mdi:bell-ring",
                    always_available=True,
                ),
                HikvisionDoorbellSensor(
                    hub,
                    "indoor_ext_last_call_result",
                    "Last call result",
                    lambda: ext.last_call_result,
                    attrs_fn=lambda: ext.last_call_attributes,
                    device_info=hub.extension_device_info,
                    icon="mdi:phone-log",
                    device_class=SensorDeviceClass.ENUM,
                    options=["answered", "rejected", "missed"],
                    always_available=True,
                ),
            ]
        )

    async_add_entities(entities)
