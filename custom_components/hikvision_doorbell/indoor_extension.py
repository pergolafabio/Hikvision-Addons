"""Virtual Hikvision indoor extension (ISAPI IOT channel + SIP client)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import datetime
import hashlib
import json
import logging
import random
import re
import socket
import struct
import time
from typing import TYPE_CHECKING, Any, Optional
import xml.etree.ElementTree as ET

import requests
from requests.auth import HTTPDigestAuth

from homeassistant.exceptions import HomeAssistantError

from .const import RING_RESET_SECONDS
from .sip_media import SipMediaBridge

if TYPE_CHECKING:
    from .hub import DoorbellHub

_LOGGER = logging.getLogger(__name__)

SIP_SERVER_PORT = 5065
LOCAL_SIP_PORT = 5060
SIP_USER_AGENT = "eXosip/3.6.0"
DEFAULT_MAX_IOT_CHANNELS = 5


class SIPPacket:
    """Minimal SIP/2.0 message parser and builder."""

    def __init__(self, start_line: str = "", headers: Optional[list[tuple[str, str]]] = None, body: str = "") -> None:
        self.start_line = start_line
        self.headers: list[tuple[str, str]] = list(headers) if headers else []
        self.body = body

    @property
    def is_response(self) -> bool:
        return self.start_line.startswith("SIP/2.0 ")

    @property
    def status_code(self) -> Optional[int]:
        if not self.is_response:
            return None
        parts = self.start_line.split(None, 2)
        if len(parts) >= 2 and parts[1].isdigit():
            return int(parts[1])
        return None

    @property
    def method(self) -> str:
        if self.is_response:
            return ""
        parts = self.start_line.split(None, 1)
        return parts[0].upper() if parts else ""

    def get_header(self, name: str, default: str = "") -> str:
        lower = name.lower()
        for key, value in self.headers:
            if key.lower() == lower:
                return value
        return default

    def get_all_headers(self, name: str) -> list[str]:
        lower = name.lower()
        return [value for key, value in self.headers if key.lower() == lower]

    def set_header(self, name: str, value: str, replace: bool = False) -> None:
        if replace:
            lower = name.lower()
            for idx, (key, _) in enumerate(self.headers):
                if key.lower() == lower:
                    self.headers[idx] = (name, value)
                    return
        self.headers.append((name, value))

    def to_bytes(self) -> bytes:
        body_bytes = self.body.encode("utf-8") if self.body else b""
        self.set_header("Content-Length", str(len(body_bytes)), replace=True)
        lines = [self.start_line] + [f"{k}: {v}" for k, v in self.headers]
        header_block = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
        return header_block + body_bytes

    @classmethod
    def parse(cls, raw: bytes | str) -> SIPPacket:
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        if "\r\n\r\n" in text:
            head, body = text.split("\r\n\r\n", 1)
        elif "\n\n" in text:
            head, body = text.split("\n\n", 1)
        else:
            head, body = text, ""
        lines = head.splitlines()
        start_line = lines[0].strip() if lines else ""
        headers: list[tuple[str, str]] = []
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers.append((key.strip(), value.strip()))
        return cls(start_line=start_line, headers=headers, body=body)


def _md5_hex(data: str) -> str:
    return hashlib.md5(data.encode("utf-8")).hexdigest()


def build_digest_auth(
    auth_header: str,
    method: str,
    username: str,
    password: str,
    uri: str,
) -> str:
    """Compute SIP Digest MD5 Authorization header value."""
    realm_m = re.search(r'realm="([^"]*)"', auth_header)
    nonce_m = re.search(r'nonce="([^"]*)"', auth_header)
    if not realm_m or not nonce_m:
        raise ValueError(f"Invalid WWW-Authenticate header: {auth_header}")
    realm = realm_m.group(1)
    nonce = nonce_m.group(1)
    opaque_m = re.search(r'opaque="([^"]*)"', auth_header)
    qop_m = re.search(r'qop="([^"]*)"', auth_header)

    ha1 = _md5_hex(f"{username}:{realm}:{password}")
    ha2 = _md5_hex(f"{method}:{uri}")

    if qop_m:
        qop = qop_m.group(1).split(",")[0].strip()
        nc = "00000001"
        cnonce = "".join(random.choice("0123456789abcdef") for _ in range(32))
        response = _md5_hex(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}")
        parts = [
            f'username="{username}"',
            f'realm="{realm}"',
            f'nonce="{nonce}"',
            f'uri="{uri}"',
            f'response="{response}"',
            f'cnonce="{cnonce}"',
            f"nc={nc}",
            f"qop={qop}",
            "algorithm=MD5",
        ]
    else:
        response = _md5_hex(f"{ha1}:{nonce}:{ha2}")
        parts = [
            f'username="{username}"',
            f'realm="{realm}"',
            f'nonce="{nonce}"',
            f'uri="{uri}"',
            f'response="{response}"',
            "algorithm=MD5",
        ]

    if opaque_m:
        parts.append(f'opaque="{opaque_m.group(1)}"')

    return "Digest " + ",".join(parts)


def parse_max_iot_channels(capabilities_xml: str) -> tuple[bool, int]:
    """Parse <IOTCap> from /ISAPI/System/capabilities and return (supported, max_channels)."""
    try:
        root = ET.fromstring(capabilities_xml)
    except ET.ParseError:
        return False, 0

    iot_cap = root.find(".//{*}IOTCap")
    if iot_cap is None:
        return False, 0

    cap_flag = iot_cap.findtext("{*}isSupportIOTChannelCap")
    has_indoor_cfg = any(
        (el.findtext("{*}unitType") or "").strip().lower() == "indoor"
        for el in iot_cap.findall(".//{*}channelConfig")
    )
    supported = (cap_flag or "").strip().lower() == "true" or has_indoor_cfg

    max_ch = DEFAULT_MAX_IOT_CHANNELS
    num_el = iot_cap.find("{*}supportChannelNum")
    if num_el is not None:
        opt = num_el.attrib.get("opt", "")
        nums = [int(n) for n in re.findall(r"\d+", opt)]
        if nums:
            max_ch = max(nums)
        elif num_el.text and num_el.text.strip().isdigit():
            max_ch = max(1, int(num_el.text.strip()))

    return supported, max_ch


def parse_iot_channels(raw_json: str) -> list[dict[str, Any]]:
    """Parse GET /ISAPI/System/IOT/channels?format=json into non-empty channel dicts."""
    if not raw_json or not raw_json.strip():
        return []
    clean = raw_json.split("\x00", 1)[0].strip()
    try:
        data = json.loads(clean)
    except ValueError:
        return []
    items = data.get("IOTChannelList")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and item.get("channel") is not None]


def parse_outdoor_iot_channels(raw_json: str) -> list[dict[str, Any]]:
    """Parse POST /ISAPI/System/IOT/channels/status/searchTask?format=json on an outdoor station."""
    if not raw_json or not raw_json.strip():
        return []
    clean = raw_json.split("\x00", 1)[0].strip()
    try:
        data = json.loads(clean)
    except ValueError:
        return []
    resp = data.get("SearchTaskResponse") or {}
    items = resp.get("IOTChannelStatusList")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and item.get("channel") is not None]


def parse_outdoor_reg_number(reg_number: str) -> tuple[int, int, int, int, int]:
    """Parse 11-digit primary indoor SIP number into (period, building, unit, floor, room)."""
    raw = (reg_number or "").strip()
    if len(raw) == 11 and raw.isdigit():
        period = max(1, int(raw[0]))
        building = max(1, int(raw[1:4]))
        unit = max(1, int(raw[4:6]))
        floor = max(1, int(raw[6]))
        room = max(1, int(raw[7:11]))
        return period, building, unit, floor, room
    return 1, 1, 1, 1, 1


def select_outdoor_room(
    existing: list[dict[str, Any]],
    own_serial: str,
    *,
    preferred_floor: int = 1,
    preferred_room: int = 1,
) -> tuple[int, int, Optional[int]]:
    """Pick (floor_number, room_number, existing_channel_or_none) for an outdoor station."""
    used_rooms: set[tuple[int, int]] = set()
    for item in existing:
        dev_info = item.get("DeviceInfo") or {}
        serial = str(dev_info.get("serialNumber") or "").upper()
        try:
            floor = int(dev_info.get("floorNumber") or 1)
            room = int(dev_info.get("roomNumber") or 1)
        except (TypeError, ValueError):
            floor, room = 1, 1
        if serial == own_serial.upper():
            try:
                ch = int(item["channel"])
            except (KeyError, TypeError, ValueError):
                ch = None
            return floor, room, ch
        used_rooms.add((floor, room))

    if (preferred_floor, preferred_room) not in used_rooms:
        return preferred_floor, preferred_room, None

    for room_candidate in range(1, 100):
        if (preferred_floor, room_candidate) not in used_rooms:
            return preferred_floor, room_candidate, None
    raise RuntimeError("No free indoor room number available on outdoor station")


def build_outdoor_reg_number(
    period: int, building: int, unit: int, floor: int, room: int
) -> str:
    """Build primary indoor SIP regNumber (e.g. 10010110001, 10010110002)."""
    return f"{period}{building:03d}{unit:02d}{floor}{room:04d}"


def _sync_http_isapi(
    host: str,
    http_port: int,
    username: str,
    password: str,
    method: str,
    url: str,
    body: str = "",
    timeout: float = 8.0,
) -> str:
    """Call an outdoor station ISAPI endpoint directly over HTTP port 80 with Digest Auth."""
    full_url = f"http://{host}:{http_port}{url}"
    headers = {"Content-Type": "application/json"} if body else {}
    resp = requests.request(
        method.upper(),
        full_url,
        data=body.encode("utf-8") if body else None,
        headers=headers,
        auth=HTTPDigestAuth(username, password),
        timeout=timeout,
    )
    if resp.status_code == 401:
        raise PermissionError(f"HTTP ISAPI authentication failed on {host}:{http_port}")
    if resp.status_code >= 400:
        raise RuntimeError(
            f"HTTP ISAPI {method} {url} failed ({resp.status_code}): {resp.text[:200]}"
        )
    return resp.text


async def async_test_outdoor_http_isapi(
    loop: asyncio.AbstractEventLoop,
    host: str,
    http_port: int,
    username: str,
    password: str,
) -> tuple[bool, str]:
    """Validate outdoor station HTTP ISAPI credentials via searchTask (read-only)."""
    search_body = json.dumps(
        {
            "SearchTaskCond": {
                "searchID": "1",
                "maxResults": 20,
                "searchResultPosition": 0,
                "unitType": "",
                "filterType": "all",
            }
        }
    )
    try:
        await loop.run_in_executor(
            None,
            _sync_http_isapi,
            host,
            http_port,
            username,
            password,
            "POST",
            "/ISAPI/System/IOT/channels/status/searchTask?format=json",
            search_body,
        )
        return True, "ok"
    except PermissionError:
        return False, "invalid_auth"
    except Exception:
        return False, "cannot_connect"


def select_extension_channel(
    existing: list[dict[str, Any]],
    max_channels: int,
    own_serial: str,
) -> tuple[int, bool]:
    """Select an extension channel: reuse own serial if present, else pick highest free slot."""
    used: set[int] = set()
    for item in existing:
        try:
            ch = int(item["channel"])
        except (KeyError, TypeError, ValueError):
            continue
        used.add(ch)
        if str(item.get("serialNumber") or "").upper() == own_serial.upper():
            return ch, True

    for candidate in range(max_channels, 0, -1):
        if candidate not in used:
            return candidate, False

    raise RuntimeError(
        f"All indoor extension channels (1-{max_channels}) are already in use on this indoor station"
    )


def build_reg_number(channel: int, existing: list[dict[str, Any]]) -> str:
    """Derive SIP registration number matching existing indoor extensions (e.g. 10000000005)."""
    for item in existing:
        reg = str(item.get("regNumber") or "").strip()
        ch_val = item.get("channel")
        if reg.isdigit() and ch_val is not None:
            ch_str = str(ch_val)
            if len(reg) >= 6 and reg.endswith(ch_str):
                prefix_len = len(reg) - len(str(channel))
                if prefix_len > 0:
                    return reg[:prefix_len] + str(channel)
    if channel >= 10:
        return f"100000000{channel}"
    return f"1000000000{channel}"


def derive_extension_identity(entry_id: str) -> tuple[str, str, str]:
    """Generate deterministic (serial_number, mac_address, sip_password) per config entry."""
    digest = hashlib.sha256(f"ha-hikvision-ext:{entry_id}".encode("utf-8")).hexdigest()
    # 9-char Hikvision-style serial number (similar to Q12345678)
    serial = "HA" + digest[:7].upper()
    # Locally administered unicast MAC address
    mac = f"02:48:41:{digest[8:10]}:{digest[10:12]}:{digest[12:14]}"
    # 12-char alphanumeric password compatible with Hikvision registration password rules
    sip_password = "Ha" + digest[16:24] + "9x"
    return serial, mac, sip_password


def detect_local_ip(target_ip: str, target_port: int = SIP_SERVER_PORT) -> str:
    """Detect local IPv4 address used to reach target_ip."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((target_ip, target_port))
        return str(sock.getsockname()[0])
    finally:
        sock.close()


def infer_gateway_ip(ip_address: str, existing: list[dict[str, Any]]) -> str:
    """Reuse existing DefaultGateway if present, else infer x.x.x.1 from the panel IP."""
    for item in existing:
        gw = (item.get("DefaultGateway") or {}).get("ipAddress")
        if isinstance(gw, str) and gw and gw != "0.0.0.0":
            return gw
    parts = ip_address.split(".")
    if len(parts) == 4:
        return f"{parts[0]}.{parts[1]}.{parts[2]}.1"
    return "192.168.0.1"


def extract_caller_label(from_header: str) -> str:
    """Extract a human-readable caller name/URI from a SIP From header."""
    if not from_header:
        return "unknown"
    disp_m = re.match(r'\s*"([^"]+)"', from_header)
    uri_m = re.search(r"<sip:([^>;]+)>", from_header)
    disp = disp_m.group(1).strip() if disp_m else ""
    uri = uri_m.group(1).strip() if uri_m else ""
    if disp and uri and disp != uri:
        return f"{disp} ({uri})"
    return disp or uri or from_header


_IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")


def _is_usable_ip(ip: Optional[str]) -> bool:
    if not ip:
        return False
    ip = ip.strip()
    if ip in ("0.0.0.0", "127.0.0.1"):
        return False
    parts = ip.split(".")
    if len(parts) != 4:
        return False
    try:
        return all(0 <= int(p) <= 255 for p in parts)
    except ValueError:
        return False


def _extract_sip_uri_parts(
    header: str,
) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Parse a SIP From/Contact/PAI/RPID header into (display_name, user, host, uri)."""
    if not header:
        return None, None, None, None

    display_name: Optional[str] = None
    quoted_m = re.match(r'\s*"([^"]*)"', header)
    if quoted_m:
        cand = quoted_m.group(1).strip()
        if cand:
            display_name = cand
    else:
        unquoted_m = re.match(r"\s*([^<\";]+?)\s*<", header)
        if unquoted_m:
            cand = unquoted_m.group(1).strip()
            if cand and not cand.lower().startswith(("sip:", "sips:")):
                display_name = cand

    uri_m = re.search(r"<(sips?:[^>;\s]+)", header, re.IGNORECASE)
    if not uri_m:
        uri_m = re.search(r"\b(sips?:[^>;\s,]+)", header, re.IGNORECASE)
    if not uri_m:
        return display_name, None, None, None

    uri = uri_m.group(1).strip()
    addr_part = re.sub(r"^sips?:", "", uri, flags=re.IGNORECASE)
    if "@" in addr_part:
        user_raw, hostport = addr_part.split("@", 1)
        user = user_raw.strip() or None
    else:
        user = None
        hostport = addr_part
    host = hostport.split(":", 1)[0].strip() or None
    return display_name, user, host, uri


def _extract_sdp_ip(sdp: str) -> Optional[str]:
    """Extract media IPv4 address strictly from SDP c=IN IP4 (not o=, which is often the indoor panel)."""
    if not sdp:
        return None
    m = re.search(r"(?m)^c=IN\s+IP4\s+(\d{1,3}(?:\.\d{1,3}){3})\b", sdp)
    if m and _is_usable_ip(m.group(1)):
        return m.group(1)
    return None


def _extract_sdp_audio_port(sdp: str) -> Optional[int]:
    """Extract remote audio RTP port from SDP m=audio <port> line."""
    if not sdp:
        return None
    m = re.search(r"(?m)^m=audio\s+(\d+)\s+", sdp)
    if not m:
        return None
    port = int(m.group(1))
    return port if 0 < port <= 65535 else None


def _extract_sdp_hikvision_attrs(sdp: str) -> dict[str, int]:
    """Extract optional Hikvision door attributes from SDP (a=doorFloor, a=doorType, a=lockNum)."""
    result: dict[str, int] = {}
    if not sdp:
        return result
    for sdp_key, attr_key in (
        ("doorFloor", "door_floor"),
        ("doorType", "door_type"),
        ("lockNum", "lock_num"),
    ):
        m = re.search(rf"(?m)^a={sdp_key}:(-?\d+)\b", sdp)
        if m:
            try:
                result[attr_key] = int(m.group(1))
            except ValueError:
                pass
    return result


def _extract_via_ip(via_header: str) -> Optional[str]:
    """Extract IPv4 address from a SIP Via header."""
    if not via_header:
        return None
    recv_m = re.search(r";\s*received=(\d{1,3}(?:\.\d{1,3}){3})\b", via_header, re.IGNORECASE)
    if recv_m and _is_usable_ip(recv_m.group(1)):
        return recv_m.group(1)
    sent_m = re.search(r"SIP/2\.0/\S+\s+(\d{1,3}(?:\.\d{1,3}){3})\b", via_header, re.IGNORECASE)
    if sent_m and _is_usable_ip(sent_m.group(1)):
        return sent_m.group(1)
    return None


def _format_originator(
    name: Optional[str],
    number: Optional[str],
    ip: Optional[str],
    fallback: str = "unknown",
) -> str:
    """Build a concise human-readable originator string."""
    clean_name = (name or "").strip() or None
    clean_num = (number or "").strip() or None
    clean_ip = (ip or "").strip() or None

    if clean_name and clean_name.lower() in ("anonymous", "unknown"):
        clean_name = None

    if clean_name and clean_num and clean_ip:
        if clean_name == clean_num:
            return f"{clean_num} ({clean_ip})"
        if clean_name == clean_ip:
            return f"{clean_num} ({clean_ip})"
        return f"{clean_name} ({clean_num} @ {clean_ip})"
    if clean_name and clean_ip:
        return clean_ip if clean_name == clean_ip else f"{clean_name} ({clean_ip})"
    if clean_name and clean_num:
        return clean_num if clean_name == clean_num else f"{clean_name} ({clean_num})"
    if clean_num and clean_ip:
        return f"{clean_num} ({clean_ip})"
    return clean_name or clean_num or clean_ip or fallback


def parse_sip_invite_originator(
    pkt: SIPPacket,
    addr: tuple[str, int],
    *,
    panel_ip: Optional[str] = None,
    resolved_name_fn: Optional[Any] = None,
) -> dict[str, Optional[str]]:
    """Extract structured originator metadata from an incoming SIP INVITE packet."""
    remote_ip = addr[0] if addr else ""
    from_disp, from_user, from_host, from_uri = _extract_sip_uri_parts(pkt.get_header("From"))
    contact_disp, contact_user, contact_host, _ = _extract_sip_uri_parts(pkt.get_header("Contact"))
    pai_disp, pai_user, pai_host, _ = _extract_sip_uri_parts(
        pkt.get_header("P-Asserted-Identity") or pkt.get_header("Remote-Party-ID")
    )
    sdp_ip = _extract_sdp_ip(pkt.body)
    hik_sdp = _extract_sdp_hikvision_attrs(pkt.body)
    vias = pkt.get_all_headers("Via")
    bottom_via_ip = _extract_via_ip(vias[-1]) if vias else None
    user_agent = pkt.get_header("User-Agent") or None

    # Prefer SDP c=IN IP4 first (real doorstation media IP even when relayed by indoor panel),
    # then any header IP distinct from the relaying panel_ip.
    ip_candidates = [sdp_ip, from_host, contact_host, pai_host, bottom_via_ip, remote_ip]
    originator_ip: Optional[str] = None
    if panel_ip:
        for cand in ip_candidates:
            if _is_usable_ip(cand) and cand != panel_ip:
                originator_ip = cand
                break
    if originator_ip is None:
        for cand in ip_candidates:
            if _is_usable_ip(cand):
                originator_ip = cand
                break
    if originator_ip is None:
        originator_ip = from_host or contact_host or remote_ip or None

    originator_number = from_user or pai_user or contact_user or None

    sip_display = from_disp or pai_disp or contact_disp or None
    if sip_display and sip_display.lower() in ("anonymous", "unknown"):
        sip_display = None

    resolved_name: Optional[str] = None
    if resolved_name_fn is not None and originator_ip:
        try:
            resolved_name = resolved_name_fn(originator_ip)
        except Exception:
            resolved_name = None

    # Match on originator_ip (SDP c=) to HA device name first; fall back to SIP From display name
    if resolved_name:
        originator_name = resolved_name
    elif sip_display and sip_display not in (originator_number, originator_ip):
        originator_name = sip_display
    else:
        originator_name = sip_display

    originator = _format_originator(
        originator_name,
        originator_number,
        originator_ip,
        fallback=extract_caller_label(pkt.get_header("From")),
    )
    out: dict[str, Any] = {
        "originator": originator,
        "originator_name": originator_name,
        "originator_number": originator_number,
        "originator_ip": originator_ip,
        "originator_uri": from_uri,
        "remote_ip": remote_ip or None,
        "sdp_ip": sdp_ip,
        "user_agent": user_agent,
        "caller": originator,
    }
    out.update(hik_sdp)
    return out


@dataclass
class _ActiveSIPCall:
    """Tracks an active incoming SIP call dialog."""

    call_id: str
    remote_addr: tuple[str, int]
    from_header: str
    to_header: str
    via_headers: list[str]
    record_routes: list[str]
    invite_cseq: str
    remote_contact: str
    caller: str
    local_tag: str
    originator: str = ""
    originator_name: Optional[str] = None
    originator_number: Optional[str] = None
    originator_ip: Optional[str] = None
    originator_uri: Optional[str] = None
    remote_ip: str = ""
    remote_rtp_ip: Optional[str] = None
    remote_rtp_port: Optional[int] = None
    user_agent: Optional[str] = None
    state: str = "ringing"  # ringing | answered
    out_cseq: int = 1
    remote_sdp: str = ""
    started_at: datetime.datetime = field(
        default_factory=lambda: datetime.datetime.now(datetime.timezone.utc)
    )
    started_mono: float = field(default_factory=time.monotonic)
    answered_at: Optional[datetime.datetime] = None
    answered_mono: Optional[float] = None
    ack_event: asyncio.Event = field(default_factory=asyncio.Event)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_summary(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "state": self.state,
            "originator": self.originator or self.caller,
            "originator_name": self.originator_name,
            "originator_number": self.originator_number,
            "originator_ip": self.originator_ip,
            "start_time": self.started_at.isoformat(timespec="seconds"),
        }


def _fill_via_rport(via: str, port: int) -> str:
    """Populate RFC 3581 ;rport=<src_port> parameter on an echoed Via header."""
    if not via:
        return via
    return re.sub(r"(?i);\s*rport(?![=\w])", f";rport={port}", via, count=1)


def _build_sip_message_response_body(
    req_body: str,
    *,
    serial_number: str,
    local_ip: str,
    reg_number: str,
) -> Optional[str]:
    """Build Hikvision <sipMsg> Success XML body for incoming /SIP/Control/* MESSAGE requests."""
    if not req_body or "<sipMsg" not in req_body:
        return None
    uri_m = re.search(r"<uri>\s*([^<\s]+)\s*</uri>", req_body)
    if not uri_m:
        return None
    uri = uri_m.group(1).strip()
    if not uri.startswith("/SIP/Control/"):
        return None
    msg_id_m = re.search(r"<msgId>\s*([^<\s]+)\s*</msgId>", req_body)
    msg_id = msg_id_m.group(1).strip() if msg_id_m else "00000000"
    resp_uri = "/SIP/Response/" + uri[len("/SIP/Control/"):]
    return (
        "<sipMsg>\r\n"
        "<header>\r\n"
        "<version>V2.0.0</version>\r\n"
        f"<msgId>{msg_id}</msgId>\r\n"
        "<encrypt>false</encrypt>\r\n"
        f"<uri>{resp_uri}</uri>\r\n"
        "<from>\r\n"
        f"<deviceSN>{serial_number}</deviceSN>\r\n"
        f"<ipAddr>{local_ip}</ipAddr>\r\n"
        f"<phoneNo>{reg_number}</phoneNo>\r\n"
        "</from>\r\n"
        "</header>\r\n"
        "<body><Result>Success</Result>\r\n"
        "<errorCode>1</errorCode>\r\n"
        "<errorMsg>success</errorMsg>\r\n"
        "</body>\r\n"
        "</sipMsg>\r\n"
    )


def _build_reg_xml_body(
    *,
    serial_number: str,
    mac_address: str,
    display_name: str,
    reg_number: str,
    is_outdoor_station: bool,
) -> str:
    """Build Hikvision <regXML> body (uses <floorNum> for outdoor stations, <regDevName> for extensions)."""
    if is_outdoor_station:
        _, _, _, floor_num, _ = parse_outdoor_reg_number(reg_number)
        return (
            "<regXML>\r\n"
            "<version>V2.0.0</version>\r\n"
            f"<floorNum>{floor_num}</floorNum>\r\n"
            f"<regDevSerial>{serial_number}</regDevSerial>\r\n"
            f"<regDevMacAddr>{mac_address}</regDevMacAddr>\r\n"
            "</regXML>"
        )
    safe_name = re.sub(r"[<>&\"']", "", display_name)[:24] or "HomeAssistant"
    return (
        "<regXML>\r\n"
        "<version>V2.0.0</version>\r\n"
        f"<regDevName>{safe_name}</regDevName>\r\n"
        f"<regDevSerial>{serial_number}</regDevSerial>\r\n"
        f"<regDevMacAddr>{mac_address}</regDevMacAddr>\r\n"
        "</regXML>"
    )


class _SIPDatagramProtocol(asyncio.DatagramProtocol):
    """Asyncio UDP datagram protocol bridging packets to IndoorExtensionManager."""

    def __init__(self, manager: IndoorExtensionManager) -> None:
        self._manager = manager
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._manager._on_sip_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("SIP UDP socket error: %s", exc)


class _SIPProbeProtocol(asyncio.DatagramProtocol):
    """Short-lived UDP protocol for validating SIP REGISTER credentials in config flow."""

    def __init__(
        self,
        host: str,
        server_port: int,
        reg_number: str,
        serial_number: str,
        password: str,
        display_name: str,
        local_ip: str,
        mac_address: str,
        result_future: asyncio.Future[tuple[bool, str]],
        is_outdoor_station: bool = False,
    ) -> None:
        self._host = host
        self._server_port = server_port
        self._reg_number = reg_number
        self._serial_number = serial_number
        self._password = password
        self._display_name = re.sub(r"[<>&\"']", "", display_name)[:24] or "HomeAssistant"
        self._local_ip = local_ip
        self._mac_address = mac_address
        self._is_outdoor_station = is_outdoor_station
        self._future = result_future
        self.transport: Optional[asyncio.DatagramTransport] = None
        self._local_port = 0
        self._call_id = "".join(random.choice("0123456789") for _ in range(10))
        self._from_tag = "".join(random.choice("0123456789abcdef") for _ in range(8))
        self._cseq = 1
        self._unregistering = False
        self._auth_sent = False

    def _build_reg(self, expires: int, auth_header: Optional[str] = None) -> bytes:
        branch = f"z9hG4bK{random.randint(100000, 999999)}"
        pkt = SIPPacket(start_line=f"REGISTER sip:{self._host}:{self._server_port} SIP/2.0")
        pkt.set_header(
            "Via", f"SIP/2.0/UDP {self._local_ip}:{self._local_port};rport;branch={branch}"
        )
        pkt.set_header("Max-Forwards", "70")
        pkt.set_header(
            "Contact", f"<sip:{self._reg_number}@{self._local_ip}:{self._local_port}>"
        )
        pkt.set_header("To", f'""<sip:{self._reg_number}@{self._host}:{self._server_port}>')
        pkt.set_header(
            "From",
            f'"{self._display_name}"<sip:{self._reg_number}@{self._host}:{self._server_port}>;tag={self._from_tag}',
        )
        pkt.set_header("Call-ID", self._call_id)
        pkt.set_header("CSeq", f"{self._cseq} REGISTER")
        pkt.set_header("Expires", str(expires))
        pkt.set_header(
            "Allow", "NOTIFY, INVITE, ACK, CANCEL, BYE, REFER, INFO, OPTIONS, MESSAGE"
        )
        pkt.set_header("Content-Type", "text/xml")
        pkt.set_header("User-Agent", SIP_USER_AGENT)
        if auth_header:
            pkt.set_header("Authorization", auth_header)
        pkt.body = _build_reg_xml_body(
            serial_number=self._serial_number,
            mac_address=self._mac_address,
            display_name=self._display_name,
            reg_number=self._reg_number,
            is_outdoor_station=self._is_outdoor_station,
        )
        return pkt.to_bytes()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]
        sockname = transport.get_extra_info("sockname")
        self._local_port = int(sockname[1]) if sockname else 0
        self.transport.sendto(self._build_reg(expires=60), (self._host, self._server_port))

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._future.done():
            return
        pkt = SIPPacket.parse(data)
        if not pkt.is_response:
            return
        if pkt.get_header("Call-ID") != self._call_id:
            return
        code = pkt.status_code
        if code == 401 and self.transport is not None:
            if self._auth_sent:
                self._future.set_result((False, "invalid_auth"))
                return
            www_auth = pkt.get_header("WWW-Authenticate")
            if not www_auth:
                self._future.set_result((False, "cannot_connect"))
                return
            try:
                uri = f"sip:{self._reg_number}@{self._host}:{self._server_port}"
                auth_val = build_digest_auth(
                    www_auth, "REGISTER", self._reg_number, self._password, uri
                )
                self._auth_sent = True
                self._cseq += 1
                self.transport.sendto(
                    self._build_reg(expires=0 if self._unregistering else 60, auth_header=auth_val),
                    addr,
                )
            except Exception:
                self._future.set_result((False, "cannot_connect"))
        elif code == 200:
            if not self._unregistering and self.transport is not None:
                # Immediately send best-effort Expires: 0 so probe leaves no stale registration
                self._unregistering = True
                self._auth_sent = False
                self._cseq += 1
                try:
                    self.transport.sendto(self._build_reg(expires=0), addr)
                except Exception:
                    pass
            self._future.set_result((True, "ok"))
        elif code in (403, 404):
            self._future.set_result((False, "invalid_auth"))
        elif code is not None and code >= 400:
            self._future.set_result((False, "cannot_connect"))


async def async_test_sip_registration(
    loop: asyncio.AbstractEventLoop,
    host: str,
    server_port: int,
    reg_number: str,
    serial_number: str,
    password: str,
    display_name: str = "HomeAssistant",
    timeout: float = 5.0,
    is_outdoor_station: bool = False,
) -> tuple[bool, str]:
    """Validate SIP extension credentials against a primary indoor panel or outdoor station."""
    try:
        local_ip = await loop.run_in_executor(None, detect_local_ip, host, server_port)
    except OSError:
        return False, "cannot_connect"

    _, mac, _ = derive_extension_identity(f"{host}:{reg_number}")
    fut: asyncio.Future[tuple[bool, str]] = loop.create_future()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _SIPProbeProtocol(
            host=host,
            server_port=server_port,
            reg_number=reg_number,
            serial_number=serial_number,
            password=password,
            display_name=display_name,
            local_ip=local_ip,
            mac_address=mac,
            result_future=fut,
            is_outdoor_station=is_outdoor_station,
        ),
        local_addr=("0.0.0.0", 0),
    )
    try:
        return await asyncio.wait_for(fut, timeout=timeout)
    except TimeoutError:
        return False, "cannot_connect"
    finally:
        transport.close()


class IndoorExtensionManager:
    """Manages virtual indoor extension provisioning (ISAPI) and SIP signaling."""

    def __init__(
        self,
        hub: DoorbellHub,
        reregister_interval_minutes: int = 5,
        *,
        standalone: bool = False,
        target_mode: str = "indoor_extension",
        sip_server_port: int = SIP_SERVER_PORT,
        reg_number: Optional[str] = None,
        serial_number: Optional[str] = None,
        sip_password: Optional[str] = None,
        http_auto_provision: bool = False,
        http_port: int = 80,
        http_username: str = "admin",
        http_password: str = "",
    ) -> None:
        self._hub = hub
        self._standalone = standalone
        self._target_mode = target_mode  # "indoor_extension" | "outdoor_station"
        self._sip_server_port = int(sip_server_port)
        self._http_auto_provision = bool(http_auto_provision and target_mode == "outdoor_station")
        self._http_port = int(http_port)
        self._http_username = http_username
        self._http_password = http_password
        self._reregister_minutes = max(1, min(60, int(reregister_interval_minutes)))
        self.reregister_interval: int = self._reregister_minutes * 60
        self.expires_seconds: int = max(self.reregister_interval * 2, 600)

        derived_serial, derived_mac, derived_password = derive_extension_identity(hub.entry_id)
        self.serial_number: str = (serial_number or derived_serial).strip()
        self._mac_address: str = derived_mac
        self._sip_password: str = sip_password if sip_password else derived_password
        self.supported: bool = standalone
        self.channel: Optional[int] = None
        self.reg_number: str = (reg_number or "").strip()
        self._preferred_reg_number: str = self.reg_number
        self.local_ip: str = ""
        self.sip_port: int = 0
        self.connected: bool = False
        self.registration_status: str = "initializing"
        self.call_state: str = "idle"
        self.call_attributes: dict[str, Any] = {}
        self.last_call_result: Optional[str] = None
        self.last_call_attributes: dict[str, Any] = {}
        self.last_registered: Optional[str] = None
        self.last_error: Optional[str] = None
        self.panel_register_status: Optional[str] = None

        self._provisioned: bool = False
        self._stopping: bool = False
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._protocol: Optional[_SIPDatagramProtocol] = None
        self._reregister_task: Optional[asyncio.Task] = None
        self._ring_reset_tasks: dict[str, asyncio.Task] = {}
        self._pending_reg_future: Optional[asyncio.Future[bool]] = None
        self._reg_call_id: str = ""
        self._reg_cseq: int = 0
        self._reg_from_tag: str = ""
        self._reg_auth_sent: bool = False
        self._calls: dict[str, _ActiveSIPCall] = {}
        self.media_bridge: Optional[SipMediaBridge] = None
        self._had_successful_reg: bool = False
        self._last_error_logged: Optional[str] = None

    @property
    def active_remote_sdp(self) -> str:
        call = self._active_call
        return call.remote_sdp if call is not None else ""

    @property
    def active_rtp_audio_dest(self) -> Optional[tuple[str, int]]:
        call = self._active_call
        if call is None:
            return None
        ip = call.remote_rtp_ip or call.remote_ip
        port = call.remote_rtp_port
        if ip and port:
            return (ip, port)
        return None

    async def async_ensure_media_bridge(self) -> SipMediaBridge:
        """Start (or reuse) the local SIP RTP <-> loopback RTSP bridge."""
        created = self.media_bridge is None
        if created:
            self.media_bridge = SipMediaBridge(self)
        assert self.media_bridge is not None
        await self.media_bridge.async_start()
        if created and self.has_active_call:
            self.media_bridge.on_call_started(self.active_remote_sdp)
        return self.media_bridge

    @property
    def _active_call(self) -> Optional[_ActiveSIPCall]:
        """Primary active call: prefers answered call, otherwise latest ringing call."""
        for call in self._calls.values():
            if call.state == "answered":
                return call
        if self._calls:
            return list(self._calls.values())[-1]
        return None

    @property
    def has_active_call(self) -> bool:
        return bool(self._calls)

    def _resolve_call(
        self,
        call_id: Optional[str] = None,
        *,
        require_state: Optional[str] = None,
    ) -> Optional[_ActiveSIPCall]:
        if call_id is not None:
            call = self._calls.get(call_id)
            if call is None:
                return None
            if require_state and call.state != require_state:
                return None
            return call
        if require_state:
            for call in reversed(list(self._calls.values())):
                if call.state == require_state:
                    return call
            return None
        return self._active_call

    def _active_calls_summary(self) -> list[dict[str, Any]]:
        return [call.to_summary() for call in self._calls.values()]

    def _build_call_attrs(self, call: _ActiveSIPCall, last_event: str) -> dict[str, Any]:
        active_list = self._active_calls_summary()
        attrs: dict[str, Any] = {
            "originator": call.originator or call.caller,
            "originator_name": call.originator_name,
            "originator_number": call.originator_number,
            "originator_ip": call.originator_ip,
            "originator_uri": call.originator_uri,
            "caller": call.originator or call.caller,
            "remote_ip": call.remote_ip or None,
            "call_id": call.call_id,
            "channel": self.channel,
            "start_time": call.started_at.isoformat(timespec="seconds"),
            "last_event": last_event,
            "active_call_count": len(active_list),
            "active_calls": active_list,
        }
        if call.answered_at is not None:
            attrs["answered_time"] = call.answered_at.isoformat(timespec="seconds")
        if self.last_call_result is not None:
            attrs["last_call_result"] = self.last_call_result
            if "start_time" in self.last_call_attributes:
                attrs["last_call_start"] = self.last_call_attributes["start_time"]
            if "end_time" in self.last_call_attributes:
                attrs["last_call_end"] = self.last_call_attributes["end_time"]
            if "duration" in self.last_call_attributes:
                attrs["last_call_duration"] = self.last_call_attributes["duration"]
            if "talk_duration" in self.last_call_attributes:
                attrs["last_call_talk_duration"] = self.last_call_attributes["talk_duration"]
            if "originator" in self.last_call_attributes:
                attrs["last_call_originator"] = self.last_call_attributes["originator"]
        if call.user_agent:
            attrs["originator_user_agent"] = call.user_agent
        for extra_key in ("door_floor", "door_type", "lock_num"):
            if extra_key in call.extra:
                attrs[extra_key] = call.extra[extra_key]
        return attrs

    def _record_call_result(
        self, ended: _ActiveSIPCall, event_name: str
    ) -> tuple[str, dict[str, Any]]:
        """Classify a completed SIP call as answered / rejected / missed with timing details."""
        ended_at = datetime.datetime.now(datetime.timezone.utc)
        now_mono = time.monotonic()
        duration = round(max(0.0, now_mono - ended.started_mono), 1)
        if ended.answered_mono is not None:
            result = "answered"
            talk_duration = round(max(0.0, now_mono - ended.answered_mono), 1)
        elif event_name in ("rejected", "hangup"):
            result = "rejected"
            talk_duration = 0.0
        else:
            result = "missed"
            talk_duration = 0.0

        summary: dict[str, Any] = {
            "start_time": ended.started_at.isoformat(timespec="seconds"),
            "end_time": ended_at.isoformat(timespec="seconds"),
            "duration": duration,
            "talk_duration": talk_duration,
            "originator": ended.originator or ended.caller,
            "originator_name": ended.originator_name,
            "originator_number": ended.originator_number,
            "originator_ip": ended.originator_ip,
            "call_id": ended.call_id,
            "last_event": event_name,
        }
        if ended.answered_at is not None:
            summary["answered_time"] = ended.answered_at.isoformat(timespec="seconds")

        self.last_call_result = result
        self.last_call_attributes = summary
        return result, summary

    def _cancel_ring_reset(self, call_id: str) -> None:
        task = self._ring_reset_tasks.pop(call_id, None)
        if task and not task.done():
            task.cancel()

    @property
    def _can_provision(self) -> bool:
        return (not self._standalone) or self._http_auto_provision

    async def _async_call_isapi(self, method: str, url: str, body: str = "") -> str:
        """Call ISAPI either over HTTP port 80 (standalone outdoor HTTP mode) or via SDK hub."""
        if self._http_auto_provision:
            return await self._hub.hass.async_add_executor_job(
                _sync_http_isapi,
                self._hub.config.ip,
                self._http_port,
                self._http_username,
                self._http_password,
                method,
                url,
                body,
            )
        return await self._hub.async_isapi(method, url, body)

    @property
    def status_attributes(self) -> dict[str, Any]:
        """Diagnostic attributes for registration/connectivity sensors (never exposes password)."""
        if self._standalone:
            if self._http_auto_provision:
                mode = "standalone_http_isapi_sip_station"
            elif self._target_mode == "outdoor_station":
                mode = "standalone_virtual_indoor_station"
            else:
                mode = "standalone_sip_extension"
        else:
            mode = (
                "outdoor_isapi_sip_station"
                if self._target_mode == "outdoor_station"
                else "indoor_isapi_sip_extension"
            )
        attrs: dict[str, Any] = {
            "mode": mode,
            "registration_status": self.registration_status,
            "channel": self.channel,
            "reg_number": self.reg_number or None,
            "serial_number": self.serial_number,
            "local_ip": self.local_ip or None,
            "sip_port": self.sip_port or None,
            "panel_ip": self._hub.config.ip,
            "panel_sip_port": self._sip_server_port,
            "reregister_interval_minutes": self._reregister_minutes,
            "expires_seconds": self.expires_seconds,
            "last_registered": self.last_registered,
            "panel_register_status": self.panel_register_status,
        }
        if self.last_error:
            attrs["last_error"] = self.last_error
        return attrs

    def _notify(self) -> None:
        self._hub.notify_entities()

    def _set_reg_state(
        self,
        status: str,
        connected: bool,
        *,
        error: Optional[str] = None,
    ) -> None:
        prev_status = self.registration_status
        prev_connected = self.connected
        self.registration_status = status
        self.connected = connected
        self.last_error = error
        if connected:
            self.last_registered = datetime.datetime.now(datetime.timezone.utc).isoformat(
                timespec="seconds"
            )
            self._last_error_logged = None
        if prev_status != status or prev_connected != connected or error:
            self._notify()

    def _set_call_state(self, state: str, attrs: Optional[dict[str, Any]] = None) -> None:
        prev = self.call_state
        self.call_state = state
        if attrs is not None:
            self.call_attributes = attrs
        if prev != state or attrs is not None:
            _LOGGER.info(
                "Virtual indoor extension call state for %s: %s -> %s",
                self._hub.config.name,
                prev,
                state,
            )
            self._notify()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_start(self) -> None:
        """Start SIP virtual indoor extension (standalone SIP or ISAPI-provisioned)."""
        self._stopping = False
        try:
            if self._standalone and not self._http_auto_provision:
                self.supported = True
                self.local_ip = await self._hub.hass.async_add_executor_job(
                    detect_local_ip, self._hub.config.ip, self._sip_server_port
                )
                await self._async_bind_sip_socket()
                self._reregister_task = self._hub.hass.async_create_background_task(
                    self._reregister_loop(),
                    name=f"hikvision_indoor_ext_{self._hub.entry_id}",
                )
                return

            if self._target_mode == "outdoor_station":
                self.supported = True
                await self._async_provision_outdoor_channel()
                await self._async_bind_sip_socket()
                self._reregister_task = self._hub.hass.async_create_background_task(
                    self._reregister_loop(),
                    name=f"hikvision_indoor_ext_{self._hub.entry_id}",
                )
                return

            # 1. Verify this is a primary indoor station (not an indoor extension)
            try:
                dev_id_xml = await self._hub.async_isapi("GET", "/ISAPI/VideoIntercom/deviceId")
                root = ET.fromstring(dev_id_xml)
                unit_type = (root.findtext("{*}unitType") or "").strip()
                if unit_type.lower() == "indoorextension":
                    msg = (
                        "Virtual indoor extension requires a primary indoor station "
                        "(this device is configured as an indoorExtension)"
                    )
                    _LOGGER.warning("%s: %s", self._hub.config.name, msg)
                    self._set_reg_state("unsupported", False, error=msg)
                    self._hub.log_extension_activity("warning", msg)
                    return
            except Exception as err:
                _LOGGER.debug("Could not read deviceId on %s: %s", self._hub.config.name, err)

            # 2. Verify <IOTCap> and determine max extension channels
            caps_xml = await self._hub.async_isapi("GET", "/ISAPI/System/capabilities")
            supported, max_channels = parse_max_iot_channels(caps_xml)
            if not supported:
                msg = "Indoor station does not advertise IOT channel extension support"
                _LOGGER.warning("%s: %s", self._hub.config.name, msg)
                self._set_reg_state("unsupported", False, error=msg)
                self._hub.log_extension_activity("warning", msg)
                return

            self.supported = True
            self._max_channels = max_channels

            # 3. Provision channel on the indoor panel
            await self._async_provision_channel()

            # 4. Bind UDP SIP socket
            await self._async_bind_sip_socket()

            # 5. Start background registration & renewal loop
            self._reregister_task = self._hub.hass.async_create_background_task(
                self._reregister_loop(),
                name=f"hikvision_indoor_ext_{self._hub.entry_id}",
            )
        except Exception as err:
            msg = f"Failed to initialize virtual indoor extension: {err}"
            _LOGGER.error("%s: %s", self._hub.config.name, msg)
            self._set_reg_state("error", False, error=str(err))
            self._hub.log_extension_activity("error", msg)

    async def _async_provision_channel(self) -> None:
        """Provision or refresh our virtual extension slot on the primary indoor station."""
        raw_channels = await self._hub.async_isapi(
            "GET", "/ISAPI/System/IOT/channels?format=json"
        )
        existing = parse_iot_channels(raw_channels)
        max_channels = getattr(self, "_max_channels", DEFAULT_MAX_IOT_CHANNELS)
        channel, reused = select_extension_channel(existing, max_channels, self.serial_number)
        reg_number = build_reg_number(channel, existing)
        local_ip = await self._hub.hass.async_add_executor_job(
            detect_local_ip, self._hub.config.ip, SIP_SERVER_PORT
        )
        gateway_ip = infer_gateway_ip(self._hub.config.ip, existing)

        if reused:
            _LOGGER.debug(
                "Refreshing existing virtual indoor extension on %s channel %d (%s)",
                self._hub.config.name,
                channel,
                self.serial_number,
            )
            try:
                await self._hub.async_isapi(
                    "DELETE", f"/ISAPI/System/IOT/channels/{channel}?format=json"
                )
            except Exception as err:
                _LOGGER.debug(
                    "Could not delete existing channel %d before re-provisioning: %s",
                    channel,
                    err,
                )

        payload = json.dumps(
            {
                "IOTChannel": {
                    "channel": channel,
                    "IOTProtocolType": "HIKVISION",
                    "addressingFormatType": "ipaddress",
                    "ipAddress": local_ip,
                    "protocol": "tcp",
                    "portNo": 8000,
                    "userName": "admin",
                    "password": self._sip_password,
                    "passWord": self._sip_password,
                    "regPassword": self._sip_password,
                    "deviceChannel": 1,
                    "inductiveDeviceType": "inductiveType1",
                    "subnetMask": "255.255.255.0",
                    "DefaultGateway": {"ipAddress": gateway_ip},
                    "regNumber": reg_number,
                    "unitType": "indoor",
                    "serialNumber": self.serial_number,
                }
            }
        )
        await self._hub.async_isapi(
            "POST", "/ISAPI/System/IOT/channels?format=json", payload
        )

        self.channel = channel
        self.reg_number = reg_number
        self.local_ip = local_ip
        self._provisioned = True
        _LOGGER.info(
            "Provisioned virtual indoor extension on %s: channel=%d regNumber=%s serial=%s ip=%s",
            self._hub.config.name,
            channel,
            reg_number,
            self.serial_number,
            local_ip,
        )
        self._hub.log_extension_activity(
            "info",
            f"ISAPI channel {channel} created for virtual indoor extension "
            f"(SIP {reg_number}, serial {self.serial_number})",
            icon="mdi:phone-plus",
        )
        self._notify()

    async def _async_provision_outdoor_channel(self) -> None:
        """Provision or refresh a virtual primary indoor station on an outdoor station."""
        search_body = json.dumps(
            {
                "SearchTaskCond": {
                    "searchID": "1",
                    "maxResults": 20,
                    "searchResultPosition": 0,
                    "unitType": "",
                    "filterType": "all",
                }
            }
        )
        raw_channels = await self._async_call_isapi(
            "POST", "/ISAPI/System/IOT/channels/status/searchTask?format=json", search_body
        )
        existing = parse_outdoor_iot_channels(raw_channels)
        period, building, unit, pref_floor, pref_room = parse_outdoor_reg_number(
            self._preferred_reg_number
        )
        floor_number, room_number, reused_channel = select_outdoor_room(
            existing,
            self.serial_number,
            preferred_floor=pref_floor,
            preferred_room=pref_room,
        )
        local_ip = await self._hub.hass.async_add_executor_job(
            detect_local_ip, self._hub.config.ip, self._sip_server_port
        )
        gateway_ip = infer_gateway_ip(self._hub.config.ip, existing)

        if reused_channel is not None:
            _LOGGER.debug(
                "Refreshing existing virtual indoor station on %s channel %d (%s)",
                self._hub.config.name,
                reused_channel,
                self.serial_number,
            )
            try:
                await self._async_call_isapi(
                    "DELETE", f"/ISAPI/System/IOT/channels/{reused_channel}?format=json"
                )
            except Exception as err:
                _LOGGER.debug(
                    "Could not delete existing outdoor channel %d before re-provisioning: %s",
                    reused_channel,
                    err,
                )

        payload = json.dumps(
            {
                "IOTChannel": {
                    "IOTProtocolType": "HIKVISION",
                    "userName": "admin",
                    "password": self._sip_password,
                    "regPassword": self._sip_password,
                    "ipAddress": local_ip,
                    "portNo": 8000,
                    "periodNumber": period,
                    "buildingNumber": building,
                    "unitNumber": unit,
                    "floorNumber": floor_number,
                    "roomNumber": room_number,
                    "unitType": "indoor",
                    "industryType": "",
                    "serialNumber": self.serial_number,
                    "subnetMask": "255.255.255.0",
                    "defaultGateway": {"ipAddress": gateway_ip},
                    "addressingFormatType": "ipaddress",
                    "priority": 1,
                    "transportType": "",
                    "callForwardingEnabled": False,
                    "callForwardingType": "unconditional",
                    "callTerminalNumber": "",
                    "alarmEnabled": False,
                    "customCommunicationName": "",
                }
            }
        )
        raw_post = await self._async_call_isapi(
            "POST", "/ISAPI/System/IOT/channels?format=json", payload
        )
        channel: Optional[int] = None
        try:
            post_data = json.loads(raw_post.split("\x00", 1)[0].strip())
            ch_val = (post_data.get("ChannelInfo") or {}).get("channel")
            if ch_val is not None:
                channel = int(ch_val)
        except (ValueError, TypeError):
            pass

        if channel is None:
            raw_after = await self._async_call_isapi(
                "POST", "/ISAPI/System/IOT/channels/status/searchTask?format=json", search_body
            )
            for item in parse_outdoor_iot_channels(raw_after):
                dev_info = item.get("DeviceInfo") or {}
                if str(dev_info.get("serialNumber") or "").upper() == self.serial_number.upper():
                    channel = int(item["channel"])
                    break

        reg_number = build_outdoor_reg_number(period, building, unit, floor_number, room_number)
        self.channel = channel
        self.reg_number = reg_number
        self.local_ip = local_ip
        self._provisioned = True
        _LOGGER.info(
            "Provisioned virtual indoor station on outdoor %s: channel=%s floor=%d room=%d regNumber=%s serial=%s ip=%s",
            self._hub.config.name,
            channel,
            floor_number,
            room_number,
            reg_number,
            self.serial_number,
            local_ip,
        )
        self._hub.log_extension_activity(
            "info",
            f"ISAPI channel {channel} created for virtual indoor station "
            f"(SIP {reg_number}, floor {floor_number}, room {room_number}, serial {self.serial_number})",
            icon="mdi:phone-plus",
        )
        self._notify()

    async def _async_provision_current_target(self) -> None:
        if self._target_mode == "outdoor_station":
            await self._async_provision_outdoor_channel()
        else:
            await self._async_provision_channel()

    async def _async_bind_sip_socket(self) -> None:
        if self._transport is not None and not self._transport.is_closing():
            return
        loop = self._hub.hass.loop
        try:
            transport, protocol = await loop.create_datagram_endpoint(
                lambda: _SIPDatagramProtocol(self),
                local_addr=("0.0.0.0", LOCAL_SIP_PORT),
            )
        except OSError as err:
            raise RuntimeError(
                f"Unable to bind UDP port {LOCAL_SIP_PORT} for SIP listener "
                f"(port already in use by another SIP server such as Asterisk?): {err}"
            ) from err
        self._transport = transport  # type: ignore[assignment]
        self._protocol = protocol  # type: ignore[assignment]
        sockname = transport.get_extra_info("sockname")
        self.sip_port = int(sockname[1]) if sockname else LOCAL_SIP_PORT
        _LOGGER.info(
            "Virtual indoor extension SIP listener bound on UDP port %d for %s",
            self.sip_port,
            self._hub.config.name,
        )

    async def _reregister_loop(self) -> None:
        retry_delay = 15
        auth_fail_count = 0
        while not self._stopping:
            ok = await self._async_perform_register(expires=self.expires_seconds)
            if ok:
                retry_delay = 15
                auth_fail_count = 0
                if not self._standalone:
                    await self._async_refresh_panel_status()
                wait_seconds = self.reregister_interval
            elif self.registration_status == "auth_failed":
                auth_fail_count += 1
                if self._can_provision and self.supported and auth_fail_count == 1:
                    # Panel may have rebooted or dropped channel; re-provision once promptly
                    try:
                        await self._async_provision_current_target()
                    except Exception as err:
                        _LOGGER.debug("Channel re-provision retry failed: %s", err)
                    wait_seconds = 15
                else:
                    # Back off to 2-5 minutes on repeated auth failures to avoid station lockout
                    wait_seconds = min(120 * auth_fail_count, 300)
            else:
                auth_fail_count = 0
                wait_seconds = retry_delay
                retry_delay = min(retry_delay * 2, 60)
            try:
                await asyncio.sleep(wait_seconds)
            except asyncio.CancelledError:
                return

    async def _async_refresh_panel_status(self) -> None:
        if self.channel is None or self._target_mode == "outdoor_station":
            return
        try:
            raw = await self._hub.async_isapi(
                "GET", f"/ISAPI/System/IOT/channels/{self.channel}/status?format=json"
            )
            data = json.loads(raw.split("\x00", 1)[0].strip())
            status = (data.get("IOTChannelStatus") or {}).get("registerStatus")
            if status:
                self.panel_register_status = str(status)
                self._notify()
        except Exception as err:
            _LOGGER.debug("Panel IOT status refresh failed: %s", err)

    async def async_reregister(self) -> None:
        """Manually trigger re-registration (invoked by HA button)."""
        if not self.supported:
            raise HomeAssistantError(
                f"Virtual indoor extension is not supported on {self._hub.config.name}"
            )
        if self._can_provision and not self._provisioned:
            await self._async_provision_current_target()
        if self._standalone and not self.local_ip:
            self.local_ip = await self._hub.hass.async_add_executor_job(
                detect_local_ip, self._hub.config.ip, self._sip_server_port
            )
        await self._async_bind_sip_socket()
        ok = await self._async_perform_register(expires=self.expires_seconds)
        if not ok and self._can_provision and self.registration_status == "auth_failed":
            await self._async_provision_current_target()
            ok = await self._async_perform_register(expires=self.expires_seconds)
        if not ok:
            detail = self.last_error or self.registration_status
            raise HomeAssistantError(
                f"SIP re-registration failed on {self._hub.config.name}: {detail}"
            )
        if not self._standalone:
            await self._async_refresh_panel_status()
        detail = (
            f"SIP {self.reg_number} on channel {self.channel}"
            if self.channel is not None
            else f"SIP {self.reg_number}"
        )
        self._hub.log_extension_activity(
            "info",
            f"Re-registered {detail}",
            icon="mdi:phone-check",
        )

    async def async_shutdown(self) -> None:
        """Unregister SIP, stop background tasks, and clean up IOT channel on the panel."""
        self._stopping = True
        if self._reregister_task and not self._reregister_task.done():
            self._reregister_task.cancel()
        self._reregister_task = None
        for task in list(self._ring_reset_tasks.values()):
            if task and not task.done():
                task.cancel()
        self._ring_reset_tasks.clear()
        self._calls.clear()

        if self.media_bridge is not None:
            try:
                await self.media_bridge.async_stop()
            except Exception as err:
                _LOGGER.debug("Error stopping SIP media bridge: %s", err)
            self.media_bridge = None

        if self.connected and self._transport is not None and not self._transport.is_closing():
            try:
                await asyncio.wait_for(self._async_perform_register(expires=0), timeout=3.0)
            except Exception:
                pass

        if self._transport is not None:
            try:
                self._transport.close()
            except Exception:
                pass
            self._transport = None
            self._protocol = None

        self.connected = False
        self.registration_status = "offline"

        if self._provisioned and self.channel is not None:
            ch = self.channel
            self._provisioned = False
            try:
                await asyncio.wait_for(
                    self._async_call_isapi(
                        "DELETE", f"/ISAPI/System/IOT/channels/{ch}?format=json"
                    ),
                    timeout=5.0,
                )
                _LOGGER.info(
                    "Removed virtual indoor extension channel %d from %s",
                    ch,
                    self._hub.config.name,
                )
            except Exception as err:
                _LOGGER.debug(
                    "Could not delete virtual indoor extension channel %d on shutdown: %s",
                    ch,
                    err,
                )

    # ------------------------------------------------------------------
    # SIP Registration
    # ------------------------------------------------------------------

    def _build_reg_xml(self) -> str:
        return _build_reg_xml_body(
            serial_number=self.serial_number,
            mac_address=self._mac_address,
            display_name=f"HA-{self._hub.config.name}",
            reg_number=self.reg_number,
            is_outdoor_station=self._target_mode == "outdoor_station",
        )

    def _build_register_packet(
        self,
        cseq: int,
        expires: int,
        auth_header: Optional[str] = None,
    ) -> SIPPacket:
        branch = f"z9hG4bK{random.randint(100000, 999999)}"
        domain = self._hub.config.ip
        port = self._sip_server_port
        pkt = SIPPacket(start_line=f"REGISTER sip:{domain}:{port} SIP/2.0")
        pkt.set_header("Via", f"SIP/2.0/UDP {self.local_ip}:{self.sip_port};rport;branch={branch}")
        pkt.set_header("Max-Forwards", "70")
        pkt.set_header("Contact", f"<sip:{self.reg_number}@{self.local_ip}:{self.sip_port}>")
        pkt.set_header("To", f'""<sip:{self.reg_number}@{domain}:{port}>')
        pkt.set_header(
            "From",
            f'"HomeAssistant"<sip:{self.reg_number}@{domain}:{port}>;tag={self._reg_from_tag}',
        )
        pkt.set_header("Call-ID", self._reg_call_id)
        pkt.set_header("CSeq", f"{cseq} REGISTER")
        pkt.set_header("Expires", str(expires))
        pkt.set_header("Allow", "NOTIFY, INVITE, ACK, CANCEL, BYE, REFER, INFO, OPTIONS, MESSAGE")
        pkt.set_header("Content-Type", "text/xml")
        pkt.set_header("User-Agent", SIP_USER_AGENT)
        if auth_header:
            pkt.set_header("Authorization", auth_header)
        pkt.body = self._build_reg_xml()
        return pkt

    def _send_sip(self, pkt: SIPPacket, addr: Optional[tuple[str, int]] = None) -> None:
        if self._transport is None or self._transport.is_closing():
            raise RuntimeError("SIP UDP transport is not open")
        target = addr or (self._hub.config.ip, self._sip_server_port)
        raw = pkt.to_bytes()
        _LOGGER.debug("SIP >>> %s:%d %s", target[0], target[1], pkt.start_line)
        if _LOGGER.isEnabledFor(logging.DEBUG) and pkt.body and "Authorization" not in pkt.start_line:
            _LOGGER.debug("SIP >>> body (%d bytes):\n%s", len(pkt.body), pkt.body)
        self._transport.sendto(raw, target)

    async def _async_perform_register(self, expires: int) -> bool:
        if self._transport is None or self._transport.is_closing():
            return False

        if expires > 0 and not self.connected:
            self._set_reg_state("registering", False)

        self._reg_call_id = "".join(random.choice("0123456789") for _ in range(10))
        self._reg_from_tag = "".join(random.choice("0123456789abcdef") for _ in range(8))
        self._reg_cseq = 1
        self._reg_auth_sent = False
        self._pending_expires = expires

        fut: asyncio.Future[bool] = self._hub.hass.loop.create_future()
        self._pending_reg_future = fut

        try:
            pkt = self._build_register_packet(self._reg_cseq, expires)
            self._send_sip(pkt)
            result = await asyncio.wait_for(fut, timeout=8.0)
            return result
        except TimeoutError:
            err = f"SIP REGISTER timed out waiting for {self._hub.config.ip}:{self._sip_server_port}"
            _LOGGER.warning("%s: %s", self._hub.config.name, err)
            if expires > 0:
                self._set_reg_state("offline", False, error=err)
                if self._last_error_logged != err:
                    self._last_error_logged = err
                    self._hub.fire_extension_event("registration_failed", {"reason": "timeout"})
            return False
        except Exception as err:
            if expires > 0:
                self._set_reg_state("error", False, error=str(err))
                self._hub.log_extension_activity("error", f"SIP registration error: {err}")
            return False
        finally:
            if self._pending_reg_future is fut:
                self._pending_reg_future = None

    # ------------------------------------------------------------------
    # Incoming SIP datagram dispatch
    # ------------------------------------------------------------------

    def _on_sip_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            pkt = SIPPacket.parse(data)
        except Exception as err:
            _LOGGER.debug("Ignoring malformed SIP packet from %s: %s", addr, err)
            return

        _LOGGER.debug("SIP <<< %s:%d %s", addr[0], addr[1], pkt.start_line)
        if _LOGGER.isEnabledFor(logging.DEBUG) and pkt.body:
            _LOGGER.debug("SIP <<< body (%d bytes):\n%s", len(pkt.body), pkt.body)

        if pkt.is_response:
            self._handle_sip_response(pkt, addr)
        else:
            self._handle_sip_request(pkt, addr)

    def _handle_sip_response(self, pkt: SIPPacket, addr: tuple[str, int]) -> None:
        code = pkt.status_code
        cseq_hdr = pkt.get_header("CSeq")
        cseq_parts = cseq_hdr.split(None, 1)
        cseq_method = cseq_parts[1].upper() if len(cseq_parts) == 2 else ""

        # Learn NAT-observed IP if the panel reports received=<ip>
        via = pkt.get_header("Via")
        recv_m = re.search(r"received=([0-9.]+)", via)
        if recv_m and recv_m.group(1) != self.local_ip:
            _LOGGER.debug(
                "SIP server observed IP %s (local socket %s)", recv_m.group(1), self.local_ip
            )

        if cseq_method == "REGISTER":
            if pkt.get_header("Call-ID") != self._reg_call_id:
                return
            if self._pending_reg_future is None or self._pending_reg_future.done():
                return

            if code == 401:
                if self._reg_auth_sent:
                    err = f"SIP REGISTER unauthorized ({pkt.start_line})"
                    _LOGGER.warning("%s: %s", self._hub.config.name, err)
                    self._set_reg_state("auth_failed", False, error=err)
                    if self._last_error_logged != err:
                        self._last_error_logged = err
                        self._hub.fire_extension_event(
                            "registration_failed",
                            {
                                "status_code": code,
                                "reason": pkt.start_line,
                                "reg_number": self.reg_number,
                                "target_mode": self._target_mode,
                            },
                        )
                    self._finish_reg_future(False)
                    return

                www_auth = pkt.get_header("WWW-Authenticate")
                if not www_auth:
                    self._finish_reg_future(False)
                    return
                try:
                    uri = f"sip:{self.reg_number}@{self._hub.config.ip}:{self._sip_server_port}"
                    auth_val = build_digest_auth(
                        www_auth, "REGISTER", self.reg_number, self._sip_password, uri
                    )
                    self._reg_auth_sent = True
                    self._reg_cseq += 1
                    auth_pkt = self._build_register_packet(
                        self._reg_cseq, self._pending_expires, auth_header=auth_val
                    )
                    self._send_sip(auth_pkt, addr)
                except Exception as err:
                    _LOGGER.error("Failed to compute SIP Digest auth: %s", err)
                    self._set_reg_state("error", False, error=str(err))
                    self._finish_reg_future(False)
                return

            if code == 200:
                if self._pending_expires == 0:
                    self._set_reg_state("offline", False)
                    self._hub.fire_extension_event(
                        "unregistered",
                        {
                            "channel": self.channel,
                            "reg_number": self.reg_number,
                            "target_mode": self._target_mode,
                        },
                    )
                    self._finish_reg_future(True)
                    return

                was_connected = self.connected
                self._set_reg_state("registered", True, error=None)
                if not was_connected:
                    self._had_successful_reg = True
                    self._hub.fire_extension_event(
                        "registered",
                        {
                            "channel": self.channel,
                            "reg_number": self.reg_number,
                            "panel_ip": self._hub.config.ip,
                            "target_mode": self._target_mode,
                        },
                    )
                self._finish_reg_future(True)
                return

            if code in (403, 404):
                err = f"SIP REGISTER rejected ({pkt.start_line})"
                _LOGGER.warning("%s: %s", self._hub.config.name, err)
                self._set_reg_state("auth_failed", False, error=err)
                if self._last_error_logged != err:
                    self._last_error_logged = err
                    self._hub.fire_extension_event(
                        "registration_failed",
                        {
                            "status_code": code,
                            "reason": pkt.start_line,
                            "reg_number": self.reg_number,
                            "target_mode": self._target_mode,
                        },
                    )
                self._finish_reg_future(False)
                return

            if code is not None and code >= 400:
                err = f"SIP REGISTER error ({pkt.start_line})"
                self._set_reg_state("error", False, error=err)
                self._finish_reg_future(False)

    def _finish_reg_future(self, ok: bool) -> None:
        fut = self._pending_reg_future
        if fut is not None and not fut.done():
            fut.set_result(ok)

    def _handle_sip_request(self, pkt: SIPPacket, addr: tuple[str, int]) -> None:
        method = pkt.method
        if method == "INVITE":
            self._handle_sip_invite(pkt, addr)
        elif method == "CANCEL":
            self._handle_sip_cancel(pkt, addr)
        elif method == "BYE":
            self._handle_sip_bye(pkt, addr)
        elif method in ("OPTIONS", "MESSAGE", "INFO", "NOTIFY"):
            to_hdr = pkt.get_header("To")
            if ";tag=" not in to_hdr.lower():
                tag = "".join(random.choice("0123456789abcdef") for _ in range(12))
                to_hdr = f"{to_hdr};tag={tag}"
            resp_body = ""
            resp_ct: Optional[str] = None
            if method == "MESSAGE":
                xml_resp = _build_sip_message_response_body(
                    pkt.body,
                    serial_number=self.serial_number,
                    local_ip=self.local_ip,
                    reg_number=self.reg_number,
                )
                if xml_resp:
                    resp_body = xml_resp
                    resp_ct = "text/xml"
            self._send_simple_response(
                pkt,
                addr,
                "SIP/2.0 200 OK",
                to_header=to_hdr,
                body=resp_body,
                content_type=resp_ct,
                include_contact=False,
                include_allow=True,
            )
        elif method == "ACK":
            call_id = pkt.get_header("Call-ID")
            call = self._calls.get(call_id)
            if call is not None:
                call.ack_event.set()
            _LOGGER.debug("SIP ACK received for Call-ID %s", call_id)

    def _send_simple_response(
        self,
        req: SIPPacket,
        addr: tuple[str, int],
        status_line: str,
        *,
        to_header: Optional[str] = None,
        cseq_override: Optional[str] = None,
        body: str = "",
        content_type: Optional[str] = None,
        include_contact: bool = True,
        include_allow: bool = False,
    ) -> None:
        reply = SIPPacket(start_line=status_line)
        for idx, via in enumerate(req.get_all_headers("Via")):
            reply.set_header("Via", _fill_via_rport(via, addr[1]) if idx == 0 else via)
        for rr in req.get_all_headers("Record-Route"):
            reply.set_header("Record-Route", rr)
        reply.set_header("From", req.get_header("From"))
        reply.set_header("To", to_header or req.get_header("To"))
        reply.set_header("Call-ID", req.get_header("Call-ID"))
        reply.set_header("CSeq", cseq_override or req.get_header("CSeq"))
        if include_contact:
            reply.set_header("Contact", f"<sip:{self.reg_number}@{self.local_ip}:{self.sip_port}>")
        if include_allow:
            reply.set_header(
                "Allow", "INVITE, ACK, CANCEL, BYE, OPTIONS, INFO, MESSAGE"
            )
        reply.set_header("User-Agent", SIP_USER_AGENT)
        if content_type:
            reply.set_header("Content-Type", content_type)
        reply.body = body
        self._send_sip(reply, addr)

    def _handle_sip_invite(self, pkt: SIPPacket, addr: tuple[str, int]) -> None:
        call_id = pkt.get_header("Call-ID")
        from_hdr = pkt.get_header("From")
        to_hdr = pkt.get_header("To")
        cseq = pkt.get_header("CSeq") or "1 INVITE"

        existing_call = self._calls.get(call_id)
        if existing_call is not None:
            # Retransmission of an already-tracked INVITE: preserve the original To tag (RFC 3261)
            self._send_simple_response(pkt, addr, "SIP/2.0 100 Trying", to_header=to_hdr)
            if existing_call.state == "ringing":
                self._send_simple_response(
                    pkt, addr, "SIP/2.0 180 Ringing", to_header=existing_call.to_header
                )
            return

        local_tag = "".join(random.choice("0123456789abcdef") for _ in range(8))
        if ";tag=" not in to_hdr.lower():
            to_hdr_tagged = f"{to_hdr};tag={local_tag}"
        else:
            to_hdr_tagged = to_hdr

        # Reply 100 Trying + 180 Ringing immediately
        self._send_simple_response(pkt, addr, "SIP/2.0 100 Trying", to_header=to_hdr)
        self._send_simple_response(pkt, addr, "SIP/2.0 180 Ringing", to_header=to_hdr_tagged)

        contact_m = re.search(r"<(sips?:[^>]+)>", pkt.get_header("Contact"), re.IGNORECASE)
        remote_contact = (
            contact_m.group(1)
            if contact_m
            else f"sip:{addr[0]}:{addr[1]}"
        )
        resolver = getattr(self._hub, "resolve_originator_name", None)
        orig = parse_sip_invite_originator(
            pkt,
            addr,
            panel_ip=self._hub.config.ip,
            resolved_name_fn=resolver,
        )
        originator = orig["originator"] or extract_caller_label(from_hdr)

        extra_sdp = {
            k: orig[k] for k in ("door_floor", "door_type", "lock_num") if k in orig
        }
        call = _ActiveSIPCall(
            call_id=call_id,
            remote_addr=addr,
            from_header=from_hdr,
            to_header=to_hdr_tagged,
            via_headers=pkt.get_all_headers("Via"),
            record_routes=pkt.get_all_headers("Record-Route"),
            invite_cseq=cseq,
            remote_contact=remote_contact,
            caller=originator,
            local_tag=local_tag,
            originator=originator,
            originator_name=orig["originator_name"],
            originator_number=orig["originator_number"],
            originator_ip=orig["originator_ip"],
            originator_uri=orig["originator_uri"],
            remote_ip=addr[0],
            remote_rtp_ip=orig.get("sdp_ip"),
            remote_rtp_port=_extract_sdp_audio_port(pkt.body),
            user_agent=orig["user_agent"],
            remote_sdp=pkt.body,
            extra=extra_sdp,
        )
        self._calls[call_id] = call
        if self.media_bridge is not None and len(self._calls) == 1:
            self.media_bridge.on_call_started(pkt.body)

        _LOGGER.info(
            "Incoming SIP call on %s from %s (number=%s, ip=%s, via=%s, call_id=%s)",
            self._hub.config.name,
            originator,
            call.originator_number,
            call.originator_ip,
            addr[0],
            call_id,
        )
        _LOGGER.debug(
            "Incoming SIP INVITE details for %s: From=%r Contact=%r Via=%r User-Agent=%r SDP_IP=%r",
            self._hub.config.name,
            from_hdr,
            pkt.get_header("Contact"),
            pkt.get_all_headers("Via"),
            call.user_agent,
            orig["sdp_ip"],
        )

        attrs = self._build_call_attrs(call, "ringing")
        primary = self._active_call
        if primary is call:
            self._set_call_state("ringing", attrs)
        elif primary is not None:
            # Another call is already answered; keep answered state but refresh active_calls list
            self._set_call_state(
                primary.state,
                self._build_call_attrs(primary, self.call_attributes.get("last_event", primary.state)),
            )
        self._hub.fire_extension_ring(attrs)
        self._hub.fire_extension_event("ringing", attrs, fire_bus=False)

        # Safety reset in case CANCEL is missed
        self._cancel_ring_reset(call_id)

        async def _reset_stale_ring(expected_call_id: str) -> None:
            try:
                await asyncio.sleep(RING_RESET_SECONDS)
                stale = self._calls.get(expected_call_id)
                if stale is not None and stale.state == "ringing":
                    self._calls.pop(expected_call_id, None)
                    self._ring_reset_tasks.pop(expected_call_id, None)
                    self._sync_call_state_after_removal(stale, "timeout", emit_event=True)
            except asyncio.CancelledError:
                pass

        self._ring_reset_tasks[call_id] = self._hub.hass.async_create_task(
            _reset_stale_ring(call_id)
        )

    def _handle_sip_cancel(self, pkt: SIPPacket, addr: tuple[str, int]) -> None:
        call_id = pkt.get_header("Call-ID")
        call = self._calls.get(call_id)
        to_hdr = call.to_header if call is not None else pkt.get_header("To")

        # 200 OK for CANCEL
        self._send_simple_response(pkt, addr, "SIP/2.0 200 OK", to_header=to_hdr)

        # 487 Request Terminated for the original INVITE (RFC 3261)
        if call is not None:
            resp487 = SIPPacket(start_line="SIP/2.0 487 Request Terminated")
            for idx, via in enumerate(call.via_headers):
                resp487.set_header(
                    "Via", _fill_via_rport(via, call.remote_addr[1]) if idx == 0 else via
                )
            resp487.set_header("From", call.from_header)
            resp487.set_header("To", call.to_header)
            resp487.set_header("Call-ID", call.call_id)
            resp487.set_header("CSeq", call.invite_cseq)
            resp487.set_header("User-Agent", SIP_USER_AGENT)
            self._send_sip(resp487, call.remote_addr)
            self._finish_call(call_id, "cancelled")

    def _handle_sip_bye(self, pkt: SIPPacket, addr: tuple[str, int]) -> None:
        call_id = pkt.get_header("Call-ID")
        self._send_simple_response(pkt, addr, "SIP/2.0 200 OK")
        if call_id in self._calls:
            self._finish_call(call_id, "call_ended")
        elif not self._calls and self.call_state != "idle":
            self._set_call_state("idle", {**self.call_attributes, "last_event": "call_ended"})

    def _finish_call(
        self,
        call_id: str,
        event_name: str,
        *,
        pulse_state: Optional[str] = None,
    ) -> None:
        self._cancel_ring_reset(call_id)
        ended = self._calls.pop(call_id, None)
        if ended is None:
            return
        self._sync_call_state_after_removal(
            ended, event_name, pulse_state=pulse_state, emit_event=True
        )

    def _sync_call_state_after_removal(
        self,
        ended: _ActiveSIPCall,
        event_name: str,
        *,
        pulse_state: Optional[str] = None,
        emit_event: bool = True,
    ) -> None:
        result, summary = self._record_call_result(ended, event_name)
        ended_attrs = self._build_call_attrs(ended, event_name)
        ended_attrs["call_result"] = result
        ended_attrs["end_time"] = summary["end_time"]
        ended_attrs["duration"] = summary["duration"]
        ended_attrs["talk_duration"] = summary["talk_duration"]

        remaining = self._active_call
        if remaining is None:
            if self.media_bridge is not None:
                self.media_bridge.on_call_ended()
            if pulse_state:
                self._set_call_state(pulse_state, ended_attrs)
            if emit_event:
                self._hub.fire_extension_event(event_name, ended_attrs)
            self._set_call_state("idle", ended_attrs)
            return

        # Another call is still active: fire event for the ended call and reflect the remaining call
        if emit_event:
            self._hub.fire_extension_event(event_name, ended_attrs)
        self._set_call_state(remaining.state, self._build_call_attrs(remaining, remaining.state))

    # ------------------------------------------------------------------
    # Call control actions (Answer / Reject / Hangup)
    # ------------------------------------------------------------------

    def _build_answer_sdp(self, remote_sdp: str = "", *, accept_video: bool = False) -> str:
        """Build an RFC 3264 SDP answer matching every offered m= line."""
        session_id = str(random.randint(1000000, 9999999))
        audio_port = (
            self.media_bridge.audio_port
            if self.media_bridge is not None and self.media_bridge.audio_port
            else 10000 + (self.channel or 5) * 2
        )
        video_port = (
            self.media_bridge.video_port
            if accept_video and self.media_bridge is not None and self.media_bridge.video_port
            else 0
        )
        lines = [
            "v=0",
            f"o={self.serial_number} {session_id} {session_id} IN IP4 {self.local_ip}",
            "s=Talk session",
            f"c=IN IP4 {self.local_ip}",
            "t=0 0",
        ]
        if accept_video and video_port > 0:
            lines.extend(
                [
                    "a=doorFloor:0",
                    "a=responseType:0",
                    "a=doorType:0",
                    "a=isSpecialType:2",
                    "a=isConfirm:0",
                    "a=version:V2.0.0",
                ]
            )
        offered_media = re.findall(r"(?m)^m=(\S+)\s+\d+\s+(\S+)\s+([^\r\n]+)", remote_sdp or "")
        if not offered_media:
            lines.extend(
                [
                    f"m=audio {audio_port} RTP/AVP 0 8",
                    "a=rtpmap:0 PCMU/8000",
                    "a=rtpmap:8 PCMA/8000",
                    "a=ptime:20",
                    "a=sendrecv",
                ]
            )
        else:
            for media_type, proto, fmts_raw in offered_media:
                fmts = fmts_raw.strip().split()
                first_fmt = fmts[0] if fmts else "0"
                mtype = media_type.lower()
                if mtype == "audio":
                    accepted = [f for f in ("0", "8") if f in fmts] or ["0", "8"]
                    lines.append(f"m=audio {audio_port} {proto} {' '.join(accepted)}")
                    if "0" in accepted:
                        lines.append("a=rtpmap:0 PCMU/8000")
                    if "8" in accepted:
                        lines.append("a=rtpmap:8 PCMA/8000")
                    lines.append("a=ptime:20")
                    lines.append("a=sendrecv")
                elif mtype == "video" and video_port > 0:
                    lines.append(f"m=video {video_port} {proto} {first_fmt}")
                    rtpmap_m = re.search(rf"(?m)^a=rtpmap:{re.escape(first_fmt)}\s+([^\r\n]+)", remote_sdp)
                    lines.append(
                        f"a=rtpmap:{first_fmt} {rtpmap_m.group(1).strip()}"
                        if rtpmap_m
                        else f"a=rtpmap:{first_fmt} H264/90000"
                    )
                    fmtp_m = re.search(rf"(?m)^a=fmtp:{re.escape(first_fmt)}\s+([^\r\n]+)", remote_sdp)
                    if fmtp_m:
                        lines.append(f"a=fmtp:{first_fmt} {fmtp_m.group(1).strip()}")
                    lines.append("a=recvonly")
                else:
                    # Refuse video (when not accepting media) or other streams with port 0 (RFC 3264)
                    lines.append(f"m={media_type} 0 {proto} {first_fmt}")
        return "\r\n".join(lines) + "\r\n"

    def _send_invite_final_response(
        self,
        call: _ActiveSIPCall,
        status_line: str,
        *,
        sdp: str = "",
    ) -> None:
        reply = SIPPacket(start_line=status_line)
        for idx, via in enumerate(call.via_headers):
            reply.set_header(
                "Via", _fill_via_rport(via, call.remote_addr[1]) if idx == 0 else via
            )
        for rr in call.record_routes:
            reply.set_header("Record-Route", rr)
        reply.set_header("From", call.from_header)
        reply.set_header("To", call.to_header)
        reply.set_header("Call-ID", call.call_id)
        reply.set_header("CSeq", call.invite_cseq)
        reply.set_header("Contact", f"<sip:{self.reg_number}@{self.local_ip}:{self.sip_port}>")
        reply.set_header("Allow", "SUBSCRIBE, NOTIFY, INVITE, ACK, CANCEL, BYE, REFER, INFO, OPTIONS, MESSAGE")
        reply.set_header("User-Agent", SIP_USER_AGENT)
        if sdp:
            reply.set_header("Content-Type", "application/sdp")
            reply.body = sdp
        self._send_sip(reply, call.remote_addr)

    def _send_sip_bye(self, call: _ActiveSIPCall) -> None:
        branch = f"z9hG4bK{random.randint(100000, 999999)}"
        call.out_cseq += 1
        bye = SIPPacket(start_line=f"BYE {call.remote_contact} SIP/2.0")
        bye.set_header("Via", f"SIP/2.0/UDP {self.local_ip}:{self.sip_port};rport;branch={branch}")
        bye.set_header("Max-Forwards", "70")
        # Swap From/To since we (the callee) are initiating BYE
        bye.set_header("From", call.to_header)
        bye.set_header("To", call.from_header)
        bye.set_header("Call-ID", call.call_id)
        bye.set_header("CSeq", f"{call.out_cseq} BYE")
        bye.set_header("Contact", f"<sip:{self.reg_number}@{self.local_ip}:{self.sip_port}>")
        bye.set_header("User-Agent", SIP_USER_AGENT)
        self._send_sip(bye, call.remote_addr)

    async def async_answer(self, call_id: Optional[str] = None) -> None:
        """Answer an active incoming SIP call (or a specific call_id, else panel callSignal)."""
        call = self._resolve_call(call_id, require_state="ringing")
        if call is not None:
            self._cancel_ring_reset(call.call_id)
            await self.async_ensure_media_bridge()
            self._send_invite_final_response(
                call,
                "SIP/2.0 200 OK",
                sdp=self._build_answer_sdp(call.remote_sdp, accept_video=True),
            )
            call.state = "answered"
            call.answered_at = datetime.datetime.now(datetime.timezone.utc)
            call.answered_mono = time.monotonic()
            attrs = self._build_call_attrs(call, "answered")
            self._set_call_state("answered", attrs)
            self._hub.fire_extension_event("answered", attrs)
            return

        if call_id is not None:
            raise HomeAssistantError(
                f"No ringing SIP call '{call_id}' to answer on {self._hub.config.name}"
            )
        if self._standalone:
            raise HomeAssistantError(f"No incoming SIP call to answer on {self._hub.config.name}")

        await self._hub.async_call_signal("answer", 2)
        self._hub.log_extension_activity(
            "info", "Answer signal sent to primary indoor panel", icon="mdi:phone-check"
        )

    async def async_reject(self, call_id: Optional[str] = None) -> None:
        """Reject an active incoming SIP call (or a specific call_id, else panel callSignal)."""
        call = self._resolve_call(call_id, require_state="ringing")
        if call is not None:
            self._send_invite_final_response(call, "SIP/2.0 603 Decline")
            self._finish_call(call.call_id, "rejected", pulse_state="rejected")
            return

        if call_id is not None:
            raise HomeAssistantError(
                f"No ringing SIP call '{call_id}' to reject on {self._hub.config.name}"
            )
        if self._standalone:
            raise HomeAssistantError(f"No incoming SIP call to reject on {self._hub.config.name}")

        await self._hub.async_call_signal("reject", 3)
        self._hub.log_extension_activity(
            "info", "Reject signal sent to primary indoor panel", icon="mdi:phone-cancel"
        )

    async def _async_send_rtp_silence(
        self,
        remote_ip: Optional[str],
        remote_port: Optional[int],
        duration_seconds: float = 0.7,
    ) -> None:
        """Stream brief G.711 u-law silence RTP packets to remote c= IP / m=audio port."""
        if not remote_ip or not remote_port:
            await asyncio.sleep(duration_seconds)
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        try:
            ssrc = random.randint(1, 0xFFFFFFFF)
            seq = random.randint(0, 0xFFFF)
            ts = random.randint(0, 0x7FFFFFFF)
            silence_payload = b"\xff" * 160  # 20ms of G.711 PCMU silence
            packets = max(1, int(duration_seconds / 0.02))
            for _ in range(packets):
                header = struct.pack("!BBHII", 0x80, 0x00, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc)
                try:
                    sock.sendto(header + silence_payload, (remote_ip, remote_port))
                except OSError:
                    break
                seq += 1
                ts += 160
                await asyncio.sleep(0.02)
        finally:
            sock.close()

    async def async_hangup(self, call_id: Optional[str] = None) -> None:
        """Hang up an active SIP call (or answer + ACK + brief silence + BYE if ringing)."""
        call = self._resolve_call(call_id)
        if call is not None:
            self._cancel_ring_reset(call.call_id)
            if call.state == "ringing":
                call.ack_event.clear()
                self._send_invite_final_response(
                    call, "SIP/2.0 200 OK", sdp=self._build_answer_sdp(call.remote_sdp)
                )
                try:
                    await asyncio.wait_for(call.ack_event.wait(), timeout=1.5)
                except TimeoutError:
                    _LOGGER.debug(
                        "Timed out waiting for SIP ACK on Call-ID %s before BYE", call.call_id
                    )
                await self._async_send_rtp_silence(
                    call.remote_rtp_ip, call.remote_rtp_port, duration_seconds=0.7
                )
            self._send_sip_bye(call)
            self._finish_call(call.call_id, "hangup", pulse_state="hangup")
            return

        if call_id is not None:
            raise HomeAssistantError(
                f"No active SIP call '{call_id}' to hang up on {self._hub.config.name}"
            )
        if self._standalone:
            raise HomeAssistantError(f"No active SIP call to hang up on {self._hub.config.name}")

        await self._hub.async_call_signal("hangUp", 5)
        self._hub.log_extension_activity(
            "info", "Hangup signal sent to primary indoor panel", icon="mdi:phone-hangup"
        )
