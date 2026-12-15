"""A device, with aiohikvision: everything the add-on asks of it goes through its port 8000.

The methods are synchronous, and fail with a `DeviceError`. They all share one session of the device.

The alarms come in the thread of aiohikvision. Never wait there for the main loop: that one may be waiting for
an ISAPI request, which needs this thread.
"""
import asyncio
from datetime import UTC, datetime, timedelta
from typing import Callable, Optional

from aiohikvision import BadCredentials, HikvisionError, LockedOut
from aiohikvision.models.calls import CallStatus
from aiohikvision.parsers.system import TIME, parse_clock
from aiohikvision.sdk import intercom
from aiohikvision.sdk.alarm_frames import AccessRecord, DocumentAlarm, PortAlarm, RawAlarm
from aiohikvision.sdk.alarms import AlarmChannel
from aiohikvision.sdk.calls import Apartment, CallCommand, Ring, read_call_status, send_call_signal
from aiohikvision.sdk.frames import PortIdentity
from aiohikvision.sdk.link import SdkLink
from aiohikvision.sdk.voice import VoiceTalk, read_voice_channel
from aiohikvision.services.intercom.talk import TalkChannel, TalkEnd, TalkError
from loguru import logger

import isapi
from isapi import IsapiClient, describe

# The command types of `callsignal`, by the numbers Hikvision gives them
CALL_COMMANDS = {
    0: CallCommand.REQUEST,
    1: CallCommand.CANCEL,
    2: CallCommand.ANSWER,
    3: CallCommand.REJECT,
    4: CallCommand.BELL_TIMEOUT,
    5: CallCommand.HANG_UP,
    6: CallCommand.DEVICE_ON_CALL,
}
# Where a call stands, by the numbers Hikvision gives it
CALL_STATUSES = {CallStatus.IDLE: 1, CallStatus.RINGING: 2, CallStatus.ON_CALL: 3}

# Written by the device in its record of the unlocking: what the add-on always wrote, so that the
# control source of the events stays the same
UNLOCK_REASON = "abcd"
# The picture of the main stream of the first channel
PICTURE_URL = "/ISAPI/Streaming/channels/101/picture"
# A device that does not name the codec of its voice gets mu-law, which the add-on always sent
DEFAULT_VOICE = TalkChannel("1", "G.711ulaw")
# Seconds between the answer of an indoor station and its voice
VOICE_AFTER_ANSWER = 0.5

# Seconds before listening again to a device that went away, the last one for every further attempt
REOPEN_AFTER = (5, 10, 20, 40, 60)
# Seconds when it refuses the login instead: each try counts towards the lock of the account
REOPEN_AFTER_REFUSAL = 600
# Devices send alarms of hours or days ago among the new ones: those from before listening are dropped, but
# for these last seconds, the time the connection takes
BEFORE_LISTENING = timedelta(seconds=5)
# The clock of a device may be set while it is listened to: read again for an alarm that looks old, not more
# often than this
CLOCK_VALID_FOR = timedelta(minutes=1)


class IntercomClient(IsapiClient):
    """What the add-on does with a device, in one session of its port 8000 that the first command opens."""

    def __init__(self, ip: str, port: int, username: str, password: str, redact_cards: bool = False) -> None:
        super().__init__(ip, port, username, password, redact_cards)
        self._listening: Optional[asyncio.Task[None]] = None
        self._following: Optional[asyncio.Task[None]] = None
        self._voice: Optional[VoiceTalk] = None
        self._clock_offset: Optional[timedelta] = None
        self._clock_error: Optional[timedelta] = None
        self._clock_read_at = datetime.min.replace(tzinfo=UTC)
        self._unread_codes: set[int] = set()

    # ------------------------------------------------------------ the device

    def identity(self) -> Optional[PortIdentity]:
        """Log in, and return the serial number and the type the device answers with."""
        async def read() -> Optional[PortIdentity]:
            return await (await self._linked()).read_identity()

        return self._run("Error while logging in", read(), isapi.CALL_WITHIN)

    def open_door(self, lock_id: int) -> None:
        """Open a door; `lock_id` is from 0."""
        async def send() -> None:
            await intercom.open_door(await self._linked(), lock_id + 1, reason=UNLOCK_REASON)

        self._run(f"Error while opening door {lock_id + 1}", send(), isapi.CALL_WITHIN)

    def linked_door_station(self) -> Optional[str]:
        """Return the address of the main door station an indoor station is linked to."""
        async def read() -> Optional[str]:
            return (await intercom.read_linked_addresses(await self._linked())).door_station

        return self._run("Error while reading the linked devices", read(), isapi.CALL_WITHIN)

    def count_outputs(self) -> Optional[int]:
        """Return the number of relays the device says it has; None when it does not say."""
        async def read() -> Optional[int]:
            return await intercom.count_outputs(await self._linked())

        return self._run("Error while getting device ability", read(), isapi.CALL_WITHIN)

    def picture(self) -> bytes:
        """Return a JPEG of what the camera sees now."""
        async def read() -> bytes:
            return (await (await self._linked()).read_bytes(PICTURE_URL)).body

        return self._run("Error while taking a picture", read(), isapi.CALL_WITHIN)

    def notify(self, title: str, text: str, number: str, at: datetime, picture: Optional[bytes] = None) -> None:
        """Show a notice on the screen of an indoor station."""
        async def send() -> None:
            await intercom.notify(await self._linked(), title, text, picture=picture, number=number, at=at)

        self._run("Error while sending the notice", send(), isapi.CALL_WITHIN)

    # -------------------------------------------------------------- the call

    def send_call_signal(self, cmd_type: int) -> None:
        """Answer, refuse or end the call the device is in; `cmd_type` is one of CALL_COMMANDS."""
        async def send() -> None:
            await send_call_signal(await self._linked(), CALL_COMMANDS[cmd_type])

        self._run("Error while sending the call signal", send(), isapi.CALL_WITHIN)

    def call_status(self) -> int:
        """Return where the call of the device stands, by the numbers of CALL_STATUSES; 0 when it does not say."""
        async def read() -> int:
            status = await read_call_status(await self._linked())
            return 0 if status is None else CALL_STATUSES.get(status, 0)

        return self._run("Error while reading the call status", read(), isapi.CALL_WITHIN)

    def ring(self, building: int, unit: int, floor: int, room: int, dev_index: int) -> None:
        """Make an indoor station ring, and open its voice once somebody answers."""
        apartment = Apartment(room=room, floor=floor, entrance=unit, building=building, number=dev_index)
        self._run("Error while calling the indoor station", self._start_ring(apartment), isapi.CALL_WITHIN)

    def stop_ring(self) -> bool:
        """End the call made by `ring`, whether it was answered or not; return False without one."""
        return self._run("Error while ending the call", self._stop_ring(), isapi.CALL_WITHIN)

    async def _start_ring(self, apartment: Apartment) -> None:
        await self._stop_ring()
        ring = Ring(await self._linked(), apartment)
        await ring.open()
        self._following = asyncio.create_task(self._follow(ring))

    async def _follow(self, ring: Ring) -> None:
        """Do what the indoor station asks, until the call ends on either side."""
        try:
            while not await self._next_step(ring):
                pass
        except HikvisionError as err:
            logger.warning("The call was lost: {}", describe(err))
        finally:
            if self._following is asyncio.current_task():
                self._following = None
            await self._close_voice()
            await ring.close()

    async def _next_step(self, ring: Ring) -> bool:
        """Wait for the next signal of the indoor station; return whether it ended the call."""
        signal = await ring.wait()
        logger.debug("The indoor station sent the call signal {}", signal)
        if signal is not CallCommand.ANSWER:
            return ring.over
        await asyncio.sleep(VOICE_AFTER_ANSWER)
        try:
            await self._open_voice()
        except HikvisionError as err:
            logger.error("The voice of the call did not open: {}", describe(err))
        return False

    async def _stop_ring(self) -> bool:
        following = self._following
        if following is None:
            return False
        following.cancel()
        await asyncio.wait({following})
        return True

    # ------------------------------------------------------------- the voice

    def open_voice(self) -> str:
        """Open the voice of the device, unless it is already; return its codec, `G.711ulaw` or `G.711alaw`."""
        return self._run("Error while opening the voice", self._open_voice(), isapi.CALL_WITHIN)

    def play(self, sound: bytes) -> None:
        """Play sound in the codec of the voice, and return when it ends or the voice is closed."""
        async def play() -> None:
            if self._voice is not None:
                await self._voice.play(sound)

        self._run("Error while playing sound", play(), None)

    def close_voice(self) -> bool:
        """Close the voice; return False when it was not open."""
        return self._run("Error while closing the voice", self._close_voice(), isapi.CALL_WITHIN)

    async def _open_voice(self) -> str:
        if self._voice is not None and not self._voice.ended:
            return self._voice.codec
        link = await self._linked()
        voice = VoiceTalk(link, await read_voice_channel(link) or DEFAULT_VOICE,
                          lambda reason: logger.debug("The voice ended: {}", reason))
        try:
            await voice.open()
        except TalkError as err:
            # The library names it for a person; its cause says what the device did
            if isinstance(err.__cause__, HikvisionError):
                raise err.__cause__
            raise
        self._voice = voice
        return voice.codec

    async def _close_voice(self) -> bool:
        voice, self._voice = self._voice, None
        if voice is None or voice.ended:
            return False
        await voice.close(TalkEnd.STOPPED)
        return True

    # ------------------------------------------------------------ the alarms

    def listen(self, on_alarm: Callable[[PortAlarm], None], on_connection: Callable[[bool], None]) -> None:
        """Listen to the alarms of the device from now on, again each time it comes back.

        Both are called in the thread of aiohikvision, and must not wait. `on_connection` hears when the device
        goes away (False) and comes back (True).

        Raises:
            DeviceError: the device refused to send its alarms, or did not answer
        """
        self._run("Error while listening to events", self._start_listening(on_alarm, on_connection),
                  isapi.CALL_WITHIN)

    async def _start_listening(self, on_alarm: Callable[[PortAlarm], None],
                               on_connection: Callable[[bool], None]) -> None:
        if self._listening is not None:
            return
        channel = await self._open_alarms()
        self._listening = asyncio.create_task(self._listen(channel, on_alarm, on_connection))

    async def _open_alarms(self) -> AlarmChannel:
        link = await self._linked()
        await self._read_clock(link)
        channel = AlarmChannel(link)
        await channel.open()
        return channel

    async def _listen(self, channel: AlarmChannel, on_alarm: Callable[[PortAlarm], None],
                      on_connection: Callable[[bool], None]) -> None:
        while True:
            try:
                await self._hand_on(channel, on_alarm)
            except HikvisionError as err:
                logger.warning("The device at {} stopped sending its events: {}", self._endpoint.host, describe(err))
            finally:
                channel.close()
            on_connection(False)
            channel = await self._reopen_alarms()
            logger.info("Listening again to the events of the device at {}", self._endpoint.host)
            on_connection(True)

    async def _hand_on(self, channel: AlarmChannel, on_alarm: Callable[[PortAlarm], None]) -> None:
        """Hand on every alarm of now, until the channel breaks."""
        since = datetime.now(UTC)
        async for alarm in channel:
            if isinstance(alarm, RawAlarm):
                self._tell_unread(alarm)
            elif await self._is_old(alarm, since):
                logger.info("Dropped an alarm the device at {} kept, of {:%Y-%m-%d %H:%M:%S} UTC",
                            self._endpoint.host, max(self._times(alarm)))
            else:
                try:
                    on_alarm(alarm)
                except Exception as err:
                    # One alarm that cannot be handled is no reason to miss the next ones
                    logger.error("An alarm was not handled: {}: {}", type(err).__name__, err)

    def _tell_unread(self, alarm: RawAlarm) -> None:
        """Say once which alarm is not read. Never what it holds: it may be a name, a card or a face."""
        if alarm.code in self._unread_codes:
            return
        self._unread_codes.add(alarm.code)
        logger.warning("The device at {} sent an alarm that aiohikvision does not read yet: code {:#x}, {} bytes. "
                       "Please report it, with what happened at the device", self._endpoint.host, alarm.code,
                       len(alarm.body))

    async def _reopen_alarms(self) -> AlarmChannel:
        """Try until the device sends its alarms again."""
        attempt = 0
        delay: float = REOPEN_AFTER[0]
        while True:
            await asyncio.sleep(delay)
            try:
                return await self._open_alarms()
            except HikvisionError as err:
                attempt += 1
                delay = REOPEN_AFTER[min(attempt, len(REOPEN_AFTER) - 1)]
                if isinstance(err, (BadCredentials, LockedOut)):
                    delay = REOPEN_AFTER_REFUSAL
                logger.debug("The device at {} is still away, next try in {} seconds: {}", self._endpoint.host,
                             delay, describe(err))

    async def _read_clock(self, link: SdkLink) -> None:
        """Learn how far the clock of the device is from UTC; without it no alarm is taken for an old one."""
        self._clock_read_at = datetime.now(UTC)
        self._clock_offset = self._clock_error = None
        try:
            clock = parse_clock(await link.read_xml(TIME, optional=True))
        except HikvisionError as err:
            logger.debug("The clock of the device at {} was not read: {}", self._endpoint.host, describe(err))
            return
        if clock is not None and clock.local_time is not None:
            now = datetime.now(UTC)
            # Most alarms have no time zone: aiohikvision reads them as UTC, and so must the clock be
            self._clock_offset = clock.local_time.replace(tzinfo=UTC) - now
            # How wrong the clock itself is, for the alarms that do have one
            self._clock_error = clock.local_time - now

    async def _is_old(self, alarm: PortAlarm, since: datetime) -> bool:
        """Return whether an alarm is from before the add-on listened."""
        def is_before() -> bool:
            times = self._times(alarm)
            return bool(times) and max(times) < since - BEFORE_LISTENING

        if is_before() and datetime.now(UTC) - self._clock_read_at > CLOCK_VALID_FOR:
            await self._read_clock(await self._linked())
        return is_before()

    def _times(self, alarm: PortAlarm) -> list[datetime]:
        """Return when an alarm happened, by our clock; none without its time or the clock of the device.

        An ISAPI event has two: some devices write their local time with a time zone that is not theirs."""
        if self._clock_offset is None or self._clock_error is None:
            return []
        if isinstance(alarm, DocumentAlarm):
            written = alarm.event.device_time
            return [] if written is None else [written - self._clock_error,
                                               written.replace(tzinfo=UTC) - self._clock_offset]
        written = getattr(alarm, "time", None)
        if written is None:
            return []
        is_utc = isinstance(alarm, AccessRecord) and alarm.utc
        return [written - (self._clock_error if is_utc else self._clock_offset)]

    async def _close(self) -> None:
        """End everything that is open on the device, then its session."""
        listening, self._listening = self._listening, None
        if listening is not None:
            listening.cancel()
            await asyncio.wait({listening})
        await self._stop_ring()
        await self._close_voice()
        await super()._close()
