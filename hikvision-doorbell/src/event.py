"""Manage events coming from the Hikvision devices"""
import asyncio
from typing_extensions import override
from loguru import logger
from aiohikvision.sdk.alarm_frames import AccessRecord, DeviceAlarm, DocumentAlarm, IntercomNotice, IntercomRecord, PortAlarm
from alarm_types import ALARM_MOTION_DETECTION
from doorbell import Doorbell


class EventHandler:
    """Base class defining the callbacks methods to be invoked when an event is received from a device"""

    name: str = 'BaseHandler'

    async def motion_detection(self, doorbell: Doorbell, alarm: DeviceAlarm):
        raise NotImplementedError

    async def video_intercom_event(self, doorbell: Doorbell, event: IntercomRecord):
        raise NotImplementedError

    async def video_intercom_alarm(self, doorbell: Doorbell, alarm: IntercomNotice):
        raise NotImplementedError

    async def isapi_alarm(self, doorbell: Doorbell, alarm: DocumentAlarm):
        raise NotImplementedError

    async def acs_alarm(self, doorbell: Doorbell, alarm: AccessRecord):
        raise NotImplementedError

    async def unhandled_event(self, doorbell: Doorbell, alarm: PortAlarm):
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
    async def motion_detection(self, doorbell: Doorbell, alarm: DeviceAlarm):
        logger.info("Motion detected from {}", doorbell._config.name)

    @override
    async def video_intercom_event(self, doorbell: Doorbell, event: IntercomRecord):
        logger.info("Video intercom event from {}", doorbell._config.name)

    @override
    async def video_intercom_alarm(self, doorbell: Doorbell, alarm: IntercomNotice):
        logger.info("Video intercom alarm from {}", doorbell._config.name)

    @override
    async def isapi_alarm(self, doorbell: Doorbell, alarm: DocumentAlarm):
        #logger.info("Isapi alarm from {}", doorbell._config.name)
        pass

    @override
    async def acs_alarm(self, doorbell: Doorbell, alarm: AccessRecord):
        logger.info("ACS alarm from {}", doorbell._config.name)

    @override
    async def unhandled_event(self, doorbell: Doorbell, alarm: PortAlarm):
        logger.warning("Unknown event from {}", doorbell._config.name)


class EventManager:
    """Invoke the handlers when there are events coming from the devices.

    Use `register_handler` with a subclass of `EventHandler`.

    Call `start`, then `arm` each device: it sends no event before.
    """
    _handlers: set[EventHandler] = set()
    _background_tasks = set()
    _offline_debounce_seconds = 2.0

    def __init__(self):
        self._pending_offline_tasks: dict[Doorbell, asyncio.Task] = {}
        self._online_sensor_states: dict[Doorbell, str] = {}
        # Save a reference to the main asyncio loop to schedule from another thread
        self._async_loop = asyncio.get_running_loop()

    async def _dispatch(self, doorbell: Doorbell, alarm: PortAlarm):
        """Start the function of each handler for this type of alarm"""
        logger.debug("Invoking {} handlers", len(self._handlers))
        for handler in self._handlers:

            # Select the handler function to call based on the type of alarm we have received
            match alarm:
                case DeviceAlarm(number=number) if number == ALARM_MOTION_DETECTION:
                    handler_func = handler.motion_detection
                case IntercomNotice():
                    handler_func = handler.video_intercom_alarm
                case IntercomRecord():
                    handler_func = handler.video_intercom_event
                case DocumentAlarm():
                    handler_func = handler.isapi_alarm
                case AccessRecord():
                    handler_func = handler.acs_alarm
                case _:
                    handler_func = handler.unhandled_event

            # Ignore type checking since it gets confused by the match-case statement above
            task = asyncio.create_task(handler_func(doorbell, alarm), name=handler.name)  # type: ignore

            # Add task to the set. This creates a strong reference, as instructed by asyncio
            self._background_tasks.add(task)

            # To prevent keeping references to finished tasks forever, make each task remove its own reference from the set after completion:
            task.add_done_callback(self._background_tasks.discard)

    def arm(self, doorbell: Doorbell):
        """Receive the events of a doorbell. It must be authenticated already"""

        # Both are called in the thread of aiohikvision: they only schedule the work on the main loop and never
        # wait for it, since the main loop may be waiting for an ISAPI request that needs that thread
        def on_alarm(alarm: PortAlarm):
            asyncio.run_coroutine_threadsafe(self._dispatch(doorbell, alarm), self._async_loop)

        def on_connection(online: bool):
            asyncio.run_coroutine_threadsafe(self._connection_changed(doorbell, online), self._async_loop)

        doorbell.listen(on_alarm, on_connection)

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

    def register_handler(self, handler: EventHandler):
        logger.debug("Adding event handler {}", handler)
        self._handlers.add(handler)

    def remove_handler(self, handler: EventHandler):
        logger.debug("Removing event handler {}", handler)
        self._handlers.discard(handler)

    def start(self):
        """Check that some handler listens to the events"""
        # Warn if there are no handlers defined (apart from ConsoleHandler, that is only useful for troubleshooting)
        if not any([not isinstance(handler, ConsoleHandler) for handler in self._handlers]):
            logger.warning("No handler defined!")
