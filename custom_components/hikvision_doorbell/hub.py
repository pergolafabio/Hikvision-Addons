"""Runtime hub and shared Hikvision SDK lifecycle for Home Assistant."""

from __future__ import annotations

import asyncio
from ctypes import CDLL, c_void_p
import datetime
import json
import logging
import os
from typing import Any, Callable, Optional
import xml.etree.ElementTree as ET

from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    DEVICE_TRIGGERS_DEFINITIONS,
    DEVICE_TRIGGERS_DEFINITIONS_EVENT,
    DOMAIN,
    EVENT_HIKVISION_DOORBELL,
    MOTION_CLEAR_SECONDS,
    RING_RESET_SECONDS,
    DeviceTriggerMetadata,
)
from .doorbell import DeviceType, Doorbell, DoorbellConfig, Registry
from .sdk.acsalarminfo import (
    AcsAlarmInfoMajor,
    AcsAlarmInfoMajorAlarm,
    AcsAlarmInfoMajorEvent,
    AcsAlarmInfoMajorException,
    AcsAlarmInfoMajorOperation,
)
from .sdk.hcnetsdk import (
    NET_DVR_ACS_ALARM_INFO,
    NET_DVR_ALARM_ISAPI_INFO,
    NET_DVR_ALARMER,
    NET_DVR_ALARMINFO_V30,
    NET_DVR_VIDEO_INTERCOM_ALARM,
    NET_DVR_VIDEO_INTERCOM_EVENT,
    VIDEO_INTERCOM_ALARM_ALARMTYPE_DOOR_NOT_OPEN,
    UnlockType,
    VideoInterComAlarmType,
    VideoInterComEventType,
)
from .sdk.utils import SDKConfig, SDKError, SDKLogLevel, loadSDK, redact_card_numbers, setupSDK, shutdownSDK
from .sdk_events import EventHandler, EventManager
from .user_manager import UserManager

_LOGGER = logging.getLogger(__name__)


def signal_hub_update(entry_id: str) -> str:
    """Dispatcher signal sent when a doorbell hub's state changes."""
    return f"{DOMAIN}_update_{entry_id}"


def signal_event_fired(entry_id: str, category: str) -> str:
    """Dispatcher signal sent when a doorbell event entity should fire."""
    return f"{DOMAIN}_event_{entry_id}_{category}"


class HomeAssistantEventHandler(EventHandler):
    """Routes SDK callbacks from EventManager to the matching DoorbellHub."""

    name = "HomeAssistant"

    def __init__(self, runtime: SDKRuntime) -> None:
        super().__init__()
        self._runtime = runtime

    def _hub_for(self, doorbell: Doorbell) -> Optional[DoorbellHub]:
        return self._runtime.get_hub_by_doorbell(doorbell)

    async def motion_detection(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info: NET_DVR_ALARMINFO_V30,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        hub = self._hub_for(doorbell)
        if hub:
            await hub.handle_motion_detection()

    async def acs_alarm(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info: NET_DVR_ACS_ALARM_INFO,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        hub = self._hub_for(doorbell)
        if hub:
            await hub.handle_acs_alarm(alarm_info)

    async def isapi_alarm(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info: NET_DVR_ALARM_ISAPI_INFO,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        hub = self._hub_for(doorbell)
        if hub:
            await hub.handle_isapi_alarm(alarm_info)

    async def video_intercom_event(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info: NET_DVR_VIDEO_INTERCOM_EVENT,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        hub = self._hub_for(doorbell)
        if hub:
            await hub.handle_video_intercom_event(alarm_info)

    async def video_intercom_alarm(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info: NET_DVR_VIDEO_INTERCOM_ALARM,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        hub = self._hub_for(doorbell)
        if hub:
            await hub.handle_video_intercom_alarm(alarm_info)

    async def unhandled_event(
        self,
        doorbell: Doorbell,
        command: int,
        device: NET_DVR_ALARMER,
        alarm_info_pointer,
        buffer_length,
        user_pointer: c_void_p,
    ) -> None:
        _LOGGER.warning("Unhandled SDK event from %s (command=%s)", doorbell._config.name, command)

    def on_online_state(self, doorbell: Doorbell, state: str) -> None:
        hub = self._hub_for(doorbell)
        if hub:
            hub.handle_online_state(state)


class SDKRuntime:
    """Process-wide singleton holding HCNetSDK, shared Registry, and EventManager."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.sdk: Optional[CDLL] = None
        self.registry = Registry()
        self.event_manager: Optional[EventManager] = None
        self.event_handler = HomeAssistantEventHandler(self)
        self.hubs: dict[str, DoorbellHub] = {}
        self._next_index = 0
        self._init_lock = asyncio.Lock()

    async def async_ensure_initialized(
        self, sdk_log_level: SDKLogLevel = SDKLogLevel.NONE, enable_exception_cb: bool = False
    ) -> CDLL:
        async with self._init_lock:
            if self.sdk is None:
                log_dir = self.hass.config.path("hikvision_sdk_logs")
                sdk_cfg: SDKConfig = {"log_level": sdk_log_level, "log_dir": log_dir}

                def _init_sdk() -> CDLL:
                    sdk = loadSDK()
                    setupSDK(sdk, sdk_cfg)
                    return sdk

                self.sdk = await self.hass.async_add_executor_job(_init_sdk)
                self.event_manager = EventManager(
                    self.sdk,
                    self.registry,
                    self.hass.loop,
                    enable_exception_callback=enable_exception_cb,
                )
                self.event_manager.register_handler(self.event_handler)
                await self.hass.async_add_executor_job(self.event_manager.start)
            elif enable_exception_cb and self.event_manager is not None:
                await self.hass.async_add_executor_job(
                    self.event_manager.enable_exception_callback
                )
            return self.sdk

    def allocate_index(self) -> int:
        idx = self._next_index
        self._next_index += 1
        return idx

    def register_hub(self, entry_id: str, hub: DoorbellHub) -> None:
        self.hubs[entry_id] = hub
        self.registry[hub.index] = hub.doorbell

    def unregister_hub(self, entry_id: str) -> Optional[DoorbellHub]:
        hub = self.hubs.pop(entry_id, None)
        if hub is not None:
            self.registry.pop(hub.index, None)
        return hub

    def get_hub_by_doorbell(self, doorbell: Doorbell) -> Optional[DoorbellHub]:
        for hub in self.hubs.values():
            if hub.doorbell is doorbell:
                return hub
        return None

    def get_hub_by_name(self, name: str) -> Optional[DoorbellHub]:
        for hub in self.hubs.values():
            if hub.config.name.lower() == name.lower():
                return hub
        return None

    async def async_shutdown_if_empty(self) -> None:
        async with self._init_lock:
            if not self.hubs and self.sdk is not None:
                sdk = self.sdk
                self.sdk = None
                self.event_manager = None
                await self.hass.async_add_executor_job(shutdownSDK, sdk)


class DoorbellHub:
    """Manages one Hikvision doorbell/indoor station and all its HA entity state."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        index: int,
        config: DoorbellConfig,
        sdk: CDLL,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.index = index
        self.config = config
        self.doorbell = Doorbell(index, config, sdk)

        # Discovered hardware metadata & capabilities
        self.serial_number: str = ""
        self.model: Optional[str] = None
        self.sw_version: Optional[str] = None
        self.hw_version: Optional[str] = None
        self.num_doors: int = 0
        self.num_coms: int = 0
        self.audio_caps: dict[str, dict[str, int]] = {}
        self.backlight_mode: Optional[str] = None
        self.motion_settings: Optional[dict[str, Any]] = None
        self.motion_detection_enabled: Optional[bool] = None
        self.motion_sensitivity: Optional[int] = None
        self.user_manager: Optional[UserManager] = None

        # Live entity state
        self.call_state: str = "idle"
        self.call_attributes: dict[str, Any] = {}
        self._call_state_version: int = 0
        self.online_state: str = "online"
        self.motion_detected: bool = False
        self.motion_attributes: dict[str, Any] = {}
        self.door_states: dict[int, bool] = {}
        self.door_attributes: dict[int, dict[str, Any]] = {}
        self.com_states: dict[int, bool] = {}
        self.scene_state: Optional[str] = None
        self.alarm_state: Optional[str] = None
        self.latest_snapshot_bytes: Optional[bytes] = None
        self.latest_snapshot_time: Optional[datetime.datetime] = None
        self.isapi_request: str = ""
        self.isapi_attributes: dict[str, Any] = {}
        self.caller_info_attributes: dict[str, Any] = {}
        self.call_status_attributes: dict[str, Any] = {}
        self.notice_text: str = ""
        self.notice_image: str = ""
        self.broadcast_audio_path: str = ""

        # Background tasks
        self._tasks: list[asyncio.Task] = []
        self._snapshot_task: Optional[asyncio.Task] = None
        self._motion_clear_task: Optional[asyncio.Task] = None

    @property
    def is_indoor(self) -> bool:
        return self.doorbell._type is DeviceType.INDOOR

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.serial_number)},
            name=self.config.name,
            manufacturer="Hikvision",
            model=self.model,
            sw_version=self.sw_version,
            hw_version=self.hw_version,
        )

    @property
    def users_device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.serial_number}_users")},
            name=f"{self.config.name} Users",
            manufacturer="Hikvision",
            model="User Management",
            sw_version=self.sw_version,
            via_device=(DOMAIN, self.serial_number),
        )

    @property
    def passwords_device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.serial_number}_passwords")},
            name=f"{self.config.name} Passwords",
            manufacturer="Hikvision",
            model="Door Password Management",
            sw_version=self.sw_version,
            via_device=(DOMAIN, self.serial_number),
        )

    def notify_entities(self) -> None:
        """Thread-safe notification to all entities of this hub."""
        self.hass.loop.call_soon_threadsafe(
            async_dispatcher_send, self.hass, signal_hub_update(self.entry_id)
        )

    async def async_setup(self) -> None:
        """Authenticate, arm, and discover device capabilities in executor."""
        await self.hass.async_add_executor_job(self._blocking_setup)
        self._start_polling_tasks()
        if self.user_manager is not None:
            if self.user_manager.users_supported:
                self._tasks.append(
                    self.hass.async_create_task(
                        self.hass.async_add_executor_job(self.user_manager.refresh_users)
                    )
                )
            if self.user_manager.passwords_supported:
                self._tasks.append(
                    self.hass.async_create_task(
                        self.hass.async_add_executor_job(
                            self.user_manager.refresh_password_status
                        )
                    )
                )

    def _blocking_setup(self) -> None:
        self.doorbell.authenticate()
        self.doorbell.setup_alarm()
        self.serial_number = self.doorbell._device_info.serialNumber() or self.config.ip

        # Extract device info
        try:
            dev_xml = self.doorbell.get_device_info()
            model_el = dev_xml.find("{*}model")
            fw_el = dev_xml.find("{*}firmwareVersion")
            hw_el = dev_xml.find("{*}hardwareVersion")
            self.model = model_el.text if model_el is not None and model_el.text else None
            self.sw_version = fw_el.text if fw_el is not None and fw_el.text else None
            self.hw_version = hw_el.text if hw_el is not None and hw_el.text else None
        except SDKError:
            pass

        # Doors & COM relays
        if not self.is_indoor:
            self.num_doors = self.doorbell.get_num_outputs()
        else:
            self.num_doors = self.doorbell.get_num_outputs_indoor()
            self.num_coms = self.doorbell.get_num_coms_indoor()
            for com_id in range(self.num_coms):
                self.com_states[com_id] = False

        for door_id in range(self.num_doors):
            self.door_states[door_id] = False
            self.door_attributes[door_id] = {}

        # Audio volume capabilities
        self.audio_caps = self.doorbell.get_audio_out_capabilities() or {}

        # Outdoor-only capabilities
        if not self.is_indoor:
            self.backlight_mode = self._fetch_backlight_mode()
            motion = self.doorbell.get_motion_detection_settings()
            if isinstance(motion, dict) and "enabled" in motion:
                self.motion_settings = motion
                self.motion_detection_enabled = bool(motion["enabled"])
                if "sensitivity" in motion:
                    self.motion_sensitivity = int(motion["sensitivity"])

            users_ok = UserManager.is_users_supported(self.doorbell)
            passwords_ok = UserManager.is_passwords_supported(self.doorbell)
            if users_ok or passwords_ok:
                self.user_manager = UserManager(
                    self.doorbell,
                    users_supported=users_ok,
                    passwords_supported=passwords_ok,
                    on_update=self.notify_entities,
                )

    def _fetch_backlight_mode(self) -> Optional[str]:
        try:
            response = self.doorbell._call_isapi(
                "GET", "/ISAPI/VideoIntercom/SubModuleBacklight?format=json"
            )
            data = json.loads(response) if response and response.strip() else {}
            mode = data.get("backlightMode") or (data.get("SubModuleBacklight") or {}).get(
                "backlightMode"
            )
            return str(mode) if mode in ("on", "off", "auto") else None
        except (SDKError, ValueError) as err:
            _LOGGER.debug("Unable to fetch backlight mode for %s: %s", self.config.name, err)
            return None

    def _start_polling_tasks(self) -> None:
        if self.config.call_state_poll is not None:
            interval = self.config.call_state_poll or 15
            self._tasks.append(self.hass.async_create_task(self._poll_call_state(interval)))

        if self.config.scenes and self.is_indoor:
            scene_interval = self.config.scene_state_poll or 15
            alarm_interval = self.config.alarm_state_poll or 15
            self._tasks.append(self.hass.async_create_task(self._poll_scene(scene_interval)))
            self._tasks.append(self.hass.async_create_task(self._poll_alarm(alarm_interval)))

    async def _poll_call_state(self, interval: int) -> None:
        while True:
            try:
                response = await self.hass.async_add_executor_job(
                    self.doorbell._call_isapi,
                    "GET",
                    "/ISAPI/VideoIntercom/callStatus?format=json",
                    "",
                )
                data = json.loads(response)
                call_state = (data.get("CallStatus") or {}).get("status")
                if call_state:
                    self._set_call_state(call_state)
            except asyncio.CancelledError:
                return
            except Exception as err:
                _LOGGER.error("Error polling call state for %s: %s", self.config.name, err)
            await asyncio.sleep(interval)

    async def _poll_scene(self, interval: int) -> None:
        while True:
            try:
                xml_string = await self.hass.async_add_executor_job(
                    self.doorbell._call_isapi, "GET", "/ISAPI/VideoIntercom/scene/nowMode", ""
                )
                root = ET.fromstring(xml_string)
                if len(root) > 0 and root[0].text is not None:
                    self.scene_state = root[0].text
                    self.notify_entities()
            except asyncio.CancelledError:
                return
            except Exception as err:
                _LOGGER.error("Error polling scene for %s: %s", self.config.name, err)
            await asyncio.sleep(interval)

    async def _poll_alarm(self, interval: int) -> None:
        while True:
            try:
                xml_string = await self.hass.async_add_executor_job(
                    self.doorbell._call_isapi, "GET", "/ISAPI/SecurityCP/AlarmControlByPhone", ""
                )
                root = ET.fromstring(xml_string)
                if len(root) > 0 and root[0].text is not None:
                    self.alarm_state = root[0].text
                    self.notify_entities()
            except asyncio.CancelledError:
                return
            except Exception as err:
                _LOGGER.error("Error polling alarm for %s: %s", self.config.name, err)
            await asyncio.sleep(interval)

    async def async_shutdown(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        if self._snapshot_task and not self._snapshot_task.done():
            self._snapshot_task.cancel()
        if self._motion_clear_task and not self._motion_clear_task.done():
            self._motion_clear_task.cancel()
        await self.hass.async_add_executor_job(self.doorbell.logout)

    # ------------------------------------------------------------------
    # Event dispatch & state updates
    # ------------------------------------------------------------------

    def _fire_event(
        self, category: str, event_type: str, attributes: Optional[dict[str, Any]] = None
    ) -> None:
        attrs = attributes or {}
        async_dispatcher_send(
            self.hass, signal_event_fired(self.entry_id, category), event_type, attrs
        )
        self.hass.bus.async_fire(
            EVENT_HIKVISION_DOORBELL,
            {
                "doorbell": self.config.name,
                "serial_number": self.serial_number,
                "category": category,
                "event_type": event_type,
                **attrs,
            },
        )

    def _handle_trigger(self, trigger: DeviceTriggerMetadata, category: str) -> None:
        attrs = {
            "type": trigger.get("type", ""),
            "subtype": trigger.get("subtype", ""),
            **(trigger.get("payload") or {}),
        }
        self._fire_event(category, trigger["name"], attrs)

    def _set_call_state(self, state: str) -> int:
        previous = self.call_state
        if previous != state:
            self._call_state_version += 1
        self.call_state = state
        self.notify_entities()

        ringing = ("ring", "ringing")
        if state in ringing and previous not in ringing:
            self._fire_event("ring", "ringing", dict(self.call_attributes))
            if self.config.snapshot is True:
                if self._snapshot_task is None or self._snapshot_task.done():
                    self._snapshot_task = self.hass.async_create_task(self.async_take_snapshot())
        return self._call_state_version

    def _update_snapshot_bytes(self, data: bytes) -> None:
        self.latest_snapshot_bytes = data
        self.latest_snapshot_time = datetime.datetime.now(datetime.timezone.utc)
        self.notify_entities()

    def handle_online_state(self, state: str) -> None:
        self.online_state = state
        _LOGGER.info("Doorbell %s online state changed to %s", self.config.name, state)
        self.notify_entities()

    async def handle_motion_detection(self) -> None:
        now = datetime.datetime.now()
        attrs = {"motion_detected": now.strftime("%Y-%m-%d %H:%M:%S")}
        if not self.is_indoor:
            self.motion_detected = True
            self.motion_attributes = attrs
            self.notify_entities()
            if self._motion_clear_task and not self._motion_clear_task.done():
                self._motion_clear_task.cancel()

            async def _clear() -> None:
                try:
                    await asyncio.sleep(MOTION_CLEAR_SECONDS)
                    self.motion_detected = False
                    self.notify_entities()
                except asyncio.CancelledError:
                    pass

            self._motion_clear_task = self.hass.async_create_task(_clear())

        self._handle_trigger(
            {
                "name": "motion_detection",
                "type": "Motion detected",
                "subtype": "motion_detection",
                "payload": attrs,
            },
            "motion_detection",
        )

    async def handle_acs_alarm(self, alarm_info: NET_DVR_ACS_ALARM_INFO) -> None:
        major = alarm_info.dwMajor
        minor = alarm_info.dwMinor
        door_id = alarm_info.struAcsEventInfo.dwDoorNo
        employee_id = alarm_info.struAcsEventInfo.dwEmployeeNo
        try:
            major_alarm = AcsAlarmInfoMajor(major)
            match major:
                case AcsAlarmInfoMajor.MAJOR_ALARM.value:
                    minor_alarm = AcsAlarmInfoMajorAlarm(minor)
                case AcsAlarmInfoMajor.MAJOR_EXCEPTION.value:
                    minor_alarm = AcsAlarmInfoMajorException(minor)
                case AcsAlarmInfoMajor.MAJOR_OPERATION.value:
                    minor_alarm = AcsAlarmInfoMajorOperation(minor)
                case AcsAlarmInfoMajor.MAJOR_EVENT.value:
                    minor_alarm = AcsAlarmInfoMajorEvent(minor)
                case _:
                    return
        except ValueError:
            _LOGGER.warning("Unknown ACS event Major=%s Minor=%s", major, minor)
            return

        event_name = f"{major_alarm.name.lower()} {minor_alarm.name.lower()}"
        payload: dict[str, Any] = {}
        if minor_alarm.name == "MINOR_LEGAL_CARD_PASS":
            card_no = (
                bytes(alarm_info.struAcsEventInfo.byCardNo)
                .split(b"\0", 1)[0]
                .decode("utf-8", errors="ignore")
            )
            payload = {"event": "legal_card_pass", "door": door_id}
            if not self.config.privacy_mode:
                payload["card_no"] = card_no
        elif minor_alarm.name in ("MINOR_FACE_VERIFY_PASS", "MINOR_FINGERPRINT_COMPARE_PASS"):
            payload = {"employee_id": employee_id}

        self._handle_trigger(
            {"name": event_name, "type": "", "subtype": event_name, "payload": payload},
            "acs_alarm",
        )

    async def handle_isapi_alarm(self, alarm_info: NET_DVR_ALARM_ISAPI_INFO) -> None:
        if alarm_info.dwAlarmDataLen <= 0:
            return
        alarm_data = alarm_info.pAlarmData.decode("utf-8", errors="ignore")
        try:
            event_name = json.loads(alarm_data).get("eventType", "isapi_event")
        except Exception:
            event_name = "isapi_event"
        self._handle_trigger(
            {
                "name": f"ISAPI {event_name}",
                "type": "isapi_alarm",
                "subtype": event_name,
                "payload": {"data": alarm_data},
            },
            "isapi_alarm",
        )

    async def handle_video_intercom_event(self, alarm_info: NET_DVR_VIDEO_INTERCOM_EVENT) -> None:
        try:
            event_type = VideoInterComEventType(alarm_info.byEventType)
        except ValueError:
            _LOGGER.warning("Unknown VideoInterComEventType: %s", alarm_info.byEventType)
            return

        picture = getattr(alarm_info, "picture", None)
        if isinstance(picture, bytes) and self.config.event_snapshot is True:
            self._update_snapshot_bytes(picture)

        async def _update_door(
            door_id: int,
            control_source: str,
            control_source_decoded: str,
            unlock_name: str,
            card_user_id: int,
            user_name: Optional[str],
        ) -> None:
            privacy = self.config.privacy_mode is True
            last_unlocked = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            attrs: dict[str, Any] = {
                "unlock_type": unlock_name,
                "card_user_id": card_user_id,
                "last_unlocked": last_unlocked,
            }
            if not privacy:
                attrs["control_source"] = control_source
                attrs["number"] = control_source_decoded
            if user_name:
                attrs["name"] = user_name
            self.door_attributes[door_id] = attrs
            self.door_states[door_id] = True
            self.notify_entities()
            self._handle_trigger(
                {
                    "name": "Door unlocked",
                    "type": "door open",
                    "subtype": f"door {door_id}",
                    "payload": attrs,
                },
                "video_intercom_event",
            )
            await asyncio.sleep(2)
            self.door_states[door_id] = False
            self.notify_entities()

        match event_type:
            case VideoInterComEventType.UNLOCK_LOG:
                rec = alarm_info.uEventInfo.struUnlockRecord
                door_id = rec.wLockID
                control_source = rec.controlSource()
                control_source_decoded = rec.controlSource_decoded()
                card_user_id = rec.dwCardUserID
                try:
                    unlock_name = UnlockType(rec.byUnlockType).name
                except ValueError:
                    unlock_name = "Unknown"

                def _resolve_user() -> Optional[str]:
                    emp = None
                    if unlock_name in (UnlockType.FACE.name, UnlockType.CARD.name) and control_source_decoded:
                        emp = self.doorbell.get_card_employee_no(control_source_decoded)
                        if not emp and unlock_name == UnlockType.FACE.name:
                            emp = control_source_decoded
                    return self.doorbell.get_user_name(emp) if emp else None

                user_name = await self.hass.async_add_executor_job(_resolve_user)
                if door_id not in self.door_states:
                    for did in range(self.num_doors):
                        await _update_door(
                            did, control_source, control_source_decoded, unlock_name, card_user_id, user_name
                        )
                else:
                    await _update_door(
                        door_id, control_source, control_source_decoded, unlock_name, card_user_id, user_name
                    )

            case VideoInterComEventType.ILLEGAL_CARD_SWIPING_EVENT:
                control_source = alarm_info.uEventInfo.struUnlockRecord.controlSource()
                payload = {} if self.config.privacy_mode else {"control_source": control_source}
                self._handle_trigger(
                    {
                        "name": "illegal_card_swiping_event",
                        "type": "event",
                        "subtype": "illegal card_swiping event",
                        "payload": payload,
                    },
                    "video_intercom_event",
                )

            case VideoInterComEventType.MAGNETIC_DOOR_STATUS:
                door_id = alarm_info.uEventInfo.struUnlockRecord.wLockID
                self._handle_trigger(
                    {
                        "name": "magnetic door status",
                        "type": "event",
                        "subtype": "magnetic_door_status",
                        "payload": {"door_id": door_id + 1},
                    },
                    "video_intercom_event",
                )

            case _:
                if event_type in DEVICE_TRIGGERS_DEFINITIONS_EVENT:
                    self._handle_trigger(
                        DEVICE_TRIGGERS_DEFINITIONS_EVENT[event_type], "video_intercom_event"
                    )

    async def handle_video_intercom_alarm(self, alarm_info: NET_DVR_VIDEO_INTERCOM_ALARM) -> None:
        try:
            alarm_type = VideoInterComAlarmType(alarm_info.byAlarmType)
        except ValueError:
            _LOGGER.warning("Unknown VideoInterComAlarmType: %s", alarm_info.byAlarmType)
            return

        match alarm_type:
            case VideoInterComAlarmType.DOORBELL_RINGING:
                try:
                    dev_number = bytes(alarm_info.byDevNumber).split(b"\x00")[0].decode("utf-8")
                except Exception:
                    dev_number = "unknown_device"
                self.call_attributes = {"device_number": dev_number}
                version = self._set_call_state("ringing")
                await asyncio.sleep(RING_RESET_SECONDS)
                if self._call_state_version == version and self.call_state in ("ring", "ringing"):
                    self._set_call_state("idle")

            case VideoInterComAlarmType.DISMISS_INCOMING_CALL:
                self._set_call_state("dismissed")
                self._set_call_state("idle")

            case VideoInterComAlarmType.ZONE_ALARM:
                zone_number = alarm_info.uAlarmInfo.struZoneAlarm.dwZonendex
                self._handle_trigger(
                    {
                        "name": f"Zone {zone_number + 1}",
                        "type": "alarm",
                        "subtype": f"alarm_{zone_number + 1}",
                    },
                    "video_intercom_alarm",
                )

            case VideoInterComAlarmType.DOOR_NOT_OPEN | VideoInterComAlarmType.DOOR_NOT_CLOSED:
                door_id = alarm_info.wLockID
                if alarm_info.byAlarmType == VIDEO_INTERCOM_ALARM_ALARMTYPE_DOOR_NOT_OPEN:
                    trigger: DeviceTriggerMetadata = {
                        "name": f"door_not_open_{door_id}",
                        "type": "not open",
                        "subtype": f"Door {door_id + 1}",
                    }
                else:
                    trigger = {
                        "name": f"door_not_closed_{door_id}",
                        "type": "not closed",
                        "subtype": f"Door {door_id + 1}",
                    }
                self._handle_trigger(trigger, "video_intercom_alarm")

            case VideoInterComAlarmType.DOOR_OPEN_BY_EXTERNAL_FORCE:
                door_id = alarm_info.wLockID
                self._handle_trigger(
                    {
                        "name": "door open by external force",
                        "type": "event",
                        "subtype": "door_open_by_external_force",
                        "payload": {"door_id": door_id + 1},
                    },
                    "video_intercom_alarm",
                )

            case _:
                if alarm_type in DEVICE_TRIGGERS_DEFINITIONS:
                    self._handle_trigger(
                        DEVICE_TRIGGERS_DEFINITIONS[alarm_type], "video_intercom_alarm"
                    )

    # ------------------------------------------------------------------
    # Actions invoked by HA entities and services
    # ------------------------------------------------------------------

    async def async_unlock_door(self, door_id: int) -> None:
        await self.hass.async_add_executor_job(self.doorbell.unlock_door, door_id)
        self.door_attributes[door_id] = {
            "last_unlocked": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        self.notify_entities()

    async def async_set_com(self, com_id: int, state: bool) -> None:
        if state:
            await self.hass.async_add_executor_job(self.doorbell.unlock_com, com_id)
        else:
            await self.hass.async_add_executor_job(self.doorbell.lock_com, com_id)
        self.com_states[com_id] = state
        self.notify_entities()

    async def async_reboot(self) -> None:
        await self.hass.async_add_executor_job(self.doorbell.reboot_device)

    async def async_call_signal(self, cmd_type: str, sdk_fallback: int) -> None:
        def _run() -> None:
            url = "/ISAPI/VideoIntercom/callSignal?format=json"
            body = json.dumps({"CallSignal": {"cmdType": cmd_type}})
            try:
                self.doorbell._call_isapi("PUT", url, body)
            except SDKError as err:
                if len(err.args) > 1 and err.args[1] == 23:
                    self.doorbell.callsignal(sdk_fallback)
                else:
                    raise

        await self.hass.async_add_executor_job(_run)

    async def async_caller_info(self) -> None:
        def _run() -> dict[str, Any]:
            try:
                resp = self.doorbell._call_isapi("GET", "/ISAPI/VideoIntercom/callerInfo?format=json", "")
                return json.loads(resp)
            except SDKError as err:
                return {"CallerInfo": f"Error while getting caller info with error code: {err.args[1]}"}

        self.caller_info_attributes = await self.hass.async_add_executor_job(_run)
        self.notify_entities()

    async def async_call_status(self) -> None:
        def _run() -> tuple[dict[str, Any], Optional[str]]:
            try:
                resp = self.doorbell._call_isapi("GET", "/ISAPI/VideoIntercom/callStatus?format=json", "")
                data = json.loads(resp)
                state = (data.get("CallStatus") or {}).get("status")
                return data, state
            except SDKError as err:
                return {"CallStatus": f"Error while getting call status with error code: {err.args[1]}"}, "error"
            except json.JSONDecodeError as err:
                return {"CallStatus": f"Invalid JSON response: {err}"}, "error"

        data, state = await self.hass.async_add_executor_job(_run)
        self.call_status_attributes = data
        if state:
            self.call_state = state
            if state == "error":
                self.call_attributes = data
        self.notify_entities()

    async def async_take_snapshot(self) -> Optional[bytes]:
        def _run() -> Optional[bytes]:
            path = self.doorbell.take_snapshot()
            raw = getattr(self.doorbell, "_last_snapshot_bytes", None)
            if raw:
                return raw
            if path and os.path.exists(path):
                with open(path, "rb") as f:
                    return f.read()
            return None

        data = await self.hass.async_add_executor_job(_run)
        if data:
            self._update_snapshot_bytes(data)
        return data

    async def async_set_backlight_mode(self, mode: str) -> None:
        body = json.dumps({"backlightMode": mode, "customBacklightTime": {}})
        await self.hass.async_add_executor_job(
            self.doorbell._call_isapi,
            "PUT",
            "/ISAPI/VideoIntercom/SubModuleBacklight?format=json",
            body,
        )
        self.backlight_mode = mode
        self.notify_entities()

    async def async_set_motion_detection(self, enabled: bool) -> None:
        await self.hass.async_add_executor_job(self.doorbell.set_motion_detection, enabled)
        self.motion_detection_enabled = enabled
        self.notify_entities()

    async def async_set_motion_sensitivity(self, level: int) -> None:
        await self.hass.async_add_executor_job(self.doorbell.set_motion_sensitivity, level)
        self.motion_sensitivity = level
        self.notify_entities()

    async def async_set_volume(self, tag: str, level: int) -> None:
        if tag == "volume":
            await self.hass.async_add_executor_job(
                lambda: self.doorbell.set_audio_out_volume(volume=level)
            )
        else:
            await self.hass.async_add_executor_job(
                lambda: self.doorbell.set_audio_out_volume(talk_volume=level)
            )
        if tag in self.audio_caps:
            self.audio_caps[tag]["value"] = level
        self.notify_entities()

    async def async_set_scene(self, scene: str) -> None:
        body = f"<SceneNowMode><nowMode>{scene}</nowMode></SceneNowMode>"
        await self.hass.async_add_executor_job(
            self.doorbell._call_isapi, "PUT", "/ISAPI/VideoIntercom/scene/nowMode", body
        )
        self.scene_state = scene
        self.notify_entities()

    async def async_set_alarm_control(self, cmd: str) -> None:
        body = f"<AlarmControlByPhoneCfg><commandType>{cmd}</commandType></AlarmControlByPhoneCfg>"
        await self.hass.async_add_executor_job(
            self.doorbell._call_isapi, "PUT", "/ISAPI/SecurityCP/AlarmControlByPhone", body
        )
        self.alarm_state = cmd
        self.notify_entities()

    async def async_send_notice(
        self, text: Optional[str] = None, image_path: Optional[str] = None
    ) -> None:
        final_text = self.notice_text if text is None else text
        final_image = self.notice_image if image_path is None else image_path
        await self.hass.async_add_executor_job(
            self.doorbell.send_notice, final_text, final_image
        )

    async def async_call_on(self) -> None:
        await self.hass.async_add_executor_job(
            lambda: self.doorbell.send_call_to_device(
                building=0, unit=0, floor=0, room=0, dev_index=0
            )
        )

    async def async_call_off(self) -> None:
        await self.hass.async_add_executor_job(self.doorbell.stop_voice_talk)
        await asyncio.sleep(1)
        await self.hass.async_add_executor_job(self.doorbell.stop_call_to_device)

    async def async_broadcast_on(self, audio_path: Optional[str] = None) -> None:
        path = audio_path or self.broadcast_audio_path
        if not path:
            _LOGGER.warning("No broadcast audio path configured for %s", self.config.name)
            return
        self.doorbell._custom_broadcast_audio_path = path
        await self.hass.async_add_executor_job(
            lambda: self.doorbell.start_voice_forwarding(audio_file_path=path)
        )

    async def async_broadcast_off(self) -> None:
        await self.hass.async_add_executor_job(self.doorbell.stop_voice_talk)

    async def async_call_isapi_command(self, text_string: str) -> str:
        self.isapi_request = text_string
        try:
            http_method, url, *request_body = text_string.split(None, 2)
        except ValueError:
            _LOGGER.warning(
                "Invalid ISAPI input (expected METHOD URL [BODY]): %s",
                text_string if text_string.strip() else "<empty>",
            )
            self.notify_entities()
            return ""
        body = request_body[0] if request_body else ""
        response = await self.hass.async_add_executor_job(
            self.doorbell._call_isapi, http_method, url, body
        )
        logged = redact_card_numbers(response) if self.config.privacy_mode else response
        _LOGGER.info("ISAPI response from %s (%s %s): %s", self.config.name, http_method, url, logged)
        self.isapi_attributes = {"request": text_string, "response": response}
        self.notify_entities()
        return response
