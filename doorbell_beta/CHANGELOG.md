# Changelog

## 3.0.0-beta.182 - 2027-01-02

### Added

- Added MQTT Discovery **`lock` entities** alongside the existing relay switches (zero breaking changes):
  - **`Door N lock`** (`lock.<doorbell>_door_lock_<n>`): unlocks momentary door output relays (`UNLOCK`), pulses `UNLOCKED` for 2 seconds before returning to `LOCKED`, mirrors unlock attributes (`last_unlocked`, method, user), ignores retained commands for safety, and stays synced with both `Door N relay` switch and SDK `UNLOCK_LOG` events
  - **`Com N lock`** (`lock.<doorbell>_com_lock_<n>`, indoor panels): controls indoor COM / A0 relays (`UNLOCK` opens, `LOCK` closes), ignores retained commands, and stays synced with `Com N relay` switch

## 3.0.0-beta.181 - 2027-01-02

### Added

- **Virtual Indoor Extensions & Stations (SIP)** — migrated from the Custom Component into the MQTT App with full MQTT Discovery and zero breaking changes for existing HA App or standalone Docker setups:
  - **Linked mode** (optional flags under `doorbells:`): enable `register_indoor_extension: true` on a primary indoor panel or `register_virtual_indoor: true` on an outdoor station (with optional `extension_reregister_interval`) to auto-provision the IOT channel over SDK ISAPI and register via SIP
  - **Standalone mode** (optional `virtual_indoors:` list in config, or `VIRTUAL_INDOORS` JSON env var in standalone Docker): add standalone SIP extensions (`mode: extension`, on a primary indoor panel) or standalone primary indoor stations (`mode: station`, directly on an outdoor station) — with optional `auto_provision_http: true` over HTTP port 80 (no SDK and no iVMS-4200 required). When `doorbells:` is empty, the app runs in **SIP-only mode** and skips loading HCNetSDK completely
  - **MQTT Discovery entities**: `Connected` (diagnostic binary sensor), `Registration status` (diagnostic sensor), `Call state` (with full SIP originator details from SDP `c=`, multi-call tracking, and door attributes), `Last call result` (`answered` / `rejected` / `missed` enum sensor with duration & talk duration), `Last activity` diagnostic sensor, `Ring` & `Extension event` entities, plus SIP `Answer call`, `Reject call`, `Hangup call`, and `Re-register` buttons (call buttons also accept an optional `call_id` MQTT payload)
  - Shared process-wide UDP `5060` SIP dispatcher (only bound when at least one virtual indoor device is configured), Hikvision `<sipMsg>` XML replies, RFC 3581 `rport`, `401` auth lockout backoff, and ACK-wait + G.711 silence before `BYE`
  - Enabled `host_network: true` in `config.yaml` so the HA App can bind UDP `5060` directly on the host LAN IP (plus optional `local_ip` override for bridged standalone Docker setups)
  - Updated `doorbell/DOCS.md`, `doorbell/README.md`, `README.md`, and `docs/docker.md` with configuration tables and Docker Compose / `.env` examples

## 3.0.0-beta.180 - 2026-12-15

### Added

- Added `Last activity` diagnostic sensor (`sensor.<doorbell>_last_activity`, `entity_category: diagnostic`, `force_update: true`) so detailed events, button results, warnings, and errors appear directly in Home Assistant's **Device → Activity** timeline (door unlocks with method/user/source respecting `privacy_mode`, intercom/ACS/ISAPI alarms with decoded zone types, rings, motion, `Call status`, `Caller info`, `ISAPI request` response summary, `Take Snapshot`, `Reboot`, indoor scenes/notices/broadcasts, online/offline transitions, and SDK/command errors)

## 3.0.0-beta.179 - 2026-12-13

### Fix

- Added `snapshot: true`, `event_snapshot: true`, and `privacy_mode: false` to default `options` in `config.yaml` so fresh installs show the default toggles accurately in the Home Assistant UI

## 3.0.0-beta.178 - 2026-12-13

### Added

- Added `Motion` binary sensor (`binary_sensor.<doorbell>_motion`, `device_class: motion`) for outdoor stations, turning `ON` when motion is detected and automatically clearing back to `OFF` after 15 seconds of inactivity

## 3.0.0-beta.177 - 2026-12-13

### Added

- New optional `event_snapshot` doorbell config option (enabled by default) to publish pictures attached to unlock/authentication events (`video_intercom_event`) to the `Latest snapshot` image entity; `snapshot` (ring events) is also enabled by default now
- New optional `privacy_mode` doorbell config option (disabled by default to avoid breaking existing automations) that omits NFC card/badge numbers from MQTT access/unlock events, `Users - Count` / `Users - Last result` attributes, and logs while still resolving user names internally (#413). Note: previously recorded card numbers may remain in Home Assistant's Recorder database and backups
- Added `Audio output volume` and `Talk volume` slider entities (`number`) for indoor and outdoor stations supporting `/ISAPI/System/Audio/AudioOut/channels/1`, reading live levels and min/max range from the device on startup
- Added `Motion detection` enable/disable switch and `Motion sensitivity` slider (`number`) for supported outdoor stations, reading live values on startup via `/ISAPI/System/Video/inputs/channels/1/motionDetection`
- Outdoor `Backlight Mode` select entity now reads the live mode from the door station on startup via `GET /ISAPI/VideoIntercom/SubModuleBacklight?format=json` instead of starting as `unknown`
- Log the response of custom `ISAPI request` text commands at `INFO` level

### Breaking Changes

- Removed `Mute audio output` and `Unmute audio output` button entities (automatically removed from MQTT discovery); use the new `Audio output volume` slider (`0` to mute) instead

## 3.0.0-beta.176 - 2026-12-11

### Fix

- Replayed event entities after an add-on restart now set `replayed: true` instead of `restored: true` (keeping `original_time`), because `restored` is a reserved Home Assistant attribute that caused HA to warn *"This entity is no longer being provided by the mqtt integration"* (#409). Update any automation conditions checking `restored` to check `replayed` instead

## 3.0.0-beta.175 - 2026-12-10

### Added

- User and door-password management for supported outdoor stations, grouped into separate linked `<doorbell> Users` and `<doorbell> Passwords` child devices (only created when supported by the device):
  - **Users:** select an existing user or `New user` (auto-assigns the next employee number), edit name, multiple comma-separated badge numbers, `Always valid` switch and native Home Assistant `datetime` pickers (`Valid from` / `Valid until`), save, delete, and refresh. `Users - Count` lists all users and `Users - Last result` records the last action and changes in its diagnostic attributes
  - **Passwords:** manage public door password slots (`Public 1`–`Public 16`) with automatic next-slot assignment, 4–6 digit validation, Lock 1 / Lock 2 selection, remarks, save, delete, and refresh. `Passwords - Door password status` shows configured slots and `Passwords - Last result` records the last action in its diagnostic attributes. Password values are never published or logged

### Changed

- Updated GitHub Actions workflows (`actions/checkout@v6`, `actions/setup-python@v6`) for Node.js 24 support

## 3.0.0-beta.174 - 2026-12-08

### Fix

- Event entities were `unknown` after restarting the add-on: the last event of each one is now saved in `persistent_data.json` (like the broadcast audio path) and fired again 10 seconds after the start, with the attributes `restored: true` and `original_time`, so the automations can ignore it. The event types learned at runtime are remembered too

## 3.0.0-beta.173 - 2026-12-06

### Added

- Event entities: `Ring` (doorbell) and one for each category of events (video intercom alarm, video intercom event, access control alarm, ISAPI alarm, motion detection), fired together with the device triggers

## 3.0.0-beta.172 - 2026-12-06

### Fix

- No MQTT connection when `ssl` is enabled on the plain-text port 1883, it is now ignored with a warning (#406)
- ISAPI requests with non-ASCII characters (e.g. umlauts) or spaces in the body failed (#407)

## 3.0.0-beta.171 - 2026-11-26

### Fix

- last will, broker retry and command errors with the shared MQTT client

## 3.0.0-beta.169 - 2026-11-24

### Added

- Added back the online sensor, but default not enabled

## 3.0.0-beta.167 - 2026-11-03

### Added

- Send Notice with text/image to indoor stations

## 3.0.0-beta.166 - 2026-10-19

### Fix

- excessive connections to Mosquitto server

## 3.0.0-beta.165 - 2026-10-07

### Added

- Publish the picture of unlock and authentication events to the Latest Snapshot image (thanks @lackas)

## 3.0.0-beta.164 - 2026-09-28

### Added

- Add name as attribute in the event when door is unlocked with badge/face

## 3.0.0-beta.163 - 2026-09-28

### Added

- Fix: Commands for "Innen OG" are sent to "Innen EG" – vowel-blind name matching in _get_doorbell_from_args confuses doorbells whose names differ only in vowels


## 3.0.0-beta.162 - 2026-09-15

### Added

- MQTT connection lost/restore functionality

## 3.0.0-beta.161 - 2026-09-15

### Fix

- Memory leak in call_ISAPI: ctypes cast() creates reference cycles on the 1 MB buffers
- 3.10.21-slim-bookworm

## 3.0.0-beta.159 - 2026-08-24

### Added

- Add support for: K1T344

## 3.0.0-beta.158 - 2026-08-03

### Changed

- Make "take snapshot" an option with doorbell ring event

## 3.0.0-beta.156 - 2026-07-28

### Changed

- Added custom alarm/scene polling interval when scenes are enabled
- Added tty inputs for call/broadcast

## 3.0.0-beta.154 - 2026-07-26

### Changed

- Added Broadcast off button

## 3.0.0-beta.153 - 2026-07-23

### Changed

- Broadcast: now also /config and /media can be used as path
- Added ffmeg to docker for broadcasting messages
- Make broadcast path entity persistent

## 3.0.0-beta.149 - 2026-07-23

### Changed

- Added Call on/off buttons for indoor stations (removed SIP and used SDK approach) to make it ring as a chime
- Add audio talk functions, so you can speak to indoor station (chrome only) (Docker container only, not working as addon (sound card missing))
- Added Broadcast Function for indoor, use the broadcast text file with an mp3 for example https://
- Fix for exception door/com unlock

## 3.0.0-beta.141 - 2026-07-15

### Added

- Added chime on/off buttons for indoor stations (test sip) , to make it ring as a chime

## 3.0.0-beta.140 - 2026-07-13

### Added

- Remove online sensor when it drops from the SDK (resource issues)

## 3.0.0-beta.138 - 2026-06-23

### Added

- Add last-unlocked attribute per door relay switch
- Add fallback door relay to 1 when device reports zero outputs
- Add online sensor when it drops from the SDK

## 3.0.0-beta.137 - 2026-03-12

### Change

- Try adding lockID when doorbell ringing event

## 3.0.0-beta.136 - 2026-02-12

### Change

- For snapshot, try first new ISAPI method, then fallback to SDK (villaVTO doesnt support SDK)
- Better ISAPI handling for indoor stations
- No more backlog on first start/use of the addon

## 3.0.0-beta.129 - 2026-02-11

### Fix

- Doorbell name failing when spaces are used
- Improve manual mqtt config for validation errors

## 3.0.0-beta.128 - 2026-02-10

### Fix

- Improve offline device handling

## 3.0.0-beta.125 - 2026-02-10

### Fix

- Fix for dev number, when not able to parse

## 3.0.0-beta.124 - 2026-01-29

### Changes

- No more timestamp on the snapshot image, since we are now using the image mqtt entity
- Added a backlight control mode for outdoor stations
- TEST: add control_source_decoded  card_user_id and unlock_type to attributes when door was opened
- TEST: add dev number to logging on incoming ring event, to hopefull identify what button on outdoor station was pressed

## 3.0.0-beta.116 - 2026-01-27

### Test

- Updated requirements to offer new functionality!
- New image entity, take snapshot button updates the image entity
- Ring event also creates a snapshot automaticly
- Pressing the call status button manually also updates the call sensor entity

## 3.0.0-beta.100 - 2026-01-23

### Test

- Snapshot command added again, if its taken from indoor , it will get the IP from linked outdoor station and trys to login with same admin credentials

## 3.0.0-beta.97 - 2026-01-20

### Test

- use 3.10.8-slim image

## 3.0.0-beta.96 - 2026-01-16

### Test

- remove outdoor_ip trying another way to capture a screenshot from indoor panel

## 3.0.0-beta.95 - 2026-01-14

### Test

- added outdoor_ip as optional to the app confog to configure on indoor stations ONLY, as a test to make a snapshot from outdoor stations

## 3.0.0-beta.94 - 2026-01-14

### Test

- Add snapshot from outdoor to hardcoded IP address : 192.168.10.100

## 3.0.0-beta.87 - 2025-12-10

### Change

- Added an optional poll sensor for callstate, for devices running newer firmware 3.7.x, where ringing event is not in the SDK anymore

## 3.0.0-beta.85 - 2025-12-10

### Fix

- fix unique loops for scene / alarm mode

## 3.0.0-beta.80 - 2025-12-04

### Test

- Added close button for com ports on indoor

## 3.0.0-beta.78 - 2025-11-25

### Test

- Put the call sensor back to idle after 60 sec in any case

## 3.0.0-beta.76 - 2024-10-20

### Change

- Add support for DS-KIT6Q 10509

## 3.0.0-beta.75 - 2024-10-07

### Change

- Fix for: uses the deprecated option 'object_id' to set the default entity id.

## 3.0.0-beta.73 - 2024-04-01

### Test

- Test For  DS-K1T341CMF

## 3.0.0-beta.72 - 2024-05-03

### Test

- Test For  DS-K1T6QT-F72M

## 3.0.0-beta.71 - 2024-11-12

### Test

- Test For DS-K1T673M

## 3.0.0-beta.70 - 2024-11-07

### Test

- Test For Ezviz HP7 device

## 3.0.0-beta.69 - 2024-10-07

### Fix

- Fix for mute button, current volume

## 3.0.0-beta.68 - 2024-10-1

### Fix

- Retry added every 15 sec, when the device is offline, when starting the app

## 3.0.0-beta.66 - 2024-09-10

### Add

- Test for : K1T670M

## 3.0.0-beta.64 - 2024-07-31

### Fix

- When muting twice by mistake, we used a default of "7" to unmuted, and not the previous "0" setting

## 3.0.0-beta.63 - 2024-06-03

### Added

- Employee ID for event: MINOR_FINGERPRINT_COMPARE_PASS

## 3.0.0-beta.62 - 2024-05-05

### Added

- Testing fIsapi alarm for invalid keypad entry

## 3.0.0-beta.61 - 2024-05-05

### Added

- Testing for NVR

## 3.0.0-beta.60 - 2024-04-11

### Added

- Added door id as asstribute for magnetic door event and external force alarm

## 3.0.0-beta.59 - 2024-02-15

### Added

- Added control source as attribute for illegal card swipe

## 3.0.0-beta.57 - 2024-01-22

### Added

- Added support for DS-KV9503-WBE1 handling more events
- For K1T devices a seperate device trigger was created when a face is verified, now the employee is an attribute
- Added Call Status button, usefull to poll the call status for devices not supporting the SDK event

## 3.0.0-beta.53 - 2024-01-08

### Added

- Employee ID is now an attribute payload, instead of making seperate topics

## 3.0.0-beta.52 - 2024-01-06

### Added

- Added support for DS-K1T502DBFWX-C

## 3.0.0-beta.47 - 2023-12-28

### Added

- Added support for DS-K1T343MWX

## 3.0.0-beta.46 - 2023-10-10

### Added

- Added alternative way for callsignal command if ISAPI fails with error 23

## 3.0.0-beta.44 - 2023-09-20

### Added

- Add support for DS-K1T342

## 3.0.0-beta.43 - 2023-09-12

### Added

- Trying to get locks for device DS-K1T341XX
- Dynamicly add door relays for indoor stations
- Dynamicly add com ports for indoor stations 

## 3.0.0-beta.39 - 2023-09-10

### Test

- Some testing to get correct info for locks for device DS-K1T341XX

## 3.0.0-beta.36 - 2023-09-08

### Fixed

- Fixed the hangUp command

## 3.0.0-beta.36 - 2023-09-07

### Added

- Added support for ACS events

## 3.0.0-beta.35 - 2023-09-06

### Added

- Added support for DS-K1T341AM (test)
- Changed logging from INFO to DEBUG for polling alarm/scenes

## 3.0.0-beta.34 - 2023-08-30

## IMPORTANT

- BETA period is over, i have now created a stable release, so you can now copy the config, uninstall the beta app, install the main release and paste the config...... This main release is the same as the current beta build

### Added

- Added the 2 com ports for indoor station as a switch, have fun with it :-)
- Optional: When you have a Secure Door Control Module(DS-K2M061), door needs to be unlocked from indoor panel, when you configyre "output_relays: 1" in the indoor config, it will create an extra switch for it

## 3.0.0-beta.32 - 2023-08-22

### Changed

- When caller_info is enabled in the config, it will now create an extra button, people with multiple buttons on outdoor, you can now build an automation to retrieve the caller_info on indoor station on incoming "ringing" event, so you know what indoor device is ringing...

## 3.0.0-beta.31 - 2023-08-09

### Added

- Added 2 extra sensors to poll scene and alarm, when you have enabled scenes support on your indoor device (for testing)

## 3.0.0-beta.30 - 2023-08-07

### Added

- Added 2 extra buttons for arm/disarm indoor panels, this can be enabled with "scenes: true" in the config

## 3.0.0-beta.29 - 2023-08-05

### Fixed

- Make sure control_source is updated before changing the door sensor

## 3.0.0-beta.28 - 2023-08-03

### Added

- Optional scenes support for indoor devices, there is a new config option to enable it, so you enable scenes like: “atHome”, “goOut”, “goToBed”, “custom”
- Optional callerinfo for outdoor devices, usefull for intercoms with multiple buttons, the callsensor does now have an new attribute, there is a new config option to enable it

### Change

- if you use "control source" in yor automations, make sure to rename it now to "control_source"

## 3.0.0-beta.27 - 2023-07-28

### Fixed

- Fix for zone as device triggers, they are all visible now

## 3.0.0-beta.26 - 2023-07-26

### Added

- Possibilty to change port 8000 in the app config for the hikvision devices 

## 3.0.0-beta.25 - 2023-07-25

### Added

- Possibilty to define an external broker in the app config

## 3.0.0-beta.24 - 2022-06-29

### Change

- Revert Device trigger automation for door open events
- Set attribute control source first (key/badge numer), before turning on door relay switch (test)

## 3.0.0-beta.23 - 2022-06-28

### Added

- Device trigger automation for door open events, to capture the control source (swipe/key number)

## 3.0.0-beta.22 - 2022-06-28

### Fixed

- Fix for Zone Alarm Inputs, its now possible to see device triggers for Alarms like Gas, Water, Panic...

## 3.0.0-beta.21 - 2022-06-19

### Fixed

- Fix for 8102 owners, where the output relay doesnt trigger on intercom event

## 3.0.0-beta.20 - 2022-06-23

### Added

- Added support for DS-K1T501SF

## 3.0.0-beta.19 - 2022-04-15

### Added

- Added hangup button
- Changed unlock record attribute for switch relay to "00" when it was empty when using Isapi/... for open door

## 3.0.0-beta.18 - 2022-04-11

### Added

- Added support for DS-HD series?

## 3.0.0-beta.17 - 2022-03-21

### Added

- Testing Alarm input for zones/types
- Changed login method to offline event uploading, preventing backlog om some devices?

## 3.0.0-beta.16 - 2022-03-18

### Added

- Zone alarm device trigger for indoor and outdoor

## 3.0.0-beta.13 - 2022-03-11

### Changed

- Revert `amd64` SDK update

## 3.0.0-beta.10 - 2022-03-11

### Added

- MQTT integration. 
  **Note: requires a running MQTT broker**
- Each doorbell is now visible as a device inside Home Assistant
- New sensors and entities:
  - `Call state` sensor: displays the state of the call (idle, ringing, dismissed)
  - `Buttons` for _accepting_/_rejecting_ the call, _rebooting_ the device
  - `Switches` for controlling the output switches connected to the doorbell unit (to open gates, doors)
  - `Device triggers` for receiving alarm events (motion detection, door not closed, tamper alarm, etc..)
  - Diagnostic `text` entity for testing out ISAPI commands (advanced)
- New configuration option: `output_relays` (to manually specify the number of relays)
- If the app has trouble connecting to the doorbells, the sensors show up as `unavailable`

### Changed

- Update documentation, add section about **MQTT** broker installation
- The app no longer creates simple `binary_sensor`, but  various entities associated to one or more `device`, each visible in the HA UI
- Update development documentation with overview on software architecture, add `docker-compose.yml` example.
- Update `amd64` SDK to version `6.1.9.4_build20220412`

### Deprecated

- The Home Assistant `REST API` integration is no longer recommended in favor of the `MQTT integration`, and no new features will be added to it

### Fixed

- Sensors no longer disappear on HA restart

## 3.0.0-beta.9 - 2022-03-06

## Fixed

- Quickfix for ISAPI alarm #af214751244b732402375adc6401a1fdd230d15d

## 3.0.0-beta.8 - 2022-03-06

### Changed

- The `door` sensors attribute `Unlock` is a more readable string

### Fixed

- Multiple doorbells no longer conflict with their sensor names #18

## 3.0.0-beta.7 - 2022-03-06

### Added

- Changed sensor 'off' state to 5 sec instead of 1 for testing
- Added ISAPI alarm
- Added alarm sensor for 'door not open/closed' alarm
- Added Face Access Terminal as supported device

## 3.0.0-beta.1 - 2022-02-23

This is the first of the releases made available under the __Beta channel__. Expect some small issues while we iron out the last bugs and get ready for an exiting official release!
You feedback is very welcome! If you have any doubt, would like to report a bug or to simply chime in, please have a look at the [Github Issues page](https://github.com/pergolafabio/Hikvision-Addons/issues) and drop us a note!
Now let's move on to __what's new__:

The app has been completely __overhauled__, with lots of __new features__ and an __improved codebase__ that will aid future integrations and improvements.

### Added

- Handle __multiple doorbells__
    - Customize the __name__ of each doorbell
    - __Command__ each device separately (open door, reboot, etc...)
- Run the app as a standalone __Docker container__, for Home Assistant installations without _supervisor_. (this feature is considered _experimental_ and still to be appropriately tested. Feedback is welcome!)
    - Load __configuration__ from a JSON/YAML file or from environment variables
- Configurable __system logs__
- Events coming from the doorbells are written to the __console__, for easier debugging and troubleshooting
- Automated __testing__ and __release__ using Github Actions
- New __beta channel__ to test pre-release versions of the app
- Add basic __blueprint__ to showcase how to integrate the sensors inside HA

### Changed

- Change the name of the app to __Hikvision Doorbell__
- Improved __documentation__ for both end users and developers
- Changed the format of __input commands__ to: `<command> <doorbell_name> <optional_argument>`
  - The __name__ of the doorbell must be specified as part of the command
- Changed the sensors created inside HA by this app:
  - The doorbell name is part of the sensor name
  - Sensors are initialized to `off` __on startup__
  - Sensors are __`binary_sensors`__
  - Define __`device_class`__ for each sensor

### Deprecated
- Old __configuration options__
- Remove __`aarch64`__ folder of the deprecated addon
