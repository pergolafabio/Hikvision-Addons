"""The alarms of aiohikvision in the structures the handlers read"""
from datetime import UTC, datetime

import pytest
from aiohikvision.sdk.alarm_frames import DeviceAlarm, IntercomNotice, IntercomRecord, RawAlarm

import alarms
from sdk.hcnetsdk import (
    COMM_ALARM_V30,
    COMM_ALARM_VIDEO_INTERCOM,
    COMM_UPLOAD_VIDEO_INTERCOM_EVENT,
    NET_DVR_ALARMINFO_V30,
    NET_DVR_VIDEO_INTERCOM_ALARM,
    NET_DVR_VIDEO_INTERCOM_EVENT,
)

WHEN = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_motion():
    command, info = alarms.to_sdk(DeviceAlarm(3, channels=(1, 3)))

    assert command == COMM_ALARM_V30
    assert isinstance(info, NET_DVR_ALARMINFO_V30)
    assert info.dwAlarmType == 3
    assert list(info.byChannel[:4]) == [1, 0, 1, 0]


def test_ring():
    command, info = alarms.to_sdk(IntercomNotice(17, WHEN, "10010100000"))

    assert command == COMM_ALARM_VIDEO_INTERCOM
    assert isinstance(info, NET_DVR_VIDEO_INTERCOM_ALARM)
    assert info.byAlarmType == 17
    assert bytes(info.byDevNumber).rstrip(b"\0") == b"10010100000"
    time = info.struTime
    assert (time.wYear, time.byMonth, time.byDay, time.byHour, time.byMinute, time.bySecond) == (2026, 1, 2, 3, 4, 5)


def test_doors_and_zones_start_at_0():
    _, door = alarms.to_sdk(IntercomNotice(6, WHEN, door=2))
    _, zone = alarms.to_sdk(IntercomNotice(1, None, zone=1, zone_type=2))

    assert door.wLockID == 1
    assert (zone.uAlarmInfo.struZoneAlarm.dwZonendex, zone.uAlarmInfo.struZoneAlarm.byZoneType) == (0, 2)
    assert zone.struTime.wYear == 0


def test_unlock():
    command, info = alarms.to_sdk(IntercomRecord(1, WHEN, door=1, method=3, source="1234567890", picture=b"jpeg"))

    assert command == COMM_UPLOAD_VIDEO_INTERCOM_EVENT
    assert isinstance(info, NET_DVR_VIDEO_INTERCOM_EVENT)
    record = info.uEventInfo.struUnlockRecord
    assert (info.byEventType, record.wLockID, record.byUnlockType) == (1, 0, 3)
    assert record.controlSource_decoded() == "1234567890"
    assert info.picture == b"jpeg"


def test_unlock_by_the_add_on_has_the_same_control_source_as_with_the_sdk():
    _, info = alarms.to_sdk(IntercomRecord(1, WHEN, door=1, method=5, source="abcd"))

    assert info.uEventInfo.struUnlockRecord.controlSource() == "979899100"


@pytest.mark.parametrize("recognized, result", [(True, 1), (False, 2), (None, 0)])
def test_authentication(recognized, result):
    _, info = alarms.to_sdk(IntercomRecord(3, WHEN, recognized=recognized, source="1234567890"))

    record = info.uEventInfo.struAuthInfo
    assert record.byAuthResult == result
    assert bytes(record.byCardNo).rstrip(b"\0") == b"1234567890"
    assert info.picture is None


@pytest.mark.parametrize("code", [5, 6, 8])
def test_other_records(code):
    _, info = alarms.to_sdk(IntercomRecord(code, WHEN, source="1234567890"))

    assert info.byEventType == code
    assert bytes(info.uEventInfo.struSendCardInfo.byCardNo).rstrip(b"\0") == b"1234567890"


def test_a_long_text_is_cut():
    _, info = alarms.to_sdk(IntercomRecord(1, WHEN, door=1, method=1, source="x" * 100))

    record = info.uEventInfo.struUnlockRecord
    assert record.controlSource_decoded() == "x" * 32
    assert (record.dwPicDataLen, record.wLockID) == (0, 0)


def test_an_alarm_not_read():
    assert alarms.to_sdk(RawAlarm(0x1B1, b"secret")) is None
