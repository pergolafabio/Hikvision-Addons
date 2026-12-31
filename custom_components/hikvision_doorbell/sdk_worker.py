"""Isolated Hikvision HCNetSDK subprocess worker.

Runs HCNetSDK in a dedicated child Python process with:
- LD_LIBRARY_PATH and cwd pointed at sdk/libs/lib-<arch>
- NO Home Assistant / aiohttp / ssl / OpenSSL 3 loaded in the process
- JSON-lines RPC on stdin/stdout for commands and pushed SDK events
- Zero risk of crashing Home Assistant Core if the native SDK faults
"""

from __future__ import annotations

import base64
from ctypes import c_void_p
import faulthandler
import json
import logging
import os
import queue
import sys
import threading
import time
from typing import Any, Optional

# Remove this script's own directory from sys.path so HA platform files
# (like datetime.py, select.py, text.py) NEVER shadow Python stdlib modules!
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path = [p for p in sys.path if os.path.abspath(p or ".") != _THIS_DIR]

# Redirect C stdout (fd 1) -> stderr (fd 2) so HCNetSDK's own printf() noise
# (e.g. "loop[2] find 2 mac and 2 ip") can NEVER corrupt our JSON-RPC channel!
_RPC_FD = os.dup(1)
os.dup2(2, 1)
_RPC_OUT = os.fdopen(_RPC_FD, "w", buffering=1, encoding="utf-8")

# Ensure native crash traces go to stderr (captured by HA logger)
faulthandler.enable(file=sys.stderr, all_threads=True)

# Create lightweight namespace package so relative imports inside sdk/ and doorbell.py
# do NOT trigger custom_components/hikvision_doorbell/__init__.py (which imports Home Assistant & ssl).
import types as _types

_pkg = _types.ModuleType("hikvision_doorbell_worker_pkg")
_pkg.__path__ = [_THIS_DIR]
sys.modules["hikvision_doorbell_worker_pkg"] = _pkg

from hikvision_doorbell_worker_pkg.doorbell import DeviceType, Doorbell, DoorbellConfig, Registry
from hikvision_doorbell_worker_pkg.sdk.hcnetsdk import (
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
    UnlockType,
    VideoInterComAlarmType,
    VideoInterComEventType,
    fExceptionCallBack,
    fMessageCallBack,
)
from hikvision_doorbell_worker_pkg.sdk.utils import (
    SDKConfig,
    SDKError,
    SDKLogLevel,
    loadSDK,
    setupSDK,
)
from hikvision_doorbell_worker_pkg.user_manager import UserManager

from ctypes import CFUNCTYPE, POINTER, cast, string_at

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(levelname)s [%(name)s] %(message)s",
)
_LOGGER = logging.getLogger("hikvision_sdk_worker")

# Lock stdout writes so event pushes and RPC responses never interleave
_STDOUT_LOCK = threading.Lock()


def _send_json(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, separators=(",", ":")) + "\n"
    with _STDOUT_LOCK:
        _RPC_OUT.write(line)
        _RPC_OUT.flush()


def _event_picture(alarm_info: NET_DVR_VIDEO_INTERCOM_EVENT) -> Optional[bytes]:
    if alarm_info.byEventType == VIDEO_INTERCOM_EVENT_EVENTTYPE_UNLOCK_LOG:
        record = alarm_info.uEventInfo.struUnlockRecord
    elif alarm_info.byEventType == VIDEO_INTERCOM_EVENT_EVENTTYPE_AUTHENTICATION_LOG:
        record = alarm_info.uEventInfo.struAuthInfo
    else:
        return None
    if not record.dwPicDataLen or not record.pImage:
        return None
    return string_at(record.pImage, record.dwPicDataLen)


class WorkerApp:
    """Owns the single HCNetSDK instance, all logged-in doorbells, and SDK callbacks."""

    def __init__(self, sdk_log_level: str, log_dir: str, enable_exception_cb: bool) -> None:
        try:
            level = SDKLogLevel[sdk_log_level]
        except KeyError:
            level = SDKLogLevel.NONE
        self._sdk = loadSDK()
        sdk_cfg: SDKConfig = {"log_level": level, "log_dir": log_dir}
        setupSDK(self._sdk, sdk_cfg)

        self._registry = Registry()
        self._entry_to_index: dict[str, int] = {}
        self._index_to_entry: dict[int, str] = {}
        self._next_index = 0
        self._lock = threading.Lock()
        self._exception_enabled = False
        self._offline_timers: dict[int, threading.Timer] = {}
        self._online_states: dict[int, str] = {}

        # Keep strong references to C callbacks
        self._msg_cb = self._make_msg_callback()
        if not self._sdk.NET_DVR_SetDVRMessageCallBack_V50(0, self._msg_cb, None):
            raise SDKError(self._sdk, "NET_DVR_SetDVRMessageCallBack_V50 failed")

        self._exc_cb = None
        if enable_exception_cb:
            self._enable_exception_callback()

    def _enable_exception_callback(self) -> None:
        if self._exception_enabled:
            return
        self._exc_cb = self._make_exc_callback()
        if not self._sdk.NET_DVR_SetExceptionCallBack_V30(0, None, self._exc_cb, None):
            raise SDKError(self._sdk, "NET_DVR_SetExceptionCallBack_V30 failed")
        self._exception_enabled = True

    def _find_entry_by_serial(self, serial: str) -> Optional[tuple[str, Doorbell]]:
        for idx, db in list(self._registry.items()):
            try:
                db_serial = db._device_info.serialNumber()
                if db_serial == serial or (serial and serial in db_serial):
                    entry_id = self._index_to_entry.get(idx)
                    if entry_id:
                        return entry_id, db
            except Exception:
                continue
        return None

    def _make_msg_callback(self):
        @fMessageCallBack
        def callback(command: int, device_p, alarm_p, buffer_length, user_pointer):
            try:
                device: NET_DVR_ALARMER = device_p.contents
                found = self._find_entry_by_serial(device.serialNumber())
                if not found:
                    return True
                entry_id, _ = found

                if command == COMM_ALARM_V30:
                    info = cast(alarm_p, POINTER(NET_DVR_ALARMINFO_V30)).contents
                    if info.dwAlarmType == ALARMINFO_V30_ALARMTYPE_MOTION_DETECTION:
                        _send_json({"event": "motion_detection", "entry_id": entry_id, "data": {}})

                elif command == COMM_ALARM_VIDEO_INTERCOM:
                    info = cast(alarm_p, POINTER(NET_DVR_VIDEO_INTERCOM_ALARM)).contents
                    try:
                        dev_number = bytes(info.byDevNumber).split(b"\x00")[0].decode("utf-8", errors="ignore")
                    except Exception:
                        dev_number = "unknown_device"
                    data = {
                        "alarm_type": int(info.byAlarmType),
                        "alarm_info_size": int(info.dwSize),
                        "buffer_length": int(buffer_length),
                        "dev_number": dev_number,
                        "zone_type_id": int(info.uAlarmInfo.struZoneAlarm.byZoneType),
                        "zone_number": int(info.uAlarmInfo.struZoneAlarm.dwZonendex),
                        "lock_id": int(info.wLockID),
                    }
                    _send_json({"event": "video_intercom_alarm", "entry_id": entry_id, "data": data})

                elif command == COMM_UPLOAD_VIDEO_INTERCOM_EVENT:
                    info = cast(alarm_p, POINTER(NET_DVR_VIDEO_INTERCOM_EVENT)).contents
                    picture = _event_picture(info)
                    rec = info.uEventInfo.struUnlockRecord
                    data = {
                        "event_type": int(info.byEventType),
                        "door_id": int(rec.wLockID),
                        "control_source": rec.controlSource(),
                        "control_source_decoded": rec.controlSource_decoded(),
                        "unlock_type": int(rec.byUnlockType),
                        "card_user_id": int(rec.dwCardUserID),
                        "picture_b64": base64.b64encode(picture).decode("ascii") if picture else None,
                    }
                    _send_json({"event": "video_intercom_event", "entry_id": entry_id, "data": data})

                elif command == COMM_ALARM_ACS:
                    info = cast(alarm_p, POINTER(NET_DVR_ACS_ALARM_INFO)).contents
                    card_no = (
                        bytes(info.struAcsEventInfo.byCardNo)
                        .split(b"\0", 1)[0]
                        .decode("utf-8", errors="ignore")
                    )
                    data = {
                        "major": int(info.dwMajor),
                        "minor": int(info.dwMinor),
                        "door_id": int(info.struAcsEventInfo.dwDoorNo),
                        "employee_id": int(info.struAcsEventInfo.dwEmployeeNo),
                        "card_no": card_no,
                    }
                    _send_json({"event": "acs_alarm", "entry_id": entry_id, "data": data})

                elif command == COMM_ISAPI_ALARM:
                    info = cast(alarm_p, POINTER(NET_DVR_ALARM_ISAPI_INFO)).contents
                    if info.dwAlarmDataLen > 0 and info.pAlarmData:
                        alarm_data = info.pAlarmData.decode("utf-8", errors="ignore")
                        data = {
                            "data_type": "JSON" if info.byDataType == 1 else "XML",
                            "alarm_data": alarm_data,
                        }
                        _send_json({"event": "isapi_alarm", "entry_id": entry_id, "data": data})
            except Exception as err:
                _LOGGER.error("Error in SDK message callback: %s", err)
            return True

        return callback

    def _make_exc_callback(self):
        @fExceptionCallBack
        def exc_callback(dwType: int, lUserID: int, lHandle: int, pUser: c_void_p):
            if dwType not in (0x8006, 0x8016):
                return
            entry_id = None
            for idx, db in list(self._registry.items()):
                if getattr(db, "user_id", -1) == lUserID:
                    entry_id = self._index_to_entry.get(idx)
                    break
            if not entry_id:
                return

            if dwType == 0x8006:
                if lUserID not in self._offline_timers:
                    def _mark_offline(uid=lUserID, eid=entry_id):
                        self._offline_timers.pop(uid, None)
                        if self._online_states.get(uid) != "offline":
                            self._online_states[uid] = "offline"
                            _send_json({"event": "online_state", "entry_id": eid, "data": {"state": "offline"}})

                    t = threading.Timer(2.0, _mark_offline)
                    t.daemon = True
                    self._offline_timers[lUserID] = t
                    t.start()
            elif dwType == 0x8016:
                t = self._offline_timers.pop(lUserID, None)
                if t:
                    t.cancel()
                if self._online_states.get(lUserID, "online") != "online":
                    self._online_states[lUserID] = "online"
                    _send_json({"event": "online_state", "entry_id": entry_id, "data": {"state": "online"}})

        return exc_callback

    def _get_db(self, entry_id: str) -> Doorbell:
        idx = self._entry_to_index.get(entry_id)
        if idx is None or idx not in self._registry:
            raise RuntimeError(f"Doorbell entry '{entry_id}' is not connected")
        return self._registry[idx]

    def _make_cfg(self, raw: dict[str, Any]) -> DoorbellConfig:
        return DoorbellConfig(
            name=raw["name"],
            ip=raw["ip"],
            port=int(raw.get("port", 8000)),
            username=raw["username"],
            password=raw["password"],
            output_relays=raw.get("output_relays"),
            snapshot=raw.get("snapshot", True),
            event_snapshot=raw.get("event_snapshot", True),
            privacy_mode=raw.get("privacy_mode", False),
            scenes=raw.get("scenes", False),
            online_sensor=raw.get("online_sensor", False),
            call_state_poll=raw.get("call_state_poll"),
            scene_state_poll=raw.get("scene_state_poll", 15),
            alarm_state_poll=raw.get("alarm_state_poll", 15),
            register_indoor_extension=raw.get("register_indoor_extension", False),
            register_virtual_indoor=raw.get("register_virtual_indoor", False),
            extension_reregister_interval=raw.get("extension_reregister_interval", 5),
        )

    def handle_command(self, cmd: str, args: dict[str, Any]) -> Any:
        if cmd == "ping":
            return {"ok": True}

        if cmd == "enable_exception_cb":
            self._enable_exception_callback()
            return {"ok": True}

        if cmd == "probe":
            cfg = self._make_cfg(args["config"])
            probe = Doorbell(-1, cfg, self._sdk)
            probe.authenticate()
            serial = probe._device_info.serialNumber() or cfg.ip
            dev_type = probe._type.name
            probe.logout()
            return {"serial_number": serial, "device_type": dev_type}

        if cmd == "connect":
            entry_id = args["entry_id"]
            cfg = self._make_cfg(args["config"])
            if cfg.online_sensor:
                self._enable_exception_callback()

            # Clean up any previous connection for this entry_id
            if entry_id in self._entry_to_index:
                self.handle_command("disconnect", {"entry_id": entry_id})

            idx = self._next_index
            self._next_index += 1
            db = Doorbell(idx, cfg, self._sdk)
            db.authenticate()
            db.setup_alarm()
            self._registry[idx] = db
            self._entry_to_index[entry_id] = idx
            self._index_to_entry[idx] = entry_id

            serial = db._device_info.serialNumber() or cfg.ip
            is_indoor = db._type is DeviceType.INDOOR

            model = sw_version = hw_version = None
            try:
                dev_xml = db.get_device_info()
                model_el = dev_xml.find("{*}model")
                fw_el = dev_xml.find("{*}firmwareVersion")
                hw_el = dev_xml.find("{*}hardwareVersion")
                model = model_el.text if model_el is not None and model_el.text else None
                sw_version = fw_el.text if fw_el is not None and fw_el.text else None
                hw_version = hw_el.text if hw_el is not None and hw_el.text else None
            except SDKError:
                pass

            if not is_indoor:
                num_doors = db.get_num_outputs()
                num_coms = 0
            else:
                num_doors = db.get_num_outputs_indoor()
                num_coms = db.get_num_coms_indoor()

            audio_caps = db.get_audio_out_capabilities() or {}
            outdoor_ip = db.get_outdoor_ip() if is_indoor else cfg.ip

            backlight_mode = None
            motion_settings = None
            users_supported = False
            passwords_supported = False
            if not is_indoor:
                try:
                    resp = db._call_isapi("GET", "/ISAPI/VideoIntercom/SubModuleBacklight?format=json")
                    data = json.loads(resp) if resp and resp.strip() else {}
                    mode = data.get("backlightMode") or (data.get("SubModuleBacklight") or {}).get("backlightMode")
                    if mode in ("on", "off", "auto"):
                        backlight_mode = str(mode)
                except (SDKError, ValueError):
                    pass

                motion = db.get_motion_detection_settings()
                if isinstance(motion, dict) and "enabled" in motion:
                    motion_settings = motion

                users_supported = UserManager.is_users_supported(db)
                passwords_supported = UserManager.is_passwords_supported(db)

            return {
                "serial_number": serial,
                "device_type": db._type.name,
                "is_indoor": is_indoor,
                "model": model,
                "sw_version": sw_version,
                "hw_version": hw_version,
                "num_doors": num_doors,
                "num_coms": num_coms,
                "audio_caps": audio_caps,
                "outdoor_ip": outdoor_ip,
                "backlight_mode": backlight_mode,
                "motion_settings": motion_settings,
                "users_supported": users_supported,
                "passwords_supported": passwords_supported,
            }

        if cmd == "disconnect":
            entry_id = args["entry_id"]
            idx = self._entry_to_index.pop(entry_id, None)
            if idx is not None:
                self._index_to_entry.pop(idx, None)
                db = self._registry.pop(idx, None)
                if db is not None:
                    db.logout()
            return {"ok": True}

        db = self._get_db(args["entry_id"])

        if cmd == "isapi":
            return {"response": db._call_isapi(args["method"], args["url"], args.get("body", ""))}

        if cmd == "unlock_door":
            db.unlock_door(int(args["door_id"]))
            return {"ok": True}

        if cmd == "unlock_com":
            db.unlock_com(int(args["com_id"]))
            return {"ok": True}

        if cmd == "lock_com":
            db.lock_com(int(args["com_id"]))
            return {"ok": True}

        if cmd == "reboot":
            db.reboot_device()
            return {"ok": True}

        if cmd == "callsignal":
            db.callsignal(int(args["cmd_type"]))
            return {"ok": True}

        if cmd == "take_snapshot":
            path = db.take_snapshot()
            raw = getattr(db, "_last_snapshot_bytes", None)
            if not raw and path and os.path.exists(path):
                with open(path, "rb") as f:
                    raw = f.read()
            return {"image_b64": base64.b64encode(raw).decode("ascii") if raw else None}

        if cmd == "send_notice":
            img_b64 = args.get("image_b64")
            img_bytes = base64.b64decode(img_b64) if img_b64 else None
            db.send_notice(args.get("text", ""), args.get("image_path", ""), image_bytes=img_bytes)
            return {"ok": True}

        if cmd == "send_call_to_device":
            db.send_call_to_device(building=0, unit=0, floor=0, room=0, dev_index=0)
            return {"ok": True}

        if cmd == "stop_call_to_device":
            db.stop_call_to_device()
            return {"ok": True}

        if cmd == "start_voice_forwarding":
            db.start_voice_forwarding(audio_file_path=args["audio_file_path"])
            return {"ok": True}

        if cmd == "stop_voice_talk":
            db.stop_voice_talk()
            return {"ok": True}

        if cmd == "set_audio_out_volume":
            db.set_audio_out_volume(
                volume=args.get("volume"), talk_volume=args.get("talk_volume")
            )
            return {"ok": True}

        if cmd == "set_motion_detection":
            db.set_motion_detection(bool(args["enabled"]))
            return {"ok": True}

        if cmd == "set_motion_sensitivity":
            db.set_motion_sensitivity(int(args["level"]))
            return {"ok": True}

        if cmd == "resolve_user":
            unlock_name = args.get("unlock_name")
            decoded = args.get("control_source_decoded")
            emp = None
            if unlock_name in (UnlockType.FACE.name, UnlockType.CARD.name) and decoded:
                emp = db.get_card_employee_no(decoded)
                if not emp and unlock_name == UnlockType.FACE.name:
                    emp = decoded
            user_name = db.get_user_name(emp) if emp else None
            return {"user_name": user_name}

        raise ValueError(f"Unknown worker command: {cmd}")


def main() -> None:
    sdk_log_level = os.environ.get("HIKVISION_SDK_LOG_LEVEL", "NONE")
    log_dir = os.environ.get("HIKVISION_SDK_LOG_DIR", "/tmp/hikvision_sdk_logs")
    enable_exc = os.environ.get("HIKVISION_ENABLE_EXC_CB", "0") == "1"

    app = WorkerApp(sdk_log_level, log_dir, enable_exc)
    _send_json({"ready": True})

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            cmd = req["cmd"]
            args = req.get("args") or {}
            if cmd == "shutdown":
                for entry_id in list(app._entry_to_index.keys()):
                    try:
                        app.handle_command("disconnect", {"entry_id": entry_id})
                    except Exception:
                        pass
                _send_json({"id": req_id, "ok": True, "result": {"ok": True}})
                # Exit immediately after logging out all devices; calling NET_DVR_Cleanup()
                # triggers dlclose() faults inside HCNetSDK on Alpine/musl.
                os._exit(0)
            result = app.handle_command(cmd, args)
            _send_json({"id": req_id, "ok": True, "result": result})
        except SDKError as err:
            _send_json(
                {
                    "id": req_id,
                    "ok": False,
                    "error_type": "SDKError",
                    "error": str(err),
                    "error_args": list(err.args),
                }
            )
        except Exception as err:
            _send_json(
                {
                    "id": req_id,
                    "ok": False,
                    "error_type": type(err).__name__,
                    "error": str(err),
                }
            )


if __name__ == "__main__":
    main()
