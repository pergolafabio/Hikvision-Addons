# Running the app as a standalone container

This program can run as a standalone Docker container, for all other type of installations. (Openhab, Home Assistant Container, ...)

## Docker Compose

If you use Docker Compose, a sample `docker-compose.yml` file might look like the following:

```yaml
# docker-compose.yml
version: "3.8"

services:
  doorbell:
    image: ghcr.io/pergolafabio/hikvision-doorbell:latest
    # OR
    # image: ghcr.io/pergolafabio/hikvision-doorbell:3.0.25-amd64
    # OR if you are using an RPI
    # image: ghcr.io/pergolafabio/hikvision-doorbell:3.0.25-aarch64
    env_file:
      - development.env
    tty: true   # To read stdin commands
```

The contents of the `development.env` should look like:
```yaml
# JSON string with the list of doorbells or indoor stations, for all options, have a look at the [docs](https://github.com/pergolafabio/Hikvision-Addons/blob/main/doorbell/DOCS.md)
DOORBELLS=[{"name":"Outdoor", "ip": "192.168.0.70", "username": "admin", "password": "xxx"},{"name":"Indoor", "ip": "192.168.0.71", "username": "admin", "password": "xxx"}]

# Connection to MQTT broker
MQTT__HOST=192.168.0.17
#MQTT__PORT=1883
MQTT__USERNAME=admin
MQTT__PASSWORD=xxx

# Help diagnose problems during development
SYSTEM__LOG_LEVEL=INFO
SYSTEM__SDK_LOG_LEVEL=NONE

# Load C native libraries required by the Hikvision SDK. Use the correct folder depending on you architecture.
LD_LIBRARY_PATH=lib-amd64/
# Or
# LD_LIBRARY_PATH=lib-aarch64/


# Enable python module to get stacktraces from C native calls in the SDK
PYTHONFAULTHANDLER=true
```

Mount as secret:

```yaml
services:
  doorbell2mqtt:
    container_name: doorbell2mqtt
    image: ghcr.io/pergolafabio/hikvision-doorbell:latest
    secrets:
      - source: doorbells_config
        target: /data/options.json
        mode: 0400

secrets:
  doorbells_config:
    file: ./doorbells_config.json   # path on the host
```

## Virtual Indoor Extensions & Stations (SIP) in Docker

Existing standalone Docker configurations require **no changes** — Virtual Indoor support is completely opt-in.

When you enable a Virtual Indoor device (either via `register_indoor_extension` / `register_virtual_indoor` inside `DOORBELLS`, or via the optional `VIRTUAL_INDOORS` environment variable), Hikvision sends incoming SIP `INVITE` packets to **UDP port `5060`**. Make sure UDP `5060` is free on your Docker host and use one of the two networking setups below:

### Option A: Host networking (Recommended)

`network_mode: host` lets the container bind UDP `5060` directly on the host and automatically detect the real LAN IP:

```yaml
services:
  doorbell:
    image: ghcr.io/pergolafabio/hikvision-doorbell:latest
    network_mode: host
    env_file:
      - development.env
    tty: true
```

Example `development.env` using a linked extension on an SDK indoor panel, a standalone SIP extension, or a standalone outdoor virtual indoor station (with HTTP port 80 auto-registration — no SDK and no iVMS-4200 required):

```env
# Linked virtual indoor extension on an SDK indoor station (optional):
DOORBELLS=[{"name":"Outdoor", "ip": "192.168.0.70", "username": "admin", "password": "xxx"}, {"name":"Indoor", "ip": "192.168.0.71", "username": "admin", "password": "xxx", "register_indoor_extension": true}]

# Standalone Virtual Indoor SIP devices (optional; omit DOORBELLS completely to run in SIP-only mode without loading HCNetSDK):
# 1) Standalone extension on a primary indoor station (registered in iVMS-4200 first):
# VIRTUAL_INDOORS=[{"name":"Virtual Extension", "ip": "192.168.0.71", "mode": "extension", "reg_number": "10000000005", "serial_number": "Q12345678", "password": "sip_password"}]
# 2) Standalone virtual indoor station directly on an outdoor station (auto-provisioned over HTTP port 80):
VIRTUAL_INDOORS=[{"name":"Front Door Virtual Indoor", "ip": "192.168.0.70", "mode": "station", "auto_provision_http": true, "http_username": "admin", "http_password": "xxx"}]

MQTT__HOST=192.168.0.17
MQTT__USERNAME=admin
MQTT__PASSWORD=xxx
SYSTEM__LOG_LEVEL=INFO
SYSTEM__SDK_LOG_LEVEL=NONE
```

### Option B: Bridged networking (Port mapping + `local_ip`)

If you cannot use `network_mode: host` (for example on Docker Desktop or Synology bridge mode), map UDP `5060` and pass your Docker host's LAN IP via `local_ip`:

```yaml
services:
  doorbell:
    image: ghcr.io/pergolafabio/hikvision-doorbell:latest
    ports:
      - "5060:5060/udp"
    environment:
      - VIRTUAL_INDOORS=[{"name":"Front Door Virtual Indoor", "ip": "192.168.0.70", "mode": "station", "auto_provision_http": true, "http_username": "admin", "http_password": "xxx", "local_ip": "192.168.0.50"}]
      - MQTT__HOST=192.168.0.17
      - MQTT__USERNAME=admin
      - MQTT__PASSWORD=xxx
      - SYSTEM__LOG_LEVEL=INFO
```


## Dockerhub

The image is available to download from Dockerhub, the configuration values are read from the environment variables, see an example screenshot from Synology Docker or Portainer

https://hub.docker.com/r/pergolafabio/hikvision-doorbell

![Synology](synology.png)
![Portainer](portainer.png)

## Manually building and running the container

To manually build and run the container, run the following from the `hikvision-doorbell` folder (dev branch):

- Build the image, specifying your architecture.
For instance:
```bash
docker build --build-arg=BUILD_ARCH=amd64 -t hikvision-doorbell .
```

- Run a container from the built image (remember to set the required environment variables, see above for details)
```bash
docker run -e MQTT__HOST=mosquitto hikvision-doorbell
```


## Configuration
If no configuration is provided, the container uses the values from the `default_config.yaml` file present in this repository (dev branch).

The application uses [Goodconf](https://github.com/lincolnloop/goodconf) to manage its configuration.
The configuration values are read from the environment variables or from a JSON/YAML file.
If a custom configuration file is available, you can define the env variable `CONFIG_FILE_PATH` pointing to its location.

You can override a single configuration option via its corresponding environment variable. For instance by exporting the env variable `SYSTEM__LOG_LEVEL=DEBUG`.
