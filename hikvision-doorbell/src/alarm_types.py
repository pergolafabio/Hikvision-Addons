"""What the alarms and the events of a video intercom are, by the numbers the devices send.

The names are part of the device triggers and of the log: renaming one breaks the automations that use it.
"""
from enum import Enum, IntEnum

ALARM_MOTION_DETECTION = 3
"""The alarm of a device that says it saw something move"""


class VideoInterComEventType(IntEnum):
    UNLOCK_LOG = 1
    ANNOUNCEMENT_READING_RECEIPT = 2
    AUTHENTICATION_LOG = 3
    UPLOAD_PLATE_INFO = 4
    ILLEGAL_CARD_SWIPING_EVENT = 5
    DOOR_STATION_ISSUED_CARD_LOG = 6
    MASK_DETECT_EVENT = 7
    MAGNETIC_DOOR_STATUS = 8


class VideoInterComAlarmType(IntEnum):
    ZONE_ALARM = 1
    TAMPERING_ALARM = 2
    HIJACKING_ALARM = 3
    MULTIPLE_PASSWORD_UNLOCK_FAILURE_ALARM = 4
    DOOR_NOT_OPEN = 5
    DOOR_NOT_CLOSED = 6
    SOS = 7
    INTERCOM = 8
    SMART_LOCK_FINGERPRINT_ALARM = 9    # fingerprint alarm for smart lock hijacking
    SMART_LOCK_PASSWORD_ALARM = 10      # password alarm for smart lock hijacking
    SMART_LOCK_DOOR_PRYING_ALARM = 11   # door prying alarm for smart lock
    SMART_LOCK_DOOR_LOCK_ALARM = 12     # door lock lock alarm for smart lock
    SMART_LOCK_LOW_BATTERY_ALARM = 13   # low battery alarm for smart lock
    BLACKLIST_ALARM = 14
    SMART_LOCK_DISCONNECTED = 15
    ACCESS_CONTROL_TAMPERING_ALARM = 16  # Access control security module tamper alarm
    DOORBELL_RINGING = 17
    DISMISS_INCOMING_CALL = 18
    SOS_CANCELLED = 19
    NO_MASK_ALARM = 20
    FIRE_INPUT_ALARM = 21
    FIRE_INPUT_RESTORED = 22
    DOOR_OPEN_BY_EXTERNAL_FORCE = 23
    TOILET_ALARM = 24
    TOILET_ALARM_CANCELLED = 25
    DRESSING_REMINDER = 26
    FACE_TEMPERATURE_ALARM = 27
    DRESSING_REMINDER_CANCELLED = 28


class UnlockType(Enum):
    PASSWORD = 1
    HIJACKING = 2
    CARD = 3
    HOUSEHOLDER = 4
    CENTER_PLATFORM = 5
    BLUETOOTH = 6
    QR_CODE = 7
    FACE = 8
    FINGERPRINT = 9
