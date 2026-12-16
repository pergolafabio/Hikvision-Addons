"""The alarms aiohikvision reads, as the structures the event handlers get from Hikvision's SDK.

The handlers do not tell where an alarm came from, so the topics, entities and triggers are the same with and
without the SDK. The structures are plain memory: nothing here needs the SDK's libraries.
"""
from ctypes import Structure, memmove, sizeof
from datetime import datetime
from typing import Optional

from aiohikvision.sdk.alarm_frames import DeviceAlarm, IntercomNotice, IntercomRecord, PortAlarm, RecordCode

from sdk.hcnetsdk import (
    COMM_ALARM_V30,
    COMM_ALARM_VIDEO_INTERCOM,
    COMM_UPLOAD_VIDEO_INTERCOM_EVENT,
    NET_DVR_ALARMINFO_V30,
    NET_DVR_TIME_EX,
    NET_DVR_VIDEO_INTERCOM_ALARM,
    NET_DVR_VIDEO_INTERCOM_EVENT,
)


def to_sdk(alarm: PortAlarm) -> Optional[tuple[int, Structure]]:
    """Return the command and the structure the SDK hands over for an alarm; None for one that is not read."""
    if isinstance(alarm, DeviceAlarm):
        return COMM_ALARM_V30, _device_alarm(alarm)
    if isinstance(alarm, IntercomNotice):
        return COMM_ALARM_VIDEO_INTERCOM, _intercom_alarm(alarm)
    if isinstance(alarm, IntercomRecord):
        return COMM_UPLOAD_VIDEO_INTERCOM_EVENT, _intercom_event(alarm)
    return None


def _device_alarm(alarm: DeviceAlarm) -> NET_DVR_ALARMINFO_V30:
    info = NET_DVR_ALARMINFO_V30()
    info.dwAlarmType = alarm.number
    # An array with a byte for each channel, the first one at 0
    for channel in alarm.channels:
        info.byChannel[channel - 1] = 1
    return info


def _intercom_alarm(notice: IntercomNotice) -> NET_DVR_VIDEO_INTERCOM_ALARM:
    info = NET_DVR_VIDEO_INTERCOM_ALARM()
    info.dwSize = sizeof(info)
    info.struTime = _time(notice.time)
    _write(info.byDevNumber, notice.station)
    info.byAlarmType = notice.code
    # aiohikvision counts doors and zones from 1, the SDK from 0
    if notice.zone is not None:
        info.uAlarmInfo.struZoneAlarm.dwZonendex = notice.zone - 1
        info.uAlarmInfo.struZoneAlarm.byZoneType = notice.zone_type or 0
    if notice.door is not None:
        info.wLockID = notice.door - 1
    return info


def _intercom_event(record: IntercomRecord) -> NET_DVR_VIDEO_INTERCOM_EVENT:
    info = NET_DVR_VIDEO_INTERCOM_EVENT()
    info.dwSize = sizeof(info)
    info.struTime = _time(record.time)
    _write(info.byDevNumber, record.station)
    info.byEventType = record.code
    details = info.uEventInfo
    if record.code == RecordCode.UNLOCKED:
        details.struUnlockRecord.byUnlockType = record.method or 0
        details.struUnlockRecord.wLockID = (record.door or 1) - 1
        _write(details.struUnlockRecord.byControlSrc, record.source)
    elif record.code == RecordCode.AUTHENTICATED:
        # 1 let through, 2 refused, 0 when the device does not say
        details.struAuthInfo.byAuthResult = {True: 1, False: 2}.get(record.recognized, 0)
        _write(details.struAuthInfo.byCardNo, record.source)
    else:
        _write(details.struSendCardInfo.byCardNo, record.source)
    # Where event.py keeps the picture it copies from the SDK's memory
    info.picture = record.picture
    return info


def _time(when: Optional[datetime]) -> NET_DVR_TIME_EX:
    """Return the time as the device wrote it; all zeros without one."""
    if when is None:
        return NET_DVR_TIME_EX()
    return NET_DVR_TIME_EX(when.year, when.month, when.day, when.hour, when.minute, when.second, 0)


def _write(field, text: str) -> None:
    """Write a text in an array of bytes, cut to what fits."""
    data = text.encode("utf-8")[:sizeof(field)]
    memmove(field, data, len(data))
