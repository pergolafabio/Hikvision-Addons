"""Diagnostics support for Hikvision Doorbell (with automatic credential redaction)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import HikvisionConfigEntry
from .const import CONF_PASSWORD, CONF_USERNAME

TO_REDACT = {CONF_USERNAME, CONF_PASSWORD, "badges", "card_no", "cardNo", "control_source", "number"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HikvisionConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a Hikvision Doorbell config entry."""
    hub = entry.runtime_data
    um = hub.user_manager
    data: dict[str, Any] = {
        "entry": {
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
        "device": {
            "name": hub.config.name,
            "type": hub.doorbell._type.name,
            "is_indoor": hub.is_indoor,
            "model": hub.model,
            "sw_version": hub.sw_version,
            "hw_version": hub.hw_version,
            "num_doors": hub.num_doors,
            "num_coms": hub.num_coms,
            "audio_caps": hub.audio_caps,
            "backlight_mode": hub.backlight_mode,
            "motion_settings": hub.motion_settings,
        },
        "state": {
            "call_state": hub.call_state,
            "online_state": hub.online_state,
            "motion_detected": hub.motion_detected,
            "scene_state": hub.scene_state,
            "alarm_state": hub.alarm_state,
            "has_snapshot": hub.latest_snapshot_bytes is not None,
        },
        "user_management": {
            "users_supported": um.users_supported if um else False,
            "passwords_supported": um.passwords_supported if um else False,
            "users_count": um.users_count if um else 0,
            "passwords_count": um.passwords_count if um else 0,
        },
    }
    return async_redact_data(data, TO_REDACT)
