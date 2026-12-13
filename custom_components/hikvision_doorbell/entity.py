"""Base entity classes for Hikvision Doorbell."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .hub import DoorbellHub, signal_hub_update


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
