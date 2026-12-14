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

## Two-Way Audio Requirement

Native two-way audio in Home Assistant (2026.11+) is a Labs feature and must be enabled first:

1. Go to **Settings → System → Labs** and enable **Two-way audio**.
2. Access Home Assistant over **HTTPS** (required by browsers to grant microphone permission).

## Alpine / Home Assistant OS Support

The integration runs Hikvision's HCNetSDK inside an **isolated child worker subprocess** with:
- `LD_LIBRARY_PATH` pointed at the bundled `sdk/libs/lib-<arch>/` and `HCNetSDKCom/` libraries (`amd64` and `aarch64`), keeping Hikvision's OpenSSL completely isolated from Home Assistant Core.
- `LD_PRELOAD=/usr/local/lib/libjemalloc.so.2` (built into Home Assistant Core) to replace musl's `mallocng` allocator inside the worker, preventing glibc-vs-musl heap crashes inside Hikvision's closed-source SDK.

## Installation

### Option 1: Marketplace (Recommended)

1. Open **Marketplace** in Home Assistant.
2. Click the three-dot menu (**⋮**) → **Custom repositories**.
3. Add `https://github.com/pergolafabio/Hikvision-Addons` with category **Integration**.
4. Search for **Hikvision Doorbell** in Marketplace and click **Download**.
5. Restart Home Assistant.
6. Go to **Settings → Devices & Services → Add Integration** and search for **Hikvision Doorbell**.

### Option 2: Manual

1. Download `hikvision_doorbell.zip` from the latest GitHub Release (or copy `custom_components/hikvision_doorbell` from this repository) into your Home Assistant `/config/custom_components/` directory.
2. Restart Home Assistant.
3. Go to **Settings → Devices & Services → Add Integration** and search for **Hikvision Doorbell**.
