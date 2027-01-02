"""MQTT Discovery bridge and lifecycle coordinator for Virtual Indoor SIP devices."""

from __future__ import annotations

import asyncio
import datetime
import json
from typing import Any, Callable, Coroutine, Optional

from config import AppConfig
from doorbell import DeviceType, Doorbell, Registry, sanitize_doorbell_name
from ha_mqtt_discoverable import DeviceInfo, Settings
from ha_mqtt_discoverable.sensors import (
    BinarySensor,
    BinarySensorInfo,
    Button,
    ButtonInfo,
    Sensor,
    SensorInfo,
)
from ha_mqtt_discoverable.utils import clean_string
from indoor_extension import (
    DEFAULT_EXTENSION_REG_NUMBER,
    DEFAULT_EXTENSION_SERIAL,
    DEFAULT_STATION_REG_NUMBER,
    DEFAULT_STATION_SERIAL,
    IndoorExtensionManager,
    SIP_SERVER_PORT,
)
from loguru import logger
from mqtt import Event, EventInfo, _register_reconnect_handler, get_shared_client
from paho.mqtt.client import MQTTMessage

_MAX_ACTIVITY_STATE_LEN = 255
_EXTENSION_EVENT_TYPES = [
    "ringing",
    "answered",
    "rejected",
    "hangup",
    "cancelled",
    "call_ended",
    "timeout",
    "registered",
    "registration_failed",
    "unregistered",
]


def _extract_optional_call_id(payload: bytes) -> Optional[str]:
    """Parse an optional call_id from a button MQTT payload (None for normal PRESS)."""
    if not payload or payload == b"PRESS":
        return None
    text = payload.decode("utf-8", errors="ignore").strip()
    if not text or text.upper() == "PRESS":
        return None
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and parsed.get("call_id"):
                return str(parsed["call_id"]).strip() or None
        except ValueError:
            return None
        return None
    return text


class VirtualIndoorMQTTDevice:
    """Publishes MQTT Discovery entities and handles button commands for one Virtual Indoor manager."""

    def __init__(
        self,
        *,
        mqtt_config: AppConfig.MQTT,
        manager: IndoorExtensionManager,
        device_name: str,
        device_identifier: str,
        model: str,
        availability_owner_name: str,
        via_device: Optional[str] = None,
        sw_version: Optional[str] = None,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self._manager = manager
        self._loop = loop
        self._availability_owner_name = availability_owner_name
        self._last_published_call_result_end: Optional[str] = None

        mqtt_client = get_shared_client(mqtt_config, availability_owner_name)
        self._mqtt_settings = Settings.MQTT(
            host=mqtt_config.host,
            port=mqtt_config.port,
            username=mqtt_config.username,
            password=mqtt_config.password,
            client=mqtt_client,
        )

        self._device = DeviceInfo(
            name=device_name,
            identifiers=device_identifier,
            manufacturer="Hikvision",
            model=model,
            sw_version=sw_version,
            via_device=via_device,
        )
        prefix = sanitize_doorbell_name(device_name)

        # 1. Connected (diagnostic binary_sensor)
        self._connected_sensor = self._register(
            BinarySensor(
                Settings(
                    mqtt=self._mqtt_settings,
                    entity=BinarySensorInfo(
                        name="Connected",
                        unique_id=f"{device_identifier}-connected",
                        device=self._device,
                        device_class="connectivity",
                        entity_category="diagnostic",
                        object_id=f"{prefix}_connected",
                    ),
                    manual_availability=True,
                )
            )
        )

        # 2. Registration status (diagnostic sensor)
        self._reg_status_sensor = self._register(
            Sensor(
                Settings(
                    mqtt=self._mqtt_settings,
                    entity=SensorInfo(
                        name="Registration status",
                        unique_id=f"{device_identifier}-registration_status",
                        device=self._device,
                        icon="mdi:phone-check",
                        entity_category="diagnostic",
                        object_id=f"{prefix}_registration_status",
                    ),
                    manual_availability=True,
                )
            )
        )

        # 3. Call state (sensor)
        self._call_state_sensor = self._register(
            Sensor(
                Settings(
                    mqtt=self._mqtt_settings,
                    entity=SensorInfo(
                        name="Call state",
                        unique_id=f"{device_identifier}-call_state",
                        device=self._device,
                        icon="mdi:bell-ring",
                        object_id=f"{prefix}_call_state",
                    ),
                    manual_availability=True,
                )
            )
        )

        # 4. Last call result (enum sensor)
        self._last_call_result_sensor = self._register(
            Sensor(
                Settings(
                    mqtt=self._mqtt_settings,
                    entity=SensorInfo(
                        name="Last call result",
                        unique_id=f"{device_identifier}-last_call_result",
                        device=self._device,
                        device_class="enum",
                        options=["answered", "rejected", "missed"],
                        icon="mdi:phone-log",
                        object_id=f"{prefix}_last_call_result",
                    ),
                    manual_availability=True,
                )
            )
        )

        # 5. Last activity (diagnostic sensor)
        self._activity_sensor = self._register(
            Sensor(
                Settings(
                    mqtt=self._mqtt_settings,
                    entity=SensorInfo(
                        name="Last activity",
                        unique_id=f"{device_identifier}-last_activity",
                        device=self._device,
                        icon="mdi:history",
                        entity_category="diagnostic",
                        force_update=True,
                        object_id=f"{prefix}_last_activity",
                    ),
                    manual_availability=True,
                )
            )
        )

        # 6. Ring & Extension event entities
        self._ring_event = self._register(
            Event(
                Settings(
                    mqtt=self._mqtt_settings,
                    entity=EventInfo(
                        name="Ring",
                        unique_id=f"{device_identifier}-event_ring",
                        device=self._device,
                        device_class="doorbell",
                        event_types=["ring", "ringing"],
                        object_id=f"{prefix}_ring",
                    ),
                    manual_availability=True,
                )
            )
        )
        self._ext_event = self._register(
            Event(
                Settings(
                    mqtt=self._mqtt_settings,
                    entity=EventInfo(
                        name="Extension event",
                        unique_id=f"{device_identifier}-event_extension",
                        device=self._device,
                        event_types=list(_EXTENSION_EVENT_TYPES),
                        object_id=f"{prefix}_extension_event",
                    ),
                    manual_availability=True,
                )
            )
        )

        # 7. SIP Control Buttons
        self._buttons = [
            self._make_button(
                unique_id=f"{device_identifier}-answer_call",
                object_id=f"{prefix}_answer_call",
                name="Answer call",
                icon="mdi:phone-check",
                action=lambda call_id: self._manager.async_answer(call_id),
            ),
            self._make_button(
                unique_id=f"{device_identifier}-reject_call",
                object_id=f"{prefix}_reject_call",
                name="Reject call",
                icon="mdi:phone-cancel",
                action=lambda call_id: self._manager.async_reject(call_id),
            ),
            self._make_button(
                unique_id=f"{device_identifier}-hangup_call",
                object_id=f"{prefix}_hangup_call",
                name="Hangup call",
                icon="mdi:phone-hangup",
                action=lambda call_id: self._manager.async_hangup(call_id),
            ),
            self._make_button(
                unique_id=f"{device_identifier}-reregister",
                object_id=f"{prefix}_reregister",
                name="Re-register",
                icon="mdi:refresh",
                entity_category="config",
                action=lambda _call_id: self._manager.async_reregister(),
            ),
        ]

        # Push initial idle / initializing state
        self.publish_state()

    def _register(self, entity: Any) -> Any:
        entity.doorbell_name = self._availability_owner_name
        entity.set_availability(True)
        _register_reconnect_handler(entity)
        return entity

    def _make_button(
        self,
        *,
        unique_id: str,
        object_id: str,
        name: str,
        icon: str,
        action: Callable[[Optional[str]], Coroutine[Any, Any, None]],
        entity_category: Optional[str] = None,
    ) -> Button:
        info = ButtonInfo(
            name=name,
            unique_id=unique_id,
            object_id=object_id,
            device=self._device,
            icon=icon,
            entity_category=entity_category,
        )

        def callback(client, user_data, message: MQTTMessage) -> None:
            if message.retain or message.dup:
                return
            call_id = _extract_optional_call_id(message.payload)
            logger.info(
                "MQTT button '{}' pressed on {} (call_id={})",
                name,
                self._manager.name,
                call_id,
            )
            fut = asyncio.run_coroutine_threadsafe(action(call_id), self._loop)

            def _on_done(done_fut) -> None:
                exc = done_fut.exception()
                if exc is not None:
                    logger.error(
                        "Virtual indoor '{}' action '{}' failed: {}",
                        self._manager.name,
                        name,
                        exc,
                    )
                    self.record_activity("error", f"{name} failed: {exc}")

            fut.add_done_callback(_on_done)

        btn = Button(
            Settings(mqtt=self._mqtt_settings, entity=info, manual_availability=True),
            callback,
        )
        return self._register(btn)

    def publish_state(self) -> None:
        """Push current registration, call state, and last call result to MQTT."""
        mgr = self._manager
        status_attrs = mgr.status_attributes

        if mgr.connected:
            self._connected_sensor.on()
        else:
            self._connected_sensor.off()
        self._connected_sensor.set_attributes(status_attrs)

        self._reg_status_sensor.set_state(mgr.registration_status)
        self._reg_status_sensor.set_attributes(status_attrs)

        self._call_state_sensor.set_state(mgr.call_state)
        if mgr.call_attributes:
            self._call_state_sensor.set_attributes(mgr.call_attributes)

        if mgr.last_call_result is not None:
            end_marker = mgr.last_call_attributes.get("end_time")
            if end_marker != self._last_published_call_result_end:
                self._last_published_call_result_end = end_marker
                self._last_call_result_sensor.set_state(mgr.last_call_result)
                self._last_call_result_sensor.set_attributes(mgr.last_call_attributes)

    def fire_ring(self, attrs: dict[str, Any]) -> None:
        self._ring_event.fire("ring", attrs)

    def fire_event(self, event_type: str, attrs: dict[str, Any]) -> None:
        self._ext_event.fire(event_type, attrs)

    def record_activity(self, level: str, message: str) -> None:
        text = " ".join(str(message).split())
        if len(text) > _MAX_ACTIVITY_STATE_LEN:
            text = f"{text[: _MAX_ACTIVITY_STATE_LEN - 1]}…"
        self._activity_sensor.set_state(text)
        self._activity_sensor.set_attributes(
            {
                "level": level,
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(
                    timespec="seconds"
                ),
            }
        )


class VirtualIndoorCoordinator:
    """Manages all linked and standalone Virtual Indoor SIP devices in the MQTT add-on."""

    def __init__(
        self,
        *,
        mqtt_config: Optional[AppConfig.MQTT],
        doorbell_configs: list[AppConfig.Doorbell],
        doorbell_registry: Registry,
    ) -> None:
        self._mqtt_config = mqtt_config
        self._doorbell_configs = doorbell_configs
        self._doorbell_registry = doorbell_registry
        self._managers: dict[str, IndoorExtensionManager] = {}
        self._mqtt_devices: dict[str, VirtualIndoorMQTTDevice] = {}

    @property
    def managers(self) -> dict[str, IndoorExtensionManager]:
        return self._managers

    def resolve_originator_name(self, ip: Optional[str]) -> Optional[str]:
        """Resolve an incoming SIP originator IP to a configured doorbell's friendly name."""
        if not ip:
            return None
        for db in self._doorbell_registry.values():
            if db._config.ip == ip:
                return db._config.name
        for cfg in self._doorbell_configs:
            if cfg.ip == ip:
                return cfg.name
        return None

    async def async_add_linked_doorbell(self, doorbell: Doorbell) -> Optional[IndoorExtensionManager]:
        """Start a linked Virtual Indoor Extension or Station if enabled on this SDK doorbell."""
        is_indoor = doorbell._type is DeviceType.INDOOR
        if is_indoor and not doorbell._config.register_indoor_extension:
            return None
        if not is_indoor and not doorbell._config.register_virtual_indoor:
            return None

        serial = doorbell._device_info.serialNumber() or sanitize_doorbell_name(doorbell._config.name)
        key = f"linked:{serial}"
        if key in self._managers:
            return self._managers[key]

        target_mode = "indoor_extension" if is_indoor else "outdoor_station"
        device_name = (
            f"{doorbell._config.name} Indoor Extension"
            if is_indoor
            else f"{doorbell._config.name} Virtual Indoor"
        )
        model = "Virtual Indoor Extension" if is_indoor else "Virtual Indoor Station"
        device_identifier = f"{serial}_indoor_extension"

        mqtt_device: Optional[VirtualIndoorMQTTDevice] = None
        mgr = IndoorExtensionManager(
            name=device_name,
            panel_ip=doorbell._config.ip,
            identity_seed=f"addon_linked:{serial}",
            reregister_interval_minutes=doorbell._config.extension_reregister_interval or 5,
            standalone=False,
            target_mode=target_mode,
            sdk_isapi_fn=doorbell._call_isapi,
            sdk_call_signal_fn=doorbell.callsignal,
            resolve_originator_name=self.resolve_originator_name,
            on_state_change=lambda: mqtt_device.publish_state() if mqtt_device else None,
            on_ring=lambda attrs: mqtt_device.fire_ring(attrs) if mqtt_device else None,
            on_event=lambda ev, attrs: mqtt_device.fire_event(ev, attrs) if mqtt_device else None,
            on_activity=lambda lvl, msg: mqtt_device.record_activity(lvl, msg) if mqtt_device else None,
        )

        if self._mqtt_config is not None:
            mqtt_device = VirtualIndoorMQTTDevice(
                mqtt_config=self._mqtt_config,
                manager=mgr,
                device_name=device_name,
                device_identifier=device_identifier,
                model=model,
                availability_owner_name=doorbell._config.name,
                via_device=serial,
                loop=asyncio.get_running_loop(),
            )
            self._mqtt_devices[key] = mqtt_device

        self._managers[key] = mgr
        await mgr.async_start()
        return mgr

    async def async_add_standalone(
        self, cfg: AppConfig.VirtualIndoor
    ) -> IndoorExtensionManager:
        """Start a standalone Virtual Indoor Extension or Station (no SDK required)."""
        is_station = cfg.mode == "station"
        target_mode = "outdoor_station" if is_station else "indoor_extension"
        default_reg = DEFAULT_STATION_REG_NUMBER if is_station else DEFAULT_EXTENSION_REG_NUMBER
        default_serial = DEFAULT_STATION_SERIAL if is_station else DEFAULT_EXTENSION_SERIAL

        reg_number = (cfg.reg_number or "").strip() or default_reg
        serial_number = (cfg.serial_number or "").strip() or default_serial
        sip_port = int(cfg.sip_port or SIP_SERVER_PORT)
        auto_http = bool(cfg.auto_provision_http and is_station)
        prefix = "sip_station" if is_station else "sip_ext"
        device_identifier = f"{prefix}_{clean_string(cfg.ip)}_{reg_number}"
        key = f"standalone:{device_identifier}"

        if key in self._managers:
            return self._managers[key]

        model = (
            "Virtual Indoor Station (SIP)"
            if is_station
            else "Virtual Indoor Extension (SIP)"
        )
        mqtt_device: Optional[VirtualIndoorMQTTDevice] = None
        mgr = IndoorExtensionManager(
            name=cfg.name,
            panel_ip=cfg.ip,
            identity_seed=f"addon_standalone:{device_identifier}",
            reregister_interval_minutes=cfg.reregister_interval or 5,
            standalone=True,
            target_mode=target_mode,
            sip_server_port=sip_port,
            reg_number=reg_number,
            serial_number=serial_number,
            sip_password=(cfg.password or "").strip() or None,
            http_auto_provision=auto_http,
            http_port=int(cfg.http_port or 80),
            http_username=(cfg.http_username or "admin").strip() or "admin",
            http_password=cfg.http_password or "",
            local_ip_override=cfg.local_ip,
            resolve_originator_name=self.resolve_originator_name,
            on_state_change=lambda: mqtt_device.publish_state() if mqtt_device else None,
            on_ring=lambda attrs: mqtt_device.fire_ring(attrs) if mqtt_device else None,
            on_event=lambda ev, attrs: mqtt_device.fire_event(ev, attrs) if mqtt_device else None,
            on_activity=lambda lvl, msg: mqtt_device.record_activity(lvl, msg) if mqtt_device else None,
        )

        if self._mqtt_config is not None:
            mqtt_device = VirtualIndoorMQTTDevice(
                mqtt_config=self._mqtt_config,
                manager=mgr,
                device_name=cfg.name,
                device_identifier=device_identifier,
                model=model,
                availability_owner_name=cfg.name,
                loop=asyncio.get_running_loop(),
            )
            self._mqtt_devices[key] = mqtt_device

        self._managers[key] = mgr
        await mgr.async_start()
        return mgr

    async def async_shutdown(self) -> None:
        """Unregister SIP, stop background tasks, and clean up provisioned ISAPI channels."""
        for mgr in list(self._managers.values()):
            try:
                await mgr.async_shutdown()
            except Exception as err:
                logger.debug("Error shutting down virtual indoor {}: {}", mgr.name, err)
        self._managers.clear()
        self._mqtt_devices.clear()
