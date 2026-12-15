import asyncio
import json
from datetime import UTC, datetime
import pytest
from pytest_mock import MockerFixture
from config import AppConfig
from doorbell import DeviceType, Doorbell, Registry
from mqtt import DEVICE_TRIGGERS_DEFINITIONS, EVENT_ENTITIES, Event, EventInfo, MQTTHandler, extract_device_info
from ha_mqtt_discoverable import DeviceInfo, Settings
from paho.mqtt.client import Client
import xml.etree.ElementTree as ET

from aiohikvision.isapi.wire.feed import FeedFrame
from aiohikvision.sdk.alarm_frames import AccessRecord, DeviceAlarm, DocumentAlarm, IntercomNotice, IntercomRecord
from acsalarminfo import AcsAlarmInfoMajor, AcsAlarmInfoMajorEvent
from alarm_types import UnlockType, VideoInterComAlarmType, VideoInterComEventType
from errors import DeviceError

WHEN = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.fixture()
def mocked_doorbell(mocker: MockerFixture) -> Doorbell:
    # Create a fake doorbell and set the parameters read by the handler
    mocked_doorbell = mocker.patch('doorbell.Doorbell')
    mocked_doorbell._type = DeviceType.OUTDOOR
    mocked_doorbell._config.name = "Test doorbell"
    mocked_doorbell._config.call_state_poll = None
    mocked_doorbell._config.online_sensor = False
    mocked_doorbell.serial_identifier = "123"
    mocked_doorbell.get_num_outputs.return_value = 1
    return mocked_doorbell


@pytest.fixture()
def handler(mocked_doorbell: Doorbell, mocker: MockerFixture) -> MQTTHandler:
    registry = Registry()

    registry[0] = mocked_doorbell

    # Mock call to get DeviceInfo
    extract_device_info = mocker.patch('mqtt.extract_device_info', autospec=True)
    dev_info = DeviceInfo(name="Outdoor unit", identifiers="id")
    extract_device_info.return_value = dev_info

    # Fake MQTT settings
    mqtt_config = AppConfig.MQTT(host="localhost")

    # Mock the client and the sensors so no MQTT connection is made
    mocker.patch("mqtt.get_shared_client", return_value=Client())
    mocker.patch("mqtt.Sensor")
    mocker.patch("mqtt.BinarySensor")
    mocker.patch("mqtt.Switch")
    mocker.patch("mqtt.DeviceTrigger")
    mocker.patch("mqtt.Event", side_effect=lambda *args, **kwargs: mocker.Mock())

    # Instantiate the handler
    handler = MQTTHandler(mqtt_config, registry)
    return handler

def test_online_sensor_is_created_when_enabled(mocked_doorbell: Doorbell, mocker: MockerFixture):
    mocked_doorbell._config.online_sensor = True
    mocked_doorbell.get_num_outputs.return_value = 0
    registry = Registry()
    registry[0] = mocked_doorbell
    mocker.patch('mqtt.extract_device_info', return_value=DeviceInfo(name="Outdoor unit", identifiers="id"))
    mocker.patch("mqtt.get_shared_client", return_value=Client())
    mocker.patch("mqtt.Sensor")
    mocker.patch("mqtt.BinarySensor")
    mocker.patch("mqtt.Switch")
    mocker.patch("mqtt.DeviceTrigger")
    mocker.patch("mqtt.Event", side_effect=lambda *args, **kwargs: mocker.Mock())

    handler = MQTTHandler(AppConfig.MQTT(host="localhost"), registry)

    assert handler._sensors[mocked_doorbell]['online'].set_state.call_args.args == ("online",)

def test_online_sensor_is_not_created_by_default(mocked_doorbell: Doorbell, handler: MQTTHandler):
    assert "online" not in handler._sensors[mocked_doorbell]


'''
async def test_init(mocked_doorbell, mocker: MockerFixture):
    registry = Registry()

    registry[0] = mocked_doorbell
    
    # Mock call to get DeviceInfo
    extract_device_info = mocker.patch('mqtt.extract_device_info', autospec=True)
    dev_info = DeviceInfo(name="test", identifiers="id")
    extract_device_info.return_value = dev_info

    # Fake MQTT settings
    mqtt_config = AppConfig.MQTT(host="localhost")

    # Mock the sensors so no MQTT connection is made
    mocker.patch("mqtt.BinarySensor")
    mocker.patch("mqtt.Sensor")
    mocker.patch("mqtt.BinarySensor")
    mocker.patch("mqtt.Switch")

    handler = MQTTHandler(mqtt_config, registry)
    assert handler is not None
'''

def test_extract_device_info(mocker: MockerFixture):
    # Create a fake doorbell and set the parameters read by the handler
    attributes = {'_config.name': 'test', 'serial_identifier': "123"}
    mocked_doorbell = mocker.patch('doorbell.Doorbell', **attributes)
    mocked_doorbell.get_device_info.return_value = ET.Element("")
    info = extract_device_info(mocked_doorbell)
    assert info is not None


def test_extract_device_info_with_exception(mocker: MockerFixture):
    # Define a subclass of DeviceError that does nothing, to be raised during the test
    class MockDeviceError(DeviceError):
        def __init__(self):
            pass

    # Create a fake doorbell and set the parameters read by the handler
    attributes = {'_config.name': 'test', 'serial_identifier': "123", "get_device_info.side_effect": MockDeviceError}
    mocked_doorbell = mocker.patch('doorbell.Doorbell', **attributes)
    info = extract_device_info(mocked_doorbell)
    assert info is not None


def test_legal_card_pass_includes_card_number_and_door(mocked_doorbell: Doorbell, mocker: MockerFixture):
    handler = MQTTHandler.__new__(MQTTHandler)
    handler.handle_device_trigger = mocker.Mock()
    alarm = AccessRecord(AcsAlarmInfoMajor.MAJOR_EVENT.value, AcsAlarmInfoMajorEvent.MINOR_LEGAL_CARD_PASS.value, WHEN,
                         door=1, card="0319845527")

    asyncio.run(handler.acs_alarm(mocked_doorbell, alarm))

    trigger = handler.handle_device_trigger.call_args.args[1]
    assert trigger['payload'] == {
        'event': 'legal_card_pass',
        'card_no': '0319845527',
        'door': 1,
    }


@pytest.mark.parametrize("employee, employee_id", [("12", 12), ("", 0), ("A12", "A12")])
def test_face_pass_has_the_employee(mocked_doorbell: Doorbell, mocker: MockerFixture, employee, employee_id):
    handler = MQTTHandler.__new__(MQTTHandler)
    handler.handle_device_trigger = mocker.Mock()

    asyncio.run(handler.acs_alarm(mocked_doorbell, AccessRecord(5, 75, WHEN, door=1, employee=employee)))

    trigger = handler.handle_device_trigger.call_args.args[1]
    assert trigger['name'] == "major_event minor_face_verify_pass"
    assert trigger['payload'] == {'employee_id': employee_id}


def test_unknown_access_control_event_is_no_trigger(mocked_doorbell: Doorbell, mocker: MockerFixture):
    handler = MQTTHandler.__new__(MQTTHandler)
    handler.handle_device_trigger = mocker.Mock()
    handler.record_activity = mocker.Mock()

    asyncio.run(handler.acs_alarm(mocked_doorbell, AccessRecord(5, 0xFFFF, WHEN)))

    handler.handle_device_trigger.assert_not_called()
    assert "Unknown access control event" in handler.record_activity.call_args.args[1]


def test_isapi_alarm_has_the_document(mocked_doorbell: Doorbell, mocker: MockerFixture):
    handler = MQTTHandler.__new__(MQTTHandler)
    handler.handle_device_trigger = mocker.Mock()
    event = {"eventType": "VMD", "channelID": 1}

    asyncio.run(handler.isapi_alarm(mocked_doorbell, DocumentAlarm(FeedFrame("VMD", "active", document=event))))

    trigger = handler.handle_device_trigger.call_args.args[1]
    assert trigger['name'] == "ISAPI VMD"
    assert json.loads(trigger['payload']['data']) == event


def test_isapi_alarm_without_a_document_is_no_trigger(mocked_doorbell: Doorbell, mocker: MockerFixture):
    handler = MQTTHandler.__new__(MQTTHandler)
    handler.handle_device_trigger = mocker.Mock()

    asyncio.run(handler.isapi_alarm(mocked_doorbell, DocumentAlarm(FeedFrame("VMD", "active"))))

    handler.handle_device_trigger.assert_not_called()


@pytest.fixture
def current_event_loop():
    # The handler fixture schedules its polling task on the current event loop, which asyncio.run()
    # in earlier tests leaves unset. The events themselves run in asyncio.run(), so that task never runs.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield
    loop.close()


@pytest.mark.usefixtures("current_event_loop")
class TestDeviceTrigger:
    @pytest.fixture
    def triggered(self, handler: MQTTHandler, mocker: MockerFixture):
        return mocker.patch.object(handler, "handle_device_trigger")

    @pytest.mark.parametrize("alarm, name, subtype", [
        (IntercomNotice(1, WHEN, zone=2, zone_type=1), "Zone 2", "alarm_2"),
        (IntercomNotice(5, WHEN, door=1), "door_not_open_0", "Door 1"),
        (IntercomNotice(6, WHEN, door=2), "door_not_closed_1", "Door 2"),
        (IntercomNotice(23, WHEN, door=2), "door open by external force", "door_open_by_external_force"),
    ])
    def test_doors_and_zones(self, mocked_doorbell, handler: MQTTHandler, triggered, alarm, name, subtype):
        asyncio.run(handler.video_intercom_alarm(mocked_doorbell, alarm))

        trigger = triggered.call_args.args[1]
        assert (trigger['name'], trigger['subtype']) == (name, subtype)

    @pytest.mark.parametrize("alarm_type", list(DEVICE_TRIGGERS_DEFINITIONS))
    def test_other_alarms(self, mocked_doorbell, handler: MQTTHandler, triggered, alarm_type):
        asyncio.run(handler.video_intercom_alarm(mocked_doorbell, IntercomNotice(alarm_type.value, WHEN)))

        triggered.assert_called_once_with(mocked_doorbell, DEVICE_TRIGGERS_DEFINITIONS[alarm_type], "video_intercom_alarm")

    def test_unknown_alarm(self, mocked_doorbell, handler: MQTTHandler, triggered):
        asyncio.run(handler.video_intercom_alarm(mocked_doorbell, IntercomNotice(99, WHEN)))

        triggered.assert_not_called()

    def test_ring(self, mocked_doorbell, handler: MQTTHandler, mocker: MockerFixture):
        mocker.patch("mqtt.asyncio.sleep")
        states = mocker.patch.object(handler, "_set_call_state", return_value=1)

        asyncio.run(handler.video_intercom_alarm(mocked_doorbell, IntercomNotice(17, WHEN, "10010100000")))

        assert states.call_args_list[0].args == (mocked_doorbell, "ringing")
        handler._sensors[mocked_doorbell]['call'].set_attributes.assert_any_call({'device_number': "10010100000"})

    def test_a_lock_without_an_entity_updates_them_all(self, mocked_doorbell, handler: MQTTHandler, triggered, mocker):
        mocker.patch("mqtt.asyncio.sleep")

        asyncio.run(handler.video_intercom_event(mocked_doorbell, IntercomRecord(1, WHEN, door=24323, method=5, source="abcd")))

        trigger = triggered.call_args.args[1]
        assert trigger['subtype'] == "door 0"
        payload = trigger['payload']
        assert (payload['control_source'], payload['number'], payload['card_user_id']) == ("979899100", "abcd", 0)


@pytest.mark.usefixtures("current_event_loop")
class TestUnlockUserName:
    def _unlock_event(self, mocker: MockerFixture, unlock_type: UnlockType, source: str = "1") -> IntercomRecord:
        mocker.patch('mqtt.asyncio.sleep')
        return IntercomRecord(VideoInterComEventType.UNLOCK_LOG, WHEN, door=1, method=unlock_type.value, source=source)

    def test_face_unlock_adds_name(self, mocked_doorbell: Doorbell, handler: MQTTHandler, mocker: MockerFixture):
        event = self._unlock_event(mocker, UnlockType.FACE)
        mocked_doorbell.get_card_employee_no.return_value = None
        mocked_doorbell.get_user_name.return_value = "Alice"

        asyncio.run(handler.video_intercom_event(mocked_doorbell, event))

        mocked_doorbell.get_user_name.assert_called_once_with("1")
        attributes = handler._sensors[mocked_doorbell]['door_0'].set_attributes.call_args.args[0]
        assert attributes['name'] == "Alice"

    def test_face_unlock_with_card_number(self, mocked_doorbell: Doorbell, handler: MQTTHandler, mocker: MockerFixture):
        event = self._unlock_event(mocker, UnlockType.FACE, source="1234567890")
        mocked_doorbell.get_card_employee_no.return_value = "1"
        mocked_doorbell.get_user_name.return_value = "Alice"

        asyncio.run(handler.video_intercom_event(mocked_doorbell, event))

        mocked_doorbell.get_user_name.assert_called_once_with("1")
        attributes = handler._sensors[mocked_doorbell]['door_0'].set_attributes.call_args.args[0]
        assert attributes['name'] == "Alice"

    def test_face_unlock_unknown_user(self, mocked_doorbell: Doorbell, handler: MQTTHandler, mocker: MockerFixture):
        event = self._unlock_event(mocker, UnlockType.FACE)
        mocked_doorbell.get_card_employee_no.return_value = None
        mocked_doorbell.get_user_name.return_value = None

        asyncio.run(handler.video_intercom_event(mocked_doorbell, event))

        attributes = handler._sensors[mocked_doorbell]['door_0'].set_attributes.call_args.args[0]
        assert 'name' not in attributes

    def test_card_unlock_adds_name(self, mocked_doorbell: Doorbell, handler: MQTTHandler, mocker: MockerFixture):
        event = self._unlock_event(mocker, UnlockType.CARD, source="1234567890")
        mocked_doorbell.get_card_employee_no.return_value = "1"
        mocked_doorbell.get_user_name.return_value = "Alice"

        asyncio.run(handler.video_intercom_event(mocked_doorbell, event))

        mocked_doorbell.get_card_employee_no.assert_called_once_with("1234567890")
        mocked_doorbell.get_user_name.assert_called_once_with("1")
        attributes = handler._sensors[mocked_doorbell]['door_0'].set_attributes.call_args.args[0]
        assert attributes['name'] == "Alice"

    def test_unknown_card_skips_user_lookup(self, mocked_doorbell: Doorbell, handler: MQTTHandler, mocker: MockerFixture):
        event = self._unlock_event(mocker, UnlockType.CARD, source="123")
        mocked_doorbell.get_card_employee_no.return_value = None

        asyncio.run(handler.video_intercom_event(mocked_doorbell, event))

        mocked_doorbell.get_user_name.assert_not_called()
        attributes = handler._sensors[mocked_doorbell]['door_0'].set_attributes.call_args.args[0]
        assert 'name' not in attributes

    def test_other_unlock_skips_lookup(self, mocked_doorbell: Doorbell, handler: MQTTHandler, mocker: MockerFixture):
        event = self._unlock_event(mocker, UnlockType.HOUSEHOLDER)

        asyncio.run(handler.video_intercom_event(mocked_doorbell, event))

        mocked_doorbell.get_user_name.assert_not_called()
        mocked_doorbell.get_card_employee_no.assert_not_called()


@pytest.mark.parametrize("ssl,port,expected", [
    (False, 1883, False),
    (None, 1883, False),
    (True, 1883, False),  # ssl on the plain-text port used to work, since the option was ignored
    (True, 8883, True),
    (False, 8883, False),
])
def test_tls_is_not_used_on_the_plain_text_port(ssl, port, expected):
    from mqtt import _use_tls
    assert _use_tls(AppConfig.MQTT(host="localhost", port=port, ssl=ssl)) is expected


def _event_entity(mocker: MockerFixture, event_types: list[str]) -> tuple[Event, Client]:
    client = Client()
    publish = mocker.patch.object(client, "publish")
    device = DeviceInfo(name="Outdoor unit", identifiers="id")
    info = EventInfo(name="Test event", unique_id="id-test_event", device=device, event_types=event_types)
    return Event(Settings(mqtt=Settings.MQTT(client=client), entity=info)), publish


def test_event_entity_fires_json_payload_without_retain(mocker: MockerFixture):
    event, publish = _event_entity(mocker, ["ring"])
    event.write_config()
    publish.reset_mock()

    event.fire("ring", {"type": "alarm", "device_number": "1"})

    topic, payload = publish.call_args.args
    assert topic == event.state_topic
    assert json.loads(payload) == {"type": "alarm", "device_number": "1", "event_type": "ring"}
    assert publish.call_args.kwargs["retain"] is False


def test_event_entity_publishes_config_again_for_a_new_event_type(mocker: MockerFixture):
    event, publish = _event_entity(mocker, ["ring"])
    event.write_config()
    publish.reset_mock()

    event.fire("ring")
    assert [call.args[0] for call in publish.call_args_list] == [event.state_topic]

    publish.reset_mock()
    event.fire("Zone 1")
    topics = [call.args[0] for call in publish.call_args_list]
    assert topics == [event.config_topic, event.state_topic]
    config = json.loads(publish.call_args_list[0].args[1])
    assert config["event_types"] == ["ring", "Zone 1"]
    assert config["device"]["name"] == "Outdoor unit"


def test_device_trigger_is_fired_on_the_event_entity_of_its_category(handler: MQTTHandler, mocked_doorbell: Doorbell, mocker: MockerFixture):
    mocker.patch("mqtt.extract_device_info", return_value=DeviceInfo(name="Outdoor unit", identifiers="id"))
    mocker.patch("mqtt.DeviceTrigger")
    trigger = DEVICE_TRIGGERS_DEFINITIONS[VideoInterComAlarmType.TAMPERING_ALARM]

    handler.handle_device_trigger(mocked_doorbell, trigger, "video_intercom_alarm")

    sensors = handler._sensors[mocked_doorbell]
    sensors["event_video_intercom_alarm"].fire.assert_called_once_with("tampering_alarm", {"type": "alarm", "subtype": "tampering"})
    for category in EVENT_ENTITIES.keys() - {"video_intercom_alarm"}:
        sensors[f"event_{category}"].fire.assert_not_called()


def test_device_trigger_without_category_does_not_fire_events(handler: MQTTHandler, mocked_doorbell: Doorbell, mocker: MockerFixture):
    mocker.patch("mqtt.extract_device_info", return_value=DeviceInfo(name="Outdoor unit", identifiers="id"))
    mocker.patch("mqtt.DeviceTrigger")

    handler.handle_device_trigger(mocked_doorbell, DEVICE_TRIGGERS_DEFINITIONS[VideoInterComAlarmType.TAMPERING_ALARM])

    for category in EVENT_ENTITIES:
        handler._sensors[mocked_doorbell][f"event_{category}"].fire.assert_not_called()


def test_ringing_is_fired_once_on_the_ring_entity(handler: MQTTHandler, mocked_doorbell: Doorbell):
    mocked_doorbell._config.snapshot = False

    handler._set_call_state(mocked_doorbell, "ringing")
    handler._set_call_state(mocked_doorbell, "ringing")
    handler._set_call_state(mocked_doorbell, "idle")

    handler._sensors[mocked_doorbell]["event_ring"].fire.assert_called_once_with("ringing", None)


def test_event_entities_are_created_at_startup(handler: MQTTHandler, mocked_doorbell: Doorbell):
    for category in EVENT_ENTITIES:
        handler._sensors[mocked_doorbell][f"event_{category}"].set_availability.assert_called_once_with(True)


def test_every_event_entity_has_event_types():
    # Home Assistant requires at least one event type
    assert all(event_types for _, _, event_types in EVENT_ENTITIES.values())


def test_event_entity_discovery_config(mocker: MockerFixture):
    event, publish = _event_entity(mocker, ["ringing"])
    config = event.generate_config()
    assert event.config_topic == "homeassistant/event/Outdoor-unit/Test-event/config"
    assert config["event_types"] == ["ringing"]
    assert config["state_topic"] == event.state_topic
    assert config["unique_id"] == "id-test_event"


def test_event_entity_saves_the_last_event(mocker: MockerFixture, persistent_data_file):
    event, _ = _event_entity(mocker, ["ring"])
    event.fire("ring", {"type": "alarm"})
    event.fire("Zone 1")

    saved = json.loads(persistent_data_file.read_text())["Outdoor unit"]["last_events"]["id-test_event"]
    assert saved["event_type"] == "Zone 1"
    assert saved["event_types"] == ["ring", "Zone 1"]


def test_event_entity_restores_the_last_event_after_a_restart(mocker: MockerFixture):
    event, _ = _event_entity(mocker, ["ring"])
    event.fire("ring", {"type": "alarm"})

    restarted, publish = _event_entity(mocker, ["ring"])
    assert restarted.restore_last_event() is True

    topic, payload = publish.call_args.args
    assert topic == restarted.state_topic
    data = json.loads(payload)
    assert data["event_type"] == "ring" and data["type"] == "alarm" and data["replayed"] is True
    assert "restored" not in data
    assert data["original_time"]
    assert publish.call_args.kwargs["retain"] is False


def test_event_entity_without_saved_event_restores_nothing(mocker: MockerFixture):
    event, publish = _event_entity(mocker, ["ring"])
    assert event.restore_last_event() is False
    publish.assert_not_called()


def test_event_entity_keeps_the_other_persistent_values(mocker: MockerFixture, persistent_data_file):
    persistent_data_file.parent.mkdir()
    persistent_data_file.write_text(json.dumps({"Outdoor unit": {"broadcast_audio_path": "/media/a.wav"}}))
    event, _ = _event_entity(mocker, ["ring"])
    event.fire("ring")

    saved = json.loads(persistent_data_file.read_text())["Outdoor unit"]
    assert saved["broadcast_audio_path"] == "/media/a.wav"
    assert saved["last_events"]["id-test_event"]["event_type"] == "ring"


def test_video_intercom_event_picture_respects_event_snapshot_option(
        mocker: MockerFixture, mocked_doorbell: Doorbell, handler: MQTTHandler):
    publish = mocker.patch.object(handler, "_publish_event_picture")
    event = IntercomRecord(VideoInterComEventType.AUTHENTICATION_LOG, WHEN, picture=b"\xff\xd8\xff")

    mocked_doorbell._config.event_snapshot = False
    asyncio.run(handler.video_intercom_event(mocked_doorbell, event))
    publish.assert_not_called()

    mocked_doorbell._config.event_snapshot = True
    asyncio.run(handler.video_intercom_event(mocked_doorbell, event))
    publish.assert_called_once_with(mocked_doorbell, b"\xff\xd8\xff")


def test_privacy_mode_omits_card_numbers_in_events_and_resolves_name(
        mocker: MockerFixture, mocked_doorbell: Doorbell, handler: MQTTHandler):
    mocked_doorbell._config.privacy_mode = True
    mocked_doorbell.get_card_employee_no.return_value = "6"
    mocked_doorbell.get_user_name.return_value = "Fabio"
    mocker.patch("mqtt.asyncio.sleep", new=mocker.AsyncMock())

    # ACS legal card pass omits card_no
    acs_alarm = AccessRecord(AcsAlarmInfoMajor.MAJOR_EVENT.value, AcsAlarmInfoMajorEvent.MINOR_LEGAL_CARD_PASS.value, WHEN,
                             door=1, card="987654321", employee="6")
    handle_trigger = mocker.patch.object(handler, "handle_device_trigger")
    asyncio.run(handler.acs_alarm(mocked_doorbell, acs_alarm))
    acs_payload = handle_trigger.call_args.args[1]["payload"]
    assert "card_no" not in acs_payload and acs_payload["event"] == "legal_card_pass"

    # Video intercom unlock omits control_source and number, keeps resolved name
    door_switch = mocker.Mock()
    handler._sensors[mocked_doorbell]["door_0"] = door_switch
    unlock = IntercomRecord(VideoInterComEventType.UNLOCK_LOG, WHEN, door=1, method=UnlockType.CARD.value, source="987654321")
    asyncio.run(handler.video_intercom_event(mocked_doorbell, unlock))
    attrs = door_switch.set_attributes.call_args.args[0]
    assert "control_source" not in attrs and "number" not in attrs
    assert attrs["name"] == "Fabio"

    # Illegal card swiping omits control_source
    illegal = IntercomRecord(VideoInterComEventType.ILLEGAL_CARD_SWIPING_EVENT, WHEN, source="111222333")
    handle_trigger.reset_mock()
    asyncio.run(handler.video_intercom_event(mocked_doorbell, illegal))
    assert handle_trigger.call_args.args[1]["payload"] == {}


def test_outdoor_motion_binary_sensor_turns_on_and_clears(
        mocker: MockerFixture, mocked_doorbell: Doorbell, handler: MQTTHandler):
    motion_sensor = handler._sensors[mocked_doorbell]["motion"]
    motion_sensor.off.assert_called_once()
    motion_sensor.off.reset_mock()

    mocker.patch("mqtt.MOTION_CLEAR_SECONDS", 0)
    mocker.patch.object(handler, "handle_device_trigger")

    async def run():
        await handler.motion_detection(mocked_doorbell, DeviceAlarm(3, channels=(1,)))
        motion_sensor.on.assert_called_once()
        await handler._motion_clear_tasks[mocked_doorbell]
        motion_sensor.off.assert_called_once()

    asyncio.run(run())


def test_last_activity_sensor_created_with_diagnostic_and_force_update(
        mocked_doorbell: Doorbell, mocker: MockerFixture):
    registry = Registry()
    registry[0] = mocked_doorbell
    mocker.patch("mqtt.extract_device_info", return_value=DeviceInfo(name="Outdoor unit", identifiers="id", model="DS-KD8003"))
    mocker.patch("mqtt.get_shared_client", return_value=Client())
    sensor_cls = mocker.patch("mqtt.Sensor", side_effect=lambda *args, **kwargs: mocker.Mock())
    mocker.patch("mqtt.BinarySensor")
    mocker.patch("mqtt.Switch")
    mocker.patch("mqtt.DeviceTrigger")
    mocker.patch("mqtt.Event", side_effect=lambda *args, **kwargs: mocker.Mock())

    handler = MQTTHandler(AppConfig.MQTT(host="localhost"), registry)

    assert "last_activity" in handler._sensors[mocked_doorbell]
    activity_settings = [
        call.args[0]
        for call in sensor_cls.call_args_list
        if call.args[0].entity.name == "Last activity"
    ]
    assert len(activity_settings) == 1
    entity = activity_settings[0].entity
    assert entity.entity_category == "diagnostic"
    assert entity.force_update is True
    assert handler._sensors[mocked_doorbell]["last_activity"].set_state.call_args.args == (
        "Connected (OUTDOOR, DS-KD8003)",
    )


def test_last_activity_records_unlock_privacy_and_truncation(
        mocked_doorbell: Doorbell, mocker: MockerFixture, handler: MQTTHandler):
    activity_sensor = mocker.Mock()
    handler._sensors[mocked_doorbell]["last_activity"] = activity_sensor

    # Long message is safely capped to 255 characters while full text is stored in attributes
    long_msg = "A" * 300
    handler.record_activity(mocked_doorbell, long_msg, level="warning")
    state_arg = activity_sensor.set_state.call_args.args[0]
    attrs_arg = activity_sensor.set_attributes.call_args.args[0]
    assert len(state_arg) == 255 and state_arg.endswith("…")
    assert attrs_arg["message"] == long_msg
    assert attrs_arg["level"] == "warning"

    # Unlock with privacy_mode=True omits badge number in Last activity
    mocked_doorbell._config.privacy_mode = True
    mocked_doorbell.get_card_employee_no.return_value = "1"
    mocked_doorbell.get_user_name.return_value = "Fabio"
    handler._sensors[mocked_doorbell]["door_0"] = mocker.Mock()
    mocker.patch.object(handler, "handle_device_trigger")
    mocker.patch("mqtt.asyncio.sleep", return_value=None)

    unlock = IntercomRecord(VideoInterComEventType.UNLOCK_LOG, WHEN, door=1, method=UnlockType.CARD.value, source="987654321")
    asyncio.run(handler.video_intercom_event(mocked_doorbell, unlock))
    assert activity_sensor.set_state.call_args.args == ("Door 1 unlocked via CARD by Fabio",)

    # Unlock with privacy_mode=False includes decoded source
    mocked_doorbell._config.privacy_mode = False
    unlock = IntercomRecord(VideoInterComEventType.UNLOCK_LOG, WHEN, door=1, method=UnlockType.PASSWORD.value, source="public")
    mocked_doorbell.get_user_name.return_value = None
    asyncio.run(handler.video_intercom_event(mocked_doorbell, unlock))
    assert activity_sensor.set_state.call_args.args == ("Door 1 unlocked via PASSWORD (public)",)
