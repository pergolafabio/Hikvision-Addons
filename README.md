# Home Assistant Hikvision Video Intercom (Doorbells & Indoor Panels)

This repository provides both a **Home Assistant App (MQTT-based)** and a **native Home Assistant Custom Component (no MQTT, with Two-Way Audio)** for **Hikvision Video Intercom systems** — supporting both **outdoor door stations (doorbells)** and **indoor panels (indoor stations)**, as well as compatible Hikvision access control terminals.

Both integrations are built on Hikvision's official **Device Network SDK (`HCNetSDK`)**, connecting directly to your outdoor door stations and indoor panels locally over SDK port `8000` (no cloud or Hik-Connect account required). Using the native SDK enables instant push events (doorbell rings, unlocks, motion, alarms), full outdoor & indoor panel control (relays, scenes, alarm zones, notices, audio broadcast), and ISAPI commands — even on firmware and models where standard HTTP ISAPI endpoints are limited or unavailable.

## [Hikvision Doorbell App (MQTT)](doorbell/README.md)

MQTT-based Home Assistant App that connects your Hikvision IP doorbells and indoor stations to Home Assistant via MQTT Discovery — ideal for Home Assistant OS or standalone Docker setups (`amd64` / `aarch64` / `i386`).

**Quick install:**
1. Click the button below (or add `https://github.com/pergolafabio/Hikvision-Addons` in **Settings → Apps → App Store → ⋮ → Repositories**).
2. Install **Hikvision Doorbell**, enter your station IP/credentials under **Configuration**, and start the app.

[![Add repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fpergolafabio%2FHikvision-Addons)
[![Open Hikvision Doorbell App](https://my.home-assistant.io/badges/supervisor_addon.svg)](https://my.home-assistant.io/redirect/supervisor_addon/?addon=aff2db71_hikvision_doorbell&repository_url=https%3A%2F%2Fgithub.com%2Fpergolafabio%2FHikvision-Addons)

## [Hikvision Doorbell Custom Component (Native / Two-Way Audio & SIP Video Talk)](https://github.com/pergolafabio/hikvision-doorbell)

Native Home Assistant integration (`custom_components/hikvision_doorbell`) with **no MQTT broker required**, UI config flow setup, isolated SDK worker process, and **full native live Video + Two-Way Audio** via Home Assistant's built-in `go2rtc` (HA 2026.11+, `amd64` / `aarch64`):

- **Outdoor Station Camera + Two-Way Audio (RTSP + ISAPI):** Live RTSP camera entity with native HA two-way talk and on-demand fresh snapshots.
- **Virtual Indoor SIP Camera + Real SIP Two-Way Talk:** Answer incoming calls directly from the camera entity with **live H.264 video and full two-way audio purely over SIP + UDP RTP** — no RTSP port `554` and no outdoor station `admin` password required (automatically answers when you press *Start two-way audio* and hangs up when you press *Stop two-way audio* or close the camera).
- **Zero-YAML UI Setup:** Guided config flow for SDK devices, standalone Virtual Indoor Extensions, and one-click HTTP port-80 auto-registered Virtual Indoor Stations.

**Quick install:**
1. Click the button below (or in **Marketplace → ⋮ → Custom repositories**, add `https://github.com/pergolafabio/hikvision-doorbell` as **Integration**), download **Hikvision Doorbell**, and restart HA. *(Manual: extract `hikvision_doorbell.zip` from the [latest Release](https://github.com/pergolafabio/hikvision-doorbell/releases) into `/config/`.)*
2. Go to **Settings → Devices & Services → Add Integration** → **Hikvision Doorbell**.

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=pergolafabio&repository=hikvision-doorbell&category=integration)

> **Note (Two-Way Audio):** Native two-way audio in Home Assistant (2026.11+) is currently a Labs feature and must be enabled under **Settings → System → Labs → Two-way audio** (requires accessing Home Assistant over HTTPS for browser microphone access).

### Which one should I choose? (Custom Component vs MQTT App)

| Feature | Custom Component (Native) | MQTT App (Add-on / Docker) |
| --- | :---: | :---: |
| **MQTT broker required?** | No | Yes |
| **UI Config Flow setup** | Yes | App YAML config / `.env` |
| **SDK Events, Relays, Users, Passwords, Notices, Scenes, ISAPI** | Yes | Yes |
| **Virtual Indoor SIP (Ring, Originator, Call History, Answer/Reject/Hangup)** | Yes | Yes |
| **Live Outdoor Camera + Native Two-Way Audio (RTSP + ISAPI)** | **Yes** | Snapshots only |
| **Live Virtual Indoor SIP Camera + Real SIP Two-Way Talk (Video + Audio over SIP)** | **Yes** | No (MQTT only) |
| **Standalone Docker / non-HA (OpenHAB, etc.) & `i386`** | No | **Yes** |

## What It Can Do

Both the MQTT App and the Custom Component expose your Hikvision outdoor and indoor intercom stations in Home Assistant:

- **Real-Time Events & Sensors:** Incoming doorbell ring / call state, missed calls, motion detection, door unlock / access control events (card, face, fingerprint, PIN, indoor unlock), tamper & zone alarms, and device online/offline status.
- **Door & Call Control:** Unlock doors and indoor COM relays, answer / reject / hang up calls, initiate intercom calls, and reboot stations.
- **Virtual Indoor Extensions & Stations (SIP):** Register Home Assistant as a virtual Hikvision indoor extension (on a primary indoor panel) or virtual primary indoor station (directly on an outdoor station, with optional HTTP port-80 auto-provisioning — no SDK or iVMS-4200 required) for instant SIP ring/originator sensors, call history (`Last call result`), and SIP Answer/Reject/Hangup controls. Available in both the MQTT App and the Custom Component (the Custom Component additionally provides a **live SIP Camera with Two-Way Audio**).
- **Snapshots & Live Video:** Automatic snapshots on ring and unlock/authentication events, on-demand snapshot capture, plus a **live Camera entity with Two-Way Audio** (Custom Component).
- **Audio & Device Settings:** Output & talk volume sliders, outdoor motion detection switch & sensitivity slider, outdoor backlight mode (`on` / `off` / `auto`), and indoor station scenes (Home, Away, Sleep, Custom).
- **Notices & Announcements:** Send text and image notices directly to indoor stations, and broadcast audio messages.
- **Access Management:** Manage outdoor station users, RFID cards/badges, validity dates, and public door unlock passwords directly from Home Assistant, plus privacy mode to redact sensitive card numbers.
- **Custom ISAPI Commands:** Execute raw ISAPI `GET` / `PUT` / `POST` / `DELETE` requests directly against your stations.

### Example

<p align="center">
   <img src="https://raw.githubusercontent.com/pergolafabio/Hikvision-Addons/main/hikvision-doorbell/assets/outdoor.png" width="500px" alt="Outdoor station entities">
</p>
<p align="center">
   <img src="https://raw.githubusercontent.com/pergolafabio/Hikvision-Addons/main/hikvision-doorbell/assets/indoor.png" width="500px" alt="Indoor station entities">
</p>
<p align="center">
   <img src="https://raw.githubusercontent.com/pergolafabio/Hikvision-Addons/main/hikvision-doorbell/assets/users.png" width="500px" alt="User management entities">
</p>


## [Running as a standalone container](docs/docker.md)

This program can run as a standalone Docker container, for all other type of installations. (Openhab, Home Assistant Container, ...)


## Tips & Guides

- **[Use Asterisk as Indoor extension](asterisk/asterisk.as.indoor.md)** — An alternative way to set up Asterisk as an indoor extension without configuring SIP on the devices.
- **[Use Advanced Card (Lovelace) with Two-Way Audio Support](advanced_card/twowayaudio.with.advanced.camera.card.md)** — An alternative way to answer calls in Home Assistant using the Advanced Camera Card with Two-Way Audio ISAPI support.

## Supported devices

These devices have been reported to be working by other HA users.
If your device is not on the list, we are happy to include it — just [open an issue here](https://github.com/pergolafabio/Hikvision-Addons/issues) on GitHub and let us know which device you have.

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

## License

The code and documentation of this repository are released under the [MIT License](LICENSE).

The following files are not covered by it: they belong to their own authors and keep their own terms.

- `hikvision-doorbell/lib-amd64/`, `hikvision-doorbell/lib-aarch64/`, and `custom_components/hikvision_doorbell/sdk/libs/`: Hikvision's Device Network SDK (HCNetSDK), proprietary, redistributed as Hikvision ships it, together with the libraries it bundles (OpenSSL, zlib, OpenAL), each under its own license.
- `hikvision-doorbell/docs/Device Network SDK.pdf` and `hikvision-doorbell/docs/Device Network SDK Programming Manual.chm`: Hikvision's documentation.
- `hikvision-doorbell/examples/hikcli-main/`: hikcli, under the Apache License 2.0 (see its `LICENSE`).
- `doorbell/icon.png`, `doorbell/logo.png`, `doorbell_beta/icon.png`, `doorbell_beta/logo.png`, and `custom_components/hikvision_doorbell/brand/`: the Hik-Connect logo. Hikvision and Hik-Connect are trademarks of Hangzhou Hikvision Digital Technology Co., Ltd.; this project is not affiliated with or endorsed by Hikvision.

## Donations

Like my work? You can always [send me a donation](https://paypal.me/pergolafabio).

## Credits

This project was initially inspired by [this script](https://github.com/laszlojakab/hikvision-intercom-python-demo).
