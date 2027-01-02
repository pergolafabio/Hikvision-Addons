"""Constants for the Hikvision Doorbell custom component."""

from __future__ import annotations

from typing import Optional, TypedDict

from homeassistant.const import Platform

from .sdk.hcnetsdk import VideoInterComAlarmType, VideoInterComEventType

DOMAIN = "hikvision_doorbell"

PLATFORMS: list[Platform] = [
    Platform.CAMERA,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.EVENT,
    Platform.IMAGE,
    Platform.SWITCH,
    Platform.LOCK,
    Platform.BUTTON,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.TEXT,
    Platform.DATETIME,
]

# Config entry data / options keys
CONF_NAME = "name"
CONF_HOST = "ip"
CONF_PORT = "port"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_OUTPUT_RELAYS = "output_relays"
CONF_SNAPSHOT = "snapshot"
CONF_EVENT_SNAPSHOT = "event_snapshot"
CONF_PRIVACY_MODE = "privacy_mode"
CONF_SCENES = "scenes"
CONF_ONLINE_SENSOR = "online_sensor"
CONF_CALL_STATE_POLL = "call_state_poll"
CONF_SCENE_STATE_POLL = "scene_state_poll"
CONF_ALARM_STATE_POLL = "alarm_state_poll"
CONF_SDK_LOG_LEVEL = "sdk_log_level"
CONF_REGISTER_INDOOR_EXTENSION = "register_indoor_extension"
CONF_REGISTER_VIRTUAL_INDOOR = "register_virtual_indoor"
CONF_EXTENSION_REREGISTER_INTERVAL = "extension_reregister_interval"
CONF_ENTRY_TYPE = "entry_type"
CONF_SIP_SERVER_PORT = "sip_server_port"
CONF_REG_NUMBER = "reg_number"
CONF_EXTENSION_SERIAL = "serial_number"
CONF_AUTO_PROVISION_HTTP = "auto_provision_http"
CONF_HTTP_PORT = "http_port"
CONF_HTTP_USERNAME = "http_username"
CONF_HTTP_PASSWORD = "http_password"

ENTRY_TYPE_DEVICE = "device"
ENTRY_TYPE_VIRTUAL_INDOOR = "virtual_indoor"
ENTRY_TYPE_VIRTUAL_INDOOR_STATION = "virtual_indoor_station"

VIRTUAL_INDOOR_PLATFORMS: list[Platform] = [
    Platform.CAMERA,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.EVENT,
]

# Defaults (identical to addon)
DEFAULT_PORT = 8000
DEFAULT_HTTP_PORT = 80
DEFAULT_SIP_SERVER_PORT = 5065
DEFAULT_AUTO_PROVISION_HTTP = False
DEFAULT_REG_NUMBER = "10000000005"
DEFAULT_EXTENSION_SERIAL = "Q12345678"
DEFAULT_STATION_REG_NUMBER = "10010110001"
DEFAULT_STATION_SERIAL = "J11222333"
DEFAULT_SNAPSHOT = True
DEFAULT_EVENT_SNAPSHOT = True
DEFAULT_PRIVACY_MODE = False
DEFAULT_SCENES = False
DEFAULT_ONLINE_SENSOR = False
DEFAULT_SCENE_STATE_POLL = 15
DEFAULT_ALARM_STATE_POLL = 15
DEFAULT_SDK_LOG_LEVEL = "NONE"
DEFAULT_REGISTER_INDOOR_EXTENSION = False
DEFAULT_REGISTER_VIRTUAL_INDOOR = False
DEFAULT_EXTENSION_REREGISTER_INTERVAL = 5

MOTION_CLEAR_SECONDS = 15
RING_RESET_SECONDS = 60

# HA event bus names for device triggers / automations & Activity (Logbook)
EVENT_HIKVISION_DOORBELL = f"{DOMAIN}_event"
EVENT_HIKVISION_DOORBELL_ACTIVITY = f"{DOMAIN}_activity"

# Services
SERVICE_SEND_NOTICE = "send_notice"
SERVICE_CALL_ISAPI = "call_isapi"
SERVICE_CALL_SIGNAL = "call_signal"
SERVICE_BROADCAST_AUDIO = "broadcast_audio"
SERVICE_STOP_BROADCAST = "stop_broadcast"
SERVICE_TAKE_SNAPSHOT = "take_snapshot"
SERVICE_UNLOCK_DOOR = "unlock_door"


class DeviceTriggerMetadata(TypedDict, total=False):
    """Metadata describing a doorbell alarm/event."""

    name: str
    type: str
    subtype: str
    payload: dict[str, object]


DEVICE_TRIGGERS_DEFINITIONS: dict[VideoInterComAlarmType, DeviceTriggerMetadata] = {
    VideoInterComAlarmType.TAMPERING_ALARM: {
        "name": "tampering_alarm",
        "type": "alarm",
        "subtype": "tampering",
    },
    VideoInterComAlarmType.HIJACKING_ALARM: {
        "name": "hijacking_alarm",
        "type": "alarm",
        "subtype": "hijacking",
    },
    VideoInterComAlarmType.MULTIPLE_PASSWORD_UNLOCK_FAILURE_ALARM: {
        "name": "multiple_passwords_unlock_failure",
        "type": "alarm",
        "subtype": "password unlock failures",
    },
    VideoInterComAlarmType.SOS: {"name": "sos", "type": "SOS", "subtype": ""},
    VideoInterComAlarmType.INTERCOM: {"name": "intercom", "type": "Intercom", "subtype": ""},
    VideoInterComAlarmType.SMART_LOCK_FINGERPRINT_ALARM: {
        "name": "smart_lock_fingerprint_alarm",
        "type": "smart lock alarm",
        "subtype": "fingerprint",
    },
    VideoInterComAlarmType.SMART_LOCK_PASSWORD_ALARM: {
        "name": "smart_lock_password_alarm",
        "type": "smart lock alarm",
        "subtype": "password",
    },
    VideoInterComAlarmType.SMART_LOCK_DOOR_PRYING_ALARM: {
        "name": "smart_lock_door_prying_alarm",
        "type": "smart lock alarm",
        "subtype": "door prying",
    },
    VideoInterComAlarmType.SMART_LOCK_DOOR_LOCK_ALARM: {
        "name": "smart_lock_door_lock_alarm",
        "type": "smart lock alarm",
        "subtype": "door lock",
    },
    VideoInterComAlarmType.SMART_LOCK_LOW_BATTERY_ALARM: {
        "name": "smart_lock_low_battery_alarm",
        "type": "smart lock alarm",
        "subtype": "low battery",
    },
    VideoInterComAlarmType.BLACKLIST_ALARM: {
        "name": "smart_lock_blacklist_alarm",
        "type": "alarm",
        "subtype": "blacklist",
    },
    VideoInterComAlarmType.SMART_LOCK_DISCONNECTED: {
        "name": "smart_lock_disconnected",
        "type": "smart lock disconnected",
        "subtype": "",
    },
    VideoInterComAlarmType.ACCESS_CONTROL_TAMPERING_ALARM: {
        "name": "access_control_tampering_alarm",
        "type": "alarm",
        "subtype": "access control tampering alarm",
    },
    VideoInterComAlarmType.SOS_CANCELLED: {
        "name": "sos_cancelled",
        "type": "alarm",
        "subtype": "sos cancelled",
    },
    VideoInterComAlarmType.NO_MASK_ALARM: {
        "name": "no_mask_alarm",
        "type": "alarm",
        "subtype": "no mask alarm",
    },
    VideoInterComAlarmType.FIRE_INPUT_ALARM: {
        "name": "fire_input_alarm",
        "type": "alarm",
        "subtype": "fire input alarm",
    },
    VideoInterComAlarmType.FIRE_INPUT_RESTORED: {
        "name": "fire_input_restored",
        "type": "alarm",
        "subtype": "fire input restored",
    },
    VideoInterComAlarmType.TOILET_ALARM: {
        "name": "toilet_alarm",
        "type": "alarm",
        "subtype": "toilet alarm",
    },
    VideoInterComAlarmType.TOILET_ALARM_CANCELLED: {
        "name": "toilet_alarm_cancelled",
        "type": "alarm",
        "subtype": "toilet alarm cancelled",
    },
    VideoInterComAlarmType.DRESSING_REMINDER: {
        "name": "dressing_reminder",
        "type": "alarm",
        "subtype": "dressing reminder",
    },
    VideoInterComAlarmType.FACE_TEMPERATURE_ALARM: {
        "name": "face_temperature_alarm",
        "type": "alarm",
        "subtype": "face temperature alarm",
    },
    VideoInterComAlarmType.DRESSING_REMINDER_CANCELLED: {
        "name": "dressing_reminder_cancelled",
        "type": "force",
        "subtype": "dressing reminder cancelled",
    },
}

DEVICE_TRIGGERS_DEFINITIONS_EVENT: dict[VideoInterComEventType, DeviceTriggerMetadata] = {
    VideoInterComEventType.AUTHENTICATION_LOG: {
        "name": "authentication_log",
        "type": "event",
        "subtype": "authentication log",
    },
    VideoInterComEventType.ANNOUNCEMENT_READING_RECEIPT: {
        "name": "announcement_reading_receipt",
        "type": "event",
        "subtype": "announcement reading receipt",
    },
    VideoInterComEventType.UPLOAD_PLATE_INFO: {
        "name": "upload_plate_info",
        "type": "event",
        "subtype": "upload plate info",
    },
    VideoInterComEventType.DOOR_STATION_ISSUED_CARD_LOG: {
        "name": "door_station_issued_card_log",
        "type": "event",
        "subtype": "door station issued card log",
    },
    VideoInterComEventType.MASK_DETECT_EVENT: {
        "name": "mask_detect_event",
        "type": "event",
        "subtype": "mask detect event",
    },
}

EVENT_ENTITIES: dict[str, tuple[str, Optional[str], list[str]]] = {
    "ring": ("Ring", "doorbell", ["ring", "ringing"]),
    "video_intercom_alarm": (
        "Video intercom alarm",
        None,
        [
            *[metadata["name"] for metadata in DEVICE_TRIGGERS_DEFINITIONS.values()],
            "door open by external force",
        ],
    ),
    "video_intercom_event": (
        "Video intercom event",
        None,
        [
            "Door unlocked",
            "illegal_card_swiping_event",
            "magnetic door status",
            *[metadata["name"] for metadata in DEVICE_TRIGGERS_DEFINITIONS_EVENT.values()],
        ],
    ),
    "acs_alarm": (
        "Access control alarm",
        None,
        [
            "major_event minor_legal_card_pass",
            "major_event minor_face_verify_pass",
            "major_event minor_fingerprint_compare_pass",
        ],
    ),
    "isapi_alarm": ("ISAPI alarm", None, ["ISAPI isapi_event"]),
    "motion_detection": ("Motion detection", "motion", ["motion_detection"]),
}

EXTENSION_EVENT_TYPES: list[str] = [
    "registered",
    "unregistered",
    "registration_failed",
    "ringing",
    "answered",
    "rejected",
    "hangup",
    "cancelled",
    "call_ended",
    "timeout",
]
