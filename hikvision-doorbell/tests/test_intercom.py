"""The doorbells, with stand-ins for what aiohikvision opens on the device"""
import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from aiohikvision import BadCredentials, Unreachable, Unsupported
from aiohikvision.isapi.wire.xmlview import parse
from aiohikvision.isapi.wire.feed import FeedFrame
from aiohikvision.sdk.alarm_frames import AccessRecord, DeviceAlarm, DocumentAlarm, IntercomNotice, IntercomRecord, RawAlarm
from aiohikvision.sdk.calls import Apartment, CallCommand
from aiohikvision.sdk.frames import PortIdentity
from aiohikvision.services.intercom.talk import TalkChannel, TalkError
from pytest_mock import MockerFixture

import intercom
import isapi
from config import AppConfig
from errors import DeviceError
from doorbell import DeviceType, Doorbell
from event import EventManager
from intercom import IntercomClient

SERIAL = "DS-TEST00000000"
JPEG = b"\xff\xd8jpeg\xff\xd9"


def wait_until(condition, within=3.0):
    deadline = time.monotonic() + within
    while not condition():
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.005)


class FakeLink:
    """A device that logs in, and has a clock and a picture"""

    made: list["FakeLink"] = []
    type_number = 603
    clock_ahead = timedelta()
    fault: Exception | None = None

    def __init__(self, session, endpoint, username, password):
        self.host = endpoint.host
        self.closed = False
        self.clock_reads = 0
        FakeLink.made.append(self)

    async def read_identity(self):
        if FakeLink.fault:
            raise FakeLink.fault
        return PortIdentity(SERIAL, FakeLink.type_number)

    async def read_xml(self, path, *, optional):
        self.clock_reads += 1
        local = datetime.now(UTC) + FakeLink.clock_ahead
        return parse(f"<Time><timeMode>NTP</timeMode><localTime>{local:%Y-%m-%dT%H:%M:%S}+00:00</localTime></Time>")

    async def read_bytes(self, path):
        assert path == "/ISAPI/Streaming/channels/101/picture"
        return SimpleNamespace(body=JPEG)

    async def close(self):
        self.closed = True


class FakeAlarms:
    """An alarm channel: `say` sends an alarm on it, or breaks it with a fault"""

    made: list["FakeAlarms"] = []
    refusals: list[Exception] = []

    def __init__(self, link):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    async def open(self):
        if FakeAlarms.refusals:
            raise FakeAlarms.refusals.pop(0)
        FakeAlarms.made.append(self)

    def say(self, *alarms):
        for alarm in alarms:
            isapi._background_loop().call_soon_threadsafe(self.queue.put_nowait, alarm)

    def __aiter__(self):
        return self

    async def __anext__(self):
        alarm = await self.queue.get()
        if isinstance(alarm, Exception):
            raise alarm
        return alarm

    def close(self):
        self.closed = True


class FakeRing:
    """A call to an indoor station: `say` is what happens there"""

    made: list["FakeRing"] = []

    def __init__(self, link, apartment):
        self.apartment = apartment
        self.signals: asyncio.Queue = asyncio.Queue()
        self.over = self.closed = False
        FakeRing.made.append(self)

    async def open(self):
        pass

    def say(self, signal):
        isapi._background_loop().call_soon_threadsafe(self.signals.put_nowait, signal)

    async def wait(self):
        signal = await self.signals.get()
        self.over = signal is not CallCommand.ANSWER
        if isinstance(signal, Exception):
            raise signal
        return signal

    async def close(self):
        self.closed = True


class FakeVoice:
    made: list["FakeVoice"] = []
    fault: Exception | None = None

    def __init__(self, link, channel, on_end):
        self.codec = channel.codec
        self.on_end = on_end
        self.ended = False
        self.played = b""

    async def open(self):
        if FakeVoice.fault:
            raise TalkError("talk_failed") from FakeVoice.fault
        FakeVoice.made.append(self)

    async def play(self, sound):
        self.played += sound

    async def close(self, reason):
        self.ended = True
        self.on_end(reason)


@pytest.fixture(autouse=True)
def device(monkeypatch: pytest.MonkeyPatch):
    """Replace what the client opens on the device"""
    for fake, values in (
        (FakeLink, {"made": [], "type_number": 603, "clock_ahead": timedelta(), "fault": None}),
        (FakeAlarms, {"made": [], "refusals": []}),
        (FakeRing, {"made": []}),
        (FakeVoice, {"made": [], "fault": None}),
    ):
        for name, value in values.items():
            monkeypatch.setattr(fake, name, value)

    async def read_voice_channel(link):
        return TalkChannel("1", "G.711alaw")

    monkeypatch.setattr(isapi, "SdkLink", FakeLink)
    monkeypatch.setattr(intercom, "AlarmChannel", FakeAlarms)
    monkeypatch.setattr(intercom, "Ring", FakeRing)
    monkeypatch.setattr(intercom, "VoiceTalk", FakeVoice)
    monkeypatch.setattr(intercom, "read_voice_channel", read_voice_channel)
    monkeypatch.setattr(intercom, "VOICE_AFTER_ANSWER", 0)
    monkeypatch.setattr(intercom, "REOPEN_AFTER", (0.01,))


@pytest.fixture
def client():
    client = IntercomClient("192.0.2.10", 8000, "admin", "password")
    yield client
    client.close()


def ring_now():
    return IntercomNotice(17, datetime.now(UTC).replace(microsecond=0), "10010100000")


class TestAlarms:
    @pytest.fixture
    def heard(self, client: IntercomClient):
        alarms, connections = [], []
        client.listen(alarms.append, connections.append)
        return SimpleNamespace(alarms=alarms, connections=connections)

    def test_in_the_thread_of_aiohikvision(self, client: IntercomClient):
        threads = []
        client.listen(lambda alarm: threads.append(threading.current_thread().name), lambda online: None)
        FakeAlarms.made[0].say(ring_now())
        wait_until(lambda: threads)

        assert threads == ["aiohikvision"]

    def test_refused_at_first_is_an_error(self, client: IntercomClient):
        FakeAlarms.refusals.append(Unsupported("notSupport"))

        with pytest.raises(DeviceError) as err:
            client.listen(lambda alarm: None, lambda online: None)

        assert err.value.args[1] == 23

    def test_listened_to_once(self, client: IntercomClient, heard):
        client.listen(heard.alarms.append, heard.connections.append)

        assert len(FakeAlarms.made) == 1

    def test_opened_again_when_the_device_comes_back(self, heard):
        FakeAlarms.refusals.extend([Unreachable("away"), Unreachable("away")])
        first = FakeAlarms.made[0]
        first.say(Unreachable("gone"))
        wait_until(lambda: len(FakeAlarms.made) == 2)
        FakeAlarms.made[1].say(ring_now())
        wait_until(lambda: heard.alarms)

        assert first.closed
        assert heard.connections == [False, True]

    def test_a_refused_login_is_not_repeated_soon(self, heard, mocker: MockerFixture):
        """The device would lock the account"""
        waits = []

        async def sleep(seconds):
            waits.append(seconds)

        FakeAlarms.refusals.append(BadCredentials("wrong"))
        mocker.patch("intercom.asyncio.sleep", sleep)
        FakeAlarms.made[0].say(Unreachable("gone"))
        wait_until(lambda: len(FakeAlarms.made) == 2)

        assert waits == [0.01, intercom.REOPEN_AFTER_REFUSAL]

    @pytest.mark.parametrize("ahead", [timedelta(), timedelta(hours=-5), timedelta(days=3)])
    def test_alarms_from_before_are_dropped_whatever_the_clock_of_the_device(self, client: IntercomClient, ahead):
        FakeLink.clock_ahead = ahead
        heard = []
        client.listen(heard.append, lambda online: None)
        now = datetime.now(UTC).replace(microsecond=0) + ahead
        new = IntercomRecord(1, now, door=1)
        FakeAlarms.made[0].say(IntercomRecord(1, now - timedelta(minutes=1), door=2), new)
        wait_until(lambda: heard)

        assert heard == [new]

    def test_a_clock_set_back_while_listening_loses_no_ring(self, client: IntercomClient, monkeypatch):
        """As at the end of summer time"""
        monkeypatch.setattr(intercom, "CLOCK_VALID_FOR", timedelta())
        heard = []
        client.listen(heard.append, lambda online: None)
        FakeLink.clock_ahead = timedelta(hours=-1)
        ring = IntercomNotice(17, datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1))
        FakeAlarms.made[0].say(ring)
        wait_until(lambda: heard)

        assert heard == [ring]

    def test_old_access_control_and_isapi_events_are_dropped(self, client: IntercomClient):
        """Some say their time is UTC, some give the time zone; the clock of this device is an hour ahead"""
        FakeLink.clock_ahead = timedelta(hours=1)
        heard = []
        client.listen(heard.append, lambda online: None)
        now = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=1)
        before = now - timedelta(minutes=10)
        new = [AccessRecord(5, 1, now, utc=True), AccessRecord(5, 1, now),
               DocumentAlarm(FeedFrame("VMD", "active", device_time=now)), DocumentAlarm(FeedFrame("VMD", "active"))]
        FakeAlarms.made[0].say(AccessRecord(5, 1, before, utc=True), AccessRecord(5, 1, before),
                               DocumentAlarm(FeedFrame("VMD", "active", device_time=before)), *new)
        wait_until(lambda: len(heard) == len(new))

        assert heard == new

    def test_an_isapi_event_with_a_wrong_time_zone_is_not_old(self, client: IntercomClient):
        """It gives its local time, right, with the time zone of somewhere else"""
        heard = []
        client.listen(heard.append, lambda online: None)
        now = datetime.now(UTC).replace(microsecond=0, tzinfo=timezone(timedelta(hours=8)))
        FakeAlarms.made[0].say(DocumentAlarm(FeedFrame("VMD", "active", device_time=now)))
        wait_until(lambda: heard)

    def test_without_a_time_is_never_old(self, heard):
        FakeAlarms.made[0].say(DeviceAlarm(3), IntercomNotice(17))
        wait_until(lambda: len(heard.alarms) == 2)

    def test_an_unread_alarm_is_told_once_without_what_it_holds(self, heard, mocker: MockerFixture):
        warning = mocker.patch("intercom.logger.warning")
        FakeAlarms.made[0].say(RawAlarm(0x1B1, b"secret"), RawAlarm(0x1B1, b"secret"), ring_now())
        wait_until(lambda: heard.alarms)

        assert warning.call_count == 1
        assert 0x1B1 in warning.call_args.args and 6 in warning.call_args.args
        assert "secret" not in str(warning.call_args)

    def test_one_that_fails_does_not_stop_the_others(self, client: IntercomClient):
        heard = []

        def on_alarm(alarm):
            heard.append(alarm)
            raise ValueError("no")

        client.listen(on_alarm, lambda online: None)
        FakeAlarms.made[0].say(ring_now(), ring_now())
        wait_until(lambda: len(heard) == 2)

    def test_close_stops_listening(self, client: IntercomClient, heard):
        client.close()

        assert FakeAlarms.made[0].closed
        assert FakeLink.made[0].closed
        assert heard.connections == []


class TestCall:
    def ring(self, client: IntercomClient) -> FakeRing:
        client.ring(building=1, unit=2, floor=3, room=4, dev_index=5)
        return FakeRing.made[-1]

    def test_answered_then_hung_up(self, client: IntercomClient):
        ring = self.ring(client)
        assert ring.apartment == Apartment(room=4, floor=3, entrance=2, building=1, number=5)

        ring.say(CallCommand.ANSWER)
        wait_until(lambda: FakeVoice.made)
        ring.say(CallCommand.HANG_UP)
        wait_until(lambda: ring.closed)

        assert FakeVoice.made[0].ended
        assert client.stop_ring() is False

    @pytest.mark.parametrize("ending", [CallCommand.REJECT, CallCommand.BELL_TIMEOUT, Unreachable("gone")])
    def test_not_answered(self, client: IntercomClient, ending):
        ring = self.ring(client)
        ring.say(ending)
        wait_until(lambda: ring.closed)

        assert FakeVoice.made == []

    def test_goes_on_without_a_voice(self, client: IntercomClient):
        FakeVoice.fault = Unsupported("notSupport")
        ring = self.ring(client)
        ring.say(CallCommand.ANSWER)
        time.sleep(0.05)

        assert not ring.closed
        assert client.stop_ring() is True
        assert ring.closed

    def test_another_call_ends_the_one_before(self, client: IntercomClient):
        first = self.ring(client)
        second = self.ring(client)

        assert first.closed and not second.closed
        client.close()
        assert second.closed


class TestVoice:
    def test_plays_in_the_codec_of_the_device(self, client: IntercomClient):
        assert client.open_voice() == "G.711alaw"
        assert client.open_voice() == "G.711alaw"
        client.play(b"sound")

        assert [voice.played for voice in FakeVoice.made] == [b"sound"]
        assert client.close_voice() is True
        assert client.close_voice() is False

    def test_mu_law_when_the_device_does_not_say(self, client: IntercomClient, monkeypatch):
        async def says_nothing(link):
            return None

        monkeypatch.setattr(intercom, "read_voice_channel", says_nothing)

        assert client.open_voice() == "G.711ulaw"

    def test_a_refusal_has_the_number_of_its_cause(self, client: IntercomClient):
        FakeVoice.fault = Unsupported("notSupport")

        with pytest.raises(DeviceError) as err:
            client.open_voice()

        assert err.value.args[1] == 23

    def test_play_without_a_voice(self, client: IntercomClient):
        client.play(b"sound")

        assert FakeVoice.made == []


@pytest.mark.parametrize("number, command", [(2, "ANSWER"), (3, "REJECT"), (5, "HANG_UP")])
def test_call_signals_have_the_numbers_of_hikvision(client: IntercomClient, mocker: MockerFixture, number, command):
    send = mocker.patch("intercom.send_call_signal", mocker.AsyncMock())
    client.send_call_signal(number)

    assert send.call_args.args[1] is CallCommand[command]


class TestDoorbell:
    @pytest.fixture
    def make(self):
        made = []

        def make(type_number=603, **options) -> Doorbell:
            FakeLink.type_number = type_number
            config = AppConfig.Doorbell(name="test", ip="192.0.2.10", username="admin", password="password", **options)
            doorbell = Doorbell(0, config)
            doorbell.authenticate()
            made.append(doorbell)
            return doorbell

        yield make
        for doorbell in made:
            doorbell.logout()

    def test_identifier(self, make):
        doorbell = make()

        assert doorbell.serial_identifier == "".join(str(byte) for byte in SERIAL.encode()).rstrip("0")
        assert doorbell._type is DeviceType.OUTDOOR

    def test_login_refused(self, make):
        FakeLink.fault = BadCredentials("wrong")

        with pytest.raises(DeviceError) as err:
            make()

        assert err.value.args[1] == 1

    def test_opens_a_door(self, make, mocker: MockerFixture):
        open_door = mocker.patch("intercom.intercom.open_door", mocker.AsyncMock())
        make().unlock_door(1)

        assert open_door.call_args.args[1:] == (2,)
        assert open_door.call_args.kwargs == {"reason": "abcd"}

    @pytest.mark.parametrize("type_number, body", [
        (603, "<RemoteControlDoor><cmd>open</cmd></RemoteControlDoor>"),
        (602, "<RemoteControlDoor><channelNo>1</channelNo><cmd>open</cmd>"
              "<controlType>monitor</controlType></RemoteControlDoor>"),
    ])
    def test_opens_a_door_through_isapi(self, make, mocker: MockerFixture, type_number, body):
        mocker.patch("intercom.intercom.open_door", mocker.AsyncMock(side_effect=Unsupported("notSupport")))
        doorbell = make(type_number)
        call = mocker.patch.object(doorbell._client, "call")
        doorbell.unlock_door(0)

        call.assert_called_once_with("PUT", "/ISAPI/AccessControl/RemoteControl/door/1", body)

    def test_outputs(self, make, mocker: MockerFixture):
        mocker.patch("intercom.intercom.count_outputs", mocker.AsyncMock(return_value=2))

        assert make().get_num_outputs() == 2

    def test_outputs_unknown(self, make, mocker: MockerFixture):
        mocker.patch("intercom.intercom.count_outputs", mocker.AsyncMock(return_value=None))
        doorbell = make()
        mocker.patch.object(doorbell._client, "call", side_effect=DeviceError("no", 23, "no"))

        assert doorbell.get_num_outputs() == 1

    @pytest.fixture
    def saved(self, mocker: MockerFixture):
        """The pictures saved, and no request over HTTP"""
        mocker.patch("doorbell.requests.get", side_effect=ConnectionError)
        return mocker.patch.object(Doorbell, "_save_snapshot_result", return_value="snapshot.jpg")

    def test_snapshot(self, make, saved):
        assert make().take_snapshot() == "snapshot.jpg"
        saved.assert_called_once_with(JPEG)
        assert len(FakeLink.made) == 1

    def test_snapshot_of_an_indoor_station_is_of_its_door_station(self, make, saved, mocker: MockerFixture):
        mocker.patch("intercom.intercom.read_linked_addresses",
                     mocker.AsyncMock(return_value=SimpleNamespace(door_station="192.0.2.20")))

        assert make(602).take_snapshot() == "snapshot.jpg"
        assert [(link.host, link.closed) for link in FakeLink.made] == [("192.0.2.10", False), ("192.0.2.20", True)]

    def test_no_snapshot_without_a_door_station(self, make, saved, mocker: MockerFixture):
        mocker.patch("intercom.intercom.read_linked_addresses",
                     mocker.AsyncMock(return_value=SimpleNamespace(door_station=None)))

        assert make(602).take_snapshot() is None
        saved.assert_not_called()

    def test_notice(self, make, mocker: MockerFixture, tmp_path):
        notify = mocker.patch("intercom.intercom.notify", mocker.AsyncMock())
        image = tmp_path / "notice.jpg"
        image.write_bytes(JPEG)
        make(602).send_notice("Door|A parcel", str(image))

        assert notify.call_args.args[1:] == ("Door", "A parcel")
        assert notify.call_args.kwargs["picture"] == JPEG
        assert notify.call_args.kwargs["number"].startswith("ha-")

    def test_broadcast(self, make, mocker: MockerFixture, tmp_path):
        """The sound is in the codec of the device, and the voice closes after it"""
        mocker.patch("doorbell.time.sleep")
        segment = mocker.patch("pydub.AudioSegment.from_file").return_value
        audio = segment.set_frame_rate.return_value.set_channels.return_value.set_sample_width.return_value
        audio.export.side_effect = lambda buffer, **options: buffer.write(b"h" * 44 + b"sound")
        sound = tmp_path / "sound.mp3"
        sound.touch()

        assert make().start_voice_forwarding(str(sound)) is True
        wait_until(lambda: FakeVoice.made and FakeVoice.made[0].ended)
        assert FakeVoice.made[0].played == b"sound"
        assert audio.export.call_args.kwargs["codec"] == "pcm_alaw"

    def test_broadcast_of_a_broken_file_closes_the_voice(self, make, mocker: MockerFixture, tmp_path):
        mocker.patch("pydub.AudioSegment.from_file", side_effect=ValueError("not a sound"))
        sound = tmp_path / "sound.mp3"
        sound.touch()
        make().start_voice_forwarding(str(sound))

        wait_until(lambda: FakeVoice.made and FakeVoice.made[0].ended)

    def test_broadcast_refused(self, make):
        FakeVoice.fault = Unsupported("notSupport")

        assert make().start_voice_forwarding("sound.mp3") is False

    def test_events_reach_the_handlers_while_the_main_loop_waits_for_isapi(self, make, mocker: MockerFixture):
        """The main loop waits for the thread of the alarms, so that thread must not wait for it"""
        doorbell = make()
        handler = mocker.MagicMock()
        handler.name = "test"
        handler.video_intercom_alarm = mocker.AsyncMock()

        async def run():
            manager = EventManager()
            manager._handlers = {handler}
            manager.start()
            manager.arm(doorbell)
            FakeAlarms.made[0].say(ring_now())
            time.sleep(0.05)
            assert doorbell._client.picture() == JPEG
            await asyncio.sleep(0.05)

        asyncio.run(run())

        received, alarm = handler.video_intercom_alarm.call_args.args
        assert received is doorbell
        assert alarm.code == 17

    def test_online_sensor(self, make, mocker: MockerFixture):
        doorbell = make()

        async def scenario():
            manager = EventManager()
            manager._offline_debounce_seconds = 0
            set_state = mocker.patch.object(manager, "_set_online_sensor_state", mocker.AsyncMock())
            manager.arm(doorbell)
            mocker.patch.object(intercom, "REOPEN_AFTER", (0.05,))
            FakeAlarms.made[0].say(Unreachable("gone"))
            await asyncio.sleep(0.3)
            return [call.args[1] for call in set_state.call_args_list]

        assert asyncio.run(scenario()) == ["offline", "online"]

