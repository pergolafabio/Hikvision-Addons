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

This repository can be added to an Home Assistant OS installation.
It provides the following apps:

## [Hikvision Doorbell](doorbell/README.md)

Connect your Hikvision IP doorbells to receive events (motion detection, incoming call, etc..) and relay back commands (reject call, open doors, take snapshots, etc...).

To quickly get started, click the following button:
[![Open your Home Assistant instance and show the dashboard of a Supervisor apps.](https://my.home-assistant.io/badges/supervisor_addon.svg)](https://my.home-assistant.io/redirect/supervisor_addon/?addon=aff2db71_hikvision_doorbell&repository_url=https%3A%2F%2Fgithub.com%2Fpergolafabio%2FHikvision-Addons)


## [Running as a standalone container](docs/docker.md)

This program can run as a standalone Docker container, for all other type of installations. (Openhab, Home Assistant Container, ...)


## [Use Asterisk as Indoor extension](asterisk/asterisk.as.indoor.md)

__NOTE__: This is not an app, just an alternate way to setup Asterisk without setting up SIP on the devices!

## [Use Advanced Card (Lovelace) with Two Audio Support](advanced_card/twowayaudio.with.advanced.camera.card.md)

__NOTE__: This is not an app, just an alternate way to answers calls using Home Assistant with Two Way Audio ISAPI support!

## License

The code and documentation of this repository are released under the [MIT License](LICENSE).

The following files are not covered by it: they belong to their own authors and keep their own terms.

- `hikvision-doorbell/lib-amd64/` and `hikvision-doorbell/lib-aarch64/`: Hikvision's Device Network SDK (HCNetSDK), proprietary, redistributed as Hikvision ships it, together with the libraries it bundles (OpenSSL, zlib, OpenAL), each under its own license.
- `hikvision-doorbell/docs/Device Network SDK.pdf` and `hikvision-doorbell/docs/Device Network SDK Programming Manual.chm`: Hikvision's documentation.
- `hikvision-doorbell/examples/hikcli-main/`: hikcli, under the Apache License 2.0 (see its `LICENSE`).
- `doorbell/icon.png`, `doorbell/logo.png`, `doorbell_beta/icon.png` and `doorbell_beta/logo.png`: the Hik-Connect logo. Hikvision and Hik-Connect are trademarks of Hangzhou Hikvision Digital Technology Co., Ltd.; this project is not affiliated with or endorsed by Hikvision.

## Donations
 Like my work? You can always [send me a donation](https://paypal.me/pergolafabio).
