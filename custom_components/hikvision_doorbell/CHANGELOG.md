# Changelog (Custom Component)

## 2026.12.6-beta.14 - 2027-01-02

### Added

- Added native Home Assistant **`lock` entities** (`lock.py`) alongside the existing relay switches (zero breaking changes):
  - **`Door N lock`** (`lock.<device>_door_n_lock`): unlocks momentary door output relays (`lock.unlock`), pulses `unlocked` for 2 seconds before returning to `locked`, mirrors unlock attributes (`last_unlocked`, method, user), and syncs with both the `Door N relay` switch and SDK `UNLOCK_LOG` events
  - **`Com N lock`** (`lock.<device>_com_n_lock`, indoor panels): controls indoor COM / A0 relays (`lock.unlock` opens / energizes, `lock.lock` closes / de-energizes) and stays synced with the `Com N relay` switch

## 2026.12.6-beta.13 - 2027-01-02

### Improved

- **SIP Camera (`sip_media.py`)**:
  - Pressing **Stop two-way audio** on the SIP Camera now automatically hangs up the SIP call (`SIP BYE`), both when the frontend tears down `/backchannel` immediately and when Home Assistant's built-in camera dialog stops sending browser microphone RTP packets (1.5 s watchdog)
  - Return `RTSP 404 Not Found` on `DESCRIBE` when no SIP call is active and close active `/backchannel` sessions when a call ends remotely, so `go2rtc` stops cleanly instead of reconnecting to silence
- **Home Assistant 2027.8 compatibility (`__init__.py`)**:
  - Replaced deprecated `device_registry.async_get_or_create(..., via_device=...)` with `via_device_id` (with fallback for older HA) and replaced deprecated `device_registry.async_get_device(...)` with `dr.async_entries_for_config_entry(...)`

## 2026.12.6-beta.12 - 2027-01-02

### Improved

- **SIP Camera (`sip_media.py` / `indoor_extension.py`)**:
  - Use a single shared UDP RTP port (preferring `9654`, falling back to ephemeral) and include Hikvision's `200 OK` SDP session attributes (`a=doorFloor:0`, `a=doorType:0`, `a=isSpecialType:2`, `a=version:V2.0.0`) matching real Hikvision indoor extensions
  - Send `sprop-parameter-sets` + a minimal 16×16 H.264 Baseline black-frame keepalive while ringing (stopped as soon as real doorbell video arrives) so Home Assistant's `go2rtc` finishes WebRTC video negotiation immediately instead of staying on *Connecting...*
  - Added detailed `DEBUG` logging for SIP SDP bodies, RTSP `DESCRIBE`/`SETUP`/`PLAY`, `go2rtc` WebRTC events, and incoming/outgoing UDP RTP packets (plus live HA state updates for RTP packet counters)

## 2026.12.6-beta.11 - 2027-01-02

### Added

- Added **SIP Camera** (`camera` entity with native Home Assistant two-way audio) on Virtual Indoor Extension and Virtual Indoor Station devices (`sip_media.py` + `HikvisionVirtualIndoorCamera`):
  - Uses 100% SIP-negotiated UDP RTP for both live H.264 video and G.711 PCMU/PCMA two-way audio via HA's built-in `go2rtc` (no RTSP connection or outdoor `admin` password required)
  - Opening the camera when no call is active displays a clear *"No incoming SIP call active"* message
  - Opening during an incoming ring and pressing **Start two-way audio** automatically answers the SIP call (`200 OK` accepting audio + video), stops the ringing, streams live SIP H.264 video + visitor audio + browser microphone audio, and sends SIP `BYE` when the camera is closed

## 2026.12.6-beta.10 - 2027-01-02

### Added

- Added **Last call result** (`answered` / `rejected` / `missed`) enum sensor on Virtual Indoor devices with `start_time`, `end_time`, `duration`, `talk_duration`, and `originator` attributes (also mirrored on the **Call state** sensor and call-ended events) for call history and missed-call alerts
- Included call duration in Virtual Indoor Activity / Logbook entries for finished, cancelled, hung-up, and timed-out calls
- Added two-way audio troubleshooting tip in `README.md` for progressive WebRTC latency when the outdoor station audio sampling rate is set to `16 kHz` instead of `8 kHz` / `G.711ulaw` (closes [#4](https://github.com/pergolafabio/hikvision-doorbell/issues/4))

### Fixed

- Fixed endless SIP `REGISTER` loop when a station responds with `401 Unauthorized` to a wrong password (fixes [#5](https://github.com/pergolafabio/hikvision-doorbell/issues/5)): both the setup probe (`_SIPProbeProtocol`) and runtime registration (`IndoorExtensionManager`) now send Digest credentials once per attempt, treat a second `401` immediately as `invalid_auth` / `auth_failed`, and back off to 2–5 minutes on repeated auth failures to prevent station lockouts
- Fixed `camera` entity (`async_camera_image`) returning a stale `latest_snapshot_bytes` from a previous visitor forever — it now reuses recent snapshots for up to `5 s` and fetches a fresh snapshot afterward without overwriting the `Latest Snapshot` image entity or spamming Activity logs

## 2026.12.6-beta.9 - 2027-01-01

### Fixed

- Fixed native two-way audio (`isapi_audio.py`) staying silent for the entire call if `PUT /ISAPI/System/TwoWayAudio/channels/1/open` initially returns `400` while the outdoor station is still releasing a SIP ring (fixes [#3](https://github.com/pergolafabio/hikvision-doorbell/issues/3)): the local RTSP backchannel bridge now retries `/open` every `0.5 s` (up to `20` times) while microphone audio continues arriving, and recovers after mid-call write failures too

## 2026.12.6-beta.8 - 2026-12-31

### Improved

- Made SIP number, serial number, and SIP registration password **optional** on **Add Virtual Indoor Station (SIP)** when **Auto-register on outdoor station** is checked — only **Device name** and **Outdoor station IP address** are required, and Home Assistant automatically generates a strong SIP registration password (and picks the next free room) during HTTP ISAPI provisioning
- When **Auto-register** is unchecked (manual iVMS-4200 mode), clearly validates that SIP number, serial number, and SIP registration password are provided

## 2026.12.6-beta.7 - 2026-12-31

### Improved

- Moved **Auto-register on outdoor station (no iVMS-4200 needed)** to the top of the **Add Virtual Indoor Station (SIP)** form and added clear inline helper text (`data_description`) explaining what it does

## 2026.12.6-beta.6 - 2026-12-31

### Improved

- Reply to incoming Hikvision SIP `MESSAGE` `/SIP/Control/ExIndoorInfo` (and `/SIP/Control/*`) requests with a proper `Content-Type: text/xml` `<sipMsg>` `<uri>/SIP/Response/ExIndoorInfo</uri>` + echoed `<msgId>` + `<Result>Success</Result>` body, matching real Hikvision indoor extensions
- Populate RFC 3581 `;rport=<src_port>` on echoed top `Via` headers in all SIP responses
- Send `<floorNum>` (derived from the room SIP number) in `<regXML>` when registering directly on an outdoor station (`outdoor_station` mode), matching real Hikvision primary indoor panels

## 2026.12.6-beta.5 - 2026-12-31

### Added

- Extract structured call originator metadata from incoming SIP `INVITE` packets — prioritizing SDP `c=IN IP4` (the real doorstation media IP even when relayed by an indoor station whose IP appears in `From`/`Contact`/`o=`), matching against configured HA Hikvision devices by IP with fallback to the SIP `From` display name, and parsing Hikvision SDP door attributes (`door_floor`, `door_type`, `lock_num`)
- Expose `originator`, `originator_name`, `originator_number`, `originator_ip`, `originator_uri`, `remote_ip`, `call_id`, `door_floor`, `door_type`, `lock_num`, `active_call_count`, and `active_calls` on the Virtual Indoor **Call state** sensor, **Ring** / **Extension event** entities, and `hikvision_doorbell_event` bus events
- Show the call originator in Home Assistant **Activity / Logbook** for ringing, answered, rejected, hung up, cancelled, and ended calls
- Track multiple concurrent SIP call dialogs independently by `Call-ID` (preserving RFC 3261 `To` tags on `INVITE` retransmissions and preventing a `CANCEL`/`BYE` for one doorstation from clearing another active call)
- Reply `SIP/2.0 200 OK` to incoming SIP `MESSAGE` (such as Hikvision's post-registration `/SIP/Control/ExIndoorInfo`), `INFO`, and `NOTIFY` requests
- Match every offered SDP `m=` media line in SIP `200 OK` answers (including `a=ptime:20` and refusing offered `m=video` streams cleanly with port `0` per RFC 3264), and when hanging up a ringing call, wait for the panel's `ACK` and stream brief G.711 µ-law silence RTP to the doorstation's `c=` / `m=audio` endpoint before sending `BYE`
- Added optional `call_id` parameter to `hikvision_doorbell.call_signal` (and enabled `call_signal` for standalone virtual indoor devices) so automations can answer, reject, or hang up a specific call when multiple doorstations ring

## 2026.12.6-beta.4 - 2026-12-31

### Added

- Added **Auto-register on outdoor station via HTTP ISAPI (port 80, no iVMS-4200 needed)** checkbox to the standalone **Add Virtual Indoor Station (SIP, on outdoor station)** flow (followed by an HTTP port 80 admin credentials step) — automatically creates the IOT channel over HTTP Digest Auth (picking the next free room such as `10010110002` if `10010110001` is already occupied), registers over SIP, and deletes the channel cleanly on unload with zero HCNetSDK dependency
- Redacted `http_username` and `http_password` in Diagnostics

## 2026.12.6-beta.3 - 2026-12-31

### Added

- Added **Add Virtual Indoor Station (SIP, on outdoor station)** to the Add Device setup menu (prefilled with `10010110001` / `J11222333`, port `5065`) alongside **Add Virtual Indoor Extension (SIP, on primary indoor)** (`10000000005` / `Q12345678`)
- Added **Register virtual indoor station (SIP, on outdoor station)** option for SDK-connected outdoor stations — automatically discovers existing indoor stations via `/ISAPI/System/IOT/channels/status/searchTask?format=json`, picks the next free room (`10010110001`, `10010110002`, …), provisions the channel via `/ISAPI/System/IOT/channels?format=json`, creates a linked `<name> Virtual Indoor` device, and cleans up automatically on unload or when unchecked
- Clarified in `README.md` when to register a **Virtual Indoor Extension** (on a primary indoor station) vs a **Virtual Indoor Station** (directly on an outdoor station)

## 2026.12.6-beta.2 - 2026-12-31

### Added

- Added a setup menu when adding a device in Home Assistant:
  - **Connect Hikvision Doorbell / Indoor Station** (standard SDK port 8000 device)
  - **Add Virtual Indoor Extension (SIP)** (standalone SIP-only virtual indoor extension device — requires no HCNetSDK connection, validates SIP `REGISTER` credentials during setup, and supports reconfigure & re-register interval options)
- Documented both linked and standalone Virtual Indoor Extension modes in `README.md`

### Fixed

- Remove the linked `<name> Indoor Extension` device (and its entities) from the Home Assistant Device Registry when **Register virtual indoor extension** is unchecked

## 2026.12.6-beta.1 - 2026-12-31

### Added

- Optional **Register virtual indoor extension** checkbox (plus configurable **re-register interval** in minutes, default 5 min) in the Options Flow for primary indoor panels
- Automatically selects the highest available IOT extension channel (e.g. channel 5 on DS-KH9310/9510 so physical indoor panels on lower channels are preserved), provisions it via `/ISAPI/System/IOT/channels?format=json`, and keeps a built-in pure-Python SIP extension registered on panel port 5065 (listening on UDP port 5060, cleaned up automatically on unload)
- Creates a linked `<name> Indoor Extension` child device with:
  - Diagnostic **Connected** binary sensor and **Registration status** sensor (exposing channel, SIP number, serial, local IP/port, and panel registration status)
  - Instant push **Call state** sensor (`idle`, `ringing`, `answered`, `rejected`, `hangup`) driven by incoming SIP `INVITE`/`CANCEL`/`BYE`
  - **Answer call**, **Reject call**, **Hangup call**, and **Re-register** buttons
  - Native **Ring** and **Extension event** event entities plus Home Assistant **Activity (Logbook)** integration
- Redacted `regPassword` in SDK ISAPI debug logs and Diagnostics

## 2026.12.5 - 2026-12-28

### Fixed

- Point `issue_tracker` in `manifest.json` (and the README issue link) to `https://github.com/pergolafabio/hikvision-doorbell/issues`

## 2026.12.4 - 2026-12-27

### Added

- Play Home Assistant media sources, including Piper TTS, through `broadcast_audio` or the saved Broadcast Audio Path and Broadcast On button. Thanks to @zampierilucas for [#437](https://github.com/pergolafabio/Hikvision-Addons/pull/437).

### Fixed

- Omit TTS query text and signed URL parameters from broadcast start logs and activity entries.
- Convert broadcast audio directly with FFmpeg to avoid OpenSSL conflicts in the SDK worker.

## 2026.12.4-beta.1 - 2026-12-23

### Fixed

- Convert broadcast audio with FFmpeg directly in the SDK worker to avoid importing Requests/OpenSSL into the process after loading the bundled HCNetSDK OpenSSL libraries

## 2026.12.3 - 2026-12-23

### Fixed

- Fixed ARM64/musl SDK authentication by preloading a small compatibility shim before OpenSSL
- Bundled `libuuid.so.1` as a real library file for the native `libHCCore.so` dependency
- Added preload error details to SDK error 29 diagnostics

## 2026.12.3-beta.3 - 2026-12-23

### Fixed

- Replaced the broad gcompat workaround with a small arm64 musl compatibility shim loaded before OpenSSL, fixing SDK authentication
- Bundled `libuuid.so.1` as a real library file for the native `libHCCore.so` dependency
- Added preload error details to SDK error 29 diagnostics

## 2026.12.3-beta.2 - 2026-12-23

### Fixed

- Added bundled Alpine `gcompat` support for arm64/musl runtimes so the aarch64 HCNetSDK receives its required GLIBC 2.17 compatibility symbols
- Bundled `libuuid.so.1` with the arm64 SDK libraries to satisfy the native `libHCCore.so` dependency

## 2026.12.2 - 2026-12-23

### Fixed

- Changed call-state, scene, and alarm polling loops to background tasks so they no longer block Home Assistant startup
- Restricted polling intervals to positive values from 1 to 3600 seconds and normalized persisted negative or out-of-range values
- Fixed options-flow schema serialization that prevented the configuration dialog from opening
- Restored the optional call-state and relay number controls in the options dialog

## 2026.12.1 - 2026-12-22

### Added

- Added debug logging for enabled call-state, scene, and alarm polling, including the parsed polling results
- Added callback fields, alarm structure size, and SDK buffer length to warnings for unknown video intercom alarm types

## 2026.12.0 - 2026-12-15

### Added

- First stable release of the native Home Assistant **Hikvision Doorbell** Custom Component — no MQTT broker or add-on required
- Full feature parity with the Hikvision Doorbell MQTT App (`3.0.38`):
  - UI Config Flow, Reconfigure Flow, Options Flow, Diagnostics (with redacted credentials), and native `hikvision_doorbell.*` services
  - Native **Camera entity with Two-Way Audio** via Home Assistant's built-in `go2rtc` (HA 2026.11+ Labs) with a built-in local RTSP-backchannel → Hikvision ISAPI TwoWayAudio bridge (no external `go2rtc` add-on required; auto-uses direct `isapi://` if an external `go2rtc` is configured)
  - Real-time push events (`event.*` entities + `hikvision_doorbell_event` bus events), call state, online/offline status, outdoor motion binary sensor, and indoor scenes/alarms
  - Native Home Assistant **Activity (Logbook)** integration (`logbook.py`) showing detailed door unlocks (method, user, code/badge respecting `privacy_mode`), intercom/ACS/ISAPI alarms (with decoded zone types), rings, motion, button & ISAPI action results (`Call status`, `Caller info`, `ISAPI request`, `Take Snapshot`, `Reboot`, indoor scenes/notices/broadcasts), connection status, warnings, and errors directly on the device page
  - Door & indoor COM relay switches, outdoor motion detection switch, motion sensitivity slider, audio output & talk volume sliders, outdoor backlight mode select, reboot & call control buttons, snapshots, indoor notices, and audio broadcast
  - Linked `<name> Users` and `<name> Passwords` child devices for outdoor station user/badge & door password management, plus `privacy_mode`
- Isolated HCNetSDK child worker subprocess with automatic `libjemalloc.so.2` preloading for stable operation on Home Assistant OS (Alpine/musl) on `amd64` and `aarch64`
- User-facing `HomeAssistantError` notifications in the UI when any entity action or service call fails
- Official Home Assistant Marketplace metadata (`categories`, `brand/` icons, `hassfest` & Marketplace validation) and 1-click Marketplace install badge

## 2026.12.0-beta.2 - 2026-12-15

### Added

- Show action button results directly in Home Assistant **Activity (Logbook)** (`Call status`, `Caller info`, `ISAPI request` response summary respecting `privacy_mode`, `Take Snapshot` size, `Call signal`, `Reboot`, indoor `Scene` / `Alarm` / `Notice` / `Intercom call` / `Audio broadcast`)
- Added official Home Assistant Marketplace `categories` (`security_safety.doorbells_intercoms`, `security_safety.cameras`, `security_safety.locks_access`) in `manifest.json`

### Fixed

- Cleaned up SDK error formatting in **Activity** and UI error notifications for `Call signal`, `Caller info`, and `Call status` (removed raw Python tuple representation)
- Removed invalid `response` key from `services.yaml` to pass `hassfest` validation

## 2026.12.0-beta.1 - 2026-12-15

### Added

- Initial beta pre-release of the native Home Assistant **Hikvision Doorbell** Custom Component (`custom_components/hikvision_doorbell`) — no MQTT broker or add-on required
- Full feature parity with the Hikvision Doorbell MQTT App (`3.0.37`):
  - UI Config Flow, Reconfigure Flow, Options Flow, Diagnostics (with redacted credentials), and native `hikvision_doorbell.*` services
  - Native **Camera entity with Two-Way Audio** via Home Assistant's built-in `go2rtc` (HA 2026.11+ Labs) — includes a built-in local RTSP-backchannel → Hikvision ISAPI TwoWayAudio bridge (no external `go2rtc` add-on required, and auto-uses direct `isapi://` if an external `go2rtc` is configured)
  - Real-time push events (`event.*` entities + `hikvision_doorbell_event` bus events), call state, online/offline status, outdoor motion binary sensor, and indoor scenes/alarms
  - Door & indoor COM relay switches, outdoor motion detection switch, motion sensitivity slider, audio output & talk volume sliders, outdoor backlight mode select, reboot & call control buttons, snapshots, indoor notices, and audio broadcast
  - Linked `<name> Users` and `<name> Passwords` child devices for outdoor station user/badge & door password management, plus `privacy_mode`
- Isolated HCNetSDK child worker subprocess with automatic `libjemalloc.so.2` preloading for stable operation on Home Assistant OS (Alpine/musl) on `amd64` and `aarch64`
- User-facing `HomeAssistantError` notifications in the UI when any entity action or service call fails
- Native Home Assistant **Activity (Logbook)** integration (`logbook.py`) showing detailed door unlocks (method, user, code/badge respecting `privacy_mode`), intercom/ACS/ISAPI alarms, rings, motion, connection status, warnings, and errors directly on the device page
- Detailed `INFO` logging matching the MQTT add-on (initial volumes, backlight, motion settings, incoming events, commands, and user/password actions)
