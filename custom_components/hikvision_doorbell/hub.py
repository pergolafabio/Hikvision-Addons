"""Runtime hub and isolated HCNetSDK subprocess manager for Home Assistant."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import asdict
import datetime
import functools
import json
import logging
import os
import sys
from typing import Any, Callable, Optional, TypeVar
import xml.etree.ElementTree as ET

import requests
from requests.auth import HTTPDigestAuth

from homeassistant.components import media_source
from homeassistant.components.media_player import async_process_play_media_url
from homeassistant.const import ATTR_DEVICE_ID, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    DEVICE_TRIGGERS_DEFINITIONS,
    DEVICE_TRIGGERS_DEFINITIONS_EVENT,
    DOMAIN,
    EVENT_HIKVISION_DOORBELL,
    EVENT_HIKVISION_DOORBELL_ACTIVITY,
    MOTION_CLEAR_SECONDS,
    RING_RESET_SECONDS,
    DeviceTriggerMetadata,
)
from .doorbell import DoorbellConfig
from .indoor_extension import IndoorExtensionManager
from .sdk.acsalarminfo import (
    AcsAlarmInfoMajor,
    AcsAlarmInfoMajorAlarm,
    AcsAlarmInfoMajorEvent,
    AcsAlarmInfoMajorException,
    AcsAlarmInfoMajorOperation,
)
from .sdk.hcnetsdk import (
    VIDEO_INTERCOM_ALARM_ALARMTYPE_DOOR_NOT_OPEN,
    UnlockType,
    VideoInterComAlarmType,
    VideoInterComEventType,
)
from .sdk.utils import SDKLogLevel, get_sdk_lib_dir, redact_card_numbers, redact_url
from .user_manager import UserManager

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")

_ZONE_TYPE_NAMES: dict[int, str] = {
    0: "Panic button",
    1: "Door magnetic",
    2: "Smoke detector",
    3: "Active infrared",
    4: "Passive infrared",
    11: "Gas detector",
    21: "Doorbell",
}


class WorkerSDKError(RuntimeError):
    """Error returned by the isolated HCNetSDK worker process."""


def _format_worker_error(err: Exception) -> str:
    """Format WorkerSDKError/RuntimeError without raw Python tuple repr."""
    if isinstance(err, WorkerSDKError) and len(err.args) >= 3:
        return f"error {err.args[1]}: {err.args[2]}"
    if isinstance(err, WorkerSDKError) and len(err.args) == 2:
        return f"error {err.args[1]}"
    return str(err) or type(err).__name__


def _summarize_dict(data: Any, max_len: int = 160) -> str:
    """Format a JSON dict/value into a compact single-line Activity summary."""
    if isinstance(data, dict):
        if len(data) == 1:
            inner = next(iter(data.values()))
            if isinstance(inner, dict):
                data = inner
        parts = [f"{k}={v}" for k, v in data.items() if v not in ("", None, [], {})]
        text = ", ".join(parts) if parts else "empty"
    else:
        text = " ".join(str(data).split())
    return text if len(text) <= max_len else f"{text[: max_len - 1]}…"


def signal_hub_update(entry_id: str) -> str:
    """Dispatcher signal sent when a doorbell hub's state changes."""
    return f"{DOMAIN}_update_{entry_id}"


def signal_event_fired(entry_id: str, category: str) -> str:
    """Dispatcher signal sent when a doorbell event entity should fire."""
    return f"{DOMAIN}_event_{entry_id}_{category}"


class _WorkerDoorbellProxy:
    """Lightweight proxy allowing UserManager to call ISAPI through the SDK worker."""

    def __init__(self, hub: DoorbellHub) -> None:
        self._hub = hub
        self._config = hub.config

    def _call_isapi(self, http_method: str, url: str, requestBody: str = "") -> str:
        fut = asyncio.run_coroutine_threadsafe(
            self._hub.async_isapi(http_method, url, requestBody),
            self._hub.hass.loop,
        )
        return fut.result(timeout=30)


class SDKRuntime:
    """Manages a single isolated Python subprocess running Hikvision HCNetSDK.

    Home Assistant Core never loads libhcnetsdk.so or Hikvision's OpenSSL 1.0 in-process,
    eliminating OpenSSL 1.0/3.0 collisions and ensuring HCNetSDK can never crash HA Core.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.hubs: dict[str, DoorbellHub] = {}
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_req_id = 1
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._stopping = False
        self._sdk_log_level: SDKLogLevel = SDKLogLevel.NONE
        self._enable_exception_cb = False
        self._reconnect_task: Optional[asyncio.Task] = None
        self._unsub_stop: Optional[CALLBACK_TYPE] = None

    def _ensure_stop_listener(self) -> None:
        if self._unsub_stop is None:
            self._unsub_stop = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self._handle_ha_stop
            )

    async def _handle_ha_stop(self, _event: Event) -> None:
        self._unsub_stop = None
        await self.async_shutdown()

    async def async_ensure_initialized(
        self, sdk_log_level: SDKLogLevel = SDKLogLevel.NONE, enable_exception_cb: bool = False
    ) -> None:
        self._sdk_log_level = sdk_log_level
        if enable_exception_cb:
            self._enable_exception_cb = True

        async with self._start_lock:
            if self._proc is not None and self._proc.returncode is None:
                if enable_exception_cb:
                    await self.async_call("enable_exception_cb", {})
                return

            self._stopping = False
            self._ensure_stop_listener()
            await self._spawn_worker()

    async def _spawn_worker(self) -> None:
        worker_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sdk_worker.py")
        lib_dir = get_sdk_lib_dir()
        com_dir = os.path.join(lib_dir, "HCNetSDKCom")
        env = os.environ.copy()
        existing_ld = env.get("LD_LIBRARY_PATH", "")
        ld_parts = [p for p in (lib_dir, com_dir, existing_ld) if p]
        env["LD_LIBRARY_PATH"] = ":".join(ld_parts)

        # On Alpine/musl (Home Assistant OS/Container), musl's mallocng aborts with
        # SIGSEGV/GPF inside Hikvision's glibc-built HCNetSDK. Preloading HA's bundled
        # libjemalloc replaces musl mallocng and makes HCNetSDK completely stable.
        jemalloc_path = next(
            (
                candidate
                for candidate in (
                    "/usr/local/lib/libjemalloc.so.2",
                    "/usr/local/lib/libjemalloc.so",
                    "/usr/lib/libjemalloc.so.2",
                )
                if os.path.exists(candidate)
            ),
            None,
        )
        if jemalloc_path:
            existing_preload = env.get("LD_PRELOAD", "")
            if jemalloc_path not in existing_preload.split(":"):
                env["LD_PRELOAD"] = (
                    f"{jemalloc_path}:{existing_preload}" if existing_preload else jemalloc_path
                )
        env["PYTHONFAULTHANDLER"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        env["HIKVISION_SDK_LOG_LEVEL"] = self._sdk_log_level.name
        env["HIKVISION_SDK_LOG_DIR"] = self.hass.config.path("hikvision_sdk_logs")
        env["HIKVISION_ENABLE_EXC_CB"] = "1" if self._enable_exception_cb else "0"

        _LOGGER.info(
            "Starting isolated Hikvision SDK worker subprocess (libs=%s, jemalloc=%s)",
            lib_dir,
            jemalloc_path or "none",
        )
        self._proc = await asyncio.create_subprocess_exec(
            sys.executable,
            worker_script,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=lib_dir,
            env=env,
            limit=16 * 1024 * 1024,
        )

        self._stderr_task = self.hass.async_create_background_task(
            self._read_stderr(self._proc), name="hikvision_doorbell_sdk_stderr"
        )

        # Wait for {"ready": true} handshake
        assert self._proc.stdout is not None
        try:
            raw_ready = await asyncio.wait_for(self._proc.stdout.readline(), timeout=15)
        except TimeoutError as err:
            await self._kill_proc()
            raise RuntimeError("Hikvision SDK worker timed out during startup") from err

        if not raw_ready:
            rc = await self._proc.wait()
            raise RuntimeError(f"Hikvision SDK worker exited during startup (code {rc})")

        try:
            msg = json.loads(raw_ready.decode("utf-8", errors="replace"))
        except ValueError as err:
            await self._kill_proc()
            raise RuntimeError(f"Invalid handshake from SDK worker: {raw_ready!r}") from err

        if not msg.get("ready"):
            await self._kill_proc()
            raise RuntimeError(f"SDK worker failed to initialize: {msg}")

        _LOGGER.info("Hikvision SDK worker subprocess ready (pid=%s)", self._proc.pid)
        self._reader_task = self.hass.async_create_background_task(
            self._read_stdout(self._proc), name="hikvision_doorbell_sdk_stdout"
        )

    async def _read_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    _LOGGER.debug("[sdk_worker] %s", text)
        except asyncio.CancelledError:
            return

    async def _read_stdout(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    _LOGGER.debug("Ignoring non-JSON line from SDK worker: %r", raw[:200])
                    continue

                if "id" in msg and msg["id"] is not None:
                    req_id = msg["id"]
                    fut = self._pending.pop(req_id, None)
                    if fut and not fut.done():
                        if msg.get("ok"):
                            fut.set_result(msg.get("result"))
                        else:
                            err_args = msg.get("error_args")
                            if msg.get("error_type") == "SDKError" and isinstance(err_args, list):
                                fut.set_exception(WorkerSDKError(*err_args))
                            else:
                                fut.set_exception(RuntimeError(msg.get("error", "SDK worker error")))
                elif "event" in msg:
                    self._dispatch_worker_event(msg)
        except asyncio.CancelledError:
            return
        finally:
            # Fail any pending RPCs immediately (never await inside finally on cancellation)
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError("Hikvision SDK worker exited unexpectedly"))
            self._pending.clear()

        if proc is self._proc and not self._stopping:
            rc = await proc.wait()
            if proc is self._proc:
                self._proc = None
            if not self._stopping:
                _LOGGER.warning(
                    "Hikvision SDK worker exited unexpectedly (code=%s); HA Core unaffected — auto-restarting in 3s",
                    rc,
                )
                for hub in list(self.hubs.values()):
                    hub.log_activity(
                        "warning",
                        f"SDK worker exited unexpectedly (code {rc}); restarting",
                    )
                if self._reconnect_task is None or self._reconnect_task.done():
                    self._reconnect_task = self.hass.async_create_background_task(
                        self._auto_restart_worker(), name="hikvision_doorbell_sdk_restart"
                    )

    async def _auto_restart_worker(self) -> None:
        await asyncio.sleep(3)
        if self._stopping or not self.hubs:
            return
        try:
            await self.async_ensure_initialized(
                sdk_log_level=self._sdk_log_level,
                enable_exception_cb=self._enable_exception_cb,
            )
            for hub in list(self.hubs.values()):
                try:
                    await hub.async_reconnect_worker()
                except Exception as err:
                    _LOGGER.error(
                        "Failed to reconnect %s after worker restart: %s", hub.config.name, err
                    )
                    hub.log_activity(
                        "error",
                        f"Failed to reconnect after SDK worker restart: {err}",
                    )
        except Exception as err:
            _LOGGER.error("Failed to restart Hikvision SDK worker: %s", err)
            for hub in list(self.hubs.values()):
                hub.log_activity("error", f"Failed to restart SDK worker: {err}")

    def _dispatch_worker_event(self, msg: dict[str, Any]) -> None:
        entry_id = msg.get("entry_id")
        hub = self.hubs.get(entry_id) if entry_id else None
        if hub is None:
            return
        event_name = msg["event"]
        data = msg.get("data") or {}
        if event_name == "online_state":
            hub.handle_online_state(data.get("state", "online"))
        elif event_name == "motion_detection":
            self.hass.async_create_task(hub.handle_motion_detection())
        elif event_name == "video_intercom_alarm":
            self.hass.async_create_task(hub.handle_video_intercom_alarm(data))
        elif event_name == "video_intercom_event":
            self.hass.async_create_task(hub.handle_video_intercom_event(data))
        elif event_name == "acs_alarm":
            self.hass.async_create_task(hub.handle_acs_alarm(data))
        elif event_name == "isapi_alarm":
            self.hass.async_create_task(hub.handle_isapi_alarm(data))

    async def async_call(self, cmd: str, args: dict[str, Any], timeout: float = 30.0) -> Any:
        if self._proc is None or self._proc.returncode is not None:
            await self.async_ensure_initialized(
                sdk_log_level=self._sdk_log_level,
                enable_exception_cb=self._enable_exception_cb,
            )
        assert self._proc is not None and self._proc.stdin is not None

        req_id = self._next_req_id
        self._next_req_id += 1
        fut: asyncio.Future[Any] = self.hass.loop.create_future()
        self._pending[req_id] = fut

        payload = (json.dumps({"id": req_id, "cmd": cmd, "args": args}) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(payload)
            await self._proc.stdin.drain()

        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as err:
            self._pending.pop(req_id, None)
            raise RuntimeError(f"Timed out waiting for SDK worker command '{cmd}'") from err

    def register_hub(self, entry_id: str, hub: DoorbellHub) -> None:
        self.hubs[entry_id] = hub

    def unregister_hub(self, entry_id: str) -> Optional[DoorbellHub]:
        return self.hubs.pop(entry_id, None)

    def get_hub_by_name(self, name: str) -> Optional[DoorbellHub]:
        for hub in self.hubs.values():
            if hub.config.name.lower() == name.lower():
                return hub
        return None

    async def _kill_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=1)
                except Exception:
                    pass
        tasks = []
        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._reader_task = None
        self._stderr_task = None

    async def async_shutdown(self) -> None:
        """Stop the SDK worker subprocess cleanly (e.g. on HA stop or last entry unload)."""
        async with self._start_lock:
            self._stopping = True
            if self._unsub_stop is not None:
                self._unsub_stop()
                self._unsub_stop = None
            if self._reconnect_task and not self._reconnect_task.done():
                self._reconnect_task.cancel()
                await asyncio.gather(self._reconnect_task, return_exceptions=True)
            self._reconnect_task = None
            if self._proc is not None and self._proc.returncode is None:
                try:
                    await self.async_call("shutdown", {}, timeout=2.0)
                except Exception:
                    pass
            await self._kill_proc()

    async def async_shutdown_if_empty(self) -> None:
        if not self.hubs:
            await self.async_shutdown()


class DoorbellHub:
    """Manages one Hikvision doorbell/indoor station via the isolated SDK worker."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        config: DoorbellConfig,
        runtime: Optional[SDKRuntime],
        *,
        is_standalone_extension: bool = False,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.config = config
        self._runtime = runtime
        self.is_standalone_extension: bool = is_standalone_extension

        # Discovered hardware metadata & capabilities
        self.serial_number: str = ""
        self.parent_device_id: Optional[str] = None
        self.extension_device_id: Optional[str] = None
        self.device_type: str = "OUTDOOR"
        self.is_indoor: bool = False
        self.outdoor_ip: Optional[str] = config.ip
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
        self.indoor_extension: Optional[IndoorExtensionManager] = None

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
        self._snapshot_lock = asyncio.Lock()
        self._motion_clear_task: Optional[asyncio.Task] = None
        self._door_relock_tasks: dict[int, asyncio.Task] = {}
        self._poll_error_logged: set[str] = set()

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
        if self.parent_device_id:
            return DeviceInfo(
                identifiers={(DOMAIN, f"{self.serial_number}_users")},
                name=f"{self.config.name} Users",
                manufacturer="Hikvision",
                model="User Management",
                sw_version=self.sw_version,
                via_device_id=self.parent_device_id,
            )
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.serial_number}_users")},
            name=f"{self.config.name} Users",
            manufacturer="Hikvision",
            model="User Management",
            sw_version=self.sw_version,
        )

    @property
    def passwords_device_info(self) -> DeviceInfo:
        if self.parent_device_id:
            return DeviceInfo(
                identifiers={(DOMAIN, f"{self.serial_number}_passwords")},
                name=f"{self.config.name} Passwords",
                manufacturer="Hikvision",
                model="Door Password Management",
                sw_version=self.sw_version,
                via_device_id=self.parent_device_id,
            )
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.serial_number}_passwords")},
            name=f"{self.config.name} Passwords",
            manufacturer="Hikvision",
            model="Door Password Management",
            sw_version=self.sw_version,
        )

    @property
    def extension_device_info(self) -> DeviceInfo:
        if self.is_standalone_extension:
            return self.device_info
        ext_name = (
            f"{self.config.name} Indoor Extension"
            if self.is_indoor
            else f"{self.config.name} Virtual Indoor"
        )
        ext_model = "Virtual Indoor Extension" if self.is_indoor else "Virtual Indoor Station"
        if self.parent_device_id:
            return DeviceInfo(
                identifiers={(DOMAIN, f"{self.serial_number}_indoor_extension")},
                name=ext_name,
                manufacturer="Hikvision",
                model=ext_model,
                sw_version=self.sw_version,
                via_device_id=self.parent_device_id,
            )
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.serial_number}_indoor_extension")},
            name=ext_name,
            manufacturer="Hikvision",
            model=ext_model,
            sw_version=self.sw_version,
        )

    def notify_entities(self) -> None:
        self.hass.loop.call_soon_threadsafe(
            async_dispatcher_send, self.hass, signal_hub_update(self.entry_id)
        )

    def log_activity(self, level: str, message: str, *, icon: Optional[str] = None) -> None:
        """Record an error, warning, action result, or connection lifecycle entry in HA Activity."""
        bus_data: dict[str, Any] = {
            "doorbell": self.config.name,
            "serial_number": self.serial_number,
            "level": level,
            "message": message,
        }
        if icon:
            bus_data["icon"] = icon
        if self.parent_device_id:
            bus_data[ATTR_DEVICE_ID] = self.parent_device_id
        self.hass.loop.call_soon_threadsafe(
            self.hass.bus.async_fire, EVENT_HIKVISION_DOORBELL_ACTIVITY, bus_data
        )

    def log_extension_activity(
        self, level: str, message: str, *, icon: Optional[str] = None
    ) -> None:
        """Record a virtual indoor extension Activity entry on the linked or standalone device."""
        ext_name = self.config.name if self.is_standalone_extension else f"{self.config.name} Indoor Extension"
        ext_serial = self.serial_number if self.is_standalone_extension else f"{self.serial_number}_indoor_extension"
        bus_data: dict[str, Any] = {
            "doorbell": ext_name,
            "serial_number": ext_serial,
            "level": level,
            "message": message,
        }
        if icon:
            bus_data["icon"] = icon
        target_device_id = self.extension_device_id or self.parent_device_id
        if target_device_id:
            bus_data[ATTR_DEVICE_ID] = target_device_id
        self.hass.loop.call_soon_threadsafe(
            self.hass.bus.async_fire, EVENT_HIKVISION_DOORBELL_ACTIVITY, bus_data
        )

    def resolve_originator_name(self, originator_ip: Optional[str]) -> Optional[str]:
        """Resolve a friendly HA device name for a calling doorstation/intercom IP if configured."""
        if not originator_ip:
            return None
        domain_data = self.hass.data.get(DOMAIN) if hasattr(self.hass, "data") else None
        runtime = self._runtime or (
            domain_data.get("runtime") if isinstance(domain_data, dict) else None
        )
        if runtime is None:
            return None
        fallback_name: Optional[str] = None
        for other in runtime.hubs.values():
            if other.config.ip != originator_ip:
                continue
            if not other.is_indoor:
                return other.config.name
            if other.entry_id != self.entry_id and fallback_name is None:
                fallback_name = other.config.name
        return fallback_name

    def fire_extension_ring(self, attributes: Optional[dict[str, Any]] = None) -> None:
        """Fire Ring event on the linked or standalone virtual indoor extension device."""
        attrs = attributes or {}
        async_dispatcher_send(
            self.hass, signal_event_fired(self.entry_id, "extension_ring"), "ring", attrs
        )
        ext_name = self.config.name if self.is_standalone_extension else f"{self.config.name} Indoor Extension"
        ext_serial = self.serial_number if self.is_standalone_extension else f"{self.serial_number}_indoor_extension"
        bus_data: dict[str, Any] = {
            "doorbell": ext_name,
            "serial_number": ext_serial,
            "category": "ring",
            "event_type": "ring",
            **attrs,
        }
        target_device_id = self.extension_device_id or self.parent_device_id
        if target_device_id:
            bus_data[ATTR_DEVICE_ID] = target_device_id
        self.hass.bus.async_fire(EVENT_HIKVISION_DOORBELL, bus_data)

    def fire_extension_event(
        self,
        event_type: str,
        attributes: Optional[dict[str, Any]] = None,
        *,
        fire_bus: bool = True,
    ) -> None:
        """Fire a virtual indoor extension lifecycle/call event on the linked or standalone device."""
        attrs = attributes or {}
        async_dispatcher_send(
            self.hass, signal_event_fired(self.entry_id, "extension_event"), event_type, attrs
        )
        if not fire_bus:
            return
        ext_name = self.config.name if self.is_standalone_extension else f"{self.config.name} Indoor Extension"
        ext_serial = self.serial_number if self.is_standalone_extension else f"{self.serial_number}_indoor_extension"
        bus_data: dict[str, Any] = {
            "doorbell": ext_name,
            "serial_number": ext_serial,
            "category": "indoor_extension",
            "event_type": event_type,
            **attrs,
        }
        target_device_id = self.extension_device_id or self.parent_device_id
        if target_device_id:
            bus_data[ATTR_DEVICE_ID] = target_device_id
        self.hass.bus.async_fire(EVENT_HIKVISION_DOORBELL, bus_data)

    async def async_start_indoor_extension(self) -> None:
        """Create and start the virtual indoor extension/station manager when enabled."""
        if self.is_indoor and self.config.register_indoor_extension:
            target_mode = "indoor_extension"
        elif not self.is_indoor and self.config.register_virtual_indoor:
            target_mode = "outdoor_station"
        else:
            return
        if self.indoor_extension is not None:
            await self.indoor_extension.async_shutdown()
        interval = self.config.extension_reregister_interval or 5
        self.indoor_extension = IndoorExtensionManager(
            self,
            reregister_interval_minutes=interval,
            target_mode=target_mode,
        )
        await self.indoor_extension.async_start()

    async def async_setup_standalone_extension(
        self,
        *,
        sip_server_port: int,
        reg_number: str,
        serial_number: Optional[str],
        sip_password: Optional[str],
        reregister_minutes: int,
        target_mode: str = "indoor_extension",
        http_auto_provision: bool = False,
        http_port: int = 80,
        http_username: str = "admin",
        http_password: str = "",
    ) -> None:
        """Start a standalone SIP-only virtual indoor extension or station (no SDK)."""
        if self.indoor_extension is not None:
            await self.indoor_extension.async_shutdown()
        self.indoor_extension = IndoorExtensionManager(
            self,
            reregister_interval_minutes=reregister_minutes,
            standalone=True,
            target_mode=target_mode,
            sip_server_port=sip_server_port,
            reg_number=reg_number,
            serial_number=serial_number,
            sip_password=sip_password,
            http_auto_provision=http_auto_provision,
            http_port=http_port,
            http_username=http_username,
            http_password=http_password,
        )
        await self.indoor_extension.async_start()

    async def async_run_sdk(self, func: Callable[..., _T], *args: Any) -> _T:
        """Run UserManager blocking methods in HA's executor (ISAPI calls go to worker)."""
        if args:
            return await self.hass.async_add_executor_job(functools.partial(func, *args))
        return await self.hass.async_add_executor_job(func)

    async def async_isapi(self, method: str, url: str, body: str = "") -> str:
        res = await self._runtime.async_call(
            "isapi",
            {"entry_id": self.entry_id, "method": method, "url": url, "body": body},
        )
        return str(res.get("response", ""))

    async def async_setup(self) -> None:
        """Connect, arm, and discover capabilities via the isolated SDK worker."""
        info = await self._runtime.async_call(
            "connect",
            {"entry_id": self.entry_id, "config": asdict(self.config)},
        )
        self.serial_number = info["serial_number"]
        self.device_type = info["device_type"]
        self.is_indoor = bool(info["is_indoor"])
        self.outdoor_ip = info.get("outdoor_ip") or self.config.ip
        self.model = info.get("model")
        self.sw_version = info.get("sw_version")
        self.hw_version = info.get("hw_version")
        self.num_doors = int(info.get("num_doors", 0))
        self.num_coms = int(info.get("num_coms", 0))
        self.audio_caps = info.get("audio_caps") or {}
        self.backlight_mode = info.get("backlight_mode")

        _LOGGER.info(
            "Connected to doorbell: %s (%s) type: %s, model: %s",
            self.config.name,
            self.config.ip,
            self.device_type,
            self.model or "unknown",
        )
        for tag, label in (("volume", "Audio output volume"), ("talkVolume", "Talk volume")):
            cap = self.audio_caps.get(tag)
            if isinstance(cap, dict) and "value" in cap:
                _LOGGER.info(
                    "Initial %s for %s: %s (range %s-%s)",
                    label,
                    self.config.name,
                    cap["value"],
                    cap.get("min", 0),
                    cap.get("max", 10),
                )
        if self.backlight_mode is not None:
            _LOGGER.info(
                "Initial backlight mode for %s: %s", self.config.name, self.backlight_mode
            )

        for door_id in range(self.num_doors):
            self.door_states[door_id] = False
            self.door_attributes[door_id] = {}
        for com_id in range(self.num_coms):
            self.com_states[com_id] = False

        motion = info.get("motion_settings")
        if isinstance(motion, dict) and "enabled" in motion:
            self.motion_settings = motion
            self.motion_detection_enabled = bool(motion["enabled"])
            _LOGGER.info(
                "Initial motion detection for %s: %s",
                self.config.name,
                "ON" if self.motion_detection_enabled else "OFF",
            )
            if "sensitivity" in motion:
                self.motion_sensitivity = int(motion["sensitivity"])
                _LOGGER.info(
                    "Initial motion sensitivity for %s: %s (range %s-%s)",
                    self.config.name,
                    self.motion_sensitivity,
                    motion.get("sensitivity_min", 1),
                    motion.get("sensitivity_max", 6),
                )

        users_ok = bool(info.get("users_supported"))
        passwords_ok = bool(info.get("passwords_supported"))
        if not self.is_indoor and (users_ok or passwords_ok):
            proxy = _WorkerDoorbellProxy(self)
            self.user_manager = UserManager(
                proxy,  # type: ignore[arg-type]
                users_supported=users_ok,
                passwords_supported=passwords_ok,
                on_update=self.notify_entities,
                on_error=lambda msg: self.log_activity("error", msg),
            )

        self._start_polling_tasks()

        if self.user_manager is not None:
            if self.user_manager.users_supported:
                self._tasks.append(
                    self.hass.async_create_task(
                        self.async_run_sdk(self.user_manager.refresh_users)
                    )
                )
            if self.user_manager.passwords_supported:
                self._tasks.append(
                    self.hass.async_create_task(
                        self.async_run_sdk(self.user_manager.refresh_password_status)
                    )
                )

    async def async_reconnect_worker(self) -> None:
        """Re-register and re-arm this doorbell after an automatic worker restart."""
        await self._runtime.async_call(
            "connect",
            {"entry_id": self.entry_id, "config": asdict(self.config)},
        )
        _LOGGER.info("Reconnected %s to restarted Hikvision SDK worker", self.config.name)
        self.log_activity("info", "Reconnected after SDK worker restart")

    def _start_polling_tasks(self) -> None:
        if self.config.call_state_poll is not None:
            interval = self.config.call_state_poll or 15
            _LOGGER.debug(
                "Enabled call-state polling for %s every %s seconds",
                self.config.name,
                interval,
            )
            self._tasks.append(
                self.hass.async_create_background_task(
                    self._poll_call_state(interval),
                    name="hikvision_call_state_poll",
                )
            )

        if self.config.scenes and self.is_indoor:
            scene_interval = self.config.scene_state_poll or 15
            alarm_interval = self.config.alarm_state_poll or 15
            _LOGGER.debug(
                "Enabled scene/alarm polling for %s: scene=%ss alarm=%ss",
                self.config.name,
                scene_interval,
                alarm_interval,
            )
            self._tasks.append(
                self.hass.async_create_background_task(
                    self._poll_scene(scene_interval),
                    name="hikvision_scene_state_poll",
                )
            )
            self._tasks.append(
                self.hass.async_create_background_task(
                    self._poll_alarm(alarm_interval),
                    name="hikvision_alarm_state_poll",
                )
            )

    async def _poll_call_state(self, interval: int) -> None:
        while True:
            try:
                _LOGGER.debug("Polling call state for %s", self.config.name)
                response = await self.async_isapi("GET", "/ISAPI/VideoIntercom/callStatus?format=json")
                data = json.loads(response)
                call_state = (data.get("CallStatus") or {}).get("status")
                _LOGGER.debug(
                    "Call-state polling result for %s: %s",
                    self.config.name,
                    call_state if call_state is not None else "<missing>",
                )
                if call_state:
                    self._set_call_state(call_state)
                self._poll_error_logged.discard("call_state")
            except asyncio.CancelledError:
                return
            except Exception as err:
                _LOGGER.error("Error polling call state for %s: %s", self.config.name, err)
                if "call_state" not in self._poll_error_logged:
                    self._poll_error_logged.add("call_state")
                    self.log_activity("warning", f"Error polling call state: {err}")
            await asyncio.sleep(interval)

    async def _poll_scene(self, interval: int) -> None:
        while True:
            try:
                _LOGGER.debug("Polling scene state for %s", self.config.name)
                xml_string = await self.async_isapi("GET", "/ISAPI/VideoIntercom/scene/nowMode")
                root = ET.fromstring(xml_string)
                if len(root) > 0 and root[0].text is not None:
                    self.scene_state = root[0].text
                    _LOGGER.debug(
                        "Scene polling result for %s: %s",
                        self.config.name,
                        self.scene_state,
                    )
                    self.notify_entities()
                self._poll_error_logged.discard("scene")
            except asyncio.CancelledError:
                return
            except Exception as err:
                _LOGGER.error("Error polling scene for %s: %s", self.config.name, err)
                if "scene" not in self._poll_error_logged:
                    self._poll_error_logged.add("scene")
                    self.log_activity("warning", f"Error polling scene: {err}")
            await asyncio.sleep(interval)

    async def _poll_alarm(self, interval: int) -> None:
        while True:
            try:
                _LOGGER.debug("Polling alarm state for %s", self.config.name)
                xml_string = await self.async_isapi("GET", "/ISAPI/SecurityCP/AlarmControlByPhone")
                _LOGGER.debug("Alarm polling response for %s: %s", self.config.name, xml_string)
                root = ET.fromstring(xml_string)
                if len(root) > 0 and root[0].text is not None:
                    self.alarm_state = root[0].text
                    _LOGGER.debug(
                        "Alarm polling result for %s: %s",
                        self.config.name,
                        self.alarm_state,
                    )
                    self.notify_entities()
                self._poll_error_logged.discard("alarm")
            except asyncio.CancelledError:
                return
            except Exception as err:
                _LOGGER.error("Error polling alarm for %s: %s", self.config.name, err)
                if "alarm" not in self._poll_error_logged:
                    self._poll_error_logged.add("alarm")
                    self.log_activity("warning", f"Error polling alarm: {err}")
            await asyncio.sleep(interval)

    async def async_shutdown(self) -> None:
        _LOGGER.info("Shutting down Hikvision Doorbell %s", self.config.name)
        if self.indoor_extension is not None:
            try:
                await self.indoor_extension.async_shutdown()
            except Exception as err:
                _LOGGER.debug(
                    "Indoor extension shutdown error for %s: %s", self.config.name, err
                )
            self.indoor_extension = None
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        if self._snapshot_task and not self._snapshot_task.done():
            self._snapshot_task.cancel()
        if self._motion_clear_task and not self._motion_clear_task.done():
            self._motion_clear_task.cancel()
        for task in list(self._door_relock_tasks.values()):
            if not task.done():
                task.cancel()
        self._door_relock_tasks.clear()
        if not self.is_standalone_extension and self._runtime is not None:
            try:
                await self._runtime.async_call("disconnect", {"entry_id": self.entry_id}, timeout=5.0)
            except Exception as err:
                _LOGGER.debug("Disconnect failed during shutdown for %s: %s", self.config.name, err)

    # ------------------------------------------------------------------
    # Event handling (pushed from isolated worker)
    # ------------------------------------------------------------------

    def _fire_event(
        self, category: str, event_type: str, attributes: Optional[dict[str, Any]] = None
    ) -> None:
        attrs = attributes or {}
        _LOGGER.info(
            "Event on %s [%s/%s]: %s",
            self.config.name,
            category,
            event_type,
            attrs,
        )
        async_dispatcher_send(
            self.hass, signal_event_fired(self.entry_id, category), event_type, attrs
        )
        bus_data: dict[str, Any] = {
            "doorbell": self.config.name,
            "serial_number": self.serial_number,
            "category": category,
            "event_type": event_type,
            **attrs,
        }
        if self.parent_device_id:
            bus_data[ATTR_DEVICE_ID] = self.parent_device_id
        self.hass.bus.async_fire(EVENT_HIKVISION_DOORBELL, bus_data)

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
            _LOGGER.info(
                "Call state for %s changed: %s -> %s", self.config.name, previous, state
            )
        self.call_state = state
        self.notify_entities()

        ringing = ("ring", "ringing")
        if state in ringing and previous not in ringing:
            self._fire_event("ring", "ring", dict(self.call_attributes))
            if self.config.snapshot is True:
                if self._snapshot_task is None or self._snapshot_task.done():
                    self._snapshot_task = self.hass.async_create_task(self.async_take_snapshot())
        return self._call_state_version

    def _update_snapshot_bytes(self, data: bytes) -> None:
        self.latest_snapshot_bytes = data
        self.latest_snapshot_time = datetime.datetime.now(datetime.timezone.utc)
        _LOGGER.info("Updated snapshot for %s (%d bytes)", self.config.name, len(data))
        self.notify_entities()

    def handle_online_state(self, state: str) -> None:
        previous = self.online_state
        self.online_state = state
        _LOGGER.info("Doorbell %s online state changed to %s", self.config.name, state)
        if previous != state:
            if state == "offline":
                self.log_activity("warning", "Device went offline")
            else:
                self.log_activity("info", "Device is back online")
        self.notify_entities()

    async def handle_motion_detection(self) -> None:
        _LOGGER.info("Motion detected on %s", self.config.name)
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

    async def handle_acs_alarm(self, data: dict[str, Any]) -> None:
        major = data["major"]
        minor = data["minor"]
        door_id = data["door_id"]
        employee_id = data["employee_id"]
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
            self.log_activity("warning", f"Unknown access control event (major={major}, minor={minor})")
            return

        event_name = f"{major_alarm.name.lower()} {minor_alarm.name.lower()}"
        payload: dict[str, Any] = {
            "major": major_alarm.name.lower(),
            "minor": minor_alarm.name.lower(),
        }
        if door_id:
            payload["door"] = door_id
        if employee_id:
            payload["employee_id"] = employee_id
        if minor_alarm.name == "MINOR_LEGAL_CARD_PASS":
            payload["event"] = "legal_card_pass"
            payload["door"] = door_id
            if not self.config.privacy_mode:
                payload["card_no"] = data.get("card_no", "")
        elif minor_alarm.name in ("MINOR_FACE_VERIFY_PASS", "MINOR_FINGERPRINT_COMPARE_PASS"):
            payload["employee_id"] = employee_id

        _LOGGER.info(
            "ACS alarm on %s: %s (door=%s, employee=%s%s)",
            self.config.name,
            event_name,
            door_id,
            employee_id,
            f", card={payload['card_no']}" if payload.get("card_no") else "",
        )
        self._handle_trigger(
            {"name": event_name, "type": "", "subtype": event_name, "payload": payload},
            "acs_alarm",
        )

    async def handle_isapi_alarm(self, data: dict[str, Any]) -> None:
        alarm_data = data.get("alarm_data", "")
        if not alarm_data:
            return
        data_type = data.get("data_type", "UNKNOWN")
        try:
            event_name = json.loads(alarm_data).get("eventType", "isapi_event")
        except Exception:
            event_name = "isapi_event"
        logged_data = redact_card_numbers(alarm_data) if self.config.privacy_mode else alarm_data
        _LOGGER.info(
            "ISAPI alarm (%s) on %s: %s (data=%s)",
            data_type,
            self.config.name,
            event_name,
            logged_data,
        )
        self._handle_trigger(
            {
                "name": f"ISAPI {event_name}",
                "type": "isapi_alarm",
                "subtype": event_name,
                "payload": {"data": logged_data if self.config.privacy_mode else alarm_data},
            },
            "isapi_alarm",
        )

    async def handle_video_intercom_event(self, data: dict[str, Any]) -> None:
        try:
            event_type = VideoInterComEventType(data["event_type"])
        except ValueError:
            _LOGGER.warning("Unknown VideoInterComEventType: %s", data.get("event_type"))
            self.log_activity(
                "warning", f"Unknown video intercom event type ({data.get('event_type')})"
            )
            return

        pic_b64 = data.get("picture_b64")
        if pic_b64 and self.config.event_snapshot is True:
            self._update_snapshot_bytes(base64.b64decode(pic_b64))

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
                "door_id": door_id + 1,
                "unlock_type": unlock_name,
                "card_user_id": card_user_id,
                "last_unlocked": last_unlocked,
            }
            if not privacy:
                attrs["control_source"] = control_source
                attrs["number"] = control_source_decoded
            if user_name:
                attrs["name"] = user_name
            details = [f"type={unlock_name}"]
            if user_name:
                details.append(f"user={user_name}")
            if not privacy and control_source_decoded:
                details.append(f"source={control_source_decoded}")
            _LOGGER.info(
                "Door %d unlocked on %s (%s)",
                door_id + 1,
                self.config.name,
                ", ".join(details),
            )
            self.door_attributes[door_id] = attrs
            self._pulse_door_unlocked(door_id)
            self._handle_trigger(
                {
                    "name": "Door unlocked",
                    "type": "door open",
                    "subtype": f"door {door_id}",
                    "payload": attrs,
                },
                "video_intercom_event",
            )

        match event_type:
            case VideoInterComEventType.UNLOCK_LOG:
                door_id = int(data["door_id"])
                control_source = data.get("control_source", "")
                control_source_decoded = data.get("control_source_decoded", "")
                card_user_id = int(data.get("card_user_id", 0))
                try:
                    unlock_name = UnlockType(data["unlock_type"]).name
                except ValueError:
                    unlock_name = "Unknown"

                user_name = None
                try:
                    res = await self._runtime.async_call(
                        "resolve_user",
                        {
                            "entry_id": self.entry_id,
                            "unlock_name": unlock_name,
                            "control_source_decoded": control_source_decoded,
                        },
                    )
                    user_name = res.get("user_name")
                except Exception:
                    pass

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
                payload = (
                    {}
                    if self.config.privacy_mode
                    else {"control_source": data.get("control_source", "")}
                )
                if self.config.privacy_mode:
                    _LOGGER.info("Illegal card swiping event on %s", self.config.name)
                else:
                    _LOGGER.info(
                        "Illegal card swiping event on %s (source=%s)",
                        self.config.name,
                        data.get("control_source", ""),
                    )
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
                door_id = int(data["door_id"])
                _LOGGER.info(
                    "Magnetic door status event on %s (door %d)", self.config.name, door_id + 1
                )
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
                _LOGGER.info(
                    "Video intercom event on %s: %s", self.config.name, event_type.name
                )
                if event_type in DEVICE_TRIGGERS_DEFINITIONS_EVENT:
                    self._handle_trigger(
                        DEVICE_TRIGGERS_DEFINITIONS_EVENT[event_type], "video_intercom_event"
                    )

    async def handle_video_intercom_alarm(self, data: dict[str, Any]) -> None:
        try:
            alarm_type = VideoInterComAlarmType(data["alarm_type"])
        except ValueError:
            _LOGGER.warning(
                "Unknown VideoInterComAlarmType on %s: alarm_type=%s callback_fields=%s",
                self.config.name,
                data.get("alarm_type"),
                data,
            )
            self.log_activity(
                "warning", f"Unknown video intercom alarm type ({data.get('alarm_type')})"
            )
            return

        match alarm_type:
            case VideoInterComAlarmType.DOORBELL_RINGING:
                dev_number = data.get("dev_number", "unknown_device")
                _LOGGER.info(
                    "Doorbell ringing on %s (device=%s)", self.config.name, dev_number
                )
                self.call_attributes = {"device_number": dev_number}
                version = self._set_call_state("ringing")
                await asyncio.sleep(RING_RESET_SECONDS)
                if self._call_state_version == version and self.call_state in ("ring", "ringing"):
                    self._set_call_state("idle")

            case VideoInterComAlarmType.DISMISS_INCOMING_CALL:
                _LOGGER.info("Incoming call dismissed on %s", self.config.name)
                self._set_call_state("dismissed")
                self._set_call_state("idle")

            case VideoInterComAlarmType.ZONE_ALARM:
                zone_number = int(data["zone_number"])
                zone_type_id = int(data.get("zone_type_id", -1))
                zone_type = _ZONE_TYPE_NAMES.get(zone_type_id, f"Unknown type {zone_type_id}")
                _LOGGER.info(
                    "Zone alarm on %s: Zone %d (%s)",
                    self.config.name,
                    zone_number + 1,
                    zone_type,
                )
                self._handle_trigger(
                    {
                        "name": f"Zone {zone_number + 1}",
                        "type": "alarm",
                        "subtype": f"alarm_{zone_number + 1}",
                        "payload": {
                            "zone_number": zone_number + 1,
                            "zone_type": zone_type,
                        },
                    },
                    "video_intercom_alarm",
                )

            case VideoInterComAlarmType.DOOR_NOT_OPEN | VideoInterComAlarmType.DOOR_NOT_CLOSED:
                door_id = int(data["lock_id"])
                _LOGGER.info(
                    "Alarm %s on %s (Door %d)", alarm_type.name, self.config.name, door_id + 1
                )
                if data["alarm_type"] == VIDEO_INTERCOM_ALARM_ALARMTYPE_DOOR_NOT_OPEN:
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
                door_id = int(data["lock_id"])
                _LOGGER.info(
                    "Door %d opened by external force on %s", door_id + 1, self.config.name
                )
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
                _LOGGER.info(
                    "Video intercom alarm on %s: %s", self.config.name, alarm_type.name
                )
                if alarm_type in DEVICE_TRIGGERS_DEFINITIONS:
                    self._handle_trigger(
                        DEVICE_TRIGGERS_DEFINITIONS[alarm_type], "video_intercom_alarm"
                    )

    # ------------------------------------------------------------------
    # Actions invoked by HA entities and services
    # ------------------------------------------------------------------

    def _pulse_door_unlocked(self, door_id: int, duration: float = 2.0) -> None:
        """Mark a momentary door relay unlocked briefly and auto-relock after duration seconds."""
        prev = self._door_relock_tasks.pop(door_id, None)
        if prev and not prev.done():
            prev.cancel()
        self.door_states[door_id] = True
        self.notify_entities()

        async def _relock() -> None:
            try:
                await asyncio.sleep(duration)
                self.door_states[door_id] = False
                self.notify_entities()
            except asyncio.CancelledError:
                pass
            finally:
                if self._door_relock_tasks.get(door_id) is asyncio.current_task():
                    self._door_relock_tasks.pop(door_id, None)

        self._door_relock_tasks[door_id] = self.hass.async_create_task(_relock())

    def set_door_locked(self, door_id: int) -> None:
        """Clear momentary unlocked state on a door relay (used by lock.lock / switch.turn_off)."""
        prev = self._door_relock_tasks.pop(door_id, None)
        if prev and not prev.done():
            prev.cancel()
        self.door_states[door_id] = False
        self.notify_entities()

    async def async_unlock_door(self, door_id: int) -> None:
        _LOGGER.info("Received unlock command for %s door %d", self.config.name, door_id + 1)
        await self._runtime.async_call("unlock_door", {"entry_id": self.entry_id, "door_id": door_id})
        _LOGGER.info("Unlocked door %d on %s", door_id + 1, self.config.name)
        self.door_attributes[door_id] = {
            "last_unlocked": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        self._pulse_door_unlocked(door_id)

    async def async_set_com(self, com_id: int, state: bool) -> None:
        _LOGGER.info(
            "Setting COM %d on %s to %s", com_id + 1, self.config.name, "ON" if state else "OFF"
        )
        cmd = "unlock_com" if state else "lock_com"
        await self._runtime.async_call(cmd, {"entry_id": self.entry_id, "com_id": com_id})
        self.com_states[com_id] = state
        self.notify_entities()

    async def async_reboot(self) -> None:
        _LOGGER.info("Received reboot command for %s", self.config.name)
        await self._runtime.async_call("reboot", {"entry_id": self.entry_id})
        self.log_activity("info", "Reboot command sent", icon="mdi:restart")

    async def async_call_signal(self, cmd_type: str, sdk_fallback: int) -> None:
        _LOGGER.info("Received %s command for doorbell: %s", cmd_type, self.config.name)
        url = "/ISAPI/VideoIntercom/callSignal?format=json"
        body = json.dumps({"CallSignal": {"cmdType": cmd_type}})
        try:
            await self.async_isapi("PUT", url, body)
        except WorkerSDKError as err:
            if len(err.args) > 1 and err.args[1] == 23:
                _LOGGER.info(
                    "ISAPI callSignal not supported on %s, falling back to SDK callsignal",
                    self.config.name,
                )
                await self._runtime.async_call(
                    "callsignal", {"entry_id": self.entry_id, "cmd_type": sdk_fallback}
                )
            else:
                detail = _format_worker_error(err)
                _LOGGER.error("Call signal '%s' rejected by %s: %s", cmd_type, self.config.name, detail)
                raise HomeAssistantError(
                    f"Call signal '{cmd_type}' rejected by {self.config.name} ({detail})"
                ) from err
        self.log_activity("info", f"Call signal '{cmd_type}' sent", icon="mdi:phone")

    async def async_caller_info(self) -> None:
        _LOGGER.info("Requesting caller info from %s", self.config.name)
        try:
            resp = await self.async_isapi("GET", "/ISAPI/VideoIntercom/callerInfo?format=json")
            self.caller_info_attributes = json.loads(resp)
            self.notify_entities()
            summary = _summarize_dict(self.caller_info_attributes)
            self.log_activity("info", f"Caller info: {summary}", icon="mdi:phone-incoming")
        except WorkerSDKError as err:
            code = err.args[1] if len(err.args) > 1 else err
            self.caller_info_attributes = {
                "CallerInfo": f"Error while getting caller info with error code: {code}"
            }
            self.notify_entities()
            detail = _format_worker_error(err)
            raise HomeAssistantError(
                f"Failed to get caller info from {self.config.name} ({detail})"
            ) from err

    async def async_call_status(self) -> None:
        _LOGGER.info("Requesting call status from %s", self.config.name)
        err_to_raise: Exception | None = None
        try:
            resp = await self.async_isapi("GET", "/ISAPI/VideoIntercom/callStatus?format=json")
            data = json.loads(resp)
            state = (data.get("CallStatus") or {}).get("status")
        except WorkerSDKError as err:
            code = err.args[1] if len(err.args) > 1 else err
            data = {"CallStatus": f"Error while getting call status with error code: {code}"}
            state = "error"
            err_to_raise = err
        except json.JSONDecodeError as err:
            data = {"CallStatus": f"Invalid JSON response: {err}"}
            state = "error"
            err_to_raise = err

        self.call_status_attributes = data
        if state:
            self.call_state = state
            if state == "error":
                self.call_attributes = data
        self.notify_entities()
        if err_to_raise is not None:
            detail = _format_worker_error(err_to_raise)
            raise HomeAssistantError(
                f"Failed to get call status from {self.config.name} ({detail})"
            ) from err_to_raise
        summary = state if state else _summarize_dict(data)
        self.log_activity("info", f"Call status: {summary}", icon="mdi:phone-check")

    def _fetch_http_snapshot(self) -> Optional[bytes]:
        target_ip = self.outdoor_ip or self.config.ip
        if not target_ip:
            return None
        for channel in (1, 101):
            url = (
                f"http://{target_ip}/ISAPI/Streaming/channels/{channel}/picture"
                "?snapShotImageType=JPEG&videoResolutionWidth=1280&videoResolutionHeight=720&imageQuality=best"
            )
            try:
                resp = requests.get(
                    url,
                    auth=HTTPDigestAuth(self.config.username, self.config.password),
                    timeout=5,
                )
                if resp.status_code == 200 and len(resp.content) > 100 and resp.content.startswith(b"\xff\xd8"):
                    return resp.content
            except Exception as err:
                _LOGGER.debug("HTTP snapshot failed on channel %s for %s: %s", channel, self.config.name, err)
        return None

    async def async_fetch_snapshot(self) -> Optional[bytes]:
        """Fetch a fresh JPEG snapshot without updating Latest Snapshot or logging Activity."""
        async with self._snapshot_lock:
            # Fast path: HTTP ISAPI Digest in HA Core (never touches OpenSSL in SDK worker)
            data = await self.hass.async_add_executor_job(self._fetch_http_snapshot)
            if not data and self._runtime is not None:
                # Fallback: SDK snapshot capture inside isolated worker
                res = await self._runtime.async_call("take_snapshot", {"entry_id": self.entry_id})
                img_b64 = res.get("image_b64")
                if img_b64:
                    data = base64.b64decode(img_b64)
            return data

    async def async_take_snapshot(self) -> Optional[bytes]:
        data = await self.async_fetch_snapshot()
        if data:
            self._update_snapshot_bytes(data)
            size_kb = max(1, round(len(data) / 1024))
            self.log_activity("info", f"Snapshot captured ({size_kb} KB)", icon="mdi:camera")
        return data

    async def async_set_backlight_mode(self, mode: str) -> None:
        _LOGGER.info("Setting backlight mode for %s to %s", self.config.name, mode)
        body = json.dumps({"backlightMode": mode, "customBacklightTime": {}})
        await self.async_isapi("PUT", "/ISAPI/VideoIntercom/SubModuleBacklight?format=json", body)
        self.backlight_mode = mode
        self.notify_entities()

    async def async_set_motion_detection(self, enabled: bool) -> None:
        _LOGGER.info(
            "Setting motion detection for %s to %s", self.config.name, "ON" if enabled else "OFF"
        )
        await self._runtime.async_call(
            "set_motion_detection", {"entry_id": self.entry_id, "enabled": enabled}
        )
        self.motion_detection_enabled = enabled
        self.notify_entities()

    async def async_set_motion_sensitivity(self, level: int) -> None:
        _LOGGER.info("Setting motion sensitivity for %s to %d", self.config.name, level)
        await self._runtime.async_call(
            "set_motion_sensitivity", {"entry_id": self.entry_id, "level": level}
        )
        self.motion_sensitivity = level
        self.notify_entities()

    async def async_set_volume(self, tag: str, level: int) -> None:
        label = "Audio output volume" if tag == "volume" else "Talk volume"
        _LOGGER.info("Setting %s for %s to %d", label, self.config.name, level)
        args: dict[str, Any] = {"entry_id": self.entry_id}
        if tag == "volume":
            args["volume"] = level
        else:
            args["talk_volume"] = level
        await self._runtime.async_call("set_audio_out_volume", args)
        if tag in self.audio_caps:
            self.audio_caps[tag]["value"] = level
        self.notify_entities()

    async def async_set_scene(self, scene: str) -> None:
        _LOGGER.info("Setting scene for %s to %s", self.config.name, scene)
        body = f"<SceneNowMode><nowMode>{scene}</nowMode></SceneNowMode>"
        await self.async_isapi("PUT", "/ISAPI/VideoIntercom/scene/nowMode", body)
        self.scene_state = scene
        self.notify_entities()
        self.log_activity("info", f"Scene set to {scene}", icon="mdi:shield")

    async def async_set_alarm_control(self, cmd: str) -> None:
        _LOGGER.info("Setting alarm control for %s to %s", self.config.name, cmd)
        body = f"<AlarmControlByPhoneCfg><commandType>{cmd}</commandType></AlarmControlByPhoneCfg>"
        await self.async_isapi("PUT", "/ISAPI/SecurityCP/AlarmControlByPhone", body)
        self.alarm_state = cmd
        self.notify_entities()
        self.log_activity("info", f"Alarm control set to {cmd}", icon="mdi:alarm-check")

    async def async_send_notice(
        self, text: Optional[str] = None, image_path: Optional[str] = None
    ) -> None:
        _LOGGER.info("Sending notice to %s", self.config.name)
        final_text = self.notice_text if text is None else text
        final_image = (self.notice_image if image_path is None else image_path) or ""
        image_b64: Optional[str] = None
        if final_image.lower().startswith(("https://", "http://")):
            def _download() -> bytes:
                with requests.get(final_image, stream=True, timeout=(5, 10)) as resp:
                    resp.raise_for_status()
                    buf = bytearray()
                    for chunk in resp.iter_content(chunk_size=8192):
                        if len(buf) + len(chunk) > 512 * 1024:
                            raise ValueError("Notice JPEG exceeds 512 KiB")
                        buf.extend(chunk)
                    return bytes(buf)

            raw = await self.hass.async_add_executor_job(_download)
            image_b64 = base64.b64encode(raw).decode("ascii")
            final_image = ""

        await self._runtime.async_call(
            "send_notice",
            {
                "entry_id": self.entry_id,
                "text": final_text,
                "image_path": final_image,
                "image_b64": image_b64,
            },
        )
        preview = final_text.strip()
        if preview:
            short = preview if len(preview) <= 80 else f"{preview[:79]}…"
            self.log_activity("info", f"Notice sent: {short}", icon="mdi:message-text")
        else:
            self.log_activity("info", "Notice sent", icon="mdi:message-text")

    async def async_call_on(self) -> None:
        _LOGGER.info("Starting intercom call to %s", self.config.name)
        await self._runtime.async_call("send_call_to_device", {"entry_id": self.entry_id})
        self.log_activity("info", "Intercom call started", icon="mdi:phone-in-talk")

    async def async_call_off(self) -> None:
        _LOGGER.info("Stopping intercom call on %s", self.config.name)
        await self._runtime.async_call("stop_voice_talk", {"entry_id": self.entry_id})
        await asyncio.sleep(1)
        await self._runtime.async_call("stop_call_to_device", {"entry_id": self.entry_id})
        self.log_activity("info", "Intercom call stopped", icon="mdi:phone-hangup")

    async def async_broadcast_on(self, audio_path: Optional[str] = None) -> None:
        path = audio_path or self.broadcast_audio_path
        if not path:
            _LOGGER.warning("No broadcast audio path configured for %s", self.config.name)
            raise HomeAssistantError(
                f"No broadcast audio path configured for {self.config.name}"
            )
        source = redact_url(path)
        if media_source.is_media_source_id(path):
            media = await media_source.async_resolve_media(self.hass, path, None)
            path = async_process_play_media_url(self.hass, media.url)
        _LOGGER.info("Starting audio broadcast on %s (%s)", self.config.name, source)
        await self._runtime.async_call(
            "start_voice_forwarding", {"entry_id": self.entry_id, "audio_file_path": path}
        )
        self.log_activity("info", f"Audio broadcast started ({source})", icon="mdi:bullhorn")

    async def async_broadcast_off(self) -> None:
        _LOGGER.info("Stopping audio broadcast on %s", self.config.name)
        await self._runtime.async_call("stop_voice_talk", {"entry_id": self.entry_id})
        self.log_activity("info", "Audio broadcast stopped", icon="mdi:bullhorn-off")

    async def async_call_isapi_command(self, text_string: str) -> str:
        self.isapi_request = text_string
        try:
            http_method, url, *request_body = text_string.split(None, 2)
        except ValueError as err:
            _LOGGER.warning(
                "Invalid ISAPI input (expected METHOD URL [BODY]): %s",
                text_string if text_string.strip() else "<empty>",
            )
            self.notify_entities()
            raise HomeAssistantError(
                "Invalid ISAPI input: expected format 'METHOD URL [BODY]'"
            ) from err
        body = request_body[0] if request_body else ""
        _LOGGER.info("Sending ISAPI command to %s: %s %s", self.config.name, http_method, url)
        try:
            response = await self.async_isapi(http_method, url, body)
        except Exception as err:
            self.isapi_attributes = {"request": text_string, "error": str(err)}
            self.notify_entities()
            raise
        logged = redact_card_numbers(response) if self.config.privacy_mode else response
        _LOGGER.info("ISAPI response from %s (%s %s): %s", self.config.name, http_method, url, logged)
        self.isapi_attributes = {"request": text_string, "response": response}
        self.notify_entities()
        compact = " ".join(logged.split())
        if len(compact) > 160:
            compact = f"{compact[:159]}…"
        self.log_activity(
            "info",
            f"ISAPI {http_method} {url}: {compact or 'OK'}",
            icon="mdi:api",
        )
        return response
