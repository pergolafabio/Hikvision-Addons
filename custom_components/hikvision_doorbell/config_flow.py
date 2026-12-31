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
    CONF_CALL_STATE_POLL,
    CONF_EVENT_SNAPSHOT,
    CONF_EXTENSION_REREGISTER_INTERVAL,
    CONF_HOST,
    CONF_NAME,
    CONF_ONLINE_SENSOR,
    CONF_OUTPUT_RELAYS,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_PRIVACY_MODE,
    CONF_REGISTER_INDOOR_EXTENSION,
    CONF_SCENE_STATE_POLL,
    CONF_SCENES,
    CONF_SDK_LOG_LEVEL,
    CONF_SNAPSHOT,
    CONF_USERNAME,
    DEFAULT_ALARM_STATE_POLL,
    DEFAULT_EVENT_SNAPSHOT,
    DEFAULT_EXTENSION_REREGISTER_INTERVAL,
    DEFAULT_ONLINE_SENSOR,
    DEFAULT_PORT,
    DEFAULT_PRIVACY_MODE,
    DEFAULT_REGISTER_INDOOR_EXTENSION,
    DEFAULT_SCENE_STATE_POLL,
    DEFAULT_SCENES,
    DEFAULT_SDK_LOG_LEVEL,
    DEFAULT_SNAPSHOT,
    DOMAIN,
)
from .doorbell import DoorbellConfig
from .hub import SDKRuntime, WorkerSDKError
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

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                serial = await self._async_validate_connection(user_input)
                await self.async_set_unique_id(serial)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={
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
            step_id="user",
            data_schema=_build_connection_schema(user_input),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow updating IP, port, username, password, or name without removing the device."""
        reconfigure_entry = self._get_reconfigure_entry()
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
        hub = getattr(self.config_entry, "runtime_data", None)
        is_indoor = bool(getattr(hub, "is_indoor", True)) if hub is not None else True
        return self.async_show_form(
            step_id="init",
            data_schema=_build_options_schema(
                dict(self.config_entry.options), is_indoor=is_indoor
            ),
        )
