"""Base entity classes for Hikvision Doorbell."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .hub import DoorbellHub, WorkerSDKError, signal_hub_update
from .sdk.utils import SDKError

_T = TypeVar("_T")


def format_sdk_error(err: Exception) -> str:
    """Format SDK or runtime exceptions into a concise user-facing message."""
    if isinstance(err, (WorkerSDKError, SDKError)) and len(err.args) >= 3:
        return f"{err.args[0]} (error {err.args[1]}: {err.args[2]})"
    if isinstance(err, (WorkerSDKError, SDKError)) and len(err.args) == 2:
        return f"{err.args[0]} (error {err.args[1]})"
    return str(err) or type(err).__name__


class HikvisionDoorbellEntity(Entity):
    """Base entity connected to a DoorbellHub via HA dispatcher."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        hub: DoorbellHub,
        unique_suffix: str,
        name: str,
        *,
        device_info: DeviceInfo | None = None,
        icon: str | None = None,
        always_available: bool = False,
    ) -> None:
        self._hub = hub
        self._always_available = always_available
        self._attr_unique_id = f"{hub.serial_number}-{unique_suffix}"
        self._attr_name = name
        self._attr_device_info = device_info or hub.device_info
        if icon:
            self._attr_icon = icon

    @property
    def available(self) -> bool:
        """Reflect SDK online/offline status when online_sensor is enabled."""
        if self._always_available or not self._hub.config.online_sensor:
            return True
        return self._hub.online_state != "offline"

    async def async_added_to_hass(self) -> None:
        """Subscribe to hub updates when added to Home Assistant."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_hub_update(self._hub.entry_id),
                self._handle_hub_update,
            )
        )

    @callback
    def _handle_hub_update(self) -> None:
        self.async_write_ha_state()

    async def _async_run_action(self, coro: Awaitable[_T]) -> _T:
        """Run an async entity action and surface any failure to the HA UI and Activity."""
        try:
            return await coro
        except HomeAssistantError as err:
            self._hub.log_activity("error", str(err))
            raise
        except Exception as err:
            msg = f"{self._attr_name} failed on {self._hub.config.name}: {format_sdk_error(err)}"
            self._hub.log_activity("error", msg)
            raise HomeAssistantError(msg) from err

    def _run_sync_action(self, fn: Callable[..., _T], *args: Any) -> _T:
        """Run a sync entity action and surface any failure to the HA UI and Activity."""
        try:
            return fn(*args)
        except HomeAssistantError as err:
            self._hub.log_activity("error", str(err))
            raise
        except Exception as err:
            msg = f"{self._attr_name} failed on {self._hub.config.name}: {format_sdk_error(err)}"
            self._hub.log_activity("error", msg)
            raise HomeAssistantError(msg) from err
