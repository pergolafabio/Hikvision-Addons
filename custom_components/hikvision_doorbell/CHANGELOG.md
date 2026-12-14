# Changelog (Custom Component)

## 2026.12.0 - 2026-12-14

### Added

- Initial release of the native Home Assistant **Hikvision Doorbell** Custom Component (`custom_components/hikvision_doorbell`) — no MQTT broker or add-on required
- Full feature parity with the Hikvision Doorbell MQTT App (`3.0.37`):
  - UI Config Flow, Reconfigure Flow, Options Flow, Diagnostics (with redacted credentials), and native `hikvision_doorbell.*` services
  - Native **Camera entity with Two-Way Audio** via Home Assistant's built-in `go2rtc` (HA 2026.11+ Labs) — includes a built-in local RTSP-backchannel → Hikvision ISAPI TwoWayAudio bridge (no external `go2rtc` add-on required, and auto-uses direct `isapi://` if an external `go2rtc` is configured)
  - Real-time push events (`event.*` entities + `hikvision_doorbell_event` bus events), call state, online/offline status, outdoor motion binary sensor, and indoor scenes/alarms
  - Door & indoor COM relay switches, outdoor motion detection switch, motion sensitivity slider, audio output & talk volume sliders, outdoor backlight mode select, reboot & call control buttons, snapshots, indoor notices, and audio broadcast
  - Linked `<name> Users` and `<name> Passwords` child devices for outdoor station user/badge & door password management, plus `privacy_mode`
- Isolated HCNetSDK child worker subprocess with automatic `libjemalloc.so.2` preloading for stable operation on Home Assistant OS (Alpine/musl) on `amd64` and `aarch64`
- User-facing `HomeAssistantError` notifications in the UI when any entity action or service call fails
