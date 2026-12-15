"""Number platform for Hikvision Doorbell (audio volumes & motion sensitivity)."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HikvisionConfigEntry
from .entity import HikvisionDoorbellEntity
from .hub import DoorbellHub

PARALLEL_UPDATES = 1


class HikvisionVolumeNumber(HikvisionDoorbellEntity, NumberEntity):
    """Audio output or talk volume slider."""

    _attr_mode = NumberMode.SLIDER
    _attr_native_step = 1.0

    def __init__(
        self,
        hub: DoorbellHub,
        tag: str,
        key: str,
        label: str,
        icon: str,
        min_val: int,
        max_val: int,
    ) -> None:
        super().__init__(hub, key, label, icon=icon)
        self._tag = tag
        self._attr_native_min_value = float(min_val)
        self._attr_native_max_value = float(max_val)

    @property
    def native_value(self) -> float | None:
        cap = self._hub.audio_caps.get(self._tag)
        return float(cap["value"]) if cap and "value" in cap else None

    async def async_set_native_value(self, value: float) -> None:
        await self._async_run_action(self._hub.async_set_volume(self._tag, int(value)))


class HikvisionMotionSensitivityNumber(HikvisionDoorbellEntity, NumberEntity):
    """Outdoor station motion detection sensitivity slider."""

    _attr_mode = NumberMode.SLIDER
    _attr_native_step = 1.0

    def __init__(self, hub: DoorbellHub, min_val: int, max_val: int) -> None:
        super().__init__(hub, "motion_sensitivity", "Motion sensitivity", icon="mdi:tune-variant")
        self._attr_native_min_value = float(min_val)
        self._attr_native_max_value = float(max_val)

    @property
    def native_value(self) -> float | None:
        return (
            float(self._hub.motion_sensitivity)
            if self._hub.motion_sensitivity is not None
            else None
        )

    async def async_set_native_value(self, value: float) -> None:
        await self._async_run_action(self._hub.async_set_motion_sensitivity(int(value)))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell number entities."""
    hub: DoorbellHub = entry.runtime_data
    entities: list[NumberEntity] = []

    for tag, key, label, icon in (
        ("volume", "audio_output_volume", "Audio output volume", "mdi:volume-high"),
        ("talkVolume", "talk_volume", "Talk volume", "mdi:microphone"),
    ):
        cap = hub.audio_caps.get(tag)
        if cap:
            entities.append(
                HikvisionVolumeNumber(hub, tag, key, label, icon, cap["min"], cap["max"])
            )

    if (
        not hub.is_indoor
        and isinstance(hub.motion_settings, dict)
        and "sensitivity" in hub.motion_settings
    ):
        entities.append(
            HikvisionMotionSensitivityNumber(
                hub,
                int(hub.motion_settings["sensitivity_min"]),
                int(hub.motion_settings["sensitivity_max"]),
            )
        )

    async_add_entities(entities)
