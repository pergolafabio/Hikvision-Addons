# Home Assistant App: Hikvision Doorbell

<p align="center">
   <a href="https://img.shields.io/badge/amd64-yes-green.svg">
      <img alt="Supports amd64 Architecture" src="https://img.shields.io/badge/amd64-yes-green.svg">
   </a>
   <a href="https://img.shields.io/badge/aarch64-yes-green.svg">
      <img alt="Supports aarch64 Architecture" src="https://img.shields.io/badge/aarch64-yes-green.svg">
   </a>
   <a href="https://img.shields.io/badge/i386-yes-green.svg">
      <img alt="Supports i386 Architecture" src="https://img.shields.io/badge/i386-yes-green.svg">
   </a>
</p>

Connect your Hikvision IP door stations to Home Assistant to receive events (like motion detection or incoming calls) and send back commands (like opening a door connected to the door station relay or rejecting a call).

Make sure to read the full documentation here! [Readme](DOCS.md)

__NOTE__: This is the stable version of the app.
You feedback is very welcome! If you have any doubt, would like to report an issue or to simply chime in, please have a look at the [Github Issues page](https://github.com/pergolafabio/Hikvision-Addons/issues) and drop us a note!


## Features
- Capture doorbell **events** (both Home Assistant `event` entities and device triggers): _doorbell ringing_ / _motion detection_ / _door unlocked (with user name)_ / _tamper alarm_ / _access control & ISAPI alarms_
- **Open doors** connected to the doorbell (_useful for older devices where port 80 is blocked and `ISAPI` is not available_)
- Remote actions such as **answering**/**rejecting** the call, **hanging** up.

   _This can be exploited in an HA automation. When for example a Zigbee door sensor signals a door opened, the ringing on the indoor stations and on the Hik-Connect devices is stopped. See the documentation for more details._
- **Virtual Indoor Extensions & Stations (SIP)**: register Home Assistant as a virtual indoor extension on a primary indoor panel (or directly on an outdoor station, with optional HTTP port-80 auto-provisioning and **SIP-only mode** requiring no SDK) to receive instant SIP ring/originator sensors, `Last call result` call history, and reliable SIP Answer / Reject / Hangup buttons — even on firmware or devices where SDK ring events or call controls don't work. *(Note: native live SIP Camera + Two-Way Audio requires the Custom Component.)*
- **Manage users & badges** on supported outdoor stations (create, edit, and delete users, assign multiple badges, choose Lock 1 or Lock 2, and set validity date/time ranges)
- **Manage public door passwords** on supported outdoor stations (`Public 1`–`Public 16`, Lock 1 or Lock 2, and remarks)
- **Send notices** (text and optional JPEG image) to indoor stations
- **Audio output & talk volume** sliders for indoor and outdoor stations (synced with live levels on startup)
- **Motion detection** binary sensor, enable/disable switch, and sensitivity slider for outdoor stations
- **Latest snapshot** image entity on incoming calls (`snapshot`) and unlock/authentication events (`event_snapshot`)
- Optional **privacy mode** to omit NFC card/badge numbers from MQTT events, entity attributes, and logs while still resolving user names
- **Reboot** the door station and send custom **ISAPI requests**
- Remote scenes / alarm / zone support such as **atHome**/**goOut**/**goToBed**/**custom** on indoor stations
- Control the **backlight** of your outdoor station
- **Broadcast** an audio file to an indoor station
- **Make a call** with an indoor panel with audio
- Optional **online state** sensor to monitor device connectivity
- ...

### Example

Here is an example setup showing two doorbells, an indoor and an outdoor unit and users control:

<p align="center">
   <img src="https://raw.githubusercontent.com/pergolafabio/Hikvision-Addons/main/hikvision-doorbell/assets/outdoor.png" width="500px">
</p>
<p align="center">
   <img src="https://raw.githubusercontent.com/pergolafabio/Hikvision-Addons/main/hikvision-doorbell/assets/indoor.png" width="500px">
</p>
<p align="center">
   <img src="https://raw.githubusercontent.com/pergolafabio/Hikvision-Addons/main/hikvision-doorbell/assets/users.png" width="500px">
</p>
Make sure to read the full documentation here! [Readme](DOCS.md)

## Getting started

**Note**: **Hikvision Doorbell** requires an MQTT broker to function correctly. Refer to the **Documentation** tab of the app to learn how to setup the official **Mosquitto app**.

__NOTE__: To use this _stable_ version, enable __Advanced mode__ in you Home Assistant profile:
   - Click on you user name (in the lower-left corner of Home Assistant UI)
   - Scroll down the profile page and toggle __Advanced Mode__
     <p align="center">
     <img src="https://user-images.githubusercontent.com/4510647/221361317-a9076a72-9762-4320-8302-24414e6019f2.png" width="600">
     </p>
- Click the following button to automatically open the app in you Home Assistance UI:
   <p align="center">
      <a href="https://my.home-assistant.io/redirect/supervisor_addon/?addon=aff2db71_hikvision_doorbell&repository_url=https%3A%2F%2Fgithub.com%2Fpergolafabio%2FHikvision-Addons" target="_blank">
         <img src="https://my.home-assistant.io/badges/supervisor_addon.svg" alt="Open your Home Assistant instance and show the dashboard of a Supervisor app." />
      </a>
   </p>

   If you are having problems, here are the manual steps:
   - Open you Home Assistance interface, and navigate to `Settings` -> `Apps` -> `Apps store` -> `Repositories` (in the upper-right corner)
   - Paste the following URL in the input field: `https://github.com/pergolafabio/Hikvision-Addons`
   - Confirm the dialog by clicking **ADD**.
   - **Hikvision Doorbell** should be available in the _app store_ of your Home Assistant. (If it is not visible after some minutes, reload the store page by navigating to _Settings_ -> _appss_ -> _apps store_).
- Select the **Hikvision Doorbell ** app, then click **INSTALL**.
- Have a look at the **Documentation** tab of the app to setup the required configuration and to understand how this app can be integrated in Home Assistant
(The documentation can also be browsed online in the [Github repository](DOCS.md)).

## Supported devices
These devices have been reported to be working from other HA users.
If your device is not on the list, we are happy to include it. Just [open an issue here](https://github.com/pergolafabio/Hikvision-Addons/issues) on GitHub and let us know the kind of device you have.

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
- Seems other rebranded devices confirmed working like: VDM10 made by Metzler 
- ...
- This is just a confirmed list, probably other devices are working too...
- DS-KV8102-IM (First generation not supported, only open lock works)
- DS-K1T502DBFWX (Not supported at all)
- DS-HD1 and DS-HD2 not supported? They dont support ISAPI?

Make sure to read the full documentation here! [Readme](DOCS.md)

## Additional resources
- [Home Assistant community forum](https://community.home-assistant.io/t/hikvision-doorbell-videointercom-integration/532796)

## Contributing

This is an active open-source project. We are always open to people who want to
use the code or contribute to it. Thank you for being involved! :heart_eyes:


### Contributors
<a href="https://github.com/pergolafabio/Hikvision-Addons/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=pergolafabio/Hikvision-Addons" />
</a>

Made with [contrib.rocks](https://contrib.rocks).

## Donations
 Like my work? You can always [send me a donation](https://paypal.me/pergolafabio).

## Credits
This app was initially inspired by [this script](https://github.com/laszlojakab/hikvision-intercom-python-demo).
