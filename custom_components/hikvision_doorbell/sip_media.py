"""Local loopback RTSP <-> SIP/RTP media bridge for Virtual Indoor cameras.

Bridges SIP-negotiated UDP RTP (H.264 video + G.711 PCMU/PCMA two-way audio)
between a Hikvision doorstation and Home Assistant's built-in go2rtc WebRTC
server over 127.0.0.1 loopback RTSP — with zero RTSP connection or admin
credentials required on the doorstation.

Option A answer trigger:
- Opening the camera during an incoming SIP ring connects WebRTC with silent
  keepalive audio so Home Assistant displays the Start Two-Way Audio button
  without auto-answering unattended dashboards.
- The first microphone RTP packet received from the browser ("Start two-way
  audio") automatically triggers SIP 200 OK (answering the call and stopping
  the ring), starts live SIP H.264 video + visitor audio, and streams browser
  microphone audio straight to the doorstation speaker.
- Closing the camera automatically hangs up the answered call (SIP BYE).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
import random
import re
import struct
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .indoor_extension import IndoorExtensionManager

_LOGGER = logging.getLogger(__name__)

_PREFERRED_RTP_PORT = 9654
_MIC_STOP_HANGUP_TIMEOUT = 1.5  # seconds of no mic RTP after answering -> hang up SIP call

# Minimal ITU-T H.264 Constrained Baseline 16x16 pure-black I_PCM frame (SPS, PPS, IDR)
# Sent only while ringing before real doorbell H.264 RTP arrives so go2rtc finishes
# WebRTC video negotiation immediately instead of stalling on "Connecting...".
_PLACEHOLDER_SPS = bytes.fromhex("6742c01eddc4")
_PLACEHOLDER_PPS = bytes.fromhex("68ce3880")
_PLACEHOLDER_IDR = bytes.fromhex("6588848680") + (b"\x10" * 256) + (b"\x80" * 128) + b"\x80"
_PLACEHOLDER_SPROP = "Z0LAHt3E,aM44gA=="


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


def _extract_video_sdp_params(remote_sdp: str) -> tuple[bool, int, str]:
    """Parse offered video track info (has_video, payload_type, fmtp_line)."""
    if not remote_sdp:
        return False, 96, "packetization-mode=1;profile-level-id=42801F"
    m = re.search(r"(?m)^m=video\s+(\d+)\s+\S+\s+([^\r\n]+)", remote_sdp)
    if not m or int(m.group(1)) == 0:
        return False, 96, "packetization-mode=1;profile-level-id=42801F"
    fmts = m.group(2).strip().split()
    pt = int(fmts[0]) if fmts and fmts[0].isdigit() else 96
    fmtp_m = re.search(rf"(?m)^a=fmtp:{pt}\s+([^\r\n]+)", remote_sdp)
    fmtp = fmtp_m.group(1).strip() if fmtp_m else "packetization-mode=1;profile-level-id=42801F"
    return True, pt, fmtp


def _extract_audio_pt(remote_sdp: str) -> tuple[int, str]:
    """Pick preferred audio codec (PCMU/0 or PCMA/8) from remote SDP."""
    if remote_sdp:
        m = re.search(r"(?m)^m=audio\s+\d+\s+\S+\s+([^\r\n]+)", remote_sdp)
        if m:
            fmts = m.group(1).strip().split()
            if "0" in fmts:
                return 0, "PCMU"
            if "8" in fmts:
                return 8, "PCMA"
    return 0, "PCMU"


@dataclass(eq=False)
class _MediaRtspClient:
    """Tracks one connected go2rtc /media RTSP consumer."""

    writer: asyncio.StreamWriter
    video_ch: Optional[int] = None
    audio_ch: Optional[int] = None
    playing: bool = False
    closed: bool = False


class _SipRtpUdpProtocol(asyncio.DatagramProtocol):
    """Receives UDP RTP packets (audio + video muxed) from the Hikvision doorstation."""

    def __init__(self, bridge: SipMediaBridge) -> None:
        self._bridge = bridge
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._bridge._on_doorbell_rtp(data, addr)

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("SIP RTP UDP socket error: %s", exc)


class SipMediaBridge:
    """Bridges SIP-negotiated UDP RTP video/audio to local loopback RTSP for go2rtc."""

    def __init__(self, manager: IndoorExtensionManager) -> None:
        self._manager = manager
        self._rtsp_server: Optional[asyncio.AbstractServer] = None
        self._rtsp_port: int = 0
        self._rtp_transport: Optional[asyncio.DatagramTransport] = None
        self.audio_port: int = 0
        self.video_port: int = 0

        self._media_clients: set[_MediaRtspClient] = set()
        self._backchannel_writers: set[asyncio.StreamWriter] = set()
        self._answer_lock = asyncio.Lock()
        self._answered_by_camera: bool = False
        self._last_mic_rtp_ts: float = 0.0
        self._mic_watchdog_task: Optional[asyncio.Task] = None
        self._received_real_audio: bool = False
        self._received_real_video: bool = False
        self._video_pt: int = 96

        # Diagnostic counters (reset on each new call)
        self.video_packets_received: int = 0
        self.audio_packets_received: int = 0
        self.audio_packets_sent: int = 0

        # Outbound RTP sequencing (HA mic -> doorbell speaker)
        self._out_ssrc: int = random.randint(1, 0xFFFFFFFF)
        self._out_seq: int = random.randint(0, 0xFFFF)
        self._out_ts: int = random.randint(0, 0x7FFFFFFF)

    @property
    def rtsp_port(self) -> int:
        return self._rtsp_port

    @property
    def media_rtsp_url(self) -> str:
        return f"rtsp://127.0.0.1:{self._rtsp_port}/media"

    @property
    def backchannel_rtsp_url(self) -> str:
        return f"rtsp://127.0.0.1:{self._rtsp_port}/backchannel"

    @property
    def media_active(self) -> bool:
        return self._received_real_audio or self._received_real_video or self.audio_packets_sent > 0

    async def async_start(self) -> None:
        """Bind shared UDP RTP socket (preferring 9654 like Hikvision panels) and loopback RTSP."""
        loop = asyncio.get_running_loop()

        if self._rtp_transport is None or self._rtp_transport.is_closing():
            rtp_t = None
            for port_candidate in (_PREFERRED_RTP_PORT, 0):
                try:
                    rtp_t, _ = await loop.create_datagram_endpoint(
                        lambda: _SipRtpUdpProtocol(self),
                        local_addr=("0.0.0.0", port_candidate),
                    )
                    break
                except OSError:
                    if port_candidate == 0:
                        raise
            assert rtp_t is not None
            self._rtp_transport = rtp_t  # type: ignore[assignment]
            bound_port = int(rtp_t.get_extra_info("sockname")[1])
            self.audio_port = bound_port
            self.video_port = bound_port

        if self._rtsp_server is None:
            self._rtsp_server = await asyncio.start_server(
                self._handle_rtsp_client,
                host="127.0.0.1",
                port=0,
            )
            sockets = self._rtsp_server.sockets
            assert sockets
            self._rtsp_port = int(sockets[0].getsockname()[1])
            _LOGGER.info(
                "Started SIP media bridge (RTSP 127.0.0.1:%d, shared UDP RTP port=%d)",
                self._rtsp_port,
                self.audio_port,
            )

    async def async_stop(self) -> None:
        """Close RTSP server, connected clients, and UDP RTP socket."""
        self._cancel_mic_watchdog()
        for client in list(self._media_clients):
            client.closed = True
            try:
                client.writer.close()
            except Exception:
                pass
        self._media_clients.clear()
        for bc_writer in list(self._backchannel_writers):
            try:
                bc_writer.close()
            except Exception:
                pass
        self._backchannel_writers.clear()

        if self._rtsp_server is not None:
            self._rtsp_server.close()
            try:
                await self._rtsp_server.wait_closed()
            except Exception:
                pass
            self._rtsp_server = None
            self._rtsp_port = 0

        if self._rtp_transport is not None:
            try:
                self._rtp_transport.close()
            except Exception:
                pass
            self._rtp_transport = None
        self.audio_port = 0
        self.video_port = 0

    def _cancel_mic_watchdog(self) -> None:
        task = self._mic_watchdog_task
        if task is not None and not task.done():
            task.cancel()
        self._mic_watchdog_task = None

    def _start_mic_watchdog(self) -> None:
        if self._mic_watchdog_task is None or self._mic_watchdog_task.done():
            self._mic_watchdog_task = asyncio.create_task(self._mic_watchdog_loop())

    async def _mic_watchdog_loop(self) -> None:
        """Hang up the SIP call if browser mic RTP stops (user clicked Stop two-way audio)."""
        try:
            while self._answered_by_camera and self._manager.call_state == "answered":
                await asyncio.sleep(0.25)
                if not self._answered_by_camera or self._manager.call_state != "answered":
                    break
                idle_for = asyncio.get_running_loop().time() - self._last_mic_rtp_ts
                if idle_for >= _MIC_STOP_HANGUP_TIMEOUT:
                    await self._async_hangup_from_camera(
                        f"Two-way audio stopped ({idle_for:.1f}s without mic RTP) on virtual indoor camera"
                    )
                    break
        except asyncio.CancelledError:
            pass

    async def _async_hangup_from_camera(self, reason: str) -> None:
        """Send SIP BYE once if this camera answered the currently active call."""
        if self._answered_by_camera and self._manager.call_state == "answered":
            self._answered_by_camera = False
            self._cancel_mic_watchdog()
            _LOGGER.info("%s; hanging up SIP call", reason)
            try:
                await self._manager.async_hangup()
            except Exception as err:
                _LOGGER.debug("SIP hangup (%s) failed: %s", reason, err)

    def on_call_started(self, remote_sdp: str) -> None:
        """Reset per-call counters when a new incoming SIP INVITE arrives."""
        _, video_pt, _ = _extract_video_sdp_params(remote_sdp)
        self._video_pt = video_pt
        self._answered_by_camera = False
        self._cancel_mic_watchdog()
        self._last_mic_rtp_ts = 0.0
        self._received_real_audio = False
        self._received_real_video = False
        self.video_packets_received = 0
        self.audio_packets_received = 0
        self.audio_packets_sent = 0
        self._out_ssrc = random.randint(1, 0xFFFFFFFF)
        self._out_seq = random.randint(0, 0xFFFF)
        self._out_ts = random.randint(0, 0x7FFFFFFF)

    def on_call_ended(self) -> None:
        """Notify connected /media and /backchannel RTSP clients when the SIP call ends."""
        self._answered_by_camera = False
        self._cancel_mic_watchdog()
        for client in list(self._media_clients):
            client.closed = True
            try:
                client.writer.close()
            except Exception:
                pass
        self._media_clients.clear()
        for bc_writer in list(self._backchannel_writers):
            try:
                bc_writer.close()
            except Exception:
                pass
        self._backchannel_writers.clear()

    async def async_on_camera_closed(self) -> None:
        """Hang up an answered call when the last HA WebRTC camera session closes."""
        await self._async_hangup_from_camera("Virtual indoor camera closed")

    # ------------------------------------------------------------------
    # Doorbell UDP RTP -> go2rtc /media RTSP
    # ------------------------------------------------------------------

    def _on_doorbell_rtp(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) < 12 or (data[0] & 0xC0) != 0x80:
            _LOGGER.debug(
                "SIP RTP ignored non-RTP datagram from %s:%d (%d bytes)", addr[0], addr[1], len(data)
            )
            return
        pt = data[1] & 0x7F
        is_audio = pt in (0, 8)
        is_video = (not is_audio) and (pt == self._video_pt or pt >= 96)
        if not is_audio and not is_video:
            _LOGGER.debug(
                "SIP RTP ignored unexpected PT=%d from %s:%d (%d bytes)",
                pt,
                addr[0],
                addr[1],
                len(data),
            )
            return

        if is_audio:
            first_audio = not self._received_real_audio
            self._received_real_audio = True
            self.audio_packets_received += 1
            if first_audio:
                _LOGGER.info(
                    "SIP RTP receiving doorbell audio from %s:%d (PT=%d, %d bytes, clients=%d)",
                    addr[0],
                    addr[1],
                    pt,
                    len(data),
                    len(self._media_clients),
                )
                self._manager._notify()
            elif self.audio_packets_received % 50 == 0:
                self._manager._notify()
        else:
            first_video = not self._received_real_video
            self._received_real_video = True
            self.video_packets_received += 1
            if first_video:
                nal = data[12] & 0x1F if len(data) > 12 else -1
                _LOGGER.info(
                    "SIP RTP receiving doorbell video from %s:%d (PT=%d, NAL=%d, %d bytes, clients=%d)",
                    addr[0],
                    addr[1],
                    pt,
                    nal,
                    len(data),
                    len(self._media_clients),
                )
                self._manager._notify()
            elif self.video_packets_received % 100 == 0:
                self._manager._notify()

        if not self._media_clients:
            return

        pkt_len = len(data)
        if pkt_len > 65535:
            return

        for client in list(self._media_clients):
            if client.closed or not client.playing or client.writer.is_closing():
                continue
            ch = client.audio_ch if is_audio else client.video_ch
            if ch is None:
                continue
            try:
                client.writer.write(b"$" + struct.pack("!BH", ch, pkt_len) + data)
            except Exception:
                client.closed = True
                self._media_clients.discard(client)

    # ------------------------------------------------------------------
    # Browser mic (go2rtc /backchannel) -> Doorbell UDP RTP
    # ------------------------------------------------------------------

    async def _handle_backchannel_rtp(self, rtp_packet: bytes) -> None:
        """Handle one mic RTP packet from go2rtc: answer if ringing, then forward via UDP RTP."""
        self._last_mic_rtp_ts = asyncio.get_running_loop().time()
        if self._manager.call_state == "ringing":
            async with self._answer_lock:
                if self._manager.call_state == "ringing":
                    _LOGGER.info(
                        "Start two-way audio pressed on virtual indoor camera; answering SIP call"
                    )
                    try:
                        await self._manager.async_answer()
                        self._answered_by_camera = True
                        self._last_mic_rtp_ts = asyncio.get_running_loop().time()
                        self._start_mic_watchdog()
                    except Exception as err:
                        _LOGGER.warning("Failed to answer SIP call on mic start: %s", err)
                        return

        dest = self._manager.active_rtp_audio_dest
        if dest is None or self._rtp_transport is None or self._rtp_transport.is_closing():
            return

        payload = _extract_rtp_payload(rtp_packet)
        if not payload:
            return

        remote_sdp = self._manager.active_remote_sdp
        audio_pt, _ = _extract_audio_pt(remote_sdp)
        header = struct.pack(
            "!BBHII",
            0x80,
            audio_pt & 0x7F,
            self._out_seq & 0xFFFF,
            self._out_ts & 0xFFFFFFFF,
            self._out_ssrc,
        )
        self._out_seq = (self._out_seq + 1) & 0xFFFF
        self._out_ts = (self._out_ts + len(payload)) & 0xFFFFFFFF
        try:
            self._rtp_transport.sendto(header + payload, dest)
            self.audio_packets_sent += 1
            if self.audio_packets_sent == 1:
                _LOGGER.info(
                    "SIP RTP sending mic audio from :%d to %s:%d (PT=%d, %d bytes)",
                    self.audio_port,
                    dest[0],
                    dest[1],
                    audio_pt,
                    len(payload),
                )
                self._manager._notify()
            elif self.audio_packets_sent % 50 == 0:
                self._manager._notify()
        except OSError as err:
            _LOGGER.debug("Failed to send SIP mic RTP packet to %s: %s", dest, err)

    # ------------------------------------------------------------------
    # Loopback RTSP Server (/media and /backchannel)
    # ------------------------------------------------------------------

    async def _read_rtsp_request(
        self, reader: asyncio.StreamReader, first_byte: bytes = b""
    ) -> tuple[str, str, dict[str, str]] | None:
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
        status: str = "200 OK",
    ) -> None:
        lines = [f"RTSP/1.0 {status}", f"CSeq: {cseq}"]
        if extra_headers:
            lines.extend(extra_headers)
        if body:
            lines.append(f"Content-Length: {len(body)}")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + body
        writer.write(raw)
        await writer.drain()

    async def _keepalive_loop(
        self, client: _MediaRtspClient, audio_pt: int, video_pt: int
    ) -> None:
        """Send gentle G.711 silence + minimal black H.264 IDR until real doorbell RTP arrives."""
        aud_ssrc = random.randint(1, 0xFFFFFFFF)
        aud_seq = random.randint(0, 0xFFFF)
        aud_ts = random.randint(0, 0x7FFFFFFF)
        vid_ssrc = random.randint(1, 0xFFFFFFFF)
        vid_seq = random.randint(0, 0xFFFF)
        vid_ts = random.randint(0, 0x7FFFFFFF)
        silence = (b"\xd5" if audio_pt == 8 else b"\xff") * 160
        tick = 0
        try:
            while (
                not client.closed
                and client.playing
                and not client.writer.is_closing()
                and (not self._received_real_audio or not self._received_real_video)
            ):
                wrote = False
                if not self._received_real_audio and client.audio_ch is not None:
                    pkt = (
                        struct.pack(
                            "!BBHII",
                            0x80,
                            audio_pt & 0x7F,
                            aud_seq & 0xFFFF,
                            aud_ts & 0xFFFFFFFF,
                            aud_ssrc,
                        )
                        + silence
                    )
                    client.writer.write(
                        b"$" + struct.pack("!BH", client.audio_ch, len(pkt)) + pkt
                    )
                    aud_seq = (aud_seq + 1) & 0xFFFF
                    aud_ts = (aud_ts + 160) & 0xFFFFFFFF
                    wrote = True

                # Send a minimal 16x16 black H.264 SPS+PPS+IDR every 0.5s (25 ticks)
                if (
                    not self._received_real_video
                    and client.video_ch is not None
                    and tick % 25 == 0
                ):
                    for idx, nal in enumerate(
                        (_PLACEHOLDER_SPS, _PLACEHOLDER_PPS, _PLACEHOLDER_IDR)
                    ):
                        marker = 0x80 if idx == 2 else 0x00
                        vpkt = (
                            struct.pack(
                                "!BBHII",
                                0x80,
                                marker | (video_pt & 0x7F),
                                vid_seq & 0xFFFF,
                                vid_ts & 0xFFFFFFFF,
                                vid_ssrc,
                            )
                            + nal
                        )
                        client.writer.write(
                            b"$" + struct.pack("!BH", client.video_ch, len(vpkt)) + vpkt
                        )
                        vid_seq = (vid_seq + 1) & 0xFFFF
                    vid_ts = (vid_ts + 45000) & 0xFFFFFFFF
                    wrote = True

                if wrote:
                    await client.writer.drain()
                tick += 1
                await asyncio.sleep(0.02)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError, OSError):
            pass

    async def _handle_rtsp_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        session_id = os.urandom(4).hex()
        is_backchannel = False
        backchannel_rtp_ch = 0
        media_client = _MediaRtspClient(writer=writer)
        silence_task: Optional[asyncio.Task] = None

        try:
            while True:
                first = await reader.read(1)
                if not first:
                    break

                if first == b"$":
                    hdr = await reader.readexactly(3)
                    ch = hdr[0]
                    pkt_len = struct.unpack("!H", hdr[1:3])[0]
                    pkt = await reader.readexactly(pkt_len)
                    if is_backchannel and ch == backchannel_rtp_ch and pkt:
                        await self._handle_backchannel_rtp(pkt)
                    continue

                req = await self._read_rtsp_request(reader, first)
                if req is None:
                    break
                method, uri, headers = req
                cseq = headers.get("cseq", "1")
                if "/backchannel" in uri:
                    is_backchannel = True
                _LOGGER.debug(
                    "SIP media RTSP <<< %s %s (cseq=%s, backchannel=%s)",
                    method,
                    uri,
                    cseq,
                    is_backchannel,
                )

                if method == "OPTIONS":
                    await self._send_rtsp_response(
                        writer,
                        cseq,
                        ["Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER"],
                    )
                elif method == "DESCRIBE":
                    if not self._manager.has_active_call:
                        _LOGGER.debug(
                            "SIP media RTSP >>> 404 Not Found for %s (no active SIP call)", uri
                        )
                        await self._send_rtsp_response(writer, cseq, status="404 Not Found")
                        break
                    remote_sdp = self._manager.active_remote_sdp
                    audio_pt, audio_codec = _extract_audio_pt(remote_sdp)
                    if is_backchannel:
                        sdp_lines = [
                            "v=0",
                            "o=- 0 0 IN IP4 127.0.0.1",
                            "s=Hikvision SIP Backchannel",
                            "c=IN IP4 127.0.0.1",
                            "t=0 0",
                            f"m=audio 0 RTP/AVP {audio_pt}",
                            f"a=rtpmap:{audio_pt} {audio_codec}/8000",
                            "a=sendonly",
                            "a=control:track1",
                        ]
                        base = f"{self.backchannel_rtsp_url}/"
                    else:
                        has_video, video_pt, video_fmtp = _extract_video_sdp_params(remote_sdp)
                        self._video_pt = video_pt
                        if "sprop-parameter-sets" not in video_fmtp.lower():
                            video_fmtp = f"{video_fmtp};sprop-parameter-sets={_PLACEHOLDER_SPROP}"
                        sdp_lines = [
                            "v=0",
                            "o=- 0 0 IN IP4 127.0.0.1",
                            "s=Hikvision SIP Media",
                            "c=IN IP4 127.0.0.1",
                            "t=0 0",
                        ]
                        if has_video:
                            sdp_lines.extend(
                                [
                                    f"m=video 0 RTP/AVP {video_pt}",
                                    f"a=rtpmap:{video_pt} H264/90000",
                                    f"a=fmtp:{video_pt} {video_fmtp}",
                                    "a=recvonly",
                                    "a=control:track1",
                                ]
                            )
                        sdp_lines.extend(
                            [
                                f"m=audio 0 RTP/AVP {audio_pt}",
                                f"a=rtpmap:{audio_pt} {audio_codec}/8000",
                                "a=recvonly",
                                "a=control:track2",
                            ]
                        )
                        base = f"{self.media_rtsp_url}/"
                    sdp = ("\r\n".join(sdp_lines) + "\r\n").encode("ascii")
                    await self._send_rtsp_response(
                        writer,
                        cseq,
                        ["Content-Type: application/sdp", f"Content-Base: {base}"],
                        body=sdp,
                    )
                elif method == "SETUP":
                    transport = headers.get("transport", "RTP/AVP/TCP;unicast;interleaved=0-1")
                    m = re.search(r"interleaved=(\d+)", transport)
                    ch = int(m.group(1)) if m else 0
                    if is_backchannel:
                        backchannel_rtp_ch = ch
                    elif "track1" in uri:
                        media_client.video_ch = ch
                    else:
                        media_client.audio_ch = ch
                    reply_transport = f"RTP/AVP/TCP;unicast;interleaved={ch}-{ch + 1}"
                    await self._send_rtsp_response(
                        writer,
                        cseq,
                        [f"Transport: {reply_transport}", f"Session: {session_id}"],
                    )
                elif method == "PLAY":
                    await self._send_rtsp_response(writer, cseq, [f"Session: {session_id}"])
                    if is_backchannel:
                        self._backchannel_writers.add(writer)
                    else:
                        media_client.playing = True
                        self._media_clients.add(media_client)
                        audio_pt, _ = _extract_audio_pt(self._manager.active_remote_sdp)
                        silence_task = asyncio.create_task(
                            self._keepalive_loop(media_client, audio_pt, self._video_pt)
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
            _LOGGER.debug("SIP media RTSP client ended: %s", err)
        finally:
            media_client.closed = True
            self._media_clients.discard(media_client)
            if is_backchannel:
                self._backchannel_writers.discard(writer)
                if self._answered_by_camera and self._manager.call_state == "answered":
                    asyncio.create_task(
                        self._async_hangup_from_camera("Two-way audio backchannel closed")
                    )
            if silence_task and not silence_task.done():
                silence_task.cancel()
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
