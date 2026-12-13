# Hikvision Doorbell (Home Assistant Custom Component)

Native Home Assistant custom integration for Hikvision Video Intercom doorbells and indoor stations using the Hikvision HCNetSDK — **no MQTT broker or add-on required**.

## Features (100% parity with the Add-on)

- **Native UI Config Flow & Options Flow** (`Settings → Devices & Services → Add Integration → Hikvision Doorbell`)
- **Camera with Two-Way Audio** (outdoor stations): native HA `camera` entity using Home Assistant's built-in `go2rtc` with dual sources (`rtsp://` video/audio + `isapi://` two-way talk backchannel) and `CameraEntityCapabilities(two_way_audio=True)` (enable **Settings → System → Labs → Two-way audio** on HA 2026.11+ over HTTPS)
- **Sensors**: Call state (push + optional polling), Online state (SDK exception callback), Indoor Scene & Alarm sensors
- **Binary Sensor**: Outdoor Motion sensor (auto-resets after 15s)
- **Event Entities** (native HA `event.*` + `hikvision_doorbell_event` bus events): Ring, Video intercom alarm, Video intercom event, Access control alarm, ISAPI alarm, Motion detection
- **Image Entity**: Latest Snapshot (manual `Take Snapshot`, auto-snapshot on ring, and unlock/auth event snapshots)
- **Switches**: Door 1/2 relays (momentary), Indoor COM 1/2 relays, Outdoor Motion detection enable/disable
- **Buttons**: Reboot, Answer/Reject/Hangup call, Caller info, Call status, Take Snapshot, Indoor Scenes (`At home`, `Go out`, `Go to bed`, `Custom`, `Alarm on`, `Alarm off`), Indoor `Send notice`, `Call On`/`Off`, `Broadcast On`/`Off`
- **Selects**: Outdoor Backlight Mode (`on`/`off`/`auto`)
- **Numbers (Sliders)**: Audio output volume, Talk volume, Outdoor Motion sensitivity
- **Texts**: ISAPI request (`METHOD URL [BODY]`), Indoor Notice text/JPEG, Broadcast Audio Path (auto-restored across restarts)
- **User & Door Password Management** (linked child devices `<name> Users` and `<name> Passwords` for supported outdoor stations): full CRUD for users, multi-badge numbers, Lock 1/2, native HA `datetime` validity start/end, and public door password slots
- **Privacy Mode**: optionally omits badge/card numbers from states, attributes, and logs
- **Native HA Services**: `hikvision_doorbell.send_notice`, `call_isapi`, `call_signal`, `broadcast_audio`, `stop_broadcast`, `take_snapshot`, `unlock_door`

## Alpine / Home Assistant OS Support

The bundled `libssl.so` binaries for both `amd64` and `aarch64` are pre-patched with `patchelf --set-rpath '$ORIGIN'` so the Hikvision HCNetSDK can load its bundled `libcrypto.so` directly inside Home Assistant OS without requiring manual patching or `LD_LIBRARY_PATH`.

## Installation

1. Copy `custom_components/hikvision_doorbell` into your Home Assistant `/config/custom_components/` directory.
2. Restart Home Assistant.
3. Go to **Settings → Devices & Services → Add Integration** and search for **Hikvision Doorbell**.
