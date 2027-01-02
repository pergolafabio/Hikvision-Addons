"""Camera platform for Hikvision Doorbell with native HA 2026.11+ two-way audio via go2rtc + ISAPI."""

from __future__ import annotations

import datetime
import logging
import time
from typing import Any
from urllib.parse import quote

from homeassistant.components.camera import (
    Camera,
    CameraEntityFeature,
    WebRTCAnswer,
    WebRTCCandidate,
    WebRTCError,
    WebRTCMessage,
    WebRTCSendMessage,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

try:
    from webrtc_models import RTCIceCandidateInit
except ImportError:
    RTCIceCandidateInit = Any  # type: ignore[assignment,misc]

try:
    from homeassistant.components.camera import CameraEntityCapabilities
except ImportError:  # Home Assistant < 2026.11
    CameraEntityCapabilities = None  # type: ignore[assignment,misc]

from . import HikvisionConfigEntry
from .entity import HikvisionDoorbellEntity
from .hub import DoorbellHub
from .isapi_audio import IsapiBackchannelBridge

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1
_CAMERA_STILL_MAX_AGE_SECONDS = 5.0


class HikvisionDoorbellCamera(HikvisionDoorbellEntity, Camera):
    """Hikvision outdoor doorbell camera with RTSP video + ISAPI two-way audio via HA's go2rtc."""

    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_use_stream_for_stills = False

    def __init__(self, hub: DoorbellHub) -> None:
        Camera.__init__(self)
        HikvisionDoorbellEntity.__init__(self, hub, "camera", "Camera")
        if CameraEntityCapabilities is not None:
            self._attr_camera_entity_capabilities = CameraEntityCapabilities(
                two_way_audio=True
            )
        self._webrtc_sessions: dict[str, Any] = {}
        self._pending_candidates: dict[str, list[RTCIceCandidateInit]] = {}
        self._audio_bridge: IsapiBackchannelBridge | None = None
        self._cached_image: bytes | None = None
        self._cached_image_time: float = 0.0

    async def async_will_remove_from_hass(self) -> None:
        """Clean up local RTSP->ISAPI two-way audio bridge on unload."""
        await super().async_will_remove_from_hass()
        if self._audio_bridge is not None:
            await self._audio_bridge.async_stop()
            self._audio_bridge = None

    @property
    def _stream_identifier(self) -> str:
        safe_serial = "".join(
            ch if ch.isalnum() or ch == "_" else "_"
            for ch in self._hub.serial_number.lower()
        )
        return f"hikvision_doorbell_{safe_serial}"

    def _encoded_credentials(self) -> tuple[str, str]:
        user = quote(self._hub.config.username, safe="")
        pwd = quote(self._hub.config.password, safe="")
        return user, pwd

    @property
    def _rtsp_url(self) -> str:
        user, pwd = self._encoded_credentials()
        return f"rtsp://{user}:{pwd}@{self._hub.config.ip}:554/Streaming/Channels/101"

    @property
    def _isapi_audio_url(self) -> str:
        user, pwd = self._encoded_credentials()
        return f"isapi://{user}:{pwd}@{self._hub.config.ip}:80/"

    async def stream_source(self) -> str | None:
        """Return the RTSP stream URL (used as fallback if go2rtc is unavailable)."""
        return self._rtsp_url

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a fresh JPEG snapshot from the doorbell (reusing stills for up to 5 s)."""
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        snap_time = self._hub.latest_snapshot_time
        if (
            self._hub.latest_snapshot_bytes
            and snap_time is not None
            and (now_utc - snap_time).total_seconds() <= _CAMERA_STILL_MAX_AGE_SECONDS
        ):
            return self._hub.latest_snapshot_bytes

        now_mono = time.monotonic()
        if (
            self._cached_image is not None
            and (now_mono - self._cached_image_time) <= _CAMERA_STILL_MAX_AGE_SECONDS
        ):
            return self._cached_image

        try:
            fresh = await self._hub.async_fetch_snapshot()
        except Exception as err:
            _LOGGER.debug("Fresh camera snapshot failed for %s: %s", self._hub.config.name, err)
            fresh = None

        if fresh:
            self._cached_image = fresh
            self._cached_image_time = time.monotonic()
            return fresh

        return self._cached_image or self._hub.latest_snapshot_bytes

    def _get_go2rtc_provider(self) -> Any | None:
        """Return Home Assistant's built-in go2rtc WebRTCProvider if loaded."""
        for entry in self.hass.config_entries.async_entries("go2rtc"):
            provider = getattr(entry, "runtime_data", None)
            if (
                provider is not None
                and hasattr(provider, "_rest_client")
                and hasattr(provider, "_url")
                and hasattr(provider, "_session")
            ):
                return provider
        return None

    async def async_handle_async_webrtc_offer(
        self,
        offer_sdp: str,
        session_id: str,
        send_message: WebRTCSendMessage,
    ) -> None:
        """Handle WebRTC offer via HA's built-in go2rtc with RTSP + ISAPI two-way audio."""
        provider = self._get_go2rtc_provider()
        if provider is None:
            # Fallback to Home Assistant's default WebRTC / stream handling (RTSP only)
            self._pending_candidates.pop(session_id, None)
            await super().async_handle_async_webrtc_offer(offer_sdp, session_id, send_message)
            return

        try:
            from go2rtc_client.exceptions import Go2RtcClientError
            from go2rtc_client.ws import (
                Go2RtcWsClient,
                ReceiveMessages,
                WebRTCAnswer as Go2RtcAnswer,
                WebRTCCandidate as Go2RtcCandidate,
                WebRTCOffer as Go2RtcOffer,
                WsError,
            )
        except ImportError:
            self._pending_candidates.pop(session_id, None)
            await super().async_handle_async_webrtc_offer(offer_sdp, session_id, send_message)
            return

        self._pending_candidates.setdefault(session_id, [])
        stream_id = self._stream_identifier

        # Detect whether the connected go2rtc instance has the `isapi` module enabled
        # (HA's built-in go2rtc disables `isapi`, so we transparently bridge via local RTSP backchannel)
        supports_isapi = False
        try:
            schemes = await provider._rest_client.schemes.list()
            supports_isapi = "isapi" in schemes
        except Exception as err:
            _LOGGER.debug("Could not query go2rtc schemes (%r); assuming built-in go2rtc", err)

        rtsp_no_backchannel = f"{self._rtsp_url}#backchannel=0"
        if supports_isapi:
            backchannel_url = self._isapi_audio_url
        else:
            if self._audio_bridge is None:
                self._audio_bridge = IsapiBackchannelBridge(
                    self._hub.config.ip,
                    self._hub.config.username,
                    self._hub.config.password,
                )
            await self._audio_bridge.async_start()
            backchannel_url = self._audio_bridge.rtsp_url

        candidate_source_sets = [
            [
                rtsp_no_backchannel,
                backchannel_url,
                f"ffmpeg:{stream_id}#audio=opus#query=log_level=debug",
            ],
            [
                rtsp_no_backchannel,
                backchannel_url,
            ],
            [
                self._rtsp_url,
                f"ffmpeg:{stream_id}#audio=opus#query=log_level=debug",
            ],
        ]

        last_err: Exception | None = None
        registered = False
        for sources in candidate_source_sets:
            try:
                await provider._rest_client.streams.add(stream_id, sources)
                registered = True
                break
            except (Go2RtcClientError, Exception) as err:
                last_err = err
                redacted = repr(err).replace(self._hub.config.password, "***")
                _LOGGER.warning(
                    "go2rtc streams.add failed for %s (%d sources): %s",
                    self._hub.config.name,
                    len(sources),
                    redacted,
                )

        if not registered:
            self._pending_candidates.pop(session_id, None)
            redacted = str(last_err).replace(self._hub.config.password, "***") if last_err else "unknown error"
            send_message(
                WebRTCError(
                    "go2rtc_webrtc_offer_failed",
                    f"Unable to register Hikvision stream in go2rtc: {redacted}",
                )
            )
            return

        ws_client = Go2RtcWsClient(provider._session, provider._url, source=stream_id)
        self._webrtc_sessions[session_id] = ws_client

        @callback
        def on_messages(message: ReceiveMessages) -> None:
            value: WebRTCMessage
            if isinstance(message, Go2RtcCandidate):
                value = WebRTCCandidate(RTCIceCandidateInit(message.candidate))
            elif isinstance(message, Go2RtcAnswer):
                value = WebRTCAnswer(message.sdp)
            elif isinstance(message, WsError):
                value = WebRTCError("go2rtc_webrtc_offer_failed", message.error)
            else:
                return
            send_message(value)

        ws_client.subscribe(on_messages)
        config = self.async_get_webrtc_client_configuration()
        await ws_client.send(Go2RtcOffer(offer_sdp, config.configuration.ice_servers))
        for pending in self._pending_candidates.pop(session_id, []):
            await ws_client.send(Go2RtcCandidate(pending.candidate))

    async def async_on_webrtc_candidate(
        self, session_id: str, candidate: RTCIceCandidateInit
    ) -> None:
        """Forward (or buffer early) browser ICE candidates to go2rtc WebRTC session."""
        ws_client = self._webrtc_sessions.get(session_id)
        if ws_client is None:
            if session_id in self._pending_candidates or self._get_go2rtc_provider() is not None:
                self._pending_candidates.setdefault(session_id, []).append(candidate)
                return
            await super().async_on_webrtc_candidate(session_id, candidate)
            return

        from go2rtc_client.ws import WebRTCCandidate as Go2RtcCandidate

        await ws_client.send(Go2RtcCandidate(candidate.candidate))

    @callback
    def close_webrtc_session(self, session_id: str) -> None:
        """Close the go2rtc WebRTC session."""
        self._pending_candidates.pop(session_id, None)
        ws_client = self._webrtc_sessions.pop(session_id, None)
        if ws_client is not None:
            self.hass.async_create_task(ws_client.close())
        else:
            super().close_webrtc_session(session_id)


class HikvisionVirtualIndoorCamera(HikvisionDoorbellEntity, Camera):
    """SIP-only camera with two-way audio for Virtual Indoor Extension / Station devices.

    Streams H.264 video + G.711 two-way audio purely from SIP-negotiated UDP RTP
    via HA's built-in go2rtc (no RTSP connection or admin password on the doorstation).
    Pressing Start Two-Way Audio during an incoming ring answers the SIP call.
    """

    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_use_stream_for_stills = False

    def __init__(self, hub: DoorbellHub) -> None:
        Camera.__init__(self)
        HikvisionDoorbellEntity.__init__(
            self,
            hub,
            "indoor_ext_camera",
            "SIP Camera",
            device_info=hub.extension_device_info,
            always_available=True,
        )
        if CameraEntityCapabilities is not None:
            self._attr_camera_entity_capabilities = CameraEntityCapabilities(
                two_way_audio=True
            )
        self._webrtc_sessions: dict[str, Any] = {}
        self._pending_candidates: dict[str, list[RTCIceCandidateInit]] = {}

    @property
    def _stream_identifier(self) -> str:
        safe_serial = "".join(
            ch if ch.isalnum() or ch == "_" else "_"
            for ch in self._hub.serial_number.lower()
        )
        return f"hikvision_sip_{safe_serial}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        ext = self._hub.indoor_extension
        if ext is None:
            return {}
        attrs: dict[str, Any] = {
            "call_state": ext.call_state,
            "originator": ext.call_attributes.get("originator"),
        }
        bridge = ext.media_bridge
        if bridge is not None:
            attrs["sip_media_active"] = bridge.media_active
            attrs["video_packets_received"] = bridge.video_packets_received
            attrs["audio_packets_received"] = bridge.audio_packets_received
            attrs["audio_packets_sent"] = bridge.audio_packets_sent
        return attrs

    async def stream_source(self) -> str | None:
        """Return local SIP media loopback RTSP URL only when a SIP call is active."""
        ext = self._hub.indoor_extension
        if ext is None or not ext.has_active_call:
            return None
        bridge = await ext.async_ensure_media_bridge()
        return bridge.media_rtsp_url

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """No idle RTSP still; SIP video streams during an active call."""
        return None

    def _get_go2rtc_provider(self) -> Any | None:
        """Return Home Assistant's built-in go2rtc WebRTCProvider if loaded."""
        for entry in self.hass.config_entries.async_entries("go2rtc"):
            provider = getattr(entry, "runtime_data", None)
            if (
                provider is not None
                and hasattr(provider, "_rest_client")
                and hasattr(provider, "_url")
                and hasattr(provider, "_session")
            ):
                return provider
        return None

    async def async_handle_async_webrtc_offer(
        self,
        offer_sdp: str,
        session_id: str,
        send_message: WebRTCSendMessage,
    ) -> None:
        """Open SIP media WebRTC stream during an active incoming call (Option A)."""
        ext = self._hub.indoor_extension
        if ext is None or not ext.has_active_call:
            self._pending_candidates.pop(session_id, None)
            send_message(
                WebRTCError(
                    "no_active_call",
                    "No incoming SIP call active. Open this camera when the doorbell rings and press Start two-way audio to answer.",
                )
            )
            return

        provider = self._get_go2rtc_provider()
        if provider is None:
            self._pending_candidates.pop(session_id, None)
            send_message(
                WebRTCError(
                    "go2rtc_unavailable",
                    "Home Assistant's go2rtc integration is required for SIP two-way audio.",
                )
            )
            return

        try:
            from go2rtc_client.exceptions import Go2RtcClientError
            from go2rtc_client.ws import (
                Go2RtcWsClient,
                ReceiveMessages,
                WebRTCAnswer as Go2RtcAnswer,
                WebRTCCandidate as Go2RtcCandidate,
                WebRTCOffer as Go2RtcOffer,
                WsError,
            )
        except ImportError:
            self._pending_candidates.pop(session_id, None)
            send_message(
                WebRTCError(
                    "go2rtc_unavailable",
                    "go2rtc_client is not installed in this Home Assistant environment.",
                )
            )
            return

        self._pending_candidates.setdefault(session_id, [])
        bridge = await ext.async_ensure_media_bridge()
        stream_id = self._stream_identifier

        sources = [
            f"{bridge.media_rtsp_url}#backchannel=0",
            bridge.backchannel_rtsp_url,
        ]
        _LOGGER.debug(
            "Registering SIP camera go2rtc stream %s with sources %s (call_state=%s, rtp_port=%d)",
            stream_id,
            sources,
            ext.call_state,
            bridge.audio_port,
        )
        try:
            await provider._rest_client.streams.add(stream_id, sources)
        except (Go2RtcClientError, Exception) as err:
            self._pending_candidates.pop(session_id, None)
            _LOGGER.warning("Unable to register SIP media stream %s in go2rtc: %s", stream_id, err)
            send_message(
                WebRTCError(
                    "go2rtc_webrtc_offer_failed",
                    f"Unable to register SIP media stream in go2rtc: {err}",
                )
            )
            return

        ws_client = Go2RtcWsClient(provider._session, provider._url, source=stream_id)
        self._webrtc_sessions[session_id] = ws_client

        @callback
        def on_messages(message: ReceiveMessages) -> None:
            value: WebRTCMessage
            if isinstance(message, Go2RtcCandidate):
                value = WebRTCCandidate(RTCIceCandidateInit(message.candidate))
            elif isinstance(message, Go2RtcAnswer):
                _LOGGER.debug("SIP camera %s received WebRTC SDP answer from go2rtc", stream_id)
                value = WebRTCAnswer(message.sdp)
            elif isinstance(message, WsError):
                _LOGGER.warning("SIP camera %s go2rtc WebRTC error: %s", stream_id, message.error)
                value = WebRTCError("go2rtc_webrtc_offer_failed", message.error)
            else:
                return
            send_message(value)

        ws_client.subscribe(on_messages)
        config = self.async_get_webrtc_client_configuration()
        await ws_client.send(Go2RtcOffer(offer_sdp, config.configuration.ice_servers))
        for pending in self._pending_candidates.pop(session_id, []):
            await ws_client.send(Go2RtcCandidate(pending.candidate))

    async def async_on_webrtc_candidate(
        self, session_id: str, candidate: RTCIceCandidateInit
    ) -> None:
        """Forward (or buffer early) browser ICE candidates to go2rtc WebRTC session."""
        ws_client = self._webrtc_sessions.get(session_id)
        if ws_client is None:
            if session_id in self._pending_candidates:
                self._pending_candidates.setdefault(session_id, []).append(candidate)
            return

        from go2rtc_client.ws import WebRTCCandidate as Go2RtcCandidate

        await ws_client.send(Go2RtcCandidate(candidate.candidate))

    @callback
    def close_webrtc_session(self, session_id: str) -> None:
        """Close the go2rtc WebRTC session and hang up if this camera answered the SIP call."""
        self._pending_candidates.pop(session_id, None)
        ws_client = self._webrtc_sessions.pop(session_id, None)
        if ws_client is not None:
            self.hass.async_create_task(ws_client.close())
        if not self._webrtc_sessions:
            ext = self._hub.indoor_extension
            if ext is not None and ext.media_bridge is not None:
                self.hass.async_create_task(ext.media_bridge.async_on_camera_closed())


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell camera entities (outdoor stations & virtual indoor SIP devices)."""
    hub: DoorbellHub = entry.runtime_data
    entities: list[Camera] = []
    if not hub.is_indoor and not hub.is_standalone_extension:
        entities.append(HikvisionDoorbellCamera(hub))
    if hub.indoor_extension is not None:
        entities.append(HikvisionVirtualIndoorCamera(hub))
    if entities:
        async_add_entities(entities)
