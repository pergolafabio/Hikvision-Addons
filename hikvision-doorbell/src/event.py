"""Manage events coming from the Hikvision devices"""
import asyncio
from ctypes import CDLL, CFUNCTYPE, POINTER, c_void_p, cast, sizeof, string_at
from typing import Optional
from typing_extensions import override
from loguru import logger
from aiohikvision.sdk.alarm_frames import PortAlarm
import alarms
from doorbell import Doorbell, Registry

from sdk.hcnetsdk import ALARMINFO_V30_ALARMTYPE_MOTION_DETECTION, BOOL, COMM_ALARM_V30, COMM_ALARM_VIDEO_INTERCOM, COMM_UPLOAD_VIDEO_INTERCOM_EVENT, DWORD, LONG, NET_DVR_ALARMER, NET_DVR_ALARMINFO_V30, NET_DVR_VIDEO_INTERCOM_ALARM, NET_DVR_VIDEO_INTERCOM_EVENT, NET_DVR_ALARM_ISAPI_INFO, NET_DVR_ACS_ALARM_INFO, COMM_ISAPI_ALARM, COMM_ALARM_ACS, MessageCallbackAlarmInfoUnion, VIDEO_INTERCOM_EVENT_EVENTTYPE_AUTHENTICATION_LOG, VIDEO_INTERCOM_EVENT_EVENTTYPE_UNLOCK_LOG
from sdk.utils import SDKError


def event_picture(alarm_info) -> Optional[bytes]:
    """Return the JPEG attached to an unlock or authentication event, or None.
    It has to be copied inside the SDK callback, the SDK frees the buffer when the callback returns"""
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
    """Base class defining the callbacks methods to be invoked when an event is received from a device"""

    name: str = 'BaseHandler'

    async def motion_detection(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_ALARMINFO_V30,
            buffer_length,
            user_pointer: c_void_p):
        raise NotImplementedError

    async def video_intercom_event(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_VIDEO_INTERCOM_EVENT,
            buffer_length,
            user_pointer: c_void_p):
        raise NotImplementedError

    async def video_intercom_alarm(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_VIDEO_INTERCOM_ALARM,
            buffer_length,
            user_pointer: c_void_p):
        raise NotImplementedError

    async def isapi_alarm(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_ALARM_ISAPI_INFO,
            buffer_length,
            user_pointer: c_void_p):
        raise NotImplementedError

    async def acs_alarm(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_ACS_ALARM_INFO,
            buffer_length,
            user_pointer: c_void_p):
        raise NotImplementedError

    async def unhandled_event(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info_pointer,
            buffer_length,
            user_pointer: c_void_p):
        raise NotImplementedError

    def __repr__(self) -> str:
        return self.name


class ConsoleHandler(EventHandler):
    """Useful for debugging: it outputs each event it receives with the configured logger"""
    name = 'ConsoleSTDOUT'

    def __init__(self) -> None:
        super().__init__()
        logger.info("Setting up event handler: Console stdout")

    @override
    async def motion_detection(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_ALARMINFO_V30,
            buffer_length,
            user_pointer: c_void_p):
        logger.info("Motion detected from {}", doorbell._config.name)

    @override
    async def video_intercom_event(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_VIDEO_INTERCOM_EVENT,
            buffer_length,
            user_pointer: c_void_p):
        logger.info("Video intercom event from {}", doorbell._config.name)

    @override
    async def video_intercom_alarm(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_VIDEO_INTERCOM_ALARM,
            buffer_length,
            user_pointer: c_void_p):
        logger.info("Video intercom alarm from {}", doorbell._config.name)

    @override
    async def isapi_alarm(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_ALARM_ISAPI_INFO,
            buffer_length,
            user_pointer: c_void_p):
        #logger.info("Isapi alarm from {}", doorbell._config.name)
        pass

    @override
    async def acs_alarm(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_ACS_ALARM_INFO,
            buffer_length,
            user_pointer: c_void_p):
        logger.info("ACS alarm from {}", doorbell._config.name)

    @override
    async def unhandled_event(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info_pointer,
            buffer_length,
            user_pointer: c_void_p):
        logger.warning("Unknown event from {}", doorbell._config.name)


class EventManager:
    """Invoke the handlers when there are events coming from the devices, through the SDK or aiohikvision.

    Use `register_handler` with a subclass of `EventHandler`.

    Call `start`, then `arm` each device: it sends no event before.
    """
    _handlers: set[EventHandler] = set()
    _background_tasks = set()
    _offline_debounce_seconds = 2.0

    def __init__(self, sdk: Optional[CDLL], doorbells: Registry, enable_exception_callback: bool = False):
        self._sdk = sdk
        self._doorbells = doorbells
        self._enable_exception_callback = enable_exception_callback
        self._pending_offline_tasks: dict[Doorbell, asyncio.Task] = {}
        self._online_sensor_states: dict[Doorbell, str] = {}
        # Save a reference to the main asyncio loop to schedule from another thread
        self._async_loop = asyncio.get_running_loop()

    def _cast_alarm_info(self, command: int, callback_alarm_info_p):
        '''Cast the alarm_info pointer received from the callback to the correct Python class, depending on the value of `command`'''
        if (command == COMM_ALARM_V30):
            return cast(callback_alarm_info_p, POINTER(NET_DVR_ALARMINFO_V30)).contents
        elif (command == COMM_ALARM_VIDEO_INTERCOM):
            return cast(callback_alarm_info_p, POINTER(NET_DVR_VIDEO_INTERCOM_ALARM)).contents
        elif (command == COMM_UPLOAD_VIDEO_INTERCOM_EVENT):
            return cast(callback_alarm_info_p, POINTER(NET_DVR_VIDEO_INTERCOM_EVENT)).contents
        elif (command == COMM_ISAPI_ALARM):
            return cast(callback_alarm_info_p, POINTER(NET_DVR_ALARM_ISAPI_INFO)).contents
        elif (command == COMM_ALARM_ACS):
            return cast(callback_alarm_info_p, POINTER(NET_DVR_ACS_ALARM_INFO)).contents
        else:
            logger.warning("Received unhandled command: {}", command)
            return callback_alarm_info_p

    async def _invoke_handlers(self, command, device: NET_DVR_ALARMER, alarm_info, buffer_length, user_pointer):
        # Match the device information from the callback with a Doorbell instance in the registry
        doorbell = self._doorbells.getBySerialNumber(device.serialNumber())
        await self._dispatch(doorbell, command, device, alarm_info, buffer_length, user_pointer)

    async def _dispatch(self, doorbell: Optional[Doorbell], command, device: NET_DVR_ALARMER, alarm_info, buffer_length, user_pointer):
        """Start the function of each handler for this type of alarm"""
        logger.debug("Invoking {} handlers", len(self._handlers))
        for handler in self._handlers:

            # Select the handler function to call based on the type of alarm we have received
            match alarm_info:
                case NET_DVR_ALARMINFO_V30() if alarm_info.dwAlarmType == ALARMINFO_V30_ALARMTYPE_MOTION_DETECTION:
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

            # Ignore type checking since it gets confused by the match-case statement above
            task = asyncio.create_task(handler_func(doorbell, command, device, alarm_info, buffer_length, user_pointer), name=handler.name)  # type: ignore

            # Add task to the set. This creates a strong reference, as instructed by asyncio
            self._background_tasks.add(task)

            # To prevent keeping references to finished tasks forever, make each task remove its own reference from the set after completion:
            task.add_done_callback(self._background_tasks.discard)

    def _handle_callback(self, command: int, alarm_device_pointer, alarm_info_pointer, buffer_length, user_pointer):
        logger.debug("Callback invoked from SDK")
        device: NET_DVR_ALARMER = alarm_device_pointer.contents

        '''
        # Match the device information with the Doorbell instance
        doorbell = self._doorbells.getBySerialNumber(device.serialNumber())
        
        # ------------------------------------------------------------------
        # NATIVE SDK AUTO-ONLINE HEAL
        # If we are receiving alarm data packets, the device is explicitly online.
        # ------------------------------------------------------------------
        if doorbell:
            for handler in self._handlers:
                if handler.__class__.__name__ == 'MQTTHandler' or handler.name == 'MQTT':
                    try:
                        if hasattr(handler, '_sensors') and doorbell in handler._sensors:
                            doorbell_sensors = handler._sensors[doorbell]
                            online_sensor = doorbell_sensors.get('online') or doorbell_sensors.get('online_state')
                            # If the sensor is missing or currently marked offline, flip it back!
                            if online_sensor and getattr(online_sensor, '_state', None) != "online":
                                online_sensor.set_state("online")
                                logger.debug(f"SDK alarm channel traffic resumed: {doorbell._config.name} marked ONLINE.")
                    except Exception as sensor_err:
                        logger.error(f"Failed to auto-heal online state via SDK callback: {sensor_err}")
        # ------------------------------------------------------------------
        '''

        # Cast the alarm_info pointer to the correct Python class
        alarm_info = self._cast_alarm_info(command, alarm_info_pointer)
        if isinstance(alarm_info, NET_DVR_VIDEO_INTERCOM_EVENT):
            # The handlers may run after the callback has returned and the SDK has reused the buffer
            picture = event_picture(alarm_info)
            alarm_info = NET_DVR_VIDEO_INTERCOM_EVENT.from_buffer_copy(alarm_info)
            alarm_info.picture = picture

        # Invoke the registered handlers on the main asyncio loop
        future = asyncio.run_coroutine_threadsafe(
            self._invoke_handlers(
                command, device, alarm_info, buffer_length, user_pointer),
            self._async_loop)
        future.result()

    def arm(self, doorbell: Doorbell):
        """Receive the events of a doorbell, the way it is configured for. It must be authenticated already"""
        if doorbell.uses_sdk:
            doorbell.setup_alarm()
            return

        # Both are called in the thread of aiohikvision: they only schedule the work on the main loop and never
        # wait for it, since the main loop may be waiting for an ISAPI request that needs that thread
        def on_alarm(alarm: PortAlarm):
            structure = alarms.to_sdk(alarm)
            if structure is None:
                return
            command, alarm_info = structure
            asyncio.run_coroutine_threadsafe(
                self._dispatch(doorbell, command, NET_DVR_ALARMER(), alarm_info, sizeof(alarm_info), None),
                self._async_loop)

        def on_connection(online: bool):
            asyncio.run_coroutine_threadsafe(self._connection_changed(doorbell, online), self._async_loop)

        doorbell.listen(on_alarm, on_connection)

    async def _process_exception(self, exception_type: int, user_id: int):
        """Toggles the HA sensor state based on native SDK connection exceptions."""
        target_index = None
        target_doorbell = None

        for index, doorbell in list(self._doorbells.items()):
            doorbell_id = getattr(doorbell, 'user_id', getattr(doorbell, '_user_id', None))
            if doorbell_id == user_id:
                target_index = index
                target_doorbell = doorbell
                break

        if target_index is None or target_doorbell is None:
            return

        if exception_type == 0x8006:
            log_msg = f"Doorbell index {target_index} dropped connection (SDK exception 0x8006)"
        elif exception_type == 0x8016:
            log_msg = f"Doorbell index {target_index} reconnected successfully (SDK exception 0x8016)"
        else:
            return

        logger.debug(log_msg)

        await self._connection_changed(target_doorbell, online=exception_type == 0x8016)

    async def _connection_changed(self, target_doorbell: Doorbell, online: bool):
        """Show whether the device is there, once it has been away for a moment"""
        if not online:
            if target_doorbell not in self._pending_offline_tasks:
                self._pending_offline_tasks[target_doorbell] = asyncio.create_task(
                    self._set_offline_after_debounce(target_doorbell)
                )
            return

        pending_task = self._pending_offline_tasks.pop(target_doorbell, None)
        if pending_task:
            pending_task.cancel()
        await self._set_online_sensor_state(target_doorbell, "online")

    async def _set_offline_after_debounce(self, target_doorbell: Doorbell):
        await asyncio.sleep(self._offline_debounce_seconds)
        self._pending_offline_tasks.pop(target_doorbell, None)
        await self._set_online_sensor_state(target_doorbell, "offline")

    async def _set_online_sensor_state(self, target_doorbell: Doorbell, new_state: str):
        # Push the updated state directly to the HA entity handler
        for handler in self._handlers:
            if handler.__class__.__name__ == 'MQTTHandler' or handler.name == 'MQTT':
                try:
                    if hasattr(handler, '_sensors') and target_doorbell in handler._sensors:
                        doorbell_sensors = handler._sensors[target_doorbell]
                        online_sensor = doorbell_sensors.get('online') or doorbell_sensors.get('online_state')
                        if online_sensor:
                            previous_state = self._online_sensor_states.setdefault(target_doorbell, "online")
                            if previous_state == new_state:
                                continue
                            online_sensor.set_state(new_state)
                            self._online_sensor_states[target_doorbell] = new_state
                            if hasattr(handler, 'record_activity'):
                                if new_state == "offline":
                                    handler.record_activity(target_doorbell, "Device went offline", level="warning")
                                else:
                                    handler.record_activity(target_doorbell, "Device is back online", level="info")
                            logger.info(f"Successfully changed entity state for {target_doorbell._config.name} to {new_state}.")
                except Exception as sensor_err:
                    logger.error(f"Failed to update entity state to {new_state}: {sensor_err}")

    def _get_exception_callback_func(self):
        """C-compatible wrapper that catches hardware drops and reconnects"""
        @CFUNCTYPE(None, DWORD, LONG, LONG, c_void_p)
        def exc_callback(dwType: int, lUserID: int, lHandle: int, pUser: c_void_p):

            logger.debug(f"SDK Global Exception Event Triggered -> Code: {hex(dwType)} (Dec: {dwType}) for UserID: {lUserID}")

            if dwType in (0x8006, 0x8016):
                asyncio.run_coroutine_threadsafe(
                    self._process_exception(dwType, lUserID), 
                    self._async_loop
                )
        return exc_callback

    def register_handler(self, handler: EventHandler):
        logger.debug("Adding event handler {}", handler)
        self._handlers.add(handler)

    def remove_handler(self, handler: EventHandler):
        logger.debug("Removing event handler {}", handler)
        self._handlers.discard(handler)

    def _get_callback_func(self):
        '''Wrapper to allow the use of a method function as a C callback function'''
        @CFUNCTYPE(BOOL, LONG, POINTER(NET_DVR_ALARMER), POINTER(MessageCallbackAlarmInfoUnion), DWORD, c_void_p)
        def callback(command: int, alarm_device_pointer, alarm_info_pointer, buffer_length, user_pointer):
            self._handle_callback(
                command,
                alarm_device_pointer,
                alarm_info_pointer,
                buffer_length,
                user_pointer)
        return callback

    def start(self):
        """Register the callbacks with the SDK, when some doorbell uses it"""
        if self._sdk is not None:
            self._register_callbacks()

        # Warn if there are no handlers defined (apart from ConsoleHandler, that is only useful for troubleshooting)
        if not any([not isinstance(handler, ConsoleHandler) for handler in self._handlers]):
            logger.warning("No handler defined!")

    def _register_callbacks(self):
        logger.debug("Registering callback function using SDK")
        self.callback_func = self._get_callback_func()
        result = self._sdk.NET_DVR_SetDVRMessageCallBack_V50(
            0,
            self.callback_func,
            None)
        if not result:
            raise SDKError(self._sdk, "Error while setting up event manager")
        
        if self._enable_exception_callback:
            logger.debug("Exception callback enabled for the Online Sensor")
            self.exception_callback_func = self._get_exception_callback_func()
            exc_result = self._sdk.NET_DVR_SetExceptionCallBack_V30(0, None, self.exception_callback_func, None)
            if not exc_result:
                raise SDKError(self._sdk, "Error while setting up event manager exception callback")
