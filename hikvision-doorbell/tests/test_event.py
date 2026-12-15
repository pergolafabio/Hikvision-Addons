import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
import pytest
from aiohikvision.isapi.wire.feed import FeedFrame
from aiohikvision.sdk.alarm_frames import AccessRecord, DeviceAlarm, DocumentAlarm, IntercomNotice, IntercomRecord
from event import EventManager


@pytest.mark.parametrize("alarm, function", [
    (DeviceAlarm(3, channels=(1,)), "motion_detection"),
    (DeviceAlarm(1), "unhandled_event"),
    (IntercomNotice(17, datetime.now(UTC)), "video_intercom_alarm"),
    (IntercomRecord(1, datetime.now(UTC), door=1), "video_intercom_event"),
    (AccessRecord(5, 1), "acs_alarm"),
    (DocumentAlarm(FeedFrame("VMD", "active")), "isapi_alarm"),
])
def test_each_alarm_has_its_function(alarm, function):
    doorbell, handler = Mock(), AsyncMock()
    handler.name = "test"

    async def run():
        event_manager = EventManager()
        event_manager._handlers = {handler}
        await event_manager._dispatch(doorbell, alarm)
        await asyncio.gather(*event_manager._background_tasks)

    asyncio.run(run())

    getattr(handler, function).assert_awaited_once_with(doorbell, alarm)
    assert len(handler.method_calls) == 1


def _event_manager_with_sensor():
    doorbell = Mock()
    doorbell._config.name = "Test doorbell"
    sensor = Mock()
    handler = Mock()
    handler.name = "MQTT"
    handler._sensors = {doorbell: {"online": sensor}}
    event_manager = EventManager()
    event_manager._handlers = {handler}
    return event_manager, doorbell, sensor


def test_reconnect_updates_online_sensor(monkeypatch):
    monkeypatch.setattr(EventManager, "_offline_debounce_seconds", 0.01)

    async def scenario():
        event_manager, doorbell, sensor = _event_manager_with_sensor()
        await event_manager._connection_changed(doorbell, online=False)
        await asyncio.sleep(0.02)
        await event_manager._connection_changed(doorbell, online=True)
        assert [call.args[0] for call in sensor.set_state.call_args_list] == ["offline", "online"]

    asyncio.run(scenario())


def test_offline_is_debounced(monkeypatch):
    monkeypatch.setattr(EventManager, "_offline_debounce_seconds", 0.01)

    async def scenario():
        event_manager, doorbell, sensor = _event_manager_with_sensor()
        await event_manager._connection_changed(doorbell, online=False)
        sensor.set_state.assert_not_called()
        await asyncio.sleep(0.02)
        sensor.set_state.assert_called_once_with("offline")

    asyncio.run(scenario())


def test_repeated_offline_does_not_repeat_sensor_update(monkeypatch):
    monkeypatch.setattr(EventManager, "_offline_debounce_seconds", 0.01)

    async def scenario():
        event_manager, doorbell, sensor = _event_manager_with_sensor()
        await event_manager._connection_changed(doorbell, online=False)
        await asyncio.sleep(0.02)
        await event_manager._connection_changed(doorbell, online=False)
        await asyncio.sleep(0.02)
        sensor.set_state.assert_called_once_with("offline")

    asyncio.run(scenario())


def test_reconnect_cancels_pending_offline(monkeypatch):
    monkeypatch.setattr(EventManager, "_offline_debounce_seconds", 0.01)

    async def scenario():
        event_manager, doorbell, sensor = _event_manager_with_sensor()
        await event_manager._connection_changed(doorbell, online=False)
        await event_manager._connection_changed(doorbell, online=True)
        await asyncio.sleep(0.02)
        sensor.set_state.assert_not_called()

    asyncio.run(scenario())
