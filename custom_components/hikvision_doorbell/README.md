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

> **Troubleshooting progressive video/audio latency (e.g. DS-KV6133-WME1):** If native WebRTC two-way audio develops progressive video latency, open your outdoor station's web UI (**Configuration → Video/Audio → Audio**) and verify that **Audio Encoding** is set to **G.711ulaw** (or G.711alaw) and **Audio Sampling Rate** is **8 kHz** rather than `16 kHz`.

## Virtual Indoor Station / Extension (Instant Ring & SIP Call Control)

If your device **does not push ring events** over the SDK/ISAPI (for example apartment setups without access to the outdoor station, or models/firmware where `callStatus` polling is otherwise required) — or if your device **does not support ISAPI/SDK `answer`, `reject`, or `hangUp`** — Home Assistant can register itself over SIP in two roles depending on which device you target:

| Mode | Registers on | Typical SIP number | When to use |
| --- | --- | --- | --- |
| **Virtual Indoor Extension** | **Primary indoor station** (e.g. DS-KH9310 / DS-KH9510) | `10000000005` (ext. 5) | You have a primary indoor station — all calls to your indoor station also ring HA while keeping Hik-Connect & physical panel video working. |
| **Virtual Indoor Station** *(not extension)* | **Outdoor station** (e.g. DS-KD8003) | `10010110001` (1st primary indoor), `10010110002` (2nd) | You want to register directly on the outdoor station (e.g. no physical indoor station, or a separate room on the outdoor station). |

#### Option A: Automatic ISAPI + SIP provisioning (recommended, no iVMS-4200 needed)

- **On a primary indoor station:** Open **Settings → Devices & Services → Hikvision Doorbell → Configure** and enable **Register virtual indoor extension (primary indoor panels only)**. HA picks the highest free extension channel (e.g. channel `5`, `10000000005`), provisions it via `/ISAPI/System/IOT/channels?format=json`, creates a linked `<name> Indoor Extension` device, and cleans it up automatically when unchecked or unloaded.
- **On an outdoor station:** Open **Configure** on your outdoor station and enable **Register virtual indoor station (SIP, on outdoor station)**. HA queries existing indoor stations via `/ISAPI/System/IOT/channels/status/searchTask?format=json`, picks the next free room (e.g. Room 1 → `10010110001`, Room 2 → `10010110002`), provisions it via `/ISAPI/System/IOT/channels?format=json`, creates a linked `<name> Virtual Indoor` device, and cleans it up automatically when unchecked or unloaded.

#### Option B: Standalone SIP device (no SDK required)

Go to **Settings → Devices & Services → Add Integration → Hikvision Doorbell** (or **Add Device**) and choose:

- **Add Virtual Indoor Extension (SIP, on primary indoor)** — registers on your **primary indoor station** (prefilled with `10000000005` / `Q12345678`, port `5065`). Register the extension manually in iVMS-4200 first on newer panels.
- **Add Virtual Indoor Station (SIP, on outdoor station)** — registers directly on your **outdoor station** (prefilled with `10010110001` / `J11222333`, port `5065`; use `10010110002` if a first primary indoor station already exists). Either register it manually in iVMS-4200 first, **or** check **Auto-register on outdoor station via HTTP ISAPI (port 80)** to let Home Assistant automatically create and clean up the channel over HTTP port `80` with **no SDK and no iVMS-4200 required** (automatically falling back to the next free room like `10010110002` if Room 1 is already occupied).

### Virtual Indoor Device Entities

- **Connected** (`binary_sensor`, diagnostic) & **Registration status** (`sensor`, diagnostic): shows live SIP registration state, assigned channel, SIP number, serial, and local port.
- **Call state** (`sensor`): instant push state (`idle`, `ringing`, `answered`, `rejected`, `hangup`) driven by SIP `INVITE` / `CANCEL` / `BYE`, with originator attributes (`originator`, `originator_name`, `originator_number`, `originator_ip`, `originator_uri`, `call_id`, `active_call_count`, `active_calls`) and last-call summary (`last_call_result`, `last_call_start`, `last_call_end`, `last_call_duration`, `last_call_talk_duration`, `last_call_originator`).
- **Last call result** (`sensor`, enum): records `answered`, `rejected`, or `missed` for each completed call, with `start_time`, `end_time`, `duration`, `talk_duration`, and `originator` attributes for easy call history and missed-call alerts.
- **SIP Camera** (`camera`, experimental): SIP-only camera with native HA two-way audio (`two_way_audio=True`, no RTSP connection or outdoor `admin` password required).
- **Answer call**, **Reject call**, **Hangup call** (`button`): SIP-based call controls (`200 OK` + SDP, `603 Decline`, `BYE`) targeting the active call's exact SIP dialog, plus a **Re-register** config button. The `hikvision_doorbell.call_signal` service also accepts an optional `call_id` to answer, reject, or hang up a specific call in automations.
- **Ring** & **Extension event** (`event`) + **Activity (Logbook)**: native HA event entities and timeline entries on the device showing who called, answered, rejected, hung up, or cancelled.

### Using the SIP Camera (Incoming Call Video & Two-Way Audio)

The **SIP Camera** entity on Virtual Indoor devices streams video and two-way audio **purely over SIP + UDP RTP** (no RTSP port `554` and no outdoor station `admin` password required):

1. **When no call is active (`idle`):** There is no live stream — opening the camera displays *"No incoming SIP call active. Open this camera when the doorbell rings and press Start two-way audio to answer."*
2. **When the doorbell rings (`ringing`):** Open the **SIP Camera** entity in Home Assistant (the doorbell keeps ringing — opening the camera alone does **not** auto-answer, so dashboards stay safe).
3. **Press *Start two-way audio*:** Home Assistant automatically answers the SIP call (`200 OK`), stops the ringing on your panels, starts live SIP H.264 video + visitor audio, and streams your browser/phone microphone straight to the doorstation speaker.
4. **Press *Stop two-way audio* or close the camera:** Automatically sends SIP `BYE` to hang up the call and records the call result (`answered`) and duration.

> **Requirements for SIP Camera:** Enable **Settings → System → Labs → Two-way audio**, access Home Assistant over **HTTPS**, and ensure Home Assistant can route UDP packets to the doorstation's LAN IP (shown in `originator_ip`).

### Requirements

- **Virtual Indoor Extension** must target a **primary indoor station** (not an indoor extension). **Virtual Indoor Station** targets an **outdoor station** directly.
- **UDP port `5060`** must be free on the Home Assistant host — Hikvision intercom devices hardcode sending incoming SIP `INVITE` packets to port `5060` (so this cannot run simultaneously with Asterisk or another SIP server bound to UDP `5060` on the same host).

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
