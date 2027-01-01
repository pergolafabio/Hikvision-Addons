"""Local RTSP-backchannel to Hikvision ISAPI TwoWayAudio bridge.

Home Assistant's built-in go2rtc disables the `isapi` module (only enabling
`rtsp`, `onvif`, `http`, `ffmpeg`, `webrtc`, etc.). This lightweight local
asyncio RTSP server bridges standard ONVIF/RTSP backchannel audio (`PCMU/8000`
or `PCMA/8000` over TCP-interleaved RTP) directly into Hikvision's HTTP ISAPI
TwoWayAudio endpoints (`/open`, `/audioData`, `/close`), enabling native
two-way audio with zero external add-ons required.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import struct
import time
import xml.etree.ElementTree as ET
from typing import Optional

_LOGGER = logging.getLogger(__name__)

_ISAPI_BASE = "/ISAPI/System/TwoWayAudio/channels/1"
_OPEN_RETRY_INTERVAL = 0.5
_MAX_OPEN_RETRIES = 20


def _parse_www_authenticate(header: str) -> dict[str, str]:
    """Parse HTTP Digest WWW-Authenticate header parameters."""
    params: dict[str, str] = {}
    for match in re.finditer(r'(\w+)=(?:"([^"]*)"|([^\s,]+))', header):
        params[match.group(1).lower()] = match.group(2) if match.group(2) is not None else match.group(3)
    return params


def _build_digest_header(
    method: str,
    uri: str,
    username: str,
    password: str,
    challenge: dict[str, str],
    nc_value: int = 1,
) -> str:
    """Build an RFC 2617 / 7616 HTTP Digest Authorization header."""
    realm = challenge.get("realm", "")
    nonce = challenge.get("nonce", "")
    qop_raw = challenge.get("qop", "")
    opaque = challenge.get("opaque", "")
    algo_raw = challenge.get("algorithm", "MD5").upper()

    if algo_raw.startswith("SHA-256"):
        hash_fn = hashlib.sha256
    else:
        hash_fn = hashlib.md5

    def _h(data: str) -> str:
        return hash_fn(data.encode("utf-8")).hexdigest()

    ha1 = _h(f"{username}:{realm}:{password}")
    ha2 = _h(f"{method}:{uri}")

    qop_options = [q.strip() for q in qop_raw.split(",") if q.strip()]
    if "auth" in qop_options:
        nc = f"{nc_value:08x}"
        cnonce = os.urandom(8).hex()
        response = _h(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")
        parts = [
            f'username="{username}"',
            f'realm="{realm}"',
            f'nonce="{nonce}"',
            f'uri="{uri}"',
        ]
        if "algorithm" in challenge:
            parts.append(f"algorithm={algo_raw}")
        parts.extend(
            [
                "qop=auth",
                f"nc={nc}",
                f'cnonce="{cnonce}"',
                f'response="{response}"',
            ]
        )
    else:
        response = _h(f"{ha1}:{nonce}:{ha2}")
        parts = [
            f'username="{username}"',
            f'realm="{realm}"',
            f'nonce="{nonce}"',
            f'uri="{uri}"',
            f'response="{response}"',
        ]
        if "algorithm" in challenge:
            parts.append(f"algorithm={algo_raw}")
    if opaque:
        parts.append(f'opaque="{opaque}"')
    return "Digest " + ", ".join(parts)


async def _http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    auth_header: Optional[str] = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    """Perform a simple HTTP/1.1 request over asyncio streams."""
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    try:
        headers = [
            f"{method} {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Content-Length: 0",
            "Connection: close",
        ]
        if auth_header:
            headers.append(f"Authorization: {auth_header}")
        raw_req = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
        writer.write(raw_req)
        await writer.drain()

        status_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if not status_line:
            return 0, {}, b""
        parts = status_line.decode("latin-1", errors="replace").split(" ", 2)
        status_code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0

        resp_headers: dict[str, str] = {}
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not line or line in (b"\r\n", b"\n"):
                break
            decoded = line.decode("latin-1", errors="replace").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                resp_headers[k.strip().lower()] = v.strip()

        body = await asyncio.wait_for(reader.read(65536), timeout=timeout)
        return status_code, resp_headers, body
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


def _extract_rtp_payload(packet: bytes) -> bytes:
    """Extract raw audio payload from an RTP packet."""
    if len(packet) < 12:
        return b""
    b0 = packet[0]
    cc = b0 & 0x0F
    has_ext = bool(b0 & 0x10)
    has_pad = bool(b0 & 0x20)
    offset = 12 + 4 * cc
    if len(packet) < offset:
        return b""
    if has_ext:
        if len(packet) < offset + 4:
            return b""
        ext_words = struct.unpack_from("!H", packet, offset + 2)[0]
        offset += 4 + 4 * ext_words
        if len(packet) < offset:
            return b""
    end = len(packet)
    if has_pad and end > offset:
        pad_len = packet[-1]
        if 0 < pad_len <= end - offset:
            end -= pad_len
    return packet[offset:end]


class IsapiBackchannelBridge:
    """Local RTSP backchannel server forwarding RTP G.711 audio to Hikvision ISAPI."""

    def __init__(self, host: str, username: str, password: str, http_port: int = 80) -> None:
        self._host = host
        self._username = username
        self._password = password
        self._http_port = http_port
        self._server: Optional[asyncio.AbstractServer] = None
        self._port: int = 0
        self._challenge: Optional[dict[str, str]] = None
        self._nc: int = 0
        self._codec_name: str = "PCMU"
        self._payload_type: int = 0
        self._codec_probed: bool = False
        self._active_lock = asyncio.Lock()

    @property
    def port(self) -> int:
        return self._port

    @property
    def rtsp_url(self) -> str:
        return f"rtsp://127.0.0.1:{self._port}/backchannel"

    async def async_start(self) -> None:
        """Start the local loopback RTSP backchannel server."""
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_rtsp_client,
            host="127.0.0.1",
            port=0,
        )
        sockets = self._server.sockets
        assert sockets
        self._port = sockets[0].getsockname()[1]
        _LOGGER.debug(
            "Started local RTSP->ISAPI two-way audio bridge for %s on 127.0.0.1:%d",
            self._host,
            self._port,
        )

    async def async_stop(self) -> None:
        """Stop the local RTSP server."""
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None
            self._port = 0

    def _next_auth(self, method: str, path: str) -> Optional[str]:
        if not self._challenge:
            return None
        self._nc += 1
        return _build_digest_header(
            method, path, self._username, self._password, self._challenge, self._nc
        )

    async def _digest_request(self, method: str, path: str) -> tuple[int, bytes]:
        """Send an HTTP ISAPI request with automatic Digest challenge handling."""
        auth = self._next_auth(method, path)
        status, headers, body = await _http_request(
            self._host, self._http_port, method, path, auth_header=auth
        )
        if status == 401:
            www_auth = headers.get("www-authenticate")
            if not www_auth:
                # Some Hikvision endpoints omit WWW-Authenticate when a stale
                # Authorization header was sent; probe once without auth.
                self._challenge = None
                self._nc = 0
                status, headers, body = await _http_request(
                    self._host, self._http_port, method, path, auth_header=None
                )
                www_auth = headers.get("www-authenticate")
            if www_auth:
                self._challenge = _parse_www_authenticate(www_auth)
                self._nc = 0
                auth = self._next_auth(method, path)
                status, headers, body = await _http_request(
                    self._host, self._http_port, method, path, auth_header=auth
                )
        return status, body

    async def _probe_codec(self) -> None:
        """Detect Hikvision TwoWayAudio codec (G.711ulaw -> PCMU or G.711alaw -> PCMA)."""
        if self._codec_probed:
            return
        self._codec_probed = True
        try:
            status, body = await self._digest_request("GET", _ISAPI_BASE)
            if status == 200 and body:
                root = ET.fromstring(body.decode("utf-8", errors="replace"))
                comp = root.find(".//{*}audioCompressionType")
                if comp is not None and comp.text:
                    ctype = comp.text.strip().lower()
                    if "alaw" in ctype or "a-law" in ctype or "pcma" in ctype:
                        self._codec_name = "PCMA"
                        self._payload_type = 8
                    else:
                        self._codec_name = "PCMU"
                        self._payload_type = 0
                    _LOGGER.debug(
                        "Detected ISAPI TwoWayAudio codec for %s: %s -> %s (PT %d)",
                        self._host,
                        comp.text.strip(),
                        self._codec_name,
                        self._payload_type,
                    )
        except Exception as err:
            _LOGGER.debug("Failed to probe ISAPI audio codec for %s (%s); defaulting to PCMU", self._host, err)

    async def _open_isapi_audio_stream(
        self, *, quiet: bool = False
    ) -> Optional[asyncio.StreamWriter]:
        """Open Hikvision TwoWayAudio session and return the open PUT /audioData writer."""
        open_path = f"{_ISAPI_BASE}/open"
        close_path = f"{_ISAPI_BASE}/close"
        data_path = f"{_ISAPI_BASE}/audioData"

        status, body = await self._digest_request("PUT", open_path)
        if status not in (200, 204):
            _LOGGER.debug(
                "ISAPI TwoWayAudio /open returned %d for %s; closing stale session and retrying",
                status,
                self._host,
            )
            await self._digest_request("PUT", close_path)
            status, body = await self._digest_request("PUT", open_path)
            if status not in (200, 204):
                log_fn = _LOGGER.debug if quiet else _LOGGER.warning
                log_fn(
                    "ISAPI TwoWayAudio /open failed (%d) for %s: %s",
                    status,
                    self._host,
                    body[:200].decode("utf-8", errors="replace"),
                )
                return None

        # Open raw TCP connection for continuous PUT /audioData stream (Content-Length: 0)
        for attempt in range(2):
            auth = self._next_auth("PUT", data_path)
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self._host, self._http_port), timeout=5.0
            )
            headers = [
                f"PUT {data_path} HTTP/1.1",
                f"Host: {self._host}:{self._http_port}",
                "Content-Type: application/octet-stream",
                "Content-Length: 0",
                "Connection: keep-alive",
            ]
            if auth:
                headers.append(f"Authorization: {auth}")
            writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
            await writer.drain()

            # Check whether the device accepted immediately (200 OK), waits silently for
            # audio bytes (TimeoutError), or rejected with 401 (stale nonce)
            try:
                peek = await asyncio.wait_for(reader.read(512), timeout=0.15)
            except TimeoutError:
                _LOGGER.info(
                    "Opened Hikvision ISAPI TwoWayAudio stream to %s (%s)",
                    self._host,
                    self._codec_name,
                )
                return writer

            first_line = peek.splitlines()[0] if peek else b""
            if b" 200 " in first_line:
                _LOGGER.info(
                    "Opened Hikvision ISAPI TwoWayAudio stream to %s (%s, 200 OK)",
                    self._host,
                    self._codec_name,
                )
                return writer

            if b" 401 " in first_line and attempt == 0:
                writer.close()
                text = peek.decode("latin-1", errors="replace")
                got_challenge = False
                for line in text.splitlines():
                    if line.lower().startswith("www-authenticate:"):
                        self._challenge = _parse_www_authenticate(line.split(":", 1)[1].strip())
                        self._nc = 0
                        got_challenge = True
                        break
                if not got_challenge:
                    # Refresh nonce via GET /channels/1
                    self._challenge = None
                    await self._digest_request("GET", _ISAPI_BASE)
                continue

            if peek:
                _LOGGER.warning(
                    "Unexpected response opening ISAPI /audioData on %s: %s",
                    self._host,
                    peek[:200].decode("latin-1", errors="replace"),
                )
            writer.close()
            return None

        return None

    async def _close_isapi_audio_stream(self, writer: Optional[asyncio.StreamWriter]) -> None:
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
        try:
            await self._digest_request("PUT", f"{_ISAPI_BASE}/close")
            _LOGGER.debug("Closed Hikvision ISAPI TwoWayAudio channel on %s", self._host)
        except Exception as err:
            _LOGGER.debug("Error closing ISAPI TwoWayAudio on %s: %s", self._host, err)

    async def _read_rtsp_request(
        self, reader: asyncio.StreamReader, first_byte: bytes = b""
    ) -> tuple[str, str, dict[str, str]] | None:
        """Read one RTSP request (request line + headers)."""
        line = await reader.readline()
        if not line:
            return None
        full_line = (first_byte + line).decode("latin-1", errors="replace").strip()
        if not full_line:
            return None
        parts = full_line.split(" ")
        method = parts[0].upper()
        uri = parts[1] if len(parts) > 1 else ""
        headers: dict[str, str] = {}
        while True:
            hline = await reader.readline()
            if not hline or hline in (b"\r\n", b"\n"):
                break
            decoded = hline.decode("latin-1", errors="replace").strip()
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        content_len = int(headers.get("content-length", "0") or "0")
        if content_len > 0:
            await reader.readexactly(content_len)
        return method, uri, headers

    @staticmethod
    async def _send_rtsp_response(
        writer: asyncio.StreamWriter,
        cseq: str,
        extra_headers: list[str] | None = None,
        body: bytes = b"",
    ) -> None:
        lines = [
            "RTSP/1.0 200 OK",
            f"CSeq: {cseq}",
        ]
        if extra_headers:
            lines.extend(extra_headers)
        if body:
            lines.append(f"Content-Length: {len(body)}")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body
        writer.write(raw)
        await writer.drain()

    async def _handle_rtsp_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Handle one RTSP backchannel session from Home Assistant's go2rtc."""
        session_id = os.urandom(4).hex()
        rtp_channel = 0
        isapi_writer: Optional[asyncio.StreamWriter] = None
        isapi_opened = False
        open_failures = 0
        next_open_at = 0.0

        try:
            while True:
                if isapi_opened:
                    try:
                        first = await asyncio.wait_for(reader.read(1), timeout=3.0)
                    except TimeoutError:
                        # Microphone muted / idle for 3s -> release doorbell speaker cleanly
                        await self._close_isapi_audio_stream(isapi_writer)
                        isapi_writer = None
                        isapi_opened = False
                        open_failures = 0
                        next_open_at = 0.0
                        continue
                else:
                    first = await reader.read(1)
                if not first:
                    break

                # Interleaved RTP/RTCP frame: '$' <ch:1B> <len:2B> <payload>
                if first == b"$":
                    hdr = await reader.readexactly(3)
                    ch = hdr[0]
                    pkt_len = struct.unpack("!H", hdr[1:3])[0]
                    pkt = await reader.readexactly(pkt_len)
                    if ch == rtp_channel and pkt:
                        payload = _extract_rtp_payload(pkt)
                        if payload:
                            if (
                                isapi_writer is None
                                and open_failures < _MAX_OPEN_RETRIES
                                and time.monotonic() >= next_open_at
                            ):
                                isapi_opened = True
                                isapi_writer = await self._open_isapi_audio_stream(
                                    quiet=open_failures > 0
                                )
                                if isapi_writer is None:
                                    open_failures += 1
                                    next_open_at = time.monotonic() + _OPEN_RETRY_INTERVAL
                                    if open_failures == _MAX_OPEN_RETRIES:
                                        _LOGGER.warning(
                                            "ISAPI TwoWayAudio /open failed %d times for %s; "
                                            "pausing retries until audio goes idle",
                                            open_failures,
                                            self._host,
                                        )
                                else:
                                    if open_failures > 0:
                                        _LOGGER.info(
                                            "ISAPI TwoWayAudio /open succeeded for %s after %d retries",
                                            self._host,
                                            open_failures,
                                        )
                                    open_failures = 0
                            if isapi_writer is not None:
                                try:
                                    isapi_writer.write(payload)
                                    await isapi_writer.drain()
                                except Exception as err:
                                    _LOGGER.warning(
                                        "ISAPI TwoWayAudio write failed for %s: %s",
                                        self._host,
                                        err,
                                    )
                                    await self._close_isapi_audio_stream(isapi_writer)
                                    isapi_writer = None
                                    open_failures += 1
                                    next_open_at = time.monotonic() + _OPEN_RETRY_INTERVAL
                    continue

                req = await self._read_rtsp_request(reader, first)
                if req is None:
                    break
                method, uri, headers = req
                cseq = headers.get("cseq", "1")

                if method == "OPTIONS":
                    await self._send_rtsp_response(
                        writer,
                        cseq,
                        ["Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER"],
                    )
                elif method == "DESCRIBE":
                    await self._probe_codec()
                    sdp = (
                        "v=0\r\n"
                        "o=- 0 0 IN IP4 127.0.0.1\r\n"
                        "s=Hikvision ISAPI TwoWayAudio\r\n"
                        "c=IN IP4 127.0.0.1\r\n"
                        "t=0 0\r\n"
                        f"m=audio 0 RTP/AVP {self._payload_type}\r\n"
                        f"a=rtpmap:{self._payload_type} {self._codec_name}/8000\r\n"
                        "a=sendonly\r\n"
                        "a=control:track1\r\n"
                    ).encode("ascii")
                    await self._send_rtsp_response(
                        writer,
                        cseq,
                        [
                            "Content-Type: application/sdp",
                            f"Content-Base: {self.rtsp_url}/",
                        ],
                        body=sdp,
                    )
                elif method == "SETUP":
                    transport = headers.get("transport", "RTP/AVP/TCP;unicast;interleaved=0-1")
                    m = re.search(r"interleaved=(\d+)", transport)
                    if m:
                        rtp_channel = int(m.group(1))
                    reply_transport = f"RTP/AVP/TCP;unicast;interleaved={rtp_channel}-{rtp_channel + 1}"
                    await self._send_rtsp_response(
                        writer,
                        cseq,
                        [
                            f"Transport: {reply_transport}",
                            f"Session: {session_id}",
                        ],
                    )
                elif method == "PLAY":
                    await self._send_rtsp_response(
                        writer,
                        cseq,
                        [f"Session: {session_id}"],
                    )
                elif method == "GET_PARAMETER":
                    await self._send_rtsp_response(writer, cseq, [f"Session: {session_id}"])
                elif method == "TEARDOWN":
                    await self._send_rtsp_response(writer, cseq, [f"Session: {session_id}"])
                    break
                else:
                    await self._send_rtsp_response(writer, cseq)
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as err:
            _LOGGER.debug("RTSP->ISAPI bridge client ended for %s: %s", self._host, err)
        finally:
            if isapi_opened or isapi_writer is not None:
                await self._close_isapi_audio_stream(isapi_writer)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
