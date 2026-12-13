"""Manage SDK alarm/event callbacks coming from Hikvision devices."""

from __future__ import annotations

import asyncio
from ctypes import CDLL, CFUNCTYPE, POINTER, c_void_p, cast, string_at
import logging
from typing import Callable, Optional

from .doorbell import Doorbell, Registry
from .sdk.hcnetsdk import (
    ALARMINFO_V30_ALARMTYPE_MOTION_DETECTION,
    BOOL,
    COMM_ALARM_ACS,
    COMM_ALARM_V30,
    COMM_ALARM_VIDEO_INTERCOM,
    COMM_ISAPI_ALARM,
    COMM_UPLOAD_VIDEO_INTERCOM_EVENT,
    DWORD,
    LONG,
    NET_DVR_ACS_ALARM_INFO,
    NET_DVR_ALARM_ISAPI_INFO,
    NET_DVR_ALARMER,
    NET_DVR_ALARMINFO_V30,
    NET_DVR_VIDEO_INTERCOM_ALARM,
    NET_DVR_VIDEO_INTERCOM_EVENT,
    VIDEO_INTERCOM_EVENT_EVENTTYPE_AUTHENTICATION_LOG,
    VIDEO_INTERCOM_EVENT_EVENTTYPE_UNLOCK_LOG,
    MessageCallbackAlarmInfoUnion,
)
from .sdk.utils import SDKError

_LOGGER = logging.getLogger(__name__)


def event_picture(alarm_info) -> Optional[bytes]:
    """Return the JPEG attached to an unlock or authentication event, or None.

    Must be copied inside the SDK callback because the SDK frees the buffer on return.
    """
    if not isinstance(alarm_info, NET_DVR_VIDEO_INTERCOM_EVENT):
        return None
    if alarm_info.byEventType == VIDEO_INTERCOM_EVENT_EVENTTYPE_UNLOCK_LOG:
        record = alarm_info.uEventInfo.struUnlockRecord
    elif alarm_info.byEventType == VIDEO_INTERCOM_EVENT_EVENTTYPE_AUTHENTICATION_LOG:
        record = alarm_info.uEventInfo.struAuthInfo
    else:
        return None
    if not record.dwPicDataLen or not record.pImage:
        return None
    return string_at(record.pImage, record.dwPicDataLen)


class EventHandler:
    """Base class defining the callbacks invoked when an SDK event arrives."""

    name: str = "BaseHandler"

    async def motion_detection(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info: NET_DVR_ALARMINFO_V30,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        raise NotImplementedError

    async def video_intercom_event(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info: NET_DVR_VIDEO_INTERCOM_EVENT,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        raise NotImplementedError

    async def video_intercom_alarm(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info: NET_DVR_VIDEO_INTERCOM_ALARM,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        raise NotImplementedError

    async def isapi_alarm(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info: NET_DVR_ALARM_ISAPI_INFO,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        raise NotImplementedError

    async def acs_alarm(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info: NET_DVR_ACS_ALARM_INFO,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        raise NotImplementedError

    async def unhandled_event(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info_pointer,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        raise NotImplementedError

    def on_online_state(self, doorbell: Doorbell, state: str) -> None:
        """Called when the SDK exception callback reports online/offline."""

    def __repr__(self) -> str:
        return self.name


class EventManager:
    """Register C callbacks with HCNetSDK and dispatch events to asyncio handlers."""

    _offline_debounce_seconds = 2.0

    def __init__(
        self,
        sdk: CDLL,
        doorbells: Registry,
        loop: asyncio.AbstractEventLoop,
        enable_exception_callback: bool = False,
    ) -> None:
        self._sdk = sdk
        self._doorbells = doorbells
        self._enable_exception_callback = enable_exception_callback
        self._handlers: set[EventHandler] = set()
        self._background_tasks: set[asyncio.Task] = set()
        self._pending_offline_tasks: dict[int, asyncio.Task] = {}
        self._online_sensor_states: dict[Doorbell, str] = {}
        self._async_loop = loop
        self._started = False
        self._exception_started = False
        self.callback_func: Optional[Callable] = None
        self.exception_callback_func: Optional[Callable] = None

    def _cast_alarm_info(self, command: int, callback_alarm_info_p):
        if command == COMM_ALARM_V30:
            return cast(callback_alarm_info_p, POINTER(NET_DVR_ALARMINFO_V30)).contents
        if command == COMM_ALARM_VIDEO_INTERCOM:
            return cast(callback_alarm_info_p, POINTER(NET_DVR_VIDEO_INTERCOM_ALARM)).contents
        if command == COMM_UPLOAD_VIDEO_INTERCOM_EVENT:
            return cast(callback_alarm_info_p, POINTER(NET_DVR_VIDEO_INTERCOM_EVENT)).contents
        if command == COMM_ISAPI_ALARM:
            return cast(callback_alarm_info_p, POINTER(NET_DVR_ALARM_ISAPI_INFO)).contents
        if command == COMM_ALARM_ACS:
            return cast(callback_alarm_info_p, POINTER(NET_DVR_ACS_ALARM_INFO)).contents
        _LOGGER.warning("Received unhandled SDK command: %s", command)
        return callback_alarm_info_p

    async def _invoke_handlers(
        self, command, device: NET_DVR_ALARMER, alarm_info, buffer_length, user_pointer
    ) -> None:
        try:
            doorbell = self._doorbells.getBySerialNumber(device.serialNumber())
        except KeyError:
            _LOGGER.debug(
                "Ignoring SDK event from unregistered serial %s", device.serialNumber()
            )
            return

        for handler in list(self._handlers):
            match alarm_info:
                case NET_DVR_ALARMINFO_V30() if (
                    alarm_info.dwAlarmType == ALARMINFO_V30_ALARMTYPE_MOTION_DETECTION
                ):
                    handler_func = handler.motion_detection
                case NET_DVR_VIDEO_INTERCOM_ALARM():
                    handler_func = handler.video_intercom_alarm
                case NET_DVR_VIDEO_INTERCOM_EVENT():
                    handler_func = handler.video_intercom_event
                case NET_DVR_ALARM_ISAPI_INFO():
                    handler_func = handler.isapi_alarm
                case NET_DVR_ACS_ALARM_INFO():
                    handler_func = handler.acs_alarm
                case _:
                    handler_func = handler.unhandled_event

            task = self._async_loop.create_task(
                handler_func(doorbell, command, device, alarm_info, buffer_length, user_pointer),
                name=handler.name,
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

    def _handle_callback(
        self, command: int, alarm_device_pointer, alarm_info_pointer, buffer_length, user_pointer
    ) -> None:
        _LOGGER.debug("Callback invoked from SDK (command=%s)", hex(command))
        device: NET_DVR_ALARMER = alarm_device_pointer.contents
        alarm_info = self._cast_alarm_info(command, alarm_info_pointer)

        if isinstance(alarm_info, NET_DVR_VIDEO_INTERCOM_EVENT):
            picture = event_picture(alarm_info)
            alarm_info = NET_DVR_VIDEO_INTERCOM_EVENT.from_buffer_copy(alarm_info)
            alarm_info.picture = picture
        elif isinstance(alarm_info, NET_DVR_ALARMINFO_V30):
            alarm_info = NET_DVR_ALARMINFO_V30.from_buffer_copy(alarm_info)
        elif isinstance(alarm_info, NET_DVR_VIDEO_INTERCOM_ALARM):
            alarm_info = NET_DVR_VIDEO_INTERCOM_ALARM.from_buffer_copy(alarm_info)
        elif isinstance(alarm_info, NET_DVR_ACS_ALARM_INFO):
            alarm_info = NET_DVR_ACS_ALARM_INFO.from_buffer_copy(alarm_info)

        device_copy = NET_DVR_ALARMER.from_buffer_copy(device)
        if not self._async_loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self._invoke_handlers(
                    command, device_copy, alarm_info, buffer_length, user_pointer
                ),
                self._async_loop,
            )

    async def _process_exception(self, exception_type: int, user_id: int) -> None:
        target_doorbell: Optional[Doorbell] = None
        for _, doorbell in list(self._doorbells.items()):
            doorbell_id = getattr(doorbell, "user_id", getattr(doorbell, "_user_id", None))
            if doorbell_id == user_id:
                target_doorbell = doorbell
                break

        if target_doorbell is None:
            return

        if exception_type == 0x8006:
            _LOGGER.debug(
                "Doorbell %s dropped connection (SDK exception 0x8006)",
                target_doorbell._config.name,
            )
            if user_id not in self._pending_offline_tasks:
                self._pending_offline_tasks[user_id] = self._async_loop.create_task(
                    self._set_offline_after_debounce(user_id, target_doorbell)
                )
            return

        if exception_type == 0x8016:
            _LOGGER.debug(
                "Doorbell %s reconnected successfully (SDK exception 0x8016)",
                target_doorbell._config.name,
            )
            pending_task = self._pending_offline_tasks.pop(user_id, None)
            if pending_task:
                pending_task.cancel()
            self._set_online_sensor_state(target_doorbell, "online")

    async def _set_offline_after_debounce(self, user_id: int, target_doorbell: Doorbell) -> None:
        await asyncio.sleep(self._offline_debounce_seconds)
        self._pending_offline_tasks.pop(user_id, None)
        self._set_online_sensor_state(target_doorbell, "offline")

    def _set_online_sensor_state(self, target_doorbell: Doorbell, new_state: str) -> None:
        previous_state = self._online_sensor_states.setdefault(target_doorbell, "online")
        if previous_state == new_state:
            return
        self._online_sensor_states[target_doorbell] = new_state
        for handler in list(self._handlers):
            try:
                handler.on_online_state(target_doorbell, new_state)
            except Exception as err:
                _LOGGER.error("Failed to notify online state %s: %s", new_state, err)

    def _get_exception_callback_func(self):
        @CFUNCTYPE(None, DWORD, LONG, LONG, c_void_p)
        def exc_callback(dwType: int, lUserID: int, lHandle: int, pUser: c_void_p):
            _LOGGER.debug(
                "SDK Global Exception Event -> Code: %s for UserID: %s", hex(dwType), lUserID
            )
            if dwType in (0x8006, 0x8016):
                asyncio.run_coroutine_threadsafe(
                    self._process_exception(dwType, lUserID),
                    self._async_loop,
                )

        return exc_callback

    def register_handler(self, handler: EventHandler) -> None:
        self._handlers.add(handler)

    def remove_handler(self, handler: EventHandler) -> None:
        self._handlers.discard(handler)

    def _get_callback_func(self):
        @CFUNCTYPE(
            BOOL,
            LONG,
            POINTER(NET_DVR_ALARMER),
            POINTER(MessageCallbackAlarmInfoUnion),
            DWORD,
            c_void_p,
        )
        def callback(
            command: int, alarm_device_pointer, alarm_info_pointer, buffer_length, user_pointer
        ):
            self._handle_callback(
                command,
                alarm_device_pointer,
                alarm_info_pointer,
                buffer_length,
                user_pointer,
            )
            return True

        return callback

    def enable_exception_callback(self) -> None:
        """Enable the SDK exception callback if not already enabled."""
        if self._exception_started:
            return
        _LOGGER.debug("Enabling SDK exception callback for Online sensor")
        self.exception_callback_func = self._get_exception_callback_func()
        exc_result = self._sdk.NET_DVR_SetExceptionCallBack_V30(
            0, None, self.exception_callback_func, None
        )
        if not exc_result:
            raise SDKError(self._sdk, "Error while setting up event manager exception callback")
        self._exception_started = True

    def start(self) -> None:
        """Register the callbacks with the SDK."""
        if not self._started:
            _LOGGER.debug("Registering SDK message callback function")
            self.callback_func = self._get_callback_func()
            result = self._sdk.NET_DVR_SetDVRMessageCallBack_V50(0, self.callback_func, None)
            if not result:
                raise SDKError(self._sdk, "Error while setting up event manager")
            self._started = True

        if self._enable_exception_callback:
            self.enable_exception_callback()
