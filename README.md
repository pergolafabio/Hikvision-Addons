# Home Assistant Hikvision Apps

<p align="center">
    <a href="https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fpergolafabio%2FHikvision-Addons">
        <img src="https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg" alt="Open your Home Assistant instance and show the add apps repository dialog with a specific repository URL pre-filled.">
    </a>
</p>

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

This repository provides both a **Home Assistant App (Add-on, MQTT-based)** and a **native Home Assistant Custom Component (no MQTT, with Two-Way Audio)** for Hikvision IP doorbells and indoor stations.

Both integrations are built on Hikvision's official **Device Network SDK (`HCNetSDK`)**, connecting directly to your stations locally over SDK port `8000` (no cloud or Hik-Connect account required). Using the native SDK enables instant push events (doorbell rings, unlocks, motion, alarms), full indoor/outdoor control, notices, and ISAPI commands — even on firmware and models where standard HTTP ISAPI endpoints are limited or unavailable.

## [Hikvision Doorbell App (MQTT)](doorbell/README.md)

MQTT-based Home Assistant App (Add-on) that connects your Hikvision IP doorbells and indoor stations to Home Assistant via MQTT Discovery — ideal for Home Assistant OS or standalone Docker setups.

**Quick install (App):**
1. Click the button below (or go to **Settings → Apps → App Store → ⋮ → Repositories** and add `https://github.com/pergolafabio/Hikvision-Addons`).
2. Install **Hikvision Doorbell**, configure your station IP/credentials under **Configuration**, and start the app.

[![Open your Home Assistant instance and show the dashboard of a Supervisor apps.](https://my.home-assistant.io/badges/supervisor_addon.svg)](https://my.home-assistant.io/redirect/supervisor_addon/?addon=aff2db71_hikvision_doorbell&repository_url=https%3A%2F%2Fgithub.com%2Fpergolafabio%2FHikvision-Addons)

## [Hikvision Doorbell Custom Component (Native / Two-Way Audio)](custom_components/hikvision_doorbell/README.md)

Native Home Assistant integration (`custom_components/hikvision_doorbell`) with **no MQTT broker required**, UI config flow setup, isolated SDK worker process, and a **native Home Assistant Camera entity with Two-Way Audio** (RTSP + ISAPI via Home Assistant's built-in `go2rtc`, HA 2026.11+).

**Quick install (Custom Component):**
1. **Via Marketplace:** Open **Marketplace** → **⋮** → **Custom repositories** → add `https://github.com/pergolafabio/Hikvision-Addons` as an **Integration**, download **Hikvision Doorbell**, and restart Home Assistant. *(Or download `hikvision_doorbell.zip` from the latest GitHub Release and extract `custom_components/hikvision_doorbell` into `/config/custom_components/`.)*
2. Go to **Settings → Devices & Services → Add Integration** and search for **Hikvision Doorbell**.

> **Note (Two-Way Audio):** Native two-way audio in Home Assistant (2026.11+) is currently a Labs feature and must be enabled under **Settings → System → Labs → Two-way audio** (requires accessing Home Assistant over HTTPS for browser microphone access).

## What It Can Do

Both the MQTT App and the Custom Component expose your Hikvision outdoor and indoor intercom stations in Home Assistant:

- **Real-Time Events & Sensors:** Incoming doorbell ring / call state, missed calls, motion detection, door unlock / access control events (card, face, fingerprint, PIN, indoor unlock), tamper & zone alarms, and device online/offline status.
- **Door & Call Control:** Unlock doors and indoor COM relays, answer / reject / hang up calls, initiate intercom calls, and reboot stations.
- **Snapshots & Live Video:** Automatic snapshots on ring and unlock/authentication events, on-demand snapshot capture, plus a **live Camera entity with Two-Way Audio** (Custom Component).
- **Audio & Device Settings:** Output & talk volume sliders, outdoor motion detection switch & sensitivity slider, outdoor backlight mode (`on` / `off` / `auto`), and indoor station scenes (Home, Away, Sleep, Custom).
- **Notices & Announcements:** Send text and image notices directly to indoor stations, and broadcast audio messages.
- **Access Management:** Manage outdoor station users, RFID cards/badges, validity dates, and public door unlock passwords directly from Home Assistant, plus privacy mode to redact sensitive card numbers.
- **Custom ISAPI Commands:** Execute raw ISAPI `GET` / `PUT` / `POST` / `DELETE` requests directly against your stations.


## [Running as a standalone container](docs/docker.md)

This program can run as a standalone Docker container, for all other type of installations. (Openhab, Home Assistant Container, ...)


## Tips & Guides

- **[Use Asterisk as Indoor extension](asterisk/asterisk.as.indoor.md)** — An alternative way to set up Asterisk as an indoor extension without configuring SIP on the devices.
- **[Use Advanced Card (Lovelace) with Two-Way Audio Support](advanced_card/twowayaudio.with.advanced.camera.card.md)** — An alternative way to answer calls in Home Assistant using the Advanced Camera Card with Two-Way Audio ISAPI support.

## License

The code and documentation of this repository are released under the [MIT License](LICENSE).

The following files are not covered by it: they belong to their own authors and keep their own terms.

- `hikvision-doorbell/lib-amd64/`, `hikvision-doorbell/lib-aarch64/`, and `custom_components/hikvision_doorbell/sdk/libs/`: Hikvision's Device Network SDK (HCNetSDK), proprietary, redistributed as Hikvision ships it, together with the libraries it bundles (OpenSSL, zlib, OpenAL), each under its own license.
- `hikvision-doorbell/docs/Device Network SDK.pdf` and `hikvision-doorbell/docs/Device Network SDK Programming Manual.chm`: Hikvision's documentation.
- `hikvision-doorbell/examples/hikcli-main/`: hikcli, under the Apache License 2.0 (see its `LICENSE`).
- `doorbell/icon.png`, `doorbell/logo.png`, `doorbell_beta/icon.png`, `doorbell_beta/logo.png`, and `custom_components/hikvision_doorbell/brand/`: the Hik-Connect logo. Hikvision and Hik-Connect are trademarks of Hangzhou Hikvision Digital Technology Co., Ltd.; this project is not affiliated with or endorsed by Hikvision.

## Donations
 Like my work? You can always [send me a donation](https://paypal.me/pergolafabio).
