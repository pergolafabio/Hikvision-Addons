# Home Assistant App: Hikvision Doorbell

## Configuration
**Note**: _Remember to restart the App when the configuration is changed._

**Note**: _When the App connects to a doorbell for the first time, it might happen that your door station gets stuck, because it is downloading the complete backlog of events. You will also see a lot of false events just give it a while, it can sometimes takes a few hours... A reboot might be required._

The following configuration options are available to be setup using the **Configuration** tab of this App in the Home Assistant interface:

### Doorbells
Configure the connection to the doorbells. If a value is not defined, the default setting is used.

For each of your doorbells, repeat the following configuration:

| Option          | Default       | Description                           |
| --------        | ----          | ----                                  |
| name            |               | Custom name for this doorbell (visibile in the HA UI and the sensors names)
| ip              |               | IP address of the doorbell
| port            | 8000          | (Optional) Port of the doorbell
| username        | admin         | Username to access the doorbell
| password        |               | Password to access the doorbell
| output_relays   | 2             | (optional) Set this option if you don't see the correct number of door switches or if you have attached an secure door control module on your indoor
| snapshot        | true          | (optional) Take a snapshot when an incoming ring/call event is received
| event_snapshot  | true          | (optional) Publish the picture attached by the doorbell on unlock and authentication events (`video_intercom_event`) to the `Latest snapshot` image entity
| privacy_mode    | false         | (optional) Omit NFC card/badge numbers from MQTT events, entity attributes (`Users - Count`, `Users - Last result`), and logs while still resolving user names internally. Note: historical card numbers may remain in Home Assistant's Recorder database and backups.
| scenes          | false         | (optional) Extra Scene buttons for indoor panels
| online_sensor   | false         | (optional) An extra sensor that checks if the device is online by SDK event, disabled by default, can be resource hungry?
| call_state_poll | 5             | (optional) Make the call state poll every 5 sec, for devices that dont support the ringing event, devices for example running 3.7.x or newer... 
| scene_state_poll | 15           | (optional) Make the scene state poll every 15 sec if scenes are enabled
| alarm_state_poll | 15           | (optional) Make the alarm state poll every 15 sec if scenes are enabled
| register_indoor_extension | false | (optional, primary indoor panels only) Auto-provisions a linked Virtual Indoor Extension via SDK ISAPI and registers over SIP (UDP 5060) for instant ring/originator events and SIP Answer/Reject/Hangup controls
| register_virtual_indoor | false | (optional, outdoor stations only) Auto-provisions a linked Virtual Indoor Station (`10010110001+`) via SDK ISAPI and registers over SIP (UDP 5060) for instant ring/originator events and SIP Answer/Reject/Hangup controls
| extension_reregister_interval | 5 | (optional) SIP registration renewal interval in minutes (1–60) for linked virtual indoor devices


#### Example config
The following configuration setups two doorbells, named `Front door` and `Rear door` and an `Indoor` panel
```yaml
- name: "Front door"
  ip: 192.168.0.1
  username: admin
  password: password
  output_relays: 2

- name: "Indoor"
  ip: 192.168.0.3
  username: admin
  password: password
  scenes: true
  call_state_poll: 5
  register_indoor_extension: true

```

### Virtual Indoor Extensions & Stations (SIP)

Home Assistant can register itself as a **virtual Hikvision indoor extension** (on a primary indoor station) or a **virtual primary indoor station** (directly on an outdoor station) over SIP. This is especially useful when your intercom does not emit SDK ring events (e.g. newer `3.7.x+` firmware) or does not support SDK Answer/Reject/Hangup commands without Hik-Connect.

> **Requirements & Note:**
> - **UDP port `5060`** must be free on the Home Assistant host (Hikvision sends incoming SIP `INVITE` messages to port `5060`; the app uses `host_network: true` so it binds directly to the host LAN IP and only opens UDP `5060` when at least one virtual indoor device is configured).
> - Because this app communicates via **MQTT**, it provides instant SIP ring/originator sensors, call history (`Last call result`), events, and SIP Answer/Reject/Hangup buttons. For a **native live SIP Camera with Two-Way Audio**, use the [Hikvision Doorbell Custom Component](https://github.com/pergolafabio/hikvision-doorbell).

There are two ways to configure Virtual Indoor devices:

1. **Linked to an SDK device** (under `doorbells:` above):
   - Set `register_indoor_extension: true` on a **primary indoor station** (auto-creates an extension channel over SDK ISAPI), or
   - Set `register_virtual_indoor: true` on an **outdoor station** (auto-creates a primary indoor station channel `10010110001+` over SDK ISAPI).
2. **Standalone (no SDK required)** under `virtual_indoors:`:
   - If you only configure `virtual_indoors:` (with `doorbells:` empty), the app runs in **SIP-only mode** and skips loading the Hikvision SDK completely.

| Option | Default | Description |
| --- | --- | --- |
| name | | Device name shown in Home Assistant via MQTT Discovery |
| ip | | IP address of the primary indoor station (`mode: extension`) or outdoor station (`mode: station`) |
| mode | `extension` | `extension` (register on a primary indoor station) or `station` (register directly on an outdoor station) |
| sip_port | `5065` | (optional) Target station SIP registration port |
| reg_number | `10000000005` / `10010110001` | (optional) SIP number (`10000000005` for `extension`, `10010110001` for `station`; use `10010110002` if Room 1 is already taken manually) |
| serial_number | `Q12345678` / `J11222333` | (optional) Virtual device serial number |
| password | | SIP registration password configured in iVMS-4200 (optional when `auto_provision_http: true` in `station` mode — auto-generated if omitted) |
| reregister_interval | `5` | (optional) SIP registration renewal interval in minutes (1–60) |
| auto_provision_http | `false` | (optional, `station` mode only) Automatically creates and cleans up the virtual indoor station on the outdoor unit via HTTP ISAPI (port 80) — no iVMS-4200 and no SDK required; automatically picks the next free room if Room 1 is occupied |
| http_port | `80` | (optional) Outdoor station HTTP ISAPI port when `auto_provision_http: true` |
| http_username | `admin` | (optional) Outdoor station admin username when `auto_provision_http: true` |
| http_password | | (optional) Outdoor station admin password when `auto_provision_http: true` |
| local_ip | | (optional) Override local LAN IP advertised in SIP `Contact` headers (only needed for bridged Docker containers without `network_mode: host`) |

#### Example `virtual_indoors` config
```yaml
virtual_indoors:
  # Option 1: Standalone indoor extension registered on a primary indoor station (added in iVMS-4200 first)
  - name: "Living Room Virtual Extension"
    ip: 192.168.0.71
    mode: extension
    reg_number: "10000000005"
    serial_number: "Q12345678"
    password: "your_sip_reg_password"

  # Option 2: Standalone primary indoor station directly on an outdoor station (auto-provisioned via HTTP port 80, no iVMS-4200 needed)
  - name: "Front Door Virtual Indoor"
    ip: 192.168.0.70
    mode: station
    auto_provision_http: true
    http_username: admin
    http_password: "outdoor_admin_password"
```

#### Entities created per Virtual Indoor device
- `Connected` (diagnostic `binary_sensor`) & `Registration status` (diagnostic `sensor`) with channel, SIP number, serial, and last registration attributes
- `Call state` (`sensor`: `idle`, `ringing`, `answered`, `rejected`, `hangup`) with full originator attributes (`originator`, `originator_name`, `originator_number`, `originator_ip`, `call_id`, `active_call_count`, `active_calls`, `door_floor`, `door_type`, `lock_num`) and last-call summary
- `Last call result` (enum `sensor`: `answered`, `rejected`, `missed`) with `start_time`, `end_time`, `duration`, `talk_duration`, and `originator` attributes
- `Last activity` (diagnostic `sensor`) logging ISAPI provisioning, SIP registration, incoming callers, call durations, and errors
- `Ring` & `Extension event` (`event` entities)
- `Answer call`, `Reject call`, `Hangup call`, and `Re-register` (`button` entities; Answer/Reject/Hangup also accept an optional `call_id` or `{"call_id": "..."}` MQTT payload when targeting a specific active call)

### System
The following system settings are available:

| Name              | Default               | Description                           |
| --------          | ----                  | ----                                  |
| log_level         | WARNING               | The verbosity of the App logs. Available options: _ERROR_ _WARNING_ _INFO_ _DEBUG_
| sdk_log_level     | NONE               | The verbosity of the Hikvision SDK logs. Available options: _NONE_ _ERROR_ _INFO_ _DEBUG_

#### Example config
```yaml
log_level: WARNING
sdk_log_level: NONE
```

## Setup

### Requirements

A running MQTT broker.

You can use the officially supported __Mosquitto broker__, available in the official apps section of your Home Assistant instance. 
You can quickly set it up by clicking the following button:
[![Open your Home Assistant instance and show the dashboard of a Supervisor App.](https://my.home-assistant.io/badges/supervisor_addon.svg)](https://my.home-assistant.io/redirect/supervisor_addon/?addon=core_mosquitto), or by manually finding it inside your `App store`.

After you have started the __Mosquitto broker__ App, you should be able to automatically connect Home Assistant to the broker by going to `Settings` -> `Devices & Services` -> `MQTT`, and clicking `Configure`.

(Optional) If you have an external MQTT broker, you can define it the App config too:

#### Example config
```yaml
host: 192.168.0.17
port: 1883
ssl: false
username: user
password: pass
```

### Getting started

After you have setup an MQTT broker, you can start __Hikvision Doorbell__. 
Each of you defined doorbell should be visible as a device under `Settings` -> `Devices & Services` -> `Devices`.

### Sensors, switches, input text and buttons
For each of your doorbells, the following entities are available:

- Sensors & Binary Sensors
  - `Call state` (_idle_, _ringing_, _dismissed_,)
  - `Motion` (Outdoor only: `binary_sensor` with `device_class: motion`, turns `ON` when motion is detected and automatically clears back to `OFF` after 15 seconds)
  - `Scene sensor` (Alarm/Scene events (Indoor Station Only))
  - `Online state` (Optional: monitors whether the doorbell is reachable via SDK events)
  - `Latest snapshot` (On incoming ring event or unlock/authentication event, updates with the snapshot image)
- Event entities
  - `Ring`, `Motion detection`, `Video intercom alarm`, `Video intercom event`, `Access control alarm`, `ISAPI alarm` (fired together with the device triggers; badge/face unlocks also include the user name).
  - The last event of each entity is remembered across app restarts and replayed 10 seconds after startup with attributes `replayed: true` and `original_time` so automations can ignore startup replays.
- Locks
  - `Door N lock` (one for each available door relay; unlocks the momentary door output relay, pulses `unlocked` for 2 seconds, and mirrors unlock attributes with `Door N relay`)
  - `Com N lock` (Indoor only: one for each COM / A0 relay; `unlock` opens and `lock` closes the relay, synced with `Com N relay`)
- Switches
  - `Door relays` (one for each available relay, open the door connected to the output relay of the device)
  - `Com relays` (Indoor only: one for each COM / A0 relay)
  - `Motion detection` (Outdoor only: enable/disable motion detection on the door station, initialized with the live state on startup)
- Number sliders
  - `Audio output volume` (Speaker/ringtone volume slider, initialized with the device's live level and min/max range on startup; set to `0` to mute)
  - `Talk volume` (Intercom talk volume slider, initialized with the device's live level and min/max range on startup)
  - `Motion sensitivity` (Outdoor only: motion detection sensitivity slider, initialized with the live level on startup)
- Input Select
  - `Backlight` (Turn the backlight of the outdoor station to on/off/auto; reads the live mode on startup)
- Input Text
  - `ISAPI Request` (Custom ISAPI control, see more info below!)
  - `Notice text` (Indoor only: `Title | Body`, e.g. `Home | Gate opened`; body alone uses `Home Assistant`. Up to 255 characters total; title up to 63 UTF-8 bytes.)
  - `Notice JPEG` (Indoor only: optional local path such as `/media/gate.jpg` or an HTTP(S) URL; JPEG up to 512 KiB. Leave empty for text only.)
- Buttons
  - `Answer call` (The device needs to be connected to Hikconnect in to make "answer" work, if its not possible, you can use "reject" instead)
  - `Hangup call` (The device needs to be connected to Hikconnect in to make "hangup" work, if its not possible, you can use "reject" instead)
  - `Reject call`
  - `Reboot`
  - `Take Snapshot` (Grabs a snapshot from the outdoor station and updates the image entity)
  - `Broadcast` (Plays a custom audio file on an indoor panel)
  - `Send notice` (Indoor only: sends the current `Notice text` and optional `Notice JPEG` values.)
  - `Call` (Start a call on an indoor panel and you can also speak (not working with HA Addon, audio card is needed))
  - ...
- User & door-password management (supported outdoor stations only; separate linked `<doorbell> Users` and `<doorbell> Passwords` child devices under the doorbell device, created only for features supported by the device):
  - **Users** (`<doorbell> Users`):
    - Select an existing user to edit or choose `New user` (automatically assigns the next employee number when saving), then press `Save user` or `Delete user`.
    - `Badge numbers` accepts comma-separated values so multiple badges for one user can be managed together.
    - Choose `Lock 1` or `Lock 2` (mutually exclusive) to assign which relay the user's badges unlock.
    - The `Always valid` switch disables the date range. When it is off, both `Valid from` and `Valid until` (native Home Assistant date/time pickers) are required and `Valid from` must be earlier than `Valid until`.
    - `Users - Count` and `Users - Last result` (Diagnostic sensors) list all users and record the last action and changes in their attributes.
  - **Passwords** (`<doorbell> Passwords`):
    - Manages public keypad door passwords (`Public 1`–`Public 16`). User records have no per-user password field in Hikvision ISAPI.
    - Select an existing slot to update or delete, or leave `Select password slot` selected to automatically use the next free slot when saving.
    - Enter a 4–6 digit password, choose `Lock 1` or `Lock 2` (mutually exclusive), add optional remarks (leave empty to clear), and press `Save door password` or `Delete door password`.
    - Hikvision devices never return stored door passwords, so updating a slot always requires entering a replacement password. Password values are never published to MQTT or written to logs.
    - `Passwords - Door password status` and `Passwords - Last result` (Diagnostic sensors) show configured slots, locks, remarks, and the last action.
- Device triggers (depending on device model)
  - `Motion detected`
  - `Tamper alarm`
  - `Door not closed`
  - ...

  The _device triggers_ are used to signal alarms and events generated by the doorbells (the type of events generated depends on the specific model).
  These are special entities that do not have a state associated to them (therefore are not visible in the list of HA entities, but under each `Device info` page). 
  
  **NOTE**: The device triggers are discovered *once the associated event is triggered on the device at least once.*

   **NOTE**: Devices that run newer firmare like 3.7.x dont support the ring event anymore, you need to manually poll it now using the call_state_poll in the config.*
  
  **NOTE**: For some reason there is no "door not closed" device trigger, here is a workaround:

  https://community.home-assistant.io/t/hikvision-doorbell-videointercom-integration/532796/537

  https://community.home-assistant.io/t/hikvision-doorbell-videointercom-integration/532796/2297?
  
  
  You can use a [device trigger](https://www.home-assistant.io/docs/automation/trigger/#device-triggers) in an automation by using a trigger of type `Device`.
  Check out the [Automating Home Assistant](https://www.home-assistant.io/getting-started/automation/) guide on automations or the [Automation](https://www.home-assistant.io/docs/automation/) documentation for full details.
  
  <p align="center">
    <img src="https://raw.githubusercontent.com/pergolafabio/Hikvision-Addons/main/hikvision-doorbell/assets/docs_device_triggers_automation.png" width="600px" />
  </p>

## Isapi Control
   - `Isapi request` (This input text is usefull for sending ISAPI commands to indoor/outdoor devices. Indoor devices dont have port 80 open to send ISAPI commands, but it does work using this app, since its based on the SDK. Be carefull using this service, it can crash the app/docker if not properly used. An example service is posted below. GET/PUT is mandatory, as well as the ISAPI command, the JSON/XML is optional, depending on the command used. Make sure there is only 1 space between the input. A sample list of usefull ISAPI commands can be found here... [ISAPI](https://github.com/pergolafabio/Hikvision-Addons/blob/main/doorbell/ISAPI.md)
   
   For a full documentation, see here: [SDK Development Guide](https://github.com/pergolafabio/Hikvision-Addons/blob/main/hikvision-doorbell/docs/Device%20Network%20SDK.pdf)


  ```
  # Get call status
  action: text.set_value
  target:
    entity_id: text.ds_kd8003_isapi_request
  data:
    value: GET /ISAPI/VideoIntercom/callStatus?format=json

  # Open a door
  action: text.set_value
  target:
    entity_id: text.ds_kd8003_isapi_request
  data:
    value: PUT /ISAPI/AccessControl/RemoteControl/door/1 <RemoteControlDoor><cmd>open</cmd></RemoteControlDoor>

  ```


## Sending commands to the doorbells

There are two ways in which you can interact with your doorbells: 
- via the automatically created MQTT entities (switches, buttons)
- manually invoking the app `stdin` service

### MQTT entities

This app automatically creates [switches](https://www.home-assistant.io/integrations/switch/) and [buttons](https://www.home-assistant.io/integrations/button/) you can toggle and react to from the Home Assistant UI or from your own automations.

### STDIN service (advanced)

There is an advanced method to interact with the devices by sending a text message to the app on its `standard input` (STDIN).
You can use the built-in `hassio.addon_stdin` service provided by Home Assistant.

The input string must be in the format
```
<command> <doorbell_name> <optional_parameter>
```
- `<command>` is one of:

  | Command     | Description                                               |
  | --------    | ----                                                      |
  | unlock      | Unlock the specified door (`<optional_parameter>` must be `1` or `2`) connected to the doorbell station output relay
  | reboot      | Reboot the specified  door station
  | reject      | Reject the incoming call and stop the indoor stations from ringing
  | request     | Unknown
  | cancel      | Unknown
  | answer      | Answers the call, usefull in combination with "hangUp" afterwards, so the intercom stops ringing (idle) and you can start two way audio with Frigate for example
  | reject      | Unknown
  | bellTimeout | Unknown
  | hangUp      | Hangs up the call, usefull in combination with "answer" before, so the intercom stops ringing (idle) and you can start two way audio with Frigate for example
  | deviceOnCall| Unknown
  | atHome      | Sending scene "At home" for indoor panels
  | goOut       | Sending scene "Go out" for indoor panels
  | goToBed     | Sending scene "Go to bed" for indoor panels
  | custom      | Sending scene "custom" for indoor panels
  | setupAlarm  | Turn on the alarm on the indoor panel
  | closeAlarm  | Turn off the alarm on the indoor panel
  | muteAudioOutput   | Mutes the audio output of the doorbell / indoor station
  | unmuteAudioOutput | Unmutes the audio output of the doorbell / indoor station
  | setVolume         | Set the speaker/audio output volume (`<optional_parameter>` is the level, e.g. `setVolume front_door 5`, `0` to mute)
  | setTalkVolume     | Set the intercom talk volume (`<optional_parameter>` is the level, e.g. `setTalkVolume front_door 7`)
  | motionOn          | Enable motion detection on an outdoor station
  | motionOff         | Disable motion detection on an outdoor station
  | motionSensitivity | Set motion detection sensitivity on an outdoor station (`<optional_parameter>` is the level, e.g. `motionSensitivity front_door 4`)
  | takeSnapshot  | Take a snapshot and save it to the /media drive
  | callStatus   | Manually get the Call Status
  | callerInfo | Manually get the Caller Info
  | backlightOn | Manually turn on the backlight
  | backlightOff | Manually turn off the backlight
  | backlightAuto | Define auto mode on the backlight
  | callOn | Start an audio call
  | callOff | Stops the audio call
  | broadcastOn | Start an broadcast
  | broadcastOff | Stops the broadcast
  | sendNotice | Sends the current `Notice text` and `Notice JPEG` values, e.g. `sendNotice indoor`

- `<doorbell_name>` is the custom name given to the doorbell in the configuration options, all lowercase and with whitespace substituted by underscores `_`. 

  E.G.: If the doorbell is named `Front door`, the input string must reference it as `front_door`.

- `<optional_parameter>` can be an additional string, used for instance to specify additional options for a command

#### Example
For more details see the [official documentation]((https://www.home-assistant.io/integrations/hassio/#service-hassioaddon_stdin)) about the `hassio.addon_stdin` service.

#### Unlock a door
This service unlocks the door connected to the _1st_ output relay of the door station named `Front door`:
````yaml
service: hassio.addon_stdin
data:
  addon: aff2db71_hikvision_doorbell
  input: unlock front_door 1
````

#### Reboot the device
To reboot the doorbell named `Rear door`:
````yaml
service: hassio.addon_stdin
data:
  addon: aff2db71_hikvision_doorbell
  input: reboot rear_door
````

#### Reject a call
It might come in handy in tandem with a sensor monitoring the status of the front door. When someone presses the ring button on the doorbell, if the door is opened by hand without picking up the call, the below service rejects the call.
All indoor stations including the Hik-Connect devices stop ringing.

This example has been tested on a `DS-KD8003` outdoor unit with indoor stations named `Indoor unit`.
This type of command must be sent to an indoor station only.

````yaml
service: hassio.addon_stdin
data:
  addon: aff2db71_hikvision_doorbell
  input: reject indoor_unit
````

## Support
If you find a bug or need support [open an issue here](https://github.com/pergolafabio/Hikvision-Addons/issues/new) on GitHub.
If possible, please provide a copy of your logs in the issue form to help us better diagnose the problem!

### Troubleshooting
Have a look at the **Log** tab of the app in the Home Assistant UI.

You can increase the verbosity by changing the `system.log_level` configuration option. For instance:
```yaml
system:
  log_level: DEBUG
  sdk_log_level: DEBUG
```

*N.B.*: When app connects to a doorbell for the first time, it might happen that your door station gets stuck, because it is downloading the complete backlog of events. A reboot might be required.

