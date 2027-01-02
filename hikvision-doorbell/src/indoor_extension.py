"""Virtual Hikvision indoor extension & station (ISAPI IOT channel + SIP client)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import datetime
import hashlib
import json
import random
import re
import socket
import struct
import time
from typing import Any, Callable, Optional
import xml.etree.ElementTree as ET

from loguru import logger
import requests
from requests.auth import HTTPDigestAuth

SIP_SERVER_PORT = 5065
LOCAL_SIP_PORT = 5060
SIP_USER_AGENT = "eXosip/3.6.0"
DEFAULT_MAX_IOT_CHANNELS = 5
RING_RESET_SECONDS = 45

DEFAULT_EXTENSION_REG_NUMBER = "10000000005"
DEFAULT_EXTENSION_SERIAL = "Q12345678"
DEFAULT_STATION_REG_NUMBER = "10010110001"
DEFAULT_STATION_SERIAL = "J11222333"


class SIPPacket:
    """Minimal SIP/2.0 message parser and builder."""

    def __init__(
        self,
        start_line: str = "",
        headers: Optional[list[tuple[str, str]]] = None,
        body: str = "",
    ) -> None:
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
    def parse(cls, data: bytes) -> SIPPacket:
        text = data.decode("utf-8", errors="replace")
        if "\r\n\r\n" in text:
            head, body = text.split("\r\n\r\n", 1)
        elif "\n\n" in text:
            head, body = text.split("\n\n", 1)
        else:
            head, body = text, ""
        lines = [line for line in head.splitlines() if line.strip()]
        if not lines:
            return cls()
        start_line = lines[0].strip()
        headers: list[tuple[str, str]] = []
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers.append((k.strip(), v.strip()))
        return cls(start_line=start_line, headers=headers, body=body)


def _md5_hex(data: str) -> str:
    return hashlib.md5(data.encode("utf-8")).hexdigest()


def build_digest_auth(
    www_authenticate: str,
    method: str,
    username: str,
    password: str,
    uri: str,
    nc: str = "00000001",
    cnonce: Optional[str] = None,
) -> str:
    """Compute a SIP Digest Authorization header from a 401 WWW-Authenticate challenge."""
    challenge = www_authenticate.strip()
    if challenge.lower().startswith("digest "):
        challenge = challenge[7:]

    params: dict[str, str] = {}
    for match in re.finditer(r'([A-Za-z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^,\s]+))', challenge):
        params[match.group(1).lower()] = (
            match.group(2) if match.group(2) is not None else match.group(3)
        )

    realm = params.get("realm", "")
    nonce = params.get("nonce", "")
    qop_raw = params.get("qop", "")
    opaque = params.get("opaque", "")
    algorithm = params.get("algorithm", "MD5")

    ha1 = _md5_hex(f"{username}:{realm}:{password}")
    ha2 = _md5_hex(f"{method}:{uri}")

    qop_options = [q.strip().lower() for q in qop_raw.split(",") if q.strip()]
    if "auth" in qop_options:
        cn = cnonce or "".join(random.choice("0123456789abcdef") for _ in range(16))
        response = _md5_hex(f"{ha1}:{nonce}:{nc}:{cn}:auth:{ha2}")
        parts = [
            f'username="{username}"',
            f'realm="{realm}"',
            f'nonce="{nonce}"',
            f'uri="{uri}"',
            f'response="{response}"',
            f"algorithm={algorithm}",
            f'cnonce="{cn}"',
            "qop=auth",
            f"nc={nc}",
        ]
    else:
        response = _md5_hex(f"{ha1}:{nonce}:{ha2}")
        parts = [
            f'username="{username}"',
            f'realm="{realm}"',
            f'nonce="{nonce}"',
            f'uri="{uri}"',
            f'response="{response}"',
            f"algorithm={algorithm}",
        ]
    if opaque:
        parts.append(f'opaque="{opaque}"')
    return "Digest " + ", ".join(parts)


def parse_max_iot_channels(capabilities_xml: str) -> tuple[bool, int]:
    """Parse /ISAPI/System/capabilities to check <IOTCap> and max IOT channels."""
    if not capabilities_xml or not capabilities_xml.strip():
        return False, 0
    try:
        root = ET.fromstring(capabilities_xml.strip().rstrip("\x00"))
    except ET.ParseError:
        return False, 0

    iot_cap = None
    for elem in root.iter():
        if elem.tag.split("}")[-1] == "IOTCap":
            iot_cap = elem
            break
    if iot_cap is None:
        return False, 0

    max_ch = DEFAULT_MAX_IOT_CHANNELS
    for child in iot_cap.iter():
        tag = child.tag.split("}")[-1]
        if tag in ("maxIOTChannelNum", "maxChannelNum", "maxExtensionNum") and child.text:
            try:
                val = int(child.text.strip())
                if val > 0:
                    max_ch = val
            except ValueError:
                pass
    return True, max_ch


def parse_iot_channels(raw_json: str) -> list[dict[str, Any]]:
    """Parse /ISAPI/System/IOT/channels?format=json into a list of channel dicts."""
    if not raw_json:
        return []
    cleaned = raw_json.split("\x00", 1)[0].strip()
    if not cleaned:
        return []
    data = json.loads(cleaned)
    raw_list = data.get("IOTChannelList") or []
    result: list[dict[str, Any]] = []
    for entry in raw_list:
        ch = entry.get("IOTChannel") if isinstance(entry, dict) else None
        if isinstance(ch, dict):
            result.append(ch)
    return result


def parse_outdoor_iot_channels(raw_json: str) -> list[dict[str, Any]]:
    """Parse /ISAPI/System/IOT/channels/status/searchTask?format=json into channel entries."""
    if not raw_json:
        return []
    cleaned = raw_json.split("\x00", 1)[0].strip()
    if not cleaned:
        return []
    data = json.loads(cleaned)
    matches = (data.get("SearchTaskResult") or {}).get("MatchList") or []
    result: list[dict[str, Any]] = []
    for item in matches:
        if isinstance(item, dict) and item.get("channel") is not None:
            result.append(item)
    return result


def parse_outdoor_reg_number(reg_number: str) -> tuple[int, int, int, int, int]:
    """Decode Hikvision outdoor indoor-station regNumber (e.g. 10010110001 -> (1, 1, 1, 1, 1))."""
    digits = re.sub(r"\D", "", str(reg_number or ""))
    if len(digits) == 11:
        try:
            period = max(1, int(digits[0:1]))
            building = max(1, int(digits[1:4]))
            unit = max(1, int(digits[4:6]))
            floor = max(1, int(digits[6:7]))
            room = max(1, int(digits[7:11]))
            return period, building, unit, floor, room
        except ValueError:
            pass
    return 1, 1, 1, 1, 1


def select_outdoor_room(
    existing: list[dict[str, Any]],
    own_serial: str,
    preferred_floor: int = 1,
    preferred_room: int = 1,
) -> tuple[int, int, Optional[int]]:
    """Pick (floor, room, reuse_channel) on an outdoor station without colliding with real panels."""
    occupied: set[tuple[int, int]] = set()
    for item in existing:
        dev_info = item.get("DeviceInfo") or {}
        if not isinstance(dev_info, dict):
            continue
        serial = str(dev_info.get("serialNumber") or "").upper()
        try:
            fl = int(dev_info.get("floorNumber") or 1)
            rm = int(dev_info.get("roomNumber") or 0)
        except (TypeError, ValueError):
            continue
        if serial == own_serial.upper():
            ch = int(item["channel"])
            return fl, max(1, rm), ch
        if rm > 0:
            occupied.add((fl, rm))

    if (preferred_floor, preferred_room) not in occupied:
        return preferred_floor, preferred_room, None

    for rm in range(1, 100):
        if (preferred_floor, rm) not in occupied:
            return preferred_floor, rm, None
    raise RuntimeError("No free indoor room slots available on outdoor station")


def build_outdoor_reg_number(
    period: int, building: int, unit: int, floor: int, room: int
) -> str:
    """Format Hikvision 11-digit primary indoor SIP regNumber (e.g. 10010110001)."""
    return f"{period:01d}{building:03d}{unit:02d}{floor:01d}{room:04d}"


def _sync_http_isapi(
    host: str,
    port: int,
    username: str,
    password: str,
    method: str,
    url: str,
    body: str = "",
    timeout: float = 10.0,
) -> str:
    """Call an ISAPI endpoint directly over HTTP port 80 with Digest auth (outdoor stations)."""
    full_url = f"http://{host}:{port}{url}"
    headers = {"Content-Type": "application/json"} if body else {}
    resp = requests.request(
        method=method.upper(),
        url=full_url,
        data=body.encode("utf-8") if body else None,
        headers=headers,
        auth=HTTPDigestAuth(username, password),
        timeout=timeout,
    )
    if resp.status_code == 401:
        raise PermissionError(f"HTTP 401 Unauthorized on {host}:{port}{url}")
    if resp.status_code >= 400:
        raise RuntimeError(
            f"HTTP {resp.status_code} on {method} {host}:{port}{url}: {resp.text[:200]}"
        )
    return resp.text


def select_extension_channel(
    existing: list[dict[str, Any]],
    max_channels: int,
    own_serial: str,
) -> tuple[int, bool]:
    """Pick the highest free IOT channel (preferring reuse of our own serial)."""
    occupied: set[int] = set()
    for ch in existing:
        try:
            num = int(ch.get("channel", 0))
        except (TypeError, ValueError):
            continue
        if str(ch.get("serialNumber", "")).upper() == own_serial.upper():
            return num, True
        occupied.add(num)

    for candidate in range(max_channels, 0, -1):
        if candidate not in occupied:
            return candidate, False

    raise RuntimeError(
        f"No free IOT extension channels available (all {max_channels} channels are in use)"
    )


def build_reg_number(channel: int, existing: list[dict[str, Any]]) -> str:
    """Build Hikvision 11-digit extension regNumber (e.g. 10000000005 for channel 5)."""
    for ch in existing:
        reg = str(ch.get("regNumber") or "").strip()
        if len(reg) >= 10 and reg.isdigit():
            prefix = reg[:-1]
            return f"{prefix}{channel}"
    return f"1000000000{channel}"


def derive_extension_identity(seed: str) -> tuple[str, str, str]:
    """Deterministically derive (serial_number, mac_address, reg_password) from a seed."""
    digest = hashlib.sha256(f"hikvision_ha_ext:{seed}".encode("utf-8")).hexdigest()
    serial = "HA" + digest[:7].upper()
    mac_bytes = [0x02] + [int(digest[i:i + 2], 16) for i in range(8, 18, 2)]
    mac = ":".join(f"{b:02x}" for b in mac_bytes)
    password = f"Ha{digest[18:28]}!"
    return serial, mac, password


def detect_local_ip(target_ip: str, target_port: int = SIP_SERVER_PORT) -> str:
    """Detect the local LAN IP address used to reach the target station."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((target_ip, target_port))
        return sock.getsockname()[0]
    finally:
        sock.close()


def infer_gateway_ip(ip_address: str, existing: list[dict[str, Any]]) -> str:
    """Infer subnet default gateway from existing channels or fallback to x.x.x.1."""
    for ch in existing:
        gw = (ch.get("DefaultGateway") or ch.get("defaultGateway") or {}).get("ipAddress")
        if isinstance(gw, str) and gw.count(".") == 3 and gw != "0.0.0.0":
            return gw
    parts = ip_address.split(".")
    if len(parts) == 4:
        return f"{parts[0]}.{parts[1]}.{parts[2]}.1"
    return "0.0.0.0"


def extract_caller_label(from_header: str) -> str:
    """Extract a readable caller name or SIP user from a SIP From header."""
    if not from_header:
        return "unknown"
    m_quoted = re.match(r'^\s*"([^"]+)"', from_header)
    if m_quoted and m_quoted.group(1).strip():
        return m_quoted.group(1).strip()
    m_unquoted = re.match(r"^\s*([^<\";]+?)\s*<", from_header)
    if m_unquoted and m_unquoted.group(1).strip():
        return m_unquoted.group(1).strip()
    m_uri = re.search(r"sip:([^@>;]+)@", from_header, re.IGNORECASE)
    if m_uri:
        return m_uri.group(1).strip()
    return from_header.split(";", 1)[0].strip()


def _is_usable_ip(ip: Optional[str]) -> bool:
    if not ip:
        return False
    ip = ip.strip()
    if ip in ("0.0.0.0", "127.0.0.1", "localhost", "::1"):
        return False
    parts = ip.split(".")
    if len(parts) != 4:
        return False
    return all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


def _extract_sip_uri_parts(
    header_value: str,
) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Parse a SIP From/Contact/P-Asserted-Identity header -> (display, user, host, uri)."""
    if not header_value:
        return None, None, None, None

    display: Optional[str] = None
    m_quoted = re.match(r'^\s*"([^"]+)"', header_value)
    if m_quoted and m_quoted.group(1).strip():
        display = m_quoted.group(1).strip()
    else:
        m_unquoted = re.match(r"^\s*([^<\";]+?)\s*<", header_value)
        if m_unquoted and m_unquoted.group(1).strip():
            display = m_unquoted.group(1).strip()

    uri: Optional[str] = None
    m_angle = re.search(r"<(sips?:[^>;\s]+)", header_value, re.IGNORECASE)
    if m_angle:
        uri = m_angle.group(1).strip()
    else:
        m_bare = re.search(r"(sips?:[^>;\s]+)", header_value, re.IGNORECASE)
        if m_bare:
            uri = m_bare.group(1).strip()

    user: Optional[str] = None
    host: Optional[str] = None
    if uri:
        body = re.sub(r"^sips?:", "", uri, flags=re.IGNORECASE)
        if "@" in body:
            user_part, host_part = body.split("@", 1)
            user = user_part.strip() or None
            host = host_part.split(":", 1)[0].strip() or None
        else:
            host = body.split(":", 1)[0].strip() or None
    return display, user, host, uri


def _extract_sdp_ip(sdp: str) -> Optional[str]:
    """Extract the originating media IP from SDP `c=IN IP4 <ip>` (ignoring `o=`)."""
    if not sdp:
        return None
    m_c = re.search(r"(?m)^c=IN\s+IP4\s+([0-9.]+)", sdp)
    if m_c and _is_usable_ip(m_c.group(1)):
        return m_c.group(1)
    return None


def _extract_sdp_audio_port(sdp: str) -> Optional[int]:
    """Extract the remote audio RTP port from SDP `m=audio <port> ...`."""
    if not sdp:
        return None
    m = re.search(r"(?m)^m=audio\s+(\d+)\b", sdp)
    if m:
        port = int(m.group(1))
        if port > 0:
            return port
    return None


def _extract_sdp_hikvision_attrs(sdp: str) -> dict[str, int]:
    """Extract Hikvision doorstation SDP attributes (doorFloor, doorType, lockNum)."""
    result: dict[str, int] = {}
    if not sdp:
        return result
    for sdp_key, out_key in (
        ("doorFloor", "door_floor"),
        ("doorType", "door_type"),
        ("lockNum", "lock_num"),
    ):
        m = re.search(rf"(?m)^a={sdp_key}:(-?\d+)\b", sdp)
        if m:
            try:
                result[out_key] = int(m.group(1))
            except ValueError:
                pass
    return result


def _extract_via_ip(via_header: str) -> Optional[str]:
    """Extract the host IP from a SIP Via header."""
    if not via_header:
        return None
    m = re.search(r"SIP/2\.0/\S+\s+([0-9.]+)", via_header, re.IGNORECASE)
    if m and _is_usable_ip(m.group(1)):
        return m.group(1)
    return None


def _format_originator(
    *,
    name: Optional[str],
    number: Optional[str],
    ip: Optional[str],
) -> str:
    """Format a concise human-readable originator string for sensors and logs."""
    clean_name = name.strip() if name else ""
    clean_num = number.strip() if number else ""
    clean_ip = ip.strip() if ip else ""

    if clean_name and clean_name == clean_num:
        clean_name = ""

    details: list[str] = []
    if clean_num:
        details.append(clean_num)
    if clean_ip:
        if details:
            details_str = f"{clean_num} @ {clean_ip}"
        else:
            details_str = clean_ip
    else:
        details_str = clean_num

    if clean_name and details_str:
        return f"{clean_name} ({details_str})"
    if clean_name:
        return clean_name
    if details_str:
        return details_str
    return "unknown"


def parse_sip_invite_originator(
    pkt: SIPPacket,
    addr: tuple[str, int],
    *,
    panel_ip: Optional[str] = None,
    resolved_name_fn: Optional[Callable[[Optional[str]], Optional[str]]] = None,
) -> dict[str, Any]:
    """Extract call originator details (name, number, IP, URI, SDP attrs) from an INVITE."""
    from_hdr = pkt.get_header("From")
    contact_hdr = pkt.get_header("Contact")
    pai_hdr = pkt.get_header("P-Asserted-Identity") or pkt.get_header("Remote-Party-ID")
    user_agent = pkt.get_header("User-Agent") or None

    from_disp, from_user, from_host, from_uri = _extract_sip_uri_parts(from_hdr)
    pai_disp, pai_user, pai_host, pai_uri = _extract_sip_uri_parts(pai_hdr)
    _, contact_user, contact_host, _ = _extract_sip_uri_parts(contact_hdr)
    sdp_ip = _extract_sdp_ip(pkt.body)
    sdp_attrs = _extract_sdp_hikvision_attrs(pkt.body)

    via_ips = [_extract_via_ip(v) for v in pkt.get_all_headers("Via")]
    via_origin_ip = next((ip for ip in reversed(via_ips) if ip and ip != panel_ip), None)

    originator_ip: Optional[str] = None
    for candidate in (sdp_ip, pai_host, via_origin_ip, contact_host, from_host):
        if _is_usable_ip(candidate) and candidate != panel_ip:
            originator_ip = candidate
            break
    if originator_ip is None:
        for candidate in (sdp_ip, contact_host, from_host, addr[0]):
            if _is_usable_ip(candidate):
                originator_ip = candidate
                break

    originator_number = pai_user or from_user or contact_user
    originator_uri = pai_uri or from_uri

    resolved_name = resolved_name_fn(originator_ip) if resolved_name_fn else None
    raw_display = pai_disp or from_disp
    if raw_display and raw_display.lower() in ("", "unknown", "anonymous"):
        raw_display = None
    originator_name = resolved_name or raw_display

    originator = _format_originator(
        name=originator_name,
        number=originator_number,
        ip=originator_ip,
    )
    info: dict[str, Any] = {
        "originator": originator,
        "originator_name": originator_name,
        "originator_number": originator_number,
        "originator_ip": originator_ip,
        "originator_uri": originator_uri,
        "sdp_ip": sdp_ip,
        "remote_ip": addr[0],
        "user_agent": user_agent,
    }
    info.update(sdp_attrs)
    return info


@dataclass
class _ActiveSIPCall:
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
    remote_sdp: str = ""
    state: str = "ringing"  # ringing | answered
    out_cseq: int = 0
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
    """Build Hikvision <regXML> body (<floorNum> for outdoor stations, <regDevName> for extensions)."""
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


class _SharedSIPProtocol(asyncio.DatagramProtocol):
    """Shared UDP 5060 SIP datagram dispatcher supporting 1+ virtual indoor devices."""

    def __init__(self, hub: _SharedSIPSocket) -> None:
        self._hub = hub
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._hub.dispatch(data, addr)

    def error_received(self, exc: Exception) -> None:
        logger.debug("SIP UDP socket error: {}", exc)


class _SharedSIPSocket:
    """Process-wide shared UDP 5060 socket so multiple virtual indoor devices can coexist."""

    def __init__(self) -> None:
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._protocol: Optional[_SharedSIPProtocol] = None
        self._managers: list[IndoorExtensionManager] = []
        self.sip_port: int = 0

    async def acquire(
        self, manager: IndoorExtensionManager, *, local_port: int = LOCAL_SIP_PORT
    ) -> tuple[asyncio.DatagramTransport, int]:
        if manager not in self._managers:
            self._managers.append(manager)
        if self._transport is None or self._transport.is_closing():
            loop = asyncio.get_running_loop()
            try:
                transport, protocol = await loop.create_datagram_endpoint(
                    lambda: _SharedSIPProtocol(self),
                    local_addr=("0.0.0.0", local_port),
                )
            except OSError as err:
                self._managers.remove(manager)
                raise RuntimeError(
                    f"Unable to bind UDP port {local_port} for SIP listener "
                    f"(port already in use by another SIP server such as Asterisk?): {err}"
                ) from err
            self._transport = transport  # type: ignore[assignment]
            self._protocol = protocol  # type: ignore[assignment]
            sockname = transport.get_extra_info("sockname")
            self.sip_port = int(sockname[1]) if sockname else local_port
        return self._transport, self.sip_port

    def release(self, manager: IndoorExtensionManager) -> None:
        if manager in self._managers:
            self._managers.remove(manager)
        if not self._managers and self._transport is not None:
            try:
                self._transport.close()
            except Exception:
                pass
            self._transport = None
            self._protocol = None
            self.sip_port = 0

    def dispatch(self, data: bytes, addr: tuple[str, int]) -> None:
        if not self._managers:
            return
        if len(self._managers) == 1:
            self._managers[0]._on_sip_datagram(data, addr)
            return

        try:
            pkt = SIPPacket.parse(data)
        except Exception as err:
            logger.debug("Ignoring malformed SIP packet from {}: {}", addr, err)
            return

        call_id = pkt.get_header("Call-ID")
        # 1. Exact Call-ID match (registration or active call)
        if call_id:
            for mgr in self._managers:
                if call_id == mgr._reg_call_id or call_id in mgr._calls:
                    mgr._on_sip_datagram(data, addr)
                    return

        # 2. Target SIP number match (Request-URI or To header)
        target_user: Optional[str] = None
        if not pkt.is_response:
            m = re.search(r"sip:([^@;\s>]+)@", pkt.start_line, re.IGNORECASE)
            if m:
                target_user = m.group(1).strip()
        if not target_user:
            _, to_user, _, _ = _extract_sip_uri_parts(pkt.get_header("To"))
            target_user = to_user

        if target_user:
            for mgr in self._managers:
                if mgr.reg_number and mgr.reg_number == target_user:
                    if mgr.panel_ip == addr[0]:
                        mgr._on_sip_datagram(data, addr)
                        return
            for mgr in self._managers:
                if mgr.reg_number and mgr.reg_number == target_user:
                    mgr._on_sip_datagram(data, addr)
                    return

        # 3. Source IP match
        for mgr in self._managers:
            if mgr.panel_ip == addr[0]:
                mgr._on_sip_datagram(data, addr)
                return

        self._managers[0]._on_sip_datagram(data, addr)


_shared_sip_socket = _SharedSIPSocket()


class IndoorExtensionManager:
    """Manages virtual indoor extension/station provisioning (ISAPI) and SIP signaling."""

    def __init__(
        self,
        *,
        name: str,
        panel_ip: str,
        identity_seed: str,
        reregister_interval_minutes: int = 5,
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
        local_ip_override: Optional[str] = None,
        local_sip_port: int = LOCAL_SIP_PORT,
        sdk_isapi_fn: Optional[Callable[[str, str, str], str]] = None,
        sdk_call_signal_fn: Optional[Callable[[int], None]] = None,
        resolve_originator_name: Optional[Callable[[Optional[str]], Optional[str]]] = None,
        on_state_change: Optional[Callable[[], None]] = None,
        on_ring: Optional[Callable[[dict[str, Any]], None]] = None,
        on_event: Optional[Callable[[str, dict[str, Any]], None]] = None,
        on_activity: Optional[Callable[[str, str], None]] = None,
        sip_socket: Optional[_SharedSIPSocket] = None,
    ) -> None:
        self.name = name
        self.panel_ip = panel_ip
        self._standalone = standalone
        self._target_mode = target_mode  # "indoor_extension" | "outdoor_station"
        self._sip_server_port = int(sip_server_port)
        self._http_auto_provision = bool(http_auto_provision and target_mode == "outdoor_station")
        self._http_port = int(http_port)
        self._http_username = http_username
        self._http_password = http_password
        self._local_ip_override = (local_ip_override or "").strip() or None
        self._local_sip_port = int(local_sip_port)
        self._sdk_isapi_fn = sdk_isapi_fn
        self._sdk_call_signal_fn = sdk_call_signal_fn
        self._resolve_originator_name = resolve_originator_name
        self._on_state_change = on_state_change
        self._on_ring = on_ring
        self._on_event = on_event
        self._on_activity = on_activity
        self._sip_socket = sip_socket or _shared_sip_socket

        self._reregister_minutes = max(1, min(60, int(reregister_interval_minutes)))
        self.reregister_interval: int = self._reregister_minutes * 60
        self.expires_seconds: int = max(self.reregister_interval * 2, 600)

        derived_serial, derived_mac, derived_password = derive_extension_identity(identity_seed)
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
        self._reregister_task: Optional[asyncio.Task] = None
        self._ring_reset_tasks: dict[str, asyncio.Task] = {}
        self._pending_reg_future: Optional[asyncio.Future[bool]] = None
        self._reg_call_id: str = ""
        self._reg_cseq: int = 0
        self._reg_from_tag: str = ""
        self._reg_auth_sent: bool = False
        self._pending_expires: int = 0
        self._calls: dict[str, _ActiveSIPCall] = {}
        self._had_successful_reg: bool = False
        self._last_error_logged: Optional[str] = None

    @property
    def _active_call(self) -> Optional[_ActiveSIPCall]:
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
            for src_key, dst_key in (
                ("start_time", "last_call_start"),
                ("end_time", "last_call_end"),
                ("duration", "last_call_duration"),
                ("talk_duration", "last_call_talk_duration"),
                ("originator", "last_call_originator"),
            ):
                if src_key in self.last_call_attributes:
                    attrs[dst_key] = self.last_call_attributes[src_key]
        if call.user_agent:
            attrs["originator_user_agent"] = call.user_agent
        for extra_key in ("door_floor", "door_type", "lock_num"):
            if extra_key in call.extra:
                attrs[extra_key] = call.extra[extra_key]
        return attrs

    def _record_call_result(
        self, ended: _ActiveSIPCall, event_name: str
    ) -> tuple[str, dict[str, Any]]:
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

    async def _async_detect_local_ip(self) -> str:
        if self._local_ip_override:
            return self._local_ip_override
        return await asyncio.to_thread(detect_local_ip, self.panel_ip, self._sip_server_port)

    async def _async_call_isapi(self, method: str, url: str, body: str = "") -> str:
        if self._http_auto_provision:
            return await asyncio.to_thread(
                _sync_http_isapi,
                self.panel_ip,
                self._http_port,
                self._http_username,
                self._http_password,
                method,
                url,
                body,
            )
        if self._sdk_isapi_fn is None:
            raise RuntimeError("No SDK ISAPI handler available")
        return await asyncio.to_thread(self._sdk_isapi_fn, method, url, body)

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
            "panel_ip": self.panel_ip,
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
        if self._on_state_change is not None:
            try:
                self._on_state_change()
            except Exception as err:
                logger.debug("Virtual indoor state callback error ({}): {}", self.name, err)

    def _log_activity(self, level: str, message: str) -> None:
        if self._on_activity is not None:
            try:
                self._on_activity(level, message)
            except Exception as err:
                logger.debug("Virtual indoor activity callback error ({}): {}", self.name, err)

    def _fire_ring(self, attrs: dict[str, Any]) -> None:
        if self._on_ring is not None:
            try:
                self._on_ring(attrs)
            except Exception as err:
                logger.debug("Virtual indoor ring callback error ({}): {}", self.name, err)

    def _fire_event(self, event_type: str, attrs: dict[str, Any]) -> None:
        if self._on_event is not None:
            try:
                self._on_event(event_type, attrs)
            except Exception as err:
                logger.debug("Virtual indoor event callback error ({}): {}", self.name, err)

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
            logger.info("Virtual indoor call state for {}: {} -> {}", self.name, prev, state)
            self._notify()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_start(self) -> None:
        """Start SIP virtual indoor extension/station (standalone SIP or ISAPI-provisioned)."""
        self._stopping = False
        try:
            if self._standalone and not self._http_auto_provision:
                self.supported = True
                self.local_ip = await self._async_detect_local_ip()
                await self._async_bind_sip_socket()
                self._reregister_task = asyncio.create_task(
                    self._reregister_loop(),
                    name=f"hikvision_virtual_indoor_{self.name}",
                )
                return

            if self._target_mode == "outdoor_station":
                self.supported = True
                await self._async_provision_outdoor_channel()
                await self._async_bind_sip_socket()
                self._reregister_task = asyncio.create_task(
                    self._reregister_loop(),
                    name=f"hikvision_virtual_indoor_{self.name}",
                )
                return

            # Linked indoor extension: verify primary indoor station & IOTCap
            try:
                dev_id_xml = await self._async_call_isapi("GET", "/ISAPI/VideoIntercom/deviceId")
                root = ET.fromstring(dev_id_xml.strip().rstrip("\x00"))
                unit_type = (root.findtext("{*}unitType") or "").strip()
                if unit_type.lower() == "indoorextension":
                    msg = (
                        "Virtual indoor extension requires a primary indoor station "
                        "(this device is configured as an indoorExtension)"
                    )
                    logger.warning("{}: {}", self.name, msg)
                    self._set_reg_state("unsupported", False, error=msg)
                    self._log_activity("warning", msg)
                    return
            except Exception as err:
                logger.debug("Could not read deviceId on {}: {}", self.name, err)

            caps_xml = await self._async_call_isapi("GET", "/ISAPI/System/capabilities")
            supported, max_channels = parse_max_iot_channels(caps_xml)
            if not supported:
                msg = "Indoor station does not advertise IOT channel extension support"
                logger.warning("{}: {}", self.name, msg)
                self._set_reg_state("unsupported", False, error=msg)
                self._log_activity("warning", msg)
                return

            self.supported = True
            self._max_channels = max_channels

            await self._async_provision_channel()
            await self._async_bind_sip_socket()
            self._reregister_task = asyncio.create_task(
                self._reregister_loop(),
                name=f"hikvision_virtual_indoor_{self.name}",
            )
        except Exception as err:
            msg = f"Failed to initialize virtual indoor: {err}"
            logger.error("{}: {}", self.name, msg)
            self._set_reg_state("error", False, error=str(err))
            self._log_activity("error", msg)

    async def _async_provision_channel(self) -> None:
        raw_channels = await self._async_call_isapi("GET", "/ISAPI/System/IOT/channels?format=json")
        existing = parse_iot_channels(raw_channels)
        max_channels = getattr(self, "_max_channels", DEFAULT_MAX_IOT_CHANNELS)
        channel, reused = select_extension_channel(existing, max_channels, self.serial_number)
        reg_number = build_reg_number(channel, existing)
        local_ip = await self._async_detect_local_ip()
        gateway_ip = infer_gateway_ip(self.panel_ip, existing)

        if reused:
            logger.debug(
                "Refreshing existing virtual indoor extension on {} channel {} ({})",
                self.name,
                channel,
                self.serial_number,
            )
            try:
                await self._async_call_isapi(
                    "DELETE", f"/ISAPI/System/IOT/channels/{channel}?format=json"
                )
            except Exception as err:
                logger.debug("Could not delete existing channel {}: {}", channel, err)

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
        await self._async_call_isapi("POST", "/ISAPI/System/IOT/channels?format=json", payload)

        self.channel = channel
        self.reg_number = reg_number
        self.local_ip = local_ip
        self._provisioned = True
        logger.info(
            "Provisioned virtual indoor extension on {}: channel={} regNumber={} serial={} ip={}",
            self.name,
            channel,
            reg_number,
            self.serial_number,
            local_ip,
        )
        self._log_activity(
            "info",
            f"ISAPI channel {channel} created for virtual indoor extension "
            f"(SIP {reg_number}, serial {self.serial_number})",
        )
        self._notify()

    async def _async_provision_outdoor_channel(self) -> None:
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
        local_ip = await self._async_detect_local_ip()
        gateway_ip = infer_gateway_ip(self.panel_ip, existing)

        if reused_channel is not None:
            logger.debug(
                "Refreshing existing virtual indoor station on {} channel {} ({})",
                self.name,
                reused_channel,
                self.serial_number,
            )
            try:
                await self._async_call_isapi(
                    "DELETE", f"/ISAPI/System/IOT/channels/{reused_channel}?format=json"
                )
            except Exception as err:
                logger.debug("Could not delete existing outdoor channel {}: {}", reused_channel, err)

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
        logger.info(
            "Provisioned virtual indoor station on {}: channel={} floor={} room={} regNumber={} serial={} ip={}",
            self.name,
            channel,
            floor_number,
            room_number,
            reg_number,
            self.serial_number,
            local_ip,
        )
        self._log_activity(
            "info",
            f"ISAPI channel {channel} created for virtual indoor station "
            f"(SIP {reg_number}, floor {floor_number}, room {room_number}, serial {self.serial_number})",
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
        transport, port = await self._sip_socket.acquire(self, local_port=self._local_sip_port)
        self._transport = transport
        self.sip_port = port
        logger.info("Virtual indoor SIP listener bound on UDP port {} for {}", self.sip_port, self.name)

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
                    try:
                        await self._async_provision_current_target()
                    except Exception as err:
                        logger.debug("Channel re-provision retry failed: {}", err)
                    wait_seconds = 15
                else:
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
            raw = await self._async_call_isapi(
                "GET", f"/ISAPI/System/IOT/channels/{self.channel}/status?format=json"
            )
            data = json.loads(raw.split("\x00", 1)[0].strip())
            status = (data.get("IOTChannelStatus") or {}).get("registerStatus")
            if status:
                self.panel_register_status = str(status)
                self._notify()
        except Exception as err:
            logger.debug("Panel IOT status refresh failed: {}", err)

    async def async_reregister(self) -> None:
        """Manually trigger re-registration (invoked by MQTT button)."""
        if not self.supported:
            raise RuntimeError(f"Virtual indoor extension is not supported on {self.name}")
        if self._can_provision and not self._provisioned:
            await self._async_provision_current_target()
        if self._standalone and not self.local_ip:
            self.local_ip = await self._async_detect_local_ip()
        await self._async_bind_sip_socket()
        ok = await self._async_perform_register(expires=self.expires_seconds)
        if not ok and self._can_provision and self.registration_status == "auth_failed":
            await self._async_provision_current_target()
            ok = await self._async_perform_register(expires=self.expires_seconds)
        if not ok:
            detail = self.last_error or self.registration_status
            raise RuntimeError(f"SIP re-registration failed on {self.name}: {detail}")
        if not self._standalone:
            await self._async_refresh_panel_status()
        detail = (
            f"SIP {self.reg_number} on channel {self.channel}"
            if self.channel is not None
            else f"SIP {self.reg_number}"
        )
        self._log_activity("info", f"Re-registered {detail}")

    async def async_shutdown(self) -> None:
        """Unregister SIP, stop background tasks, and clean up IOT channel on the panel."""
        self._stopping = True
        if self._reregister_task and not self._reregister_task.done():
            self._reregister_task.cancel()
            try:
                await self._reregister_task
            except asyncio.CancelledError:
                pass
        self._reregister_task = None
        for task in list(self._ring_reset_tasks.values()):
            if task and not task.done():
                task.cancel()
        self._ring_reset_tasks.clear()
        self._calls.clear()

        if self.connected and self._transport is not None and not self._transport.is_closing():
            try:
                await asyncio.wait_for(self._async_perform_register(expires=0), timeout=3.0)
            except Exception:
                pass

        self._sip_socket.release(self)
        self._transport = None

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
                logger.info("Removed virtual indoor channel {} from {}", ch, self.name)
            except Exception as err:
                logger.debug("Could not delete virtual indoor channel {} on shutdown: {}", ch, err)

    # ------------------------------------------------------------------
    # SIP Registration
    # ------------------------------------------------------------------

    def _build_reg_xml(self) -> str:
        return _build_reg_xml_body(
            serial_number=self.serial_number,
            mac_address=self._mac_address,
            display_name=f"HA-{self.name}",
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
        domain = self.panel_ip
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
        target = addr or (self.panel_ip, self._sip_server_port)
        raw = pkt.to_bytes()
        logger.debug("SIP >>> {}:{} {}", target[0], target[1], pkt.start_line)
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

        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending_reg_future = fut

        try:
            pkt = self._build_register_packet(self._reg_cseq, expires)
            self._send_sip(pkt)
            return await asyncio.wait_for(fut, timeout=8.0)
        except asyncio.TimeoutError:
            err = f"SIP REGISTER timed out waiting for {self.panel_ip}:{self._sip_server_port}"
            logger.warning("{}: {}", self.name, err)
            if expires > 0:
                self._set_reg_state("offline", False, error=err)
                if self._last_error_logged != err:
                    self._last_error_logged = err
                    self._fire_event("registration_failed", {"reason": "timeout"})
                    self._log_activity("warning", err)
            return False
        except Exception as err:
            if expires > 0:
                self._set_reg_state("error", False, error=str(err))
                self._log_activity("error", f"SIP registration error: {err}")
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
            logger.debug("Ignoring malformed SIP packet from {}: {}", addr, err)
            return

        logger.debug("SIP <<< {}:{} {}", addr[0], addr[1], pkt.start_line)
        if pkt.is_response:
            self._handle_sip_response(pkt, addr)
        else:
            self._handle_sip_request(pkt, addr)

    def _handle_sip_response(self, pkt: SIPPacket, addr: tuple[str, int]) -> None:
        code = pkt.status_code
        cseq_hdr = pkt.get_header("CSeq")
        cseq_parts = cseq_hdr.split(None, 1)
        cseq_method = cseq_parts[1].upper() if len(cseq_parts) == 2 else ""

        if cseq_method == "REGISTER":
            if pkt.get_header("Call-ID") != self._reg_call_id:
                return
            if self._pending_reg_future is None or self._pending_reg_future.done():
                return

            if code == 401:
                if self._reg_auth_sent:
                    err = f"SIP REGISTER unauthorized ({pkt.start_line})"
                    logger.warning("{}: {}", self.name, err)
                    self._set_reg_state("auth_failed", False, error=err)
                    if self._last_error_logged != err:
                        self._last_error_logged = err
                        self._fire_event(
                            "registration_failed",
                            {
                                "status_code": code,
                                "reason": pkt.start_line,
                                "reg_number": self.reg_number,
                                "target_mode": self._target_mode,
                            },
                        )
                        self._log_activity("error", err)
                    self._finish_reg_future(False)
                    return

                www_auth = pkt.get_header("WWW-Authenticate")
                if not www_auth:
                    self._finish_reg_future(False)
                    return
                try:
                    uri = f"sip:{self.reg_number}@{self.panel_ip}:{self._sip_server_port}"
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
                    logger.error("Failed to compute SIP Digest auth: {}", err)
                    self._set_reg_state("error", False, error=str(err))
                    self._finish_reg_future(False)
                return

            if code == 200:
                if self._pending_expires == 0:
                    self._set_reg_state("offline", False)
                    self._fire_event(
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
                    self._fire_event(
                        "registered",
                        {
                            "channel": self.channel,
                            "reg_number": self.reg_number,
                            "panel_ip": self.panel_ip,
                            "target_mode": self._target_mode,
                        },
                    )
                    detail = (
                        f"SIP {self.reg_number} registered on {self.panel_ip} (channel {self.channel})"
                        if self.channel is not None
                        else f"SIP {self.reg_number} registered on {self.panel_ip}"
                    )
                    self._log_activity("info", detail)
                self._finish_reg_future(True)
                return

            if code in (403, 404):
                err = f"SIP REGISTER rejected ({pkt.start_line})"
                logger.warning("{}: {}", self.name, err)
                self._set_reg_state("auth_failed", False, error=err)
                if self._last_error_logged != err:
                    self._last_error_logged = err
                    self._fire_event(
                        "registration_failed",
                        {
                            "status_code": code,
                            "reason": pkt.start_line,
                            "reg_number": self.reg_number,
                            "target_mode": self._target_mode,
                        },
                    )
                    self._log_activity("error", err)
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
            logger.debug("SIP ACK received for Call-ID {}", call_id)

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
            reply.set_header("Allow", "INVITE, ACK, CANCEL, BYE, OPTIONS, INFO, MESSAGE")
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
            self._send_simple_response(pkt, addr, "SIP/2.0 100 Trying", to_header=to_hdr)
            if existing_call.state == "ringing":
                self._send_simple_response(
                    pkt, addr, "SIP/2.0 180 Ringing", to_header=existing_call.to_header
                )
            return

        local_tag = "".join(random.choice("0123456789abcdef") for _ in range(8))
        to_hdr_tagged = to_hdr if ";tag=" in to_hdr.lower() else f"{to_hdr};tag={local_tag}"

        self._send_simple_response(pkt, addr, "SIP/2.0 100 Trying", to_header=to_hdr)
        self._send_simple_response(pkt, addr, "SIP/2.0 180 Ringing", to_header=to_hdr_tagged)

        contact_m = re.search(r"<(sips?:[^>]+)>", pkt.get_header("Contact"), re.IGNORECASE)
        remote_contact = contact_m.group(1) if contact_m else f"sip:{addr[0]}:{addr[1]}"

        orig = parse_sip_invite_originator(
            pkt,
            addr,
            panel_ip=self.panel_ip,
            resolved_name_fn=self._resolve_originator_name,
        )
        originator = orig["originator"] or extract_caller_label(from_hdr)
        extra_sdp = {k: orig[k] for k in ("door_floor", "door_type", "lock_num") if k in orig}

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

        logger.info(
            "Incoming SIP call on {} from {} (number={}, ip={}, via={}, call_id={})",
            self.name,
            originator,
            call.originator_number,
            call.originator_ip,
            addr[0],
            call_id,
        )

        attrs = self._build_call_attrs(call, "ringing")
        primary = self._active_call
        if primary is call:
            self._set_call_state("ringing", attrs)
        elif primary is not None:
            self._set_call_state(
                primary.state,
                self._build_call_attrs(
                    primary, self.call_attributes.get("last_event", primary.state)
                ),
            )
        self._fire_ring(attrs)
        self._fire_event("ringing", attrs)
        self._log_activity("info", f"Incoming call from {originator} (call_id={call_id})")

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

        self._ring_reset_tasks[call_id] = asyncio.create_task(_reset_stale_ring(call_id))

    def _handle_sip_cancel(self, pkt: SIPPacket, addr: tuple[str, int]) -> None:
        call_id = pkt.get_header("Call-ID")
        call = self._calls.get(call_id)
        to_hdr = call.to_header if call is not None else pkt.get_header("To")

        self._send_simple_response(pkt, addr, "SIP/2.0 200 OK", to_header=to_hdr)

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

        dur_note = f"{summary['duration']}s"
        if summary["talk_duration"] > 0:
            dur_note += f", talk {summary['talk_duration']}s"
        self._log_activity(
            "info",
            f"Call {result} ({event_name}, {dur_note}) - {summary['originator']}",
        )

        remaining = self._active_call
        if remaining is None:
            if pulse_state:
                self._set_call_state(pulse_state, ended_attrs)
            if emit_event:
                self._fire_event(event_name, ended_attrs)
            self._set_call_state("idle", ended_attrs)
            return

        if emit_event:
            self._fire_event(event_name, ended_attrs)
        self._set_call_state(remaining.state, self._build_call_attrs(remaining, remaining.state))

    # ------------------------------------------------------------------
    # Call control actions (Answer / Reject / Hangup)
    # ------------------------------------------------------------------

    def _build_answer_sdp(self, remote_sdp: str = "") -> str:
        """Build an RFC 3264 SDP answer accepting audio and refusing video (port 0)."""
        session_id = str(random.randint(1000000, 9999999))
        audio_port = 10000 + (self.channel or 5) * 2
        lines = [
            "v=0",
            f"o={self.serial_number} {session_id} {session_id} IN IP4 {self.local_ip}",
            "s=Talk session",
            f"c=IN IP4 {self.local_ip}",
            "t=0 0",
        ]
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
                if media_type.lower() == "audio":
                    accepted = [f for f in ("0", "8") if f in fmts] or ["0", "8"]
                    lines.append(f"m=audio {audio_port} {proto} {' '.join(accepted)}")
                    if "0" in accepted:
                        lines.append("a=rtpmap:0 PCMU/8000")
                    if "8" in accepted:
                        lines.append("a=rtpmap:8 PCMA/8000")
                    lines.append("a=ptime:20")
                    lines.append("a=sendrecv")
                else:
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
        reply.set_header(
            "Allow", "SUBSCRIBE, NOTIFY, INVITE, ACK, CANCEL, BYE, REFER, INFO, OPTIONS, MESSAGE"
        )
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
        bye.set_header("From", call.to_header)
        bye.set_header("To", call.from_header)
        bye.set_header("Call-ID", call.call_id)
        bye.set_header("CSeq", f"{call.out_cseq} BYE")
        bye.set_header("Contact", f"<sip:{self.reg_number}@{self.local_ip}:{self.sip_port}>")
        bye.set_header("User-Agent", SIP_USER_AGENT)
        self._send_sip(bye, call.remote_addr)

    async def async_answer(self, call_id: Optional[str] = None) -> None:
        """Answer an active incoming SIP call (or fallback to linked panel callSignal)."""
        call = self._resolve_call(call_id, require_state="ringing")
        if call is not None:
            self._cancel_ring_reset(call.call_id)
            self._send_invite_final_response(
                call, "SIP/2.0 200 OK", sdp=self._build_answer_sdp(call.remote_sdp)
            )
            call.state = "answered"
            call.answered_at = datetime.datetime.now(datetime.timezone.utc)
            call.answered_mono = time.monotonic()
            attrs = self._build_call_attrs(call, "answered")
            self._set_call_state("answered", attrs)
            self._fire_event("answered", attrs)
            self._log_activity("info", f"Answered call from {call.originator or call.caller}")
            return

        if call_id is not None:
            raise RuntimeError(f"No ringing SIP call '{call_id}' to answer on {self.name}")
        if self._standalone or self._sdk_call_signal_fn is None:
            raise RuntimeError(f"No incoming SIP call to answer on {self.name}")

        await asyncio.to_thread(self._sdk_call_signal_fn, 2)
        self._log_activity("info", "Answer signal sent to primary panel")

    async def async_reject(self, call_id: Optional[str] = None) -> None:
        """Reject an active incoming SIP call (or fallback to linked panel callSignal)."""
        call = self._resolve_call(call_id, require_state="ringing")
        if call is not None:
            self._send_invite_final_response(call, "SIP/2.0 603 Decline")
            self._finish_call(call.call_id, "rejected", pulse_state="rejected")
            return

        if call_id is not None:
            raise RuntimeError(f"No ringing SIP call '{call_id}' to reject on {self.name}")
        if self._standalone or self._sdk_call_signal_fn is None:
            raise RuntimeError(f"No incoming SIP call to reject on {self.name}")

        await asyncio.to_thread(self._sdk_call_signal_fn, 3)
        self._log_activity("info", "Reject signal sent to primary panel")

    async def _async_send_rtp_silence(
        self,
        remote_ip: Optional[str],
        remote_port: Optional[int],
        duration_seconds: float = 0.7,
    ) -> None:
        """Stream brief G.711 u-law silence RTP packets before BYE (clean doorstation hangup)."""
        if not remote_ip or not remote_port:
            await asyncio.sleep(duration_seconds)
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        try:
            ssrc = random.randint(1, 0xFFFFFFFF)
            seq = random.randint(0, 0xFFFF)
            ts = random.randint(0, 0x7FFFFFFF)
            silence_payload = b"\xff" * 160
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
                except asyncio.TimeoutError:
                    logger.debug(
                        "Timed out waiting for SIP ACK on Call-ID {} before BYE", call.call_id
                    )
                await self._async_send_rtp_silence(
                    call.remote_rtp_ip, call.remote_rtp_port, duration_seconds=0.7
                )
            self._send_sip_bye(call)
            self._finish_call(call.call_id, "hangup", pulse_state="hangup")
            return

        if call_id is not None:
            raise RuntimeError(f"No active SIP call '{call_id}' to hang up on {self.name}")
        if self._standalone or self._sdk_call_signal_fn is None:
            raise RuntimeError(f"No active SIP call to hang up on {self.name}")

        await asyncio.to_thread(self._sdk_call_signal_fn, 5)
        self._log_activity("info", "Hangup signal sent to primary panel")
