"""Config flow, reconfigure flow, and options flow for Hikvision Doorbell."""

from __future__ import annotations

from dataclasses import asdict
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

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
    ENTRY_TYPE_DEVICE,
    ENTRY_TYPE_VIRTUAL_INDOOR,
    ENTRY_TYPE_VIRTUAL_INDOOR_STATION,
)
from .doorbell import DoorbellConfig
from .hub import SDKRuntime, WorkerSDKError
from .indoor_extension import async_test_outdoor_http_isapi, async_test_sip_registration
from .sdk.utils import SDKLogLevel

_LOGGER = logging.getLogger(__name__)

_POLL_INTERVAL_SELECTOR = NumberSelector(
    NumberSelectorConfig(min=1, max=3600, step=1, mode=NumberSelectorMode.BOX)
)
_OUTPUT_RELAY_SELECTOR = NumberSelector(
    NumberSelectorConfig(min=0, max=8, step=1, mode=NumberSelectorMode.BOX)
)
_REREGISTER_INTERVAL_SELECTOR = NumberSelector(
    NumberSelectorConfig(min=1, max=60, step=1, mode=NumberSelectorMode.BOX)
)


def _build_connection_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    defaults = defaults or {}
    return vol.Schema(
        {
            vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "Hikvision Doorbell")): str,
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
            vol.Optional(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=65535)
            ),
            vol.Required(CONF_USERNAME, default=defaults.get(CONF_USERNAME, "admin")): str,
            vol.Required(CONF_PASSWORD, default=defaults.get(CONF_PASSWORD, "")): str,
        }
    )


def _build_virtual_indoor_schema(
    defaults: dict[str, Any] | None = None,
    *,
    include_interval: bool = True,
    is_station: bool = False,
) -> vol.Schema:
    defaults = defaults or {}
    default_name = (
        "Hikvision Virtual Indoor Station" if is_station else "Hikvision Virtual Indoor Extension"
    )
    default_reg = DEFAULT_STATION_REG_NUMBER if is_station else DEFAULT_REG_NUMBER
    default_serial = DEFAULT_STATION_SERIAL if is_station else DEFAULT_EXTENSION_SERIAL
    schema: dict[Any, Any] = {}
    if is_station:
        schema[
            vol.Optional(
                CONF_AUTO_PROVISION_HTTP,
                default=defaults.get(CONF_AUTO_PROVISION_HTTP, DEFAULT_AUTO_PROVISION_HTTP),
            )
        ] = bool
        schema.update(
            {
                vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, default_name)): str,
                vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
                vol.Optional(
                    CONF_SIP_SERVER_PORT,
                    default=defaults.get(CONF_SIP_SERVER_PORT, DEFAULT_SIP_SERVER_PORT),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                vol.Optional(
                    CONF_REG_NUMBER, default=defaults.get(CONF_REG_NUMBER, default_reg)
                ): str,
                vol.Optional(
                    CONF_EXTENSION_SERIAL,
                    default=defaults.get(CONF_EXTENSION_SERIAL, default_serial),
                ): str,
                vol.Optional(CONF_PASSWORD, default=defaults.get(CONF_PASSWORD, "")): str,
            }
        )
    else:
        schema.update(
            {
                vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, default_name)): str,
                vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
                vol.Optional(
                    CONF_SIP_SERVER_PORT,
                    default=defaults.get(CONF_SIP_SERVER_PORT, DEFAULT_SIP_SERVER_PORT),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                vol.Required(
                    CONF_REG_NUMBER, default=defaults.get(CONF_REG_NUMBER, default_reg)
                ): str,
                vol.Required(
                    CONF_EXTENSION_SERIAL,
                    default=defaults.get(CONF_EXTENSION_SERIAL, default_serial),
                ): str,
                vol.Required(CONF_PASSWORD, default=defaults.get(CONF_PASSWORD, "")): str,
            }
        )
    if include_interval:
        schema[
            vol.Optional(
                CONF_EXTENSION_REREGISTER_INTERVAL,
                default=defaults.get(
                    CONF_EXTENSION_REREGISTER_INTERVAL,
                    DEFAULT_EXTENSION_REREGISTER_INTERVAL,
                ),
            )
        ] = _REREGISTER_INTERVAL_SELECTOR
    return vol.Schema(schema)


def _build_outdoor_http_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    defaults = defaults or {}
    return vol.Schema(
        {
            vol.Optional(
                CONF_HTTP_PORT,
                default=defaults.get(CONF_HTTP_PORT, DEFAULT_HTTP_PORT),
            ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
            vol.Required(
                CONF_HTTP_USERNAME,
                default=defaults.get(CONF_HTTP_USERNAME, "admin"),
            ): str,
            vol.Required(
                CONF_HTTP_PASSWORD,
                default=defaults.get(CONF_HTTP_PASSWORD, ""),
            ): str,
        }
    )


def _build_virtual_indoor_options_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(
                CONF_EXTENSION_REREGISTER_INTERVAL,
                default=defaults.get(
                    CONF_EXTENSION_REREGISTER_INTERVAL,
                    DEFAULT_EXTENSION_REREGISTER_INTERVAL,
                ),
            ): _REREGISTER_INTERVAL_SELECTOR,
        }
    )


def _build_options_schema(defaults: dict[str, Any], is_indoor: bool = True) -> vol.Schema:
    schema: dict[Any, Any] = {
        vol.Optional(
            CONF_OUTPUT_RELAYS,
            description={"suggested_value": defaults.get(CONF_OUTPUT_RELAYS)},
        ): _OUTPUT_RELAY_SELECTOR,
        vol.Optional(
            CONF_SNAPSHOT, default=defaults.get(CONF_SNAPSHOT, DEFAULT_SNAPSHOT)
        ): bool,
        vol.Optional(
            CONF_EVENT_SNAPSHOT,
            default=defaults.get(CONF_EVENT_SNAPSHOT, DEFAULT_EVENT_SNAPSHOT),
        ): bool,
        vol.Optional(
            CONF_PRIVACY_MODE,
            default=defaults.get(CONF_PRIVACY_MODE, DEFAULT_PRIVACY_MODE),
        ): bool,
        vol.Optional(
            CONF_SCENES, default=defaults.get(CONF_SCENES, DEFAULT_SCENES)
        ): bool,
        vol.Optional(
            CONF_ONLINE_SENSOR,
            default=defaults.get(CONF_ONLINE_SENSOR, DEFAULT_ONLINE_SENSOR),
        ): bool,
    }
    if is_indoor:
        schema[
            vol.Optional(
                CONF_REGISTER_INDOOR_EXTENSION,
                default=defaults.get(
                    CONF_REGISTER_INDOOR_EXTENSION, DEFAULT_REGISTER_INDOOR_EXTENSION
                ),
            )
        ] = bool
    else:
        schema[
            vol.Optional(
                CONF_REGISTER_VIRTUAL_INDOOR,
                default=defaults.get(
                    CONF_REGISTER_VIRTUAL_INDOOR, DEFAULT_REGISTER_VIRTUAL_INDOOR
                ),
            )
        ] = bool
    schema[
        vol.Optional(
            CONF_EXTENSION_REREGISTER_INTERVAL,
            default=defaults.get(
                CONF_EXTENSION_REREGISTER_INTERVAL,
                DEFAULT_EXTENSION_REREGISTER_INTERVAL,
            ),
        )
    ] = _REREGISTER_INTERVAL_SELECTOR
    schema.update(
        {
            vol.Optional(
                CONF_CALL_STATE_POLL,
                description={"suggested_value": defaults.get(CONF_CALL_STATE_POLL)},
            ): _POLL_INTERVAL_SELECTOR,
            vol.Optional(
                CONF_SCENE_STATE_POLL,
                default=defaults.get(CONF_SCENE_STATE_POLL, DEFAULT_SCENE_STATE_POLL),
            ): _POLL_INTERVAL_SELECTOR,
            vol.Optional(
                CONF_ALARM_STATE_POLL,
                default=defaults.get(CONF_ALARM_STATE_POLL, DEFAULT_ALARM_STATE_POLL),
            ): _POLL_INTERVAL_SELECTOR,
            vol.Optional(
                CONF_SDK_LOG_LEVEL,
                default=defaults.get(CONF_SDK_LOG_LEVEL, DEFAULT_SDK_LOG_LEVEL),
            ): vol.In([level.name for level in SDKLogLevel]),
        }
    )
    return vol.Schema(schema)


class HikvisionDoorbellConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Hikvision Doorbell."""

    VERSION = 1

    async def _async_validate_connection(self, user_input: dict[str, Any]) -> str:
        """Validate credentials via the isolated SDK worker and return serial number."""
        _LOGGER.debug(
            "Validating connection to %s (%s:%s)",
            user_input[CONF_NAME],
            user_input[CONF_HOST],
            user_input[CONF_PORT],
        )
        runtime: SDKRuntime = self.hass.data.setdefault(DOMAIN, {}).setdefault(
            "runtime", SDKRuntime(self.hass)
        )
        await runtime.async_ensure_initialized()
        cfg = DoorbellConfig(
            name=user_input[CONF_NAME],
            ip=user_input[CONF_HOST],
            port=user_input[CONF_PORT],
            username=user_input[CONF_USERNAME],
            password=user_input[CONF_PASSWORD],
        )
        res = await runtime.async_call("probe", {"config": asdict(cfg)})
        return str(res["serial_number"])

    async def _async_validate_virtual_indoor(
        self, user_input: dict[str, Any], *, is_outdoor_station: bool = False
    ) -> tuple[bool, str]:
        """Validate standalone SIP registration against a primary indoor panel or outdoor station."""
        return await async_test_sip_registration(
            loop=self.hass.loop,
            host=str(user_input[CONF_HOST]).strip(),
            server_port=int(user_input.get(CONF_SIP_SERVER_PORT, DEFAULT_SIP_SERVER_PORT)),
            reg_number=str(user_input[CONF_REG_NUMBER]).strip(),
            serial_number=str(user_input[CONF_EXTENSION_SERIAL]).strip(),
            password=str(user_input[CONF_PASSWORD]),
            display_name=str(user_input[CONF_NAME]),
            is_outdoor_station=is_outdoor_station,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose between an SDK device, standalone SIP indoor extension, or standalone SIP indoor station."""
        return self.async_show_menu(
            step_id="user",
            menu_options=["device", "virtual_indoor", "virtual_indoor_station"],
        )

    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect a Hikvision Doorbell or Indoor Station over SDK port 8000."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                serial = await self._async_validate_connection(user_input)
                await self.async_set_unique_id(serial)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={
                        CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                        CONF_NAME: user_input[CONF_NAME],
                        CONF_HOST: user_input[CONF_HOST],
                        CONF_PORT: user_input[CONF_PORT],
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                    options={
                        CONF_SNAPSHOT: DEFAULT_SNAPSHOT,
                        CONF_EVENT_SNAPSHOT: DEFAULT_EVENT_SNAPSHOT,
                        CONF_PRIVACY_MODE: DEFAULT_PRIVACY_MODE,
                        CONF_SCENES: DEFAULT_SCENES,
                        CONF_ONLINE_SENSOR: DEFAULT_ONLINE_SENSOR,
                        CONF_REGISTER_INDOOR_EXTENSION: DEFAULT_REGISTER_INDOOR_EXTENSION,
                        CONF_REGISTER_VIRTUAL_INDOOR: DEFAULT_REGISTER_VIRTUAL_INDOOR,
                        CONF_EXTENSION_REREGISTER_INTERVAL: DEFAULT_EXTENSION_REREGISTER_INTERVAL,
                        CONF_SCENE_STATE_POLL: DEFAULT_SCENE_STATE_POLL,
                        CONF_ALARM_STATE_POLL: DEFAULT_ALARM_STATE_POLL,
                        CONF_SDK_LOG_LEVEL: DEFAULT_SDK_LOG_LEVEL,
                    },
                )
            except WorkerSDKError as err:
                _LOGGER.error("SDK authentication failed: %s", err)
                errors["base"] = "cannot_connect"
            except (RuntimeError, OSError) as err:
                _LOGGER.error("SDK initialization failed: %s", err)
                errors["base"] = "sdk_error"
            except Exception as err:
                _LOGGER.exception("Unexpected error during config flow: %s", err)
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="device",
            data_schema=_build_connection_schema(user_input),
            errors=errors,
        )

    async def async_step_virtual_indoor(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a standalone SIP Virtual Indoor Extension (no SDK connection required)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = str(user_input[CONF_HOST]).strip()
            reg_number = str(user_input[CONF_REG_NUMBER]).strip()
            serial_number = str(user_input[CONF_EXTENSION_SERIAL]).strip()
            sip_port = int(user_input.get(CONF_SIP_SERVER_PORT, DEFAULT_SIP_SERVER_PORT))
            rereg_min = int(
                user_input.get(
                    CONF_EXTENSION_REREGISTER_INTERVAL, DEFAULT_EXTENSION_REREGISTER_INTERVAL
                )
            )

            try:
                ok, reason = await self._async_validate_virtual_indoor(user_input)
                if not ok:
                    errors["base"] = reason
                else:
                    unique_id = f"sip_ext_{host}_{reg_number}"
                    await self.async_set_unique_id(unique_id)
                    self._abort_if_unique_id_configured()

                    return self.async_create_entry(
                        title=user_input[CONF_NAME],
                        data={
                            CONF_ENTRY_TYPE: ENTRY_TYPE_VIRTUAL_INDOOR,
                            CONF_NAME: user_input[CONF_NAME],
                            CONF_HOST: host,
                            CONF_SIP_SERVER_PORT: sip_port,
                            CONF_REG_NUMBER: reg_number,
                            CONF_EXTENSION_SERIAL: serial_number,
                            CONF_PASSWORD: user_input[CONF_PASSWORD],
                        },
                        options={
                            CONF_EXTENSION_REREGISTER_INTERVAL: rereg_min,
                        },
                    )
            except Exception as err:
                _LOGGER.exception("Unexpected error during virtual indoor setup: %s", err)
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="virtual_indoor",
            data_schema=_build_virtual_indoor_schema(user_input, is_station=False),
            errors=errors,
        )

    async def async_step_virtual_indoor_station(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a standalone SIP Virtual Indoor Station (registers directly on an outdoor station)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = str(user_input[CONF_HOST]).strip()
            reg_number = str(user_input.get(CONF_REG_NUMBER) or "").strip()
            serial_number = str(user_input.get(CONF_EXTENSION_SERIAL) or "").strip()
            sip_password = str(user_input.get(CONF_PASSWORD) or "")
            sip_port = int(user_input.get(CONF_SIP_SERVER_PORT, DEFAULT_SIP_SERVER_PORT))
            rereg_min = int(
                user_input.get(
                    CONF_EXTENSION_REREGISTER_INTERVAL, DEFAULT_EXTENSION_REREGISTER_INTERVAL
                )
            )
            auto_http = bool(
                user_input.get(CONF_AUTO_PROVISION_HTTP, DEFAULT_AUTO_PROVISION_HTTP)
            )

            if auto_http:
                self._pending_station_data = {
                    CONF_ENTRY_TYPE: ENTRY_TYPE_VIRTUAL_INDOOR_STATION,
                    CONF_NAME: user_input[CONF_NAME],
                    CONF_HOST: host,
                    CONF_SIP_SERVER_PORT: sip_port,
                    CONF_REG_NUMBER: reg_number or DEFAULT_STATION_REG_NUMBER,
                    CONF_EXTENSION_SERIAL: serial_number or DEFAULT_STATION_SERIAL,
                    CONF_PASSWORD: sip_password,
                    CONF_AUTO_PROVISION_HTTP: True,
                }
                self._pending_station_rereg_min = rereg_min
                self._pending_reconfigure_entry = None
                return await self.async_step_virtual_indoor_station_http()

            if not reg_number or not serial_number or not sip_password:
                errors["base"] = "missing_sip_fields"
            else:
                try:
                    ok, reason = await self._async_validate_virtual_indoor(
                        {
                            **user_input,
                            CONF_REG_NUMBER: reg_number,
                            CONF_EXTENSION_SERIAL: serial_number,
                            CONF_PASSWORD: sip_password,
                        },
                        is_outdoor_station=True,
                    )
                    if not ok:
                        errors["base"] = reason
                    else:
                        unique_id = f"sip_station_{host}_{reg_number}"
                        await self.async_set_unique_id(unique_id)
                        self._abort_if_unique_id_configured()

                        return self.async_create_entry(
                            title=user_input[CONF_NAME],
                            data={
                                CONF_ENTRY_TYPE: ENTRY_TYPE_VIRTUAL_INDOOR_STATION,
                                CONF_NAME: user_input[CONF_NAME],
                                CONF_HOST: host,
                                CONF_SIP_SERVER_PORT: sip_port,
                                CONF_REG_NUMBER: reg_number,
                                CONF_EXTENSION_SERIAL: serial_number,
                                CONF_PASSWORD: sip_password,
                                CONF_AUTO_PROVISION_HTTP: False,
                            },
                            options={
                                CONF_EXTENSION_REREGISTER_INTERVAL: rereg_min,
                            },
                        )
                except Exception as err:
                    _LOGGER.exception(
                        "Unexpected error during virtual indoor station setup: %s", err
                    )
                    errors["base"] = "unknown"

        return self.async_show_form(
            step_id="virtual_indoor_station",
            data_schema=_build_virtual_indoor_schema(user_input, is_station=True),
            errors=errors,
        )

    async def async_step_virtual_indoor_station_http(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2 for standalone Virtual Indoor Station: HTTP port 80 ISAPI admin credentials."""
        errors: dict[str, str] = {}
        pending = getattr(self, "_pending_station_data", {})
        reconfigure_entry: ConfigEntry | None = getattr(self, "_pending_reconfigure_entry", None)
        defaults = dict(reconfigure_entry.data) if reconfigure_entry is not None else {}

        if user_input is not None:
            http_port = int(user_input.get(CONF_HTTP_PORT, DEFAULT_HTTP_PORT))
            http_user = str(user_input[CONF_HTTP_USERNAME]).strip()
            http_pass = str(user_input[CONF_HTTP_PASSWORD])
            try:
                ok, reason = await async_test_outdoor_http_isapi(
                    self.hass.loop,
                    pending[CONF_HOST],
                    http_port,
                    http_user,
                    http_pass,
                )
                if not ok:
                    errors["base"] = reason
                else:
                    full_data = {
                        **pending,
                        CONF_HTTP_PORT: http_port,
                        CONF_HTTP_USERNAME: http_user,
                        CONF_HTTP_PASSWORD: http_pass,
                    }
                    if reconfigure_entry is not None:
                        return self.async_update_reload_and_abort(
                            reconfigure_entry,
                            title=full_data[CONF_NAME],
                            data_updates=full_data,
                        )
                    unique_id = f"sip_station_{full_data[CONF_HOST]}_{full_data[CONF_REG_NUMBER]}"
                    await self.async_set_unique_id(unique_id)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=full_data[CONF_NAME],
                        data=full_data,
                        options={
                            CONF_EXTENSION_REREGISTER_INTERVAL: getattr(
                                self,
                                "_pending_station_rereg_min",
                                DEFAULT_EXTENSION_REREGISTER_INTERVAL,
                            )
                        },
                    )
            except Exception as err:
                _LOGGER.exception("Unexpected error during outdoor HTTP ISAPI validation: %s", err)
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="virtual_indoor_station_http",
            data_schema=_build_outdoor_http_schema(user_input or defaults),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow updating connection details without removing the device."""
        reconfigure_entry = self._get_reconfigure_entry()
        entry_type = reconfigure_entry.data.get(CONF_ENTRY_TYPE)
        if entry_type in (ENTRY_TYPE_VIRTUAL_INDOOR, ENTRY_TYPE_VIRTUAL_INDOOR_STATION):
            return await self._async_reconfigure_virtual_indoor(reconfigure_entry, user_input)

        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                serial = await self._async_validate_connection(user_input)
                await self.async_set_unique_id(serial)
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    title=user_input[CONF_NAME],
                    data_updates={
                        CONF_ENTRY_TYPE: ENTRY_TYPE_DEVICE,
                        CONF_NAME: user_input[CONF_NAME],
                        CONF_HOST: user_input[CONF_HOST],
                        CONF_PORT: user_input[CONF_PORT],
                        CONF_USERNAME: user_input[CONF_USERNAME],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    },
                )
            except WorkerSDKError as err:
                _LOGGER.error("SDK reconfiguration failed: %s", err)
                errors["base"] = "cannot_connect"
            except (RuntimeError, OSError) as err:
                _LOGGER.error("SDK initialization failed: %s", err)
                errors["base"] = "sdk_error"
            except Exception as err:
                _LOGGER.exception("Unexpected error during reconfigure flow: %s", err)
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_build_connection_schema(dict(reconfigure_entry.data)),
            errors=errors,
        )

    async def _async_reconfigure_virtual_indoor(
        self, reconfigure_entry: ConfigEntry, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry_type = str(reconfigure_entry.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_VIRTUAL_INDOOR))
        is_station = entry_type == ENTRY_TYPE_VIRTUAL_INDOOR_STATION

        if user_input is not None:
            host = str(user_input[CONF_HOST]).strip()
            reg_number = str(user_input.get(CONF_REG_NUMBER) or "").strip()
            serial_number = str(user_input.get(CONF_EXTENSION_SERIAL) or "").strip()
            sip_password = str(user_input.get(CONF_PASSWORD) or "")
            sip_port = int(user_input.get(CONF_SIP_SERVER_PORT, DEFAULT_SIP_SERVER_PORT))
            auto_http = bool(
                is_station
                and user_input.get(CONF_AUTO_PROVISION_HTTP, DEFAULT_AUTO_PROVISION_HTTP)
            )
            if auto_http:
                self._pending_station_data = {
                    CONF_ENTRY_TYPE: entry_type,
                    CONF_NAME: user_input[CONF_NAME],
                    CONF_HOST: host,
                    CONF_SIP_SERVER_PORT: sip_port,
                    CONF_REG_NUMBER: reg_number or DEFAULT_STATION_REG_NUMBER,
                    CONF_EXTENSION_SERIAL: serial_number or DEFAULT_STATION_SERIAL,
                    CONF_PASSWORD: sip_password,
                    CONF_AUTO_PROVISION_HTTP: True,
                }
                self._pending_reconfigure_entry = reconfigure_entry
                return await self.async_step_virtual_indoor_station_http()

            if not reg_number or not serial_number or not sip_password:
                errors["base"] = "missing_sip_fields"
            else:
                try:
                    ok, reason = await self._async_validate_virtual_indoor(
                        {
                            **user_input,
                            CONF_REG_NUMBER: reg_number,
                            CONF_EXTENSION_SERIAL: serial_number,
                            CONF_PASSWORD: sip_password,
                        },
                        is_outdoor_station=is_station,
                    )
                    if not ok:
                        errors["base"] = reason
                    else:
                        updates: dict[str, Any] = {
                            CONF_ENTRY_TYPE: entry_type,
                            CONF_NAME: user_input[CONF_NAME],
                            CONF_HOST: host,
                            CONF_SIP_SERVER_PORT: sip_port,
                            CONF_REG_NUMBER: reg_number,
                            CONF_EXTENSION_SERIAL: serial_number,
                            CONF_PASSWORD: sip_password,
                        }
                        if is_station:
                            updates[CONF_AUTO_PROVISION_HTTP] = False
                        return self.async_update_reload_and_abort(
                            reconfigure_entry,
                            title=user_input[CONF_NAME],
                            data_updates=updates,
                        )
                except Exception as err:
                    _LOGGER.exception(
                        "Unexpected error during virtual indoor reconfigure: %s", err
                    )
                    errors["base"] = "unknown"

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_build_virtual_indoor_schema(
                dict(reconfigure_entry.data), include_interval=False, is_station=is_station
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HikvisionDoorbellOptionsFlow:
        return HikvisionDoorbellOptionsFlow()


class HikvisionDoorbellOptionsFlow(OptionsFlow):
    """Handle options for Hikvision Doorbell (uses HA's built-in self.config_entry)."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        if self.config_entry.data.get(CONF_ENTRY_TYPE) in (
            ENTRY_TYPE_VIRTUAL_INDOOR,
            ENTRY_TYPE_VIRTUAL_INDOOR_STATION,
        ):
            return self.async_show_form(
                step_id="init",
                data_schema=_build_virtual_indoor_options_schema(dict(self.config_entry.options)),
            )
        hub = getattr(self.config_entry, "runtime_data", None)
        is_indoor = bool(getattr(hub, "is_indoor", True)) if hub is not None else True
        return self.async_show_form(
            step_id="init",
            data_schema=_build_options_schema(
                dict(self.config_entry.options), is_indoor=is_indoor
            ),
        )
