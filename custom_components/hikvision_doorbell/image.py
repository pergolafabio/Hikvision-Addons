"""Image platform for Hikvision Doorbell (Latest Snapshot)."""

from __future__ import annotations

import datetime

from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HikvisionConfigEntry
from .hub import DoorbellHub, signal_hub_update

PARALLEL_UPDATES = 1


class HikvisionSnapshotImageEntity(ImageEntity):
    """Displays the latest JPEG snapshot from take_snapshot, ring, or event."""

    _attr_has_entity_name = True
    _attr_content_type = "image/jpeg"

    def __init__(self, hass: HomeAssistant, hub: DoorbellHub) -> None:
        super().__init__(hass)
        self._hub = hub
        self._attr_unique_id = f"{hub.serial_number}-snapshot_image"
        self._attr_name = "Latest Snapshot"
        self._attr_device_info = hub.device_info
        self._last_seen_time: datetime.datetime | None = None

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_hub_update(self._hub.entry_id),
                self._handle_hub_update,
            )
        )

    @callback
    def _handle_hub_update(self) -> None:
        if self._hub.latest_snapshot_time != self._last_seen_time:
            self._last_seen_time = self._hub.latest_snapshot_time
            self._attr_image_last_updated = self._last_seen_time
            self.async_write_ha_state()

    async def async_image(self) -> bytes | None:
        return self._hub.latest_snapshot_bytes


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HikvisionConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Hikvision Doorbell image entity."""
    hub: DoorbellHub = entry.runtime_data
    async_add_entities([HikvisionSnapshotImageEntity(hass, hub)])
