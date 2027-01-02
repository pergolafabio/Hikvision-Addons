"""Describe Hikvision Doorbell events in Home Assistant Activity (Logbook)."""

from __future__ import annotations

from collections.abc import Callable
import json
from typing import Any

from homeassistant.components.logbook import LOGBOOK_ENTRY_MESSAGE, LOGBOOK_ENTRY_NAME
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN, EVENT_HIKVISION_DOORBELL, EVENT_HIKVISION_DOORBELL_ACTIVITY

LOGBOOK_ENTRY_ICON = "icon"


def _humanize(value: str) -> str:
    """Turn enum/identifier strings into readable text."""
    return value.replace("_", " ").strip()


def _format_door_label(data: dict[str, Any]) -> str:
    """Return a 1-based door label such as 'Door 1'."""
    door_id = data.get("door_id")
    if isinstance(door_id, int) and door_id > 0:
        return f"Door {door_id}"
    subtype = str(data.get("subtype") or "")
    if subtype.lower().startswith("door "):
        raw = subtype[5:].strip()
        if raw.isdigit():
            return f"Door {int(raw) + 1}"
    return "Door"


def _describe_video_intercom_event(event_type: str, data: dict[str, Any]) -> tuple[str, str]:
    if event_type == "Door unlocked":
        door_label = _format_door_label(data)
        unlock_type = data.get("unlock_type")
        user_name = data.get("name")
        number = data.get("number")
        control_source = data.get("control_source")

        msg = f"{door_label} unlocked"
        if unlock_type:
            msg += f" via {unlock_type}"
        if user_name:
            msg += f" by {user_name}"
        detail = number or control_source
        if detail:
            msg += f" ({detail})"
        return msg, "mdi:door-open"

    if event_type == "illegal_card_swiping_event":
        src = data.get("control_source")
        msg = f"Illegal card swiped (source: {src})" if src else "Illegal card swiped"
        return msg, "mdi:credit-card-remove"

    if event_type == "magnetic door status":
        door_id = data.get("door_id")
        msg = (
            f"Magnetic door status changed on Door {door_id}"
            if door_id
            else "Magnetic door status changed"
        )
        return msg, "mdi:door"

    label = data.get("subtype") or _humanize(event_type)
    return f"Video intercom event: {label}", "mdi:intercom"


def _describe_video_intercom_alarm(event_type: str, data: dict[str, Any]) -> tuple[str, str]:
    zone_number = data.get("zone_number")
    zone_type = data.get("zone_type")
    if zone_number is not None or event_type.startswith("Zone "):
        label = f"Zone {zone_number}" if zone_number is not None else event_type
        msg = f"{label} alarm ({zone_type})" if zone_type else f"{label} alarm"
        return msg, "mdi:alarm-light"

    if event_type.startswith(("door_not_open_", "door_not_closed_")):
        door_label = data.get("subtype") or "Door"
        kind = data.get("type") or ("not open" if "not_open" in event_type else "not closed")
        return f"{door_label} alarm: {kind}", "mdi:door-open"

    if event_type == "door open by external force":
        door_id = data.get("door_id")
        msg = (
            f"Door {door_id} opened by external force"
            if door_id
            else "Door opened by external force"
        )
        return msg, "mdi:alert"

    kind = str(data.get("type") or "").strip()
    sub = str(data.get("subtype") or "").strip()
    if kind and sub and kind.lower() not in sub.lower():
        msg = f"{kind.capitalize()}: {sub}"
    else:
        msg = f"Video intercom alarm: {sub or kind or _humanize(event_type)}"
    return msg, "mdi:alarm-light"


def _describe_acs_alarm(event_type: str, data: dict[str, Any]) -> tuple[str, str]:
    major = str(data.get("major") or "")
    minor = str(data.get("minor") or "")
    if not major and not minor and " " in event_type:
        major, minor = event_type.split(" ", 1)

    major_clean = _humanize(major.removeprefix("major_").removeprefix("MAJOR_")).lower()
    minor_clean = _humanize(minor.removeprefix("minor_").removeprefix("MINOR_")).lower()

    if major_clean and minor_clean:
        msg = f"Access control ({major_clean}): {minor_clean}"
    else:
        msg = f"Access control: {_humanize(event_type)}"

    door = data.get("door")
    if isinstance(door, int) and door > 0:
        msg += f" on Door {door}"

    details: list[str] = []
    employee_id = data.get("employee_id")
    if isinstance(employee_id, int) and employee_id > 0:
        details.append(f"employee {employee_id}")
    card_no = data.get("card_no")
    if card_no:
        details.append(f"card {card_no}")
    if details:
        msg += f" ({', '.join(details)})"

    return msg, "mdi:shield-account"


def _describe_isapi_alarm(event_type: str, data: dict[str, Any]) -> tuple[str, str]:
    subtype = str(data.get("subtype") or event_type)
    raw_data = data.get("data")
    extra: list[str] = []
    if isinstance(raw_data, str) and raw_data.strip().startswith("{"):
        try:
            parsed = json.loads(raw_data)
            if isinstance(parsed, dict):
                if parsed.get("channelID") is not None:
                    extra.append(f"channel {parsed['channelID']}")
                if parsed.get("eventState"):
                    extra.append(str(parsed["eventState"]))
                if parsed.get("eventDescription"):
                    extra.append(str(parsed["eventDescription"]))
        except Exception:
            pass
    msg = f"ISAPI alarm: {subtype}"
    if extra:
        msg += f" ({', '.join(extra)})"
    return msg, "mdi:bell-alert"


def _describe_indoor_extension_event(event_type: str, data: dict[str, Any]) -> tuple[str, str]:
    originator = data.get("originator") or data.get("caller")
    channel = data.get("channel")
    reg_number = data.get("reg_number")
    panel_ip = data.get("panel_ip")
    is_station = data.get("target_mode") == "outdoor_station"
    role = "virtual indoor station" if is_station else "indoor extension"

    if event_type == "registered":
        parts: list[str] = []
        if channel is not None:
            parts.append(f"channel {channel}")
        if reg_number:
            parts.append(f"SIP {reg_number}")
        detail = ", ".join(parts)
        if panel_ip:
            detail = f"{detail} on {panel_ip}" if detail else f"on {panel_ip}"
        msg = f"SIP registered {role} ({detail})" if detail else f"SIP registered {role}"
        return msg, "mdi:lan-connect"
    if event_type == "unregistered":
        detail = f" (SIP {reg_number})" if reg_number else ""
        return f"SIP unregistered {role}{detail}", "mdi:lan-disconnect"
    if event_type == "registration_failed":
        reason = data.get("reason")
        parts = []
        if reg_number:
            parts.append(f"SIP {reg_number}")
        if reason:
            parts.append(str(reason))
        detail = f" ({', '.join(parts)})" if parts else ""
        return f"SIP {role} registration failed{detail}", "mdi:alert-circle"
    if event_type == "ringing":
        msg = f"Incoming call from {originator}" if originator else "Incoming call"
        return msg, "mdi:bell-ring"
    if event_type == "answered":
        msg = f"Call answered (from {originator})" if originator else "Call answered"
        return msg, "mdi:phone-in-talk"
    if event_type == "rejected":
        msg = f"Call rejected (from {originator})" if originator else "Call rejected"
        return msg, "mdi:phone-cancel"
    if event_type in ("hangup", "cancelled", "call_ended", "timeout"):
        label = {
            "hangup": "Call hung up",
            "cancelled": "Call cancelled",
            "call_ended": "Call ended",
            "timeout": "Call missed",
        }[event_type]
        duration = data.get("duration")
        parts: list[str] = []
        if originator:
            parts.append(f"from {originator}")
        if isinstance(duration, (int, float)) and duration > 0:
            parts.append(f"{round(duration)}s")
        msg = f"{label} ({', '.join(parts)})" if parts else label
        icon = "mdi:phone-missed" if event_type == "timeout" else "mdi:phone-hangup"
        return msg, icon
    return f"Virtual indoor: {_humanize(event_type)}", "mdi:phone"


@callback
def async_describe_events(
    hass: HomeAssistant,
    async_describe_event: Callable[[str, str, Callable[[Event], dict[str, str]]], None],
) -> None:
    """Describe Hikvision Doorbell logbook events."""
    dev_reg = dr.async_get(hass)

    def _resolve_name(data: dict[str, Any]) -> str:
        device_id = data.get(ATTR_DEVICE_ID)
        device = dev_reg.async_get(device_id) if device_id else None
        if device is not None:
            return device.name_by_user or device.name or "Hikvision Doorbell"
        return str(data.get("doorbell") or "Hikvision Doorbell")

    @callback
    def async_describe_doorbell_event(event: Event) -> dict[str, str]:
        """Describe a hikvision_doorbell_event in Home Assistant Activity."""
        data = event.data
        name = _resolve_name(data)

        category = str(data.get("category") or "")
        event_type = str(data.get("event_type") or "")

        if category == "video_intercom_event":
            message, icon = _describe_video_intercom_event(event_type, data)
        elif category == "video_intercom_alarm":
            message, icon = _describe_video_intercom_alarm(event_type, data)
        elif category == "acs_alarm":
            message, icon = _describe_acs_alarm(event_type, data)
        elif category == "isapi_alarm":
            message, icon = _describe_isapi_alarm(event_type, data)
        elif category == "indoor_extension":
            message, icon = _describe_indoor_extension_event(event_type, data)
        elif category == "ring":
            originator = data.get("originator") or data.get("caller")
            dev_num = data.get("device_number")
            if originator:
                message = f"Doorbell ringing from {originator}"
            elif dev_num and dev_num != "unknown_device":
                message = f"Doorbell ringing (device {dev_num})"
            else:
                message = "Doorbell ringing"
            icon = "mdi:bell-ring"
        elif category == "motion_detection":
            message = "Motion detected"
            icon = "mdi:motion-sensor"
        else:
            message = f"{_humanize(category)}: {_humanize(event_type)}".strip(": ")
            icon = "mdi:bell-outline"

        return {
            LOGBOOK_ENTRY_NAME: name,
            LOGBOOK_ENTRY_MESSAGE: message,
            LOGBOOK_ENTRY_ICON: icon,
        }

    @callback
    def async_describe_activity_event(event: Event) -> dict[str, str]:
        """Describe a hikvision_doorbell_activity (error/warning/connection) entry."""
        data = event.data
        name = _resolve_name(data)
        level = str(data.get("level") or "info").lower()
        raw_message = str(data.get("message") or "").strip()

        custom_icon = data.get("icon")
        if level == "error":
            icon = str(custom_icon or "mdi:alert-circle")
            message = (
                raw_message
                if raw_message.lower().startswith(("error", "failed"))
                else f"Error: {raw_message}"
            )
        elif level == "warning":
            default_icon = "mdi:lan-disconnect" if "offline" in raw_message.lower() else "mdi:alert"
            icon = str(custom_icon or default_icon)
            message = (
                raw_message
                if raw_message.lower().startswith(("warning", "device went offline"))
                else f"Warning: {raw_message}"
            )
        else:
            lower = raw_message.lower()
            default_icon = (
                "mdi:lan-connect"
                if ("connected" in lower or "online" in lower)
                else "mdi:information-outline"
            )
            icon = str(custom_icon or default_icon)
            message = raw_message

        return {
            LOGBOOK_ENTRY_NAME: name,
            LOGBOOK_ENTRY_MESSAGE: message,
            LOGBOOK_ENTRY_ICON: icon,
        }

    async_describe_event(DOMAIN, EVENT_HIKVISION_DOORBELL, async_describe_doorbell_event)
    async_describe_event(
        DOMAIN, EVENT_HIKVISION_DOORBELL_ACTIVITY, async_describe_activity_event
    )
