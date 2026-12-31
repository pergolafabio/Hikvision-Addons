# Hikvision Doorbell (Home Assistant Custom Component)

Native Home Assistant custom integration for **Hikvision Video Intercom** outdoor doorbells and indoor panels using Hikvision's official Device Network SDK (`HCNetSDK`) — connects locally over SDK port `8000` with **no cloud, MQTT broker, or separate App required**.

> **Looking for MQTT or standalone Docker?** A companion [Hikvision Doorbell MQTT App & standalone Docker container](https://github.com/pergolafabio/Hikvision-Addons) is also available in the main repository (for MQTT-based setups, OpenHAB, or standalone Docker).

## Features

- **Native UI Config Flow & Options Flow** (`Settings → Devices & Services → Add Integration → Hikvision Doorbell`)
- **Camera with Two-Way Audio** (outdoor stations): native HA `camera` entity using Home Assistant's built-in `go2rtc` with a built-in RTSP-backchannel → Hikvision ISAPI TwoWayAudio bridge (no external `go2rtc` App required; automatically uses direct `isapi://` if configured with an external `go2rtc`) and `CameraEntityCapabilities(two_way_audio=True)` (enable **Settings → System → Labs → Two-way audio** on HA 2026.11+ over HTTPS)
- **Rich Activity (Logbook) timeline**: detailed door unlocks (method, user, code/badge respecting `privacy_mode`), intercom/ACS/ISAPI alarms (with decoded zone types), rings, motion, button & ISAPI action results, connection status, warnings, and errors directly on the **Device → Activity** card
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
- **Virtual Indoor Extension** (linked child device `<name> Indoor Extension` for primary indoor panels): auto-provisions an indoor extension via ISAPI and registers over SIP so devices without SDK/ISAPI ring events or call controls still get instant push ring events and SIP-based Answer/Reject/Hangup
- **Privacy Mode**: optionally omits badge/card numbers from states, attributes, and logs
- **Native HA Services**: `hikvision_doorbell.send_notice`, `call_isapi`, `call_signal`, `broadcast_audio`, `stop_broadcast`, `take_snapshot`, `unlock_door`

## Example

<p align="center">
   <img src="https://raw.githubusercontent.com/pergolafabio/Hikvision-Addons/main/hikvision-doorbell/assets/outdoor.png" width="500px" alt="Outdoor station entities">
</p>
<p align="center">
   <img src="https://raw.githubusercontent.com/pergolafabio/Hikvision-Addons/main/hikvision-doorbell/assets/indoor.png" width="500px" alt="Indoor station entities">
</p>
<p align="center">
   <img src="https://raw.githubusercontent.com/pergolafabio/Hikvision-Addons/main/hikvision-doorbell/assets/users.png" width="500px" alt="User management entities">
</p>

## Two-Way Audio Requirement

Native two-way audio in Home Assistant (2026.11+) is a Labs feature and must be enabled first:

1. Go to **Settings → System → Labs** and enable **Two-way audio**.
2. Access Home Assistant over **HTTPS** (required by browsers to grant microphone permission).

## Virtual Indoor Extension (Instant Ring & SIP Call Control)

If your device **does not push ring events** over the SDK/ISAPI (for example apartment setups without access to the outdoor station, or models/firmware where `callStatus` polling is otherwise required) — or if your device **does not support ISAPI/SDK `answer`, `reject`, or `hangUp`** — you can let Home Assistant register itself as a **virtual indoor extension** on your primary indoor panel in either of two ways:

#### Option A: Linked to a primary indoor station (automatic ISAPI provisioning)

1. Open your **primary indoor station** under **Settings → Devices & Services → Hikvision Doorbell → Configure**.
2. Enable **Register virtual indoor extension (primary indoor panels only)** (and optionally adjust the **re-register interval** in minutes, default `5`).
3. Save — the integration automatically:
   - Selects the **highest free extension channel** (e.g. channel `5` on DS-KH9310/9510, keeping lower channels free for real physical indoor panels).
   - Provisions the extension via `/ISAPI/System/IOT/channels?format=json` with an auto-generated registration password (no iVMS-4200 or Asterisk needed) and removes the channel cleanly when unloaded or disabled.
   - Keeps a lightweight built-in SIP client registered to the primary panel (port `5065`), while **keeping Hik-Connect and video preview on your physical indoor panels working**.

#### Option B: Standalone Virtual Indoor Extension (SIP only, no SDK)

1. Go to **Settings → Devices & Services → Add Integration → Hikvision Doorbell** (or **Add Device**) and choose **Add Virtual Indoor Extension (SIP)**.
2. Enter your primary indoor station (or outdoor station) IP, SIP port (`5065`), extension/SIP number, serial number (e.g. `Q12345678`), and SIP registration password:
   - **As an extension on a primary indoor station:** use an extension SIP number such as `10000000005` (configured in iVMS-4200 or panel Extension Settings).
   - **As a primary indoor station directly on an outdoor station:** use a primary indoor SIP number such as `10010110001` (first primary indoor) or `10010110002` (second primary indoor), registered manually in iVMS-4200 first.
3. Runs pure Python SIP with **no HCNetSDK connection** required.

### Linked `<name> Indoor Extension` Device Entities

- **Connected** (`binary_sensor`, diagnostic) & **Registration status** (`sensor`, diagnostic): shows live SIP registration state, assigned channel, SIP number, serial, and local port.
- **Call state** (`sensor`): instant push state (`idle`, `ringing`, `answered`, `rejected`, `hangup`) driven by SIP `INVITE` / `CANCEL` / `BYE`.
- **Answer call**, **Reject call**, **Hangup call** (`button`): SIP-based call controls (`200 OK` + SDP, `603 Decline`, `BYE`), plus a **Re-register** config button.
- **Ring** & **Extension event** (`event`) + **Activity (Logbook)**: native HA event entities and timeline entries on the linked device.

### Requirements

- **Option A (automatic ISAPI provisioning)** must be enabled on a **primary indoor station** (not an indoor extension). **Option B (standalone SIP)** can register against either a primary indoor station or directly against an outdoor station.
- **UDP port `5060`** must be free on the Home Assistant host — Hikvision intercom panels hardcode sending incoming SIP `INVITE` packets to port `5060` (so this cannot run simultaneously with Asterisk or another SIP server bound to UDP `5060` on the same host).

## Alpine / Home Assistant OS Support

The integration runs Hikvision's HCNetSDK inside an **isolated child worker subprocess** with:
- `LD_LIBRARY_PATH` pointed at the bundled `sdk/libs/lib-<arch>/` and `HCNetSDKCom/` libraries (`amd64` and `aarch64`), keeping Hikvision's OpenSSL completely isolated from Home Assistant Core.
- `LD_PRELOAD=/usr/local/lib/libjemalloc.so.2` (built into Home Assistant Core) to replace musl's `mallocng` allocator inside the worker, preventing glibc-vs-musl heap crashes inside Hikvision's closed-source SDK.
- A bundled arm64/musl compatibility shim provides the few glibc symbols required by OpenSSL; the real `libuuid.so.1` file satisfies the native `libHCCore.so` dependency.

## Installation

### Option 1: Marketplace (Recommended)

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=pergolafabio&repository=hikvision-doorbell&category=integration)

1. Click the button above — or open **Marketplace** → **⋮** → **Custom repositories** and add `https://github.com/pergolafabio/hikvision-doorbell` with category **Integration**.
2. Download **Hikvision Doorbell** and restart Home Assistant.
3. Go to **Settings → Devices & Services → Add Integration** and search for **Hikvision Doorbell**.

### Option 2: Manual

1. Download `hikvision_doorbell.zip` from the [latest GitHub Release](https://github.com/pergolafabio/hikvision-doorbell/releases) (or copy `custom_components/hikvision_doorbell` from this repository) into your Home Assistant `/config/custom_components/` directory.
2. Restart Home Assistant.
3. Go to **Settings → Devices & Services → Add Integration** and search for **Hikvision Doorbell**.

## Supported devices

These devices have been reported to be working by other HA users.
If your device is not on the list, we are happy to include it — just [open an issue here](https://github.com/pergolafabio/hikvision-doorbell/issues) on GitHub and let us know which device you have.

- DS-KV8413
- DS-KD8003
- DS-KV8113
- DS-KV8213
- DS-KV6113
- DS-K1T34X
- DS-K1T67X
- DS-K1T670M
- DS-KB8113
- DS-KV9503 (no call event)
- DS-K1T344
- Rebranded devices confirmed working, such as VDM10 made by Metzler
- *This is just a confirmed list — other Hikvision intercom / indoor stations (e.g. DS-KH6320, DS-KH9310, DS-KH9510) are likely working too.*
- DS-KV8102-IM (First generation not supported, only open lock works)
- DS-K1T502DBFWX (Not supported)
- DS-HD1 and DS-HD2 (Not supported / no ISAPI)

## Additional resources

- [Home Assistant community forum](https://community.home-assistant.io/t/hikvision-doorbell-videointercom-integration/532796)

## Contributing

This is an active open-source project. We are always open to people who want to use the code or contribute to it. Thank you for being involved! :heart_eyes:

### Contributors

<a href="https://github.com/pergolafabio/Hikvision-Addons/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=pergolafabio/Hikvision-Addons" />
</a>

Made with [contrib.rocks](https://contrib.rocks).

## Donations

Like my work? You can always [send me a donation](https://paypal.me/pergolafabio).

## Credits

This project was initially inspired by [this script](https://github.com/laszlojakab/hikvision-intercom-python-demo).
