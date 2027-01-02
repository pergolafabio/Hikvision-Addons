"""Hikvision Doorbell native Home Assistant integration (no MQTT required)."""

from __future__ import annotations

import inspect
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr

from .const import (
    CONF_ALARM_STATE_POLL,
    CONF_AUTO_PROVISION_HTTP,
    CONF_CALL_STATE_POLL,
    CONF_ENTRY_TYPE,
    CONF_EVENT_SNAPSHOT,
    CONF_EXTENSION_REREGISTER_INTERVAL,
    CONF_EXTENSION_SERIAL,
    CONF_HOST,
    CONF_HTTP_PASSWORD,
    CONF_HTTP_PORT,
    CONF_HTTP_USERNAME,
    CONF_NAME,
    CONF_ONLINE_SENSOR,
    CONF_OUTPUT_RELAYS,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_PRIVACY_MODE,
    CONF_REG_NUMBER,
    CONF_REGISTER_INDOOR_EXTENSION,
    CONF_REGISTER_VIRTUAL_INDOOR,
    CONF_SCENE_STATE_POLL,
    CONF_SCENES,
    CONF_SDK_LOG_LEVEL,
    CONF_SIP_SERVER_PORT,
    CONF_SNAPSHOT,
    CONF_USERNAME,
    DEFAULT_ALARM_STATE_POLL,
    DEFAULT_AUTO_PROVISION_HTTP,
    DEFAULT_EVENT_SNAPSHOT,
    DEFAULT_EXTENSION_REREGISTER_INTERVAL,
    DEFAULT_EXTENSION_SERIAL,
    DEFAULT_HTTP_PORT,
    DEFAULT_ONLINE_SENSOR,
    DEFAULT_PORT,
    DEFAULT_PRIVACY_MODE,
    DEFAULT_REG_NUMBER,
    DEFAULT_REGISTER_INDOOR_EXTENSION,
    DEFAULT_REGISTER_VIRTUAL_INDOOR,
    DEFAULT_SCENE_STATE_POLL,
    DEFAULT_SCENES,
    DEFAULT_SDK_LOG_LEVEL,
    DEFAULT_SIP_SERVER_PORT,
    DEFAULT_SNAPSHOT,
    DEFAULT_STATION_REG_NUMBER,
    DEFAULT_STATION_SERIAL,
    DOMAIN,
    ENTRY_TYPE_VIRTUAL_INDOOR,
    ENTRY_TYPE_VIRTUAL_INDOOR_STATION,
    PLATFORMS,
    SERVICE_BROADCAST_AUDIO,
    SERVICE_CALL_ISAPI,
    SERVICE_CALL_SIGNAL,
    SERVICE_SEND_NOTICE,
    SERVICE_STOP_BROADCAST,
    SERVICE_TAKE_SNAPSHOT,
    SERVICE_UNLOCK_DOOR,
    VIRTUAL_INDOOR_PLATFORMS,
)
from .doorbell import DoorbellConfig
from .hub import DoorbellHub, SDKRuntime, WorkerSDKError
from .sdk.utils import SDKLogLevel

_LOGGER = logging.getLogger(__name__)

HikvisionConfigEntry = ConfigEntry[DoorbellHub]

_ALL_SERVICES = (
    SERVICE_SEND_NOTICE,
    SERVICE_CALL_ISAPI,
    SERVICE_CALL_SIGNAL,
    SERVICE_BROADCAST_AUDIO,
    SERVICE_STOP_BROADCAST,
    SERVICE_TAKE_SNAPSHOT,
    SERVICE_UNLOCK_DOOR,
)

_CALL_SIGNAL_MAP = {
    "request": ("request", 0),
    "cancel": ("cancel", 1),
    "answer": ("answer", 2),
    "reject": ("reject", 3),
    "hangUp": ("hangUp", 5),
}


def _optional_output_relays(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        relays = int(value)
    except (TypeError, ValueError):
        return None
    return relays if 0 <= relays <= 8 else None


def _positive_poll_interval(value: Any, default: int | None) -> int | None:
    if isinstance(value, bool):
        return default
    try:
        interval = int(value)
    except (TypeError, ValueError):
        return default
    return interval if 1 <= interval <= 3600 else default


def _reregister_interval_minutes(value: Any) -> int:
    if isinstance(value, bool):
        return DEFAULT_EXTENSION_REREGISTER_INTERVAL
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return DEFAULT_EXTENSION_REREGISTER_INTERVAL
    return minutes if 1 <= minutes <= 60 else DEFAULT_EXTENSION_REREGISTER_INTERVAL


def _config_from_entry(entry: HikvisionConfigEntry) -> tuple[DoorbellConfig, SDKLogLevel]:
    data = entry.data
    opts = entry.options
    cfg = DoorbellConfig(
        name=data[CONF_NAME],
        ip=data[CONF_HOST],
        port=data.get(CONF_PORT, DEFAULT_PORT),
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        output_relays=_optional_output_relays(opts.get(CONF_OUTPUT_RELAYS)),
        snapshot=opts.get(CONF_SNAPSHOT, DEFAULT_SNAPSHOT),
        event_snapshot=opts.get(CONF_EVENT_SNAPSHOT, DEFAULT_EVENT_SNAPSHOT),
        privacy_mode=opts.get(CONF_PRIVACY_MODE, DEFAULT_PRIVACY_MODE),
        scenes=opts.get(CONF_SCENES, DEFAULT_SCENES),
        online_sensor=opts.get(CONF_ONLINE_SENSOR, DEFAULT_ONLINE_SENSOR),
        call_state_poll=_positive_poll_interval(opts.get(CONF_CALL_STATE_POLL), None),
        scene_state_poll=_positive_poll_interval(
            opts.get(CONF_SCENE_STATE_POLL), DEFAULT_SCENE_STATE_POLL
        ),
        alarm_state_poll=_positive_poll_interval(
            opts.get(CONF_ALARM_STATE_POLL), DEFAULT_ALARM_STATE_POLL
        ),
        register_indoor_extension=bool(
            opts.get(CONF_REGISTER_INDOOR_EXTENSION, DEFAULT_REGISTER_INDOOR_EXTENSION)
        ),
        register_virtual_indoor=bool(
            opts.get(CONF_REGISTER_VIRTUAL_INDOOR, DEFAULT_REGISTER_VIRTUAL_INDOOR)
        ),
        extension_reregister_interval=_reregister_interval_minutes(
            opts.get(CONF_EXTENSION_REREGISTER_INTERVAL)
        ),
    )
    sdk_level_name = opts.get(CONF_SDK_LOG_LEVEL, DEFAULT_SDK_LOG_LEVEL)
    try:
        sdk_level = SDKLogLevel[sdk_level_name]
    except KeyError:
        sdk_level = SDKLogLevel.NONE
    return cfg, sdk_level


def _resolve_hub(
    hass: HomeAssistant, runtime: SDKRuntime, doorbell_name: str | None
) -> DoorbellHub:
    domain_data = hass.data.get(DOMAIN, {})
    standalone_hubs: dict[str, DoorbellHub] = domain_data.get("standalone_hubs", {})
    all_hubs: list[DoorbellHub] = [*runtime.hubs.values(), *standalone_hubs.values()]
    if doorbell_name:
        target = doorbell_name.lower()
        for hub in all_hubs:
            if hub.config.name.lower() == target:
                return hub
        raise ServiceValidationError(f"Unknown Hikvision doorbell '{doorbell_name}'")
    if len(all_hubs) == 1:
        return all_hubs[0]
    raise ServiceValidationError(
        "Multiple Hikvision doorbells are configured; please specify the 'doorbell' parameter."
    )


def _register_services(hass: HomeAssistant, runtime: SDKRuntime) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_SEND_NOTICE):
        return

    async def handle_send_notice(call: ServiceCall) -> None:
        hub = _resolve_hub(hass, runtime, call.data.get("doorbell"))
        try:
            await hub.async_send_notice(call.data.get("text"), call.data.get("image_path"))
        except HomeAssistantError as err:
            hub.log_activity("error", str(err))
            raise
        except Exception as err:
            msg = f"Failed to send notice: {err}"
            hub.log_activity("error", msg)
            raise HomeAssistantError(msg) from err

    async def handle_call_isapi(call: ServiceCall) -> ServiceResponse:
        hub = _resolve_hub(hass, runtime, call.data.get("doorbell"))
        method = call.data["method"]
        url = call.data["url"]
        body = call.data.get("body", "")
        cmd = f"{method} {url} {body}".strip()
        try:
            response = await hub.async_call_isapi_command(cmd)
        except HomeAssistantError as err:
            hub.log_activity("error", str(err))
            raise
        except Exception as err:
            msg = f"ISAPI request failed: {err}"
            hub.log_activity("error", msg)
            raise HomeAssistantError(msg) from err
        return {"response": response}

    async def handle_call_signal(call: ServiceCall) -> None:
        hub = _resolve_hub(hass, runtime, call.data.get("doorbell"))
        cmd = call.data["command"]
        call_id = call.data.get("call_id")
        if cmd not in _CALL_SIGNAL_MAP:
            raise ServiceValidationError(f"Unsupported call signal command: {cmd}")
        ext = hub.indoor_extension
        use_sip = (
            ext is not None
            and cmd in ("answer", "reject", "hangUp")
            and (hub.is_standalone_extension or call_id is not None or ext.has_active_call)
        )
        if use_sip and ext is not None:
            try:
                if cmd == "answer":
                    await ext.async_answer(call_id=call_id)
                elif cmd == "reject":
                    await ext.async_reject(call_id=call_id)
                elif cmd == "hangUp":
                    await ext.async_hangup(call_id=call_id)
                return
            except HomeAssistantError as err:
                hub.log_extension_activity("error", str(err))
                raise
            except Exception as err:
                msg = f"Failed to send SIP call signal '{cmd}': {err}"
                hub.log_extension_activity("error", msg)
                raise HomeAssistantError(msg) from err

        if hub.is_standalone_extension:
            raise ServiceValidationError(
                f"Command '{cmd}' is not supported on standalone virtual indoor devices"
            )

        isapi_cmd, sdk_code = _CALL_SIGNAL_MAP[cmd]
        try:
            await hub.async_call_signal(isapi_cmd, sdk_code)
        except HomeAssistantError as err:
            hub.log_activity("error", str(err))
            raise
        except Exception as err:
            msg = f"Failed to send call signal '{cmd}': {err}"
            hub.log_activity("error", msg)
            raise HomeAssistantError(msg) from err

    async def handle_broadcast_audio(call: ServiceCall) -> None:
        hub = _resolve_hub(hass, runtime, call.data.get("doorbell"))
        try:
            await hub.async_broadcast_on(call.data.get("audio_path"))
        except HomeAssistantError as err:
            hub.log_activity("error", str(err))
            raise
        except Exception as err:
            msg = f"Failed to broadcast audio: {err}"
            hub.log_activity("error", msg)
            raise HomeAssistantError(msg) from err

    async def handle_stop_broadcast(call: ServiceCall) -> None:
        hub = _resolve_hub(hass, runtime, call.data.get("doorbell"))
        try:
            await hub.async_broadcast_off()
        except HomeAssistantError as err:
            hub.log_activity("error", str(err))
            raise
        except Exception as err:
            msg = f"Failed to stop broadcast: {err}"
            hub.log_activity("error", msg)
            raise HomeAssistantError(msg) from err

    async def handle_take_snapshot(call: ServiceCall) -> None:
        hub = _resolve_hub(hass, runtime, call.data.get("doorbell"))
        try:
            data = await hub.async_take_snapshot()
        except HomeAssistantError as err:
            hub.log_activity("error", str(err))
            raise
        except Exception as err:
            msg = f"Failed to capture snapshot from {hub.config.name}: {err}"
            hub.log_activity("error", msg)
            raise HomeAssistantError(msg) from err
        if not data:
            msg = f"Failed to capture snapshot from {hub.config.name}"
            hub.log_activity("error", msg)
            raise HomeAssistantError(msg)

    async def handle_unlock_door(call: ServiceCall) -> None:
        hub = _resolve_hub(hass, runtime, call.data.get("doorbell"))
        door_id = int(call.data.get("door_id", 1)) - 1
        try:
            await hub.async_unlock_door(door_id)
        except HomeAssistantError as err:
            hub.log_activity("error", str(err))
            raise
        except Exception as err:
            msg = f"Failed to unlock door {door_id + 1}: {err}"
            hub.log_activity("error", msg)
            raise HomeAssistantError(msg) from err

    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_NOTICE,
        handle_send_notice,
        schema=vol.Schema(
            {
                vol.Optional("doorbell"): str,
                vol.Optional("text"): str,
                vol.Optional("image_path"): str,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CALL_ISAPI,
        handle_call_isapi,
        schema=vol.Schema(
            {
                vol.Optional("doorbell"): str,
                vol.Required("method"): str,
                vol.Required("url"): str,
                vol.Optional("body", default=""): str,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CALL_SIGNAL,
        handle_call_signal,
        schema=vol.Schema(
            {
                vol.Optional("doorbell"): str,
                vol.Required("command"): vol.In(list(_CALL_SIGNAL_MAP)),
                vol.Optional("call_id"): str,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_BROADCAST_AUDIO,
        handle_broadcast_audio,
        schema=vol.Schema(
            {
                vol.Optional("doorbell"): str,
                vol.Optional("audio_path"): str,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_STOP_BROADCAST,
        handle_stop_broadcast,
        schema=vol.Schema({vol.Optional("doorbell"): str}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_TAKE_SNAPSHOT,
        handle_take_snapshot,
        schema=vol.Schema({vol.Optional("doorbell"): str}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_UNLOCK_DOOR,
        handle_unlock_door,
        schema=vol.Schema(
            {
                vol.Optional("doorbell"): str,
                vol.Optional("door_id", default=1): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=8)
                ),
            }
        ),
    )


def _unregister_services(hass: HomeAssistant) -> None:
    for service in _ALL_SERVICES:
        if hass.services.has_service(DOMAIN, service):
            hass.services.async_remove(DOMAIN, service)


async def _async_update_listener(hass: HomeAssistant, entry: HikvisionConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


_STANDALONE_ENTRY_TYPES = (ENTRY_TYPE_VIRTUAL_INDOOR, ENTRY_TYPE_VIRTUAL_INDOOR_STATION)


async def async_setup_entry(hass: HomeAssistant, entry: HikvisionConfigEntry) -> bool:
    """Set up Hikvision Doorbell from a config entry."""
    if entry.data.get(CONF_ENTRY_TYPE) in _STANDALONE_ENTRY_TYPES:
        return await _async_setup_standalone_virtual_indoor(hass, entry)

    domain_data: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    runtime: SDKRuntime = domain_data.setdefault("runtime", SDKRuntime(hass))

    cfg, sdk_level = _config_from_entry(entry)
    try:
        await runtime.async_ensure_initialized(
            sdk_log_level=sdk_level,
            enable_exception_cb=bool(cfg.online_sensor),
        )
    except Exception as err:
        raise ConfigEntryNotReady(f"Unable to initialize Hikvision SDK worker: {err}") from err

    hub = DoorbellHub(hass, entry.entry_id, cfg, runtime)
    try:
        await hub.async_setup()
    except (WorkerSDKError, Exception) as err:
        raise ConfigEntryNotReady(
            f"Unable to connect to Hikvision doorbell {cfg.name} ({cfg.ip}): {err}"
        ) from err

    runtime.register_hub(entry.entry_id, hub)
    entry.runtime_data = hub

    device_registry = dr.async_get(hass)
    parent_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, hub.serial_number)},
        name=hub.config.name,
        manufacturer="Hikvision",
        model=hub.model,
        sw_version=hub.sw_version,
        hw_version=hub.hw_version,
    )
    hub.parent_device_id = parent_device.id
    hub.log_activity("info", f"Connected ({hub.device_type}, {hub.model or hub.config.ip})")

    want_linked_virtual = (hub.is_indoor and hub.config.register_indoor_extension) or (
        not hub.is_indoor and hub.config.register_virtual_indoor
    )
    if want_linked_virtual:
        ext_name = (
            f"{hub.config.name} Indoor Extension"
            if hub.is_indoor
            else f"{hub.config.name} Virtual Indoor"
        )
        ext_model = "Virtual Indoor Extension" if hub.is_indoor else "Virtual Indoor Station"
        ext_kwargs: dict[str, Any] = {
            "config_entry_id": entry.entry_id,
            "identifiers": {(DOMAIN, f"{hub.serial_number}_indoor_extension")},
            "name": ext_name,
            "manufacturer": "Hikvision",
            "model": ext_model,
            "sw_version": hub.sw_version,
        }
        if "via_device_id" in inspect.signature(device_registry.async_get_or_create).parameters:
            ext_kwargs["via_device_id"] = parent_device.id
        else:
            ext_kwargs["via_device"] = (DOMAIN, hub.serial_number)
        ext_device = device_registry.async_get_or_create(**ext_kwargs)
        hub.extension_device_id = ext_device.id
        await hub.async_start_indoor_extension()
    else:
        ext_identifier = (DOMAIN, f"{hub.serial_number}_indoor_extension")
        for dev in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
            if ext_identifier in dev.identifiers:
                device_registry.async_remove_device(dev.id)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    _register_services(hass, runtime)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_setup_standalone_virtual_indoor(
    hass: HomeAssistant, entry: HikvisionConfigEntry
) -> bool:
    """Set up a standalone SIP Virtual Indoor Extension or Station without loading HCNetSDK."""
    data = entry.data
    opts = entry.options
    is_station = data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_VIRTUAL_INDOOR_STATION
    rereg_min = _reregister_interval_minutes(opts.get(CONF_EXTENSION_REREGISTER_INTERVAL))
    sip_port = int(data.get(CONF_SIP_SERVER_PORT, DEFAULT_SIP_SERVER_PORT))
    default_reg = DEFAULT_STATION_REG_NUMBER if is_station else DEFAULT_REG_NUMBER
    default_serial = DEFAULT_STATION_SERIAL if is_station else DEFAULT_EXTENSION_SERIAL
    reg_number = str(data.get(CONF_REG_NUMBER) or default_reg).strip() or default_reg
    ext_serial = str(data.get(CONF_EXTENSION_SERIAL) or default_serial).strip() or default_serial
    sip_password = str(data.get(CONF_PASSWORD) or "")

    cfg = DoorbellConfig(
        name=data[CONF_NAME],
        ip=data[CONF_HOST],
        port=sip_port,
        username=reg_number,
        password=sip_password,
        register_indoor_extension=not is_station,
        register_virtual_indoor=is_station,
        extension_reregister_interval=rereg_min,
    )
    hub = DoorbellHub(hass, entry.entry_id, cfg, None, is_standalone_extension=True)
    prefix = "sip_station" if is_station else "sip_ext"
    hub.serial_number = entry.unique_id or f"{prefix}_{cfg.ip}_{reg_number}"
    hub.device_type = "VIRTUAL_INDOOR_STATION" if is_station else "VIRTUAL_INDOOR"
    hub.is_indoor = True
    hub.model = (
        "Virtual Indoor Station (SIP)" if is_station else "Virtual Indoor Extension (SIP)"
    )

    device_registry = dr.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, hub.serial_number)},
        name=hub.config.name,
        manufacturer="Hikvision",
        model=hub.model,
    )
    hub.parent_device_id = device.id
    hub.extension_device_id = device.id

    await hub.async_setup_standalone_extension(
        sip_server_port=sip_port,
        reg_number=reg_number,
        serial_number=ext_serial or None,
        sip_password=cfg.password or None,
        reregister_minutes=rereg_min,
        target_mode="outdoor_station" if is_station else "indoor_extension",
        http_auto_provision=bool(
            is_station and data.get(CONF_AUTO_PROVISION_HTTP, DEFAULT_AUTO_PROVISION_HTTP)
        ),
        http_port=int(data.get(CONF_HTTP_PORT, DEFAULT_HTTP_PORT)),
        http_username=str(data.get(CONF_HTTP_USERNAME, "admin")),
        http_password=str(data.get(CONF_HTTP_PASSWORD, "")),
    )

    domain_data: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    runtime: SDKRuntime = domain_data.setdefault("runtime", SDKRuntime(hass))
    domain_data.setdefault("standalone_hubs", {})[entry.entry_id] = hub

    entry.runtime_data = hub
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    _register_services(hass, runtime)
    await hass.config_entries.async_forward_entry_setups(entry, VIRTUAL_INDOOR_PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HikvisionConfigEntry) -> bool:
    """Unload a Hikvision Doorbell config entry."""
    is_standalone = entry.data.get(CONF_ENTRY_TYPE) in _STANDALONE_ENTRY_TYPES
    platforms = VIRTUAL_INDOOR_PLATFORMS if is_standalone else PLATFORMS
    unload_ok = await hass.config_entries.async_unload_platforms(entry, platforms)
    if not unload_ok:
        return False

    hub: DoorbellHub = entry.runtime_data
    domain_data = hass.data.get(DOMAIN, {})
    runtime: SDKRuntime | None = domain_data.get("runtime")
    standalone_hubs: dict[str, DoorbellHub] = domain_data.get("standalone_hubs", {})

    if is_standalone:
        standalone_hubs.pop(entry.entry_id, None)
        await hub.async_shutdown()
        if (runtime is None or not runtime.hubs) and not standalone_hubs:
            _unregister_services(hass)
        return True

    if runtime is not None:
        runtime.unregister_hub(entry.entry_id)
    await hub.async_shutdown()
    if runtime is not None and not runtime.hubs:
        if not standalone_hubs:
            _unregister_services(hass)
        await runtime.async_shutdown_if_empty()
    return True
