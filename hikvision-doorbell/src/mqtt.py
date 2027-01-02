import asyncio
import os
from ctypes import c_void_p
from typing import Any, Optional, TypedDict, cast
from config import AppConfig
from doorbell import DeviceType, Doorbell, Registry, sanitize_doorbell_name
from event import EventHandler
import paho.mqtt.client as mqtt
from paho.mqtt.client import MQTTMessage
from ha_mqtt_discoverable import Settings, DeviceInfo, Discoverable, EntityInfo
from ha_mqtt_discoverable.utils import clean_string
from ha_mqtt_discoverable.sensors import BinarySensor, BinarySensorInfo, Lock, LockInfo, SensorInfo, Sensor, SwitchInfo, Switch, DeviceTrigger, DeviceTriggerInfo
from loguru import logger
# from home_assistant import sanitize_doorbell_name
from sdk.hcnetsdk import (NET_DVR_ALARMER,
                          NET_DVR_ALARMINFO_V30,
                          NET_DVR_VIDEO_INTERCOM_ALARM,
                          NET_DVR_VIDEO_INTERCOM_EVENT,
                          NET_DVR_ALARM_ISAPI_INFO,
                          NET_DVR_ACS_ALARM_INFO,
                          VIDEO_INTERCOM_ALARM_ALARMTYPE_DOOR_NOT_OPEN,
                          VIDEO_INTERCOM_EVENT_EVENTTYPE_UNLOCK_LOG,
                          VideoInterComAlarmType,
                          VideoInterComEventType,
                          UnlockType)
from sdk.acsalarminfo import (AcsAlarmInfoMajor, AcsAlarmInfoMajorAlarm, AcsAlarmInfoMajorException, AcsAlarmInfoMajorOperation, AcsAlarmInfoMajorEvent)
from typing_extensions import override
import xml.etree.ElementTree as ET
import json
import datetime
import time
import threading

from sdk.utils import SDKError, redact_card_numbers

_current_mqtt_handler = None
_MAX_ACTIVITY_STATE_LEN = 255


def format_sdk_error(err: Exception) -> str:
    """Format SDKError/Exception into a concise single-line string without raw tuple repr."""
    if isinstance(err, SDKError) and len(err.args) >= 3:
        return f"error {err.args[1]}: {err.args[2]}"
    if isinstance(err, SDKError) and len(err.args) == 2:
        return f"error {err.args[1]}"
    return str(err) or type(err).__name__


def summarize_payload(data: Any, max_len: int = 160) -> str:
    """Format a JSON dict or string into a compact single-line summary."""
    if isinstance(data, dict):
        if len(data) == 1:
            inner = next(iter(data.values()))
            if isinstance(inner, dict):
                data = inner
        parts = [f"{k}={v}" for k, v in data.items() if v not in ("", None, [], {})]
        text = ", ".join(parts) if parts else "empty"
    else:
        text = " ".join(str(data).split())
    return text if len(text) <= max_len else f"{text[: max_len - 1]}…"


def record_activity(
    doorbell: Doorbell,
    message: str,
    *,
    level: str = "info",
    details: Optional[dict[str, Any]] = None,
) -> None:
    """Publish a message to the doorbell's Last activity diagnostic sensor if available."""
    handler = get_mqtt_handler()
    if handler is not None:
        handler.record_activity(doorbell, message, level=level, details=details)

class EventInfo(EntityInfo):
    """Information about an MQTT event entity, not supported by the version of the library in use"""

    component: str = "event"
    event_types: list[str]
    """The event types the entity can fire, Home Assistant rejects the other ones"""
    device: DeviceInfo

class Event(Discoverable[EventInfo]):
    """Implements an MQTT event entity
    https://www.home-assistant.io/integrations/event.mqtt/
    """

    def fire(self, event_type: str, attributes: Optional[dict[str, Any]] = None) -> None:
        """Fire an event. Add the event type to the entity first, if it is a new one"""
        if event_type not in self._entity.event_types:
            self._entity.event_types.append(event_type)
            self.write_config()
        payload = {**(attributes or {}), "event_type": event_type}
        self._update_state(json.dumps(payload), retain=False)
        _save_last_event(self._entity.device.name, self._entity.unique_id, {
            "event_type": event_type,
            "attributes": attributes or {},
            "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "event_types": self._entity.event_types,
        })

    def restore_last_event(self) -> bool:
        """Fire again the last event saved before the restart, so the entity doesn't stay `unknown`.
        Home Assistant ignores retained event messages, so a normal message is published.
        The `replayed` and `original_time` attributes allow the automations to ignore it (`restored` is reserved by HA).
        Return whether there was one"""
        last_event = _load_last_event(self._entity.device.name, self._entity.unique_id)
        if not last_event or last_event.get("event_type") not in self._entity.event_types:
            return False
        payload = {**last_event.get("attributes", {}), "event_type": last_event["event_type"],
                   "replayed": True, "original_time": last_event.get("time")}
        self._update_state(json.dumps(payload), retain=False)
        return True


PERSISTENT_DATA_FILE = os.path.join("/data" if os.path.exists("/data") else "./data", "persistent_data.json")
"""Same file of the broadcast audio path. The last event of each event entity is saved in it, under the name of the
doorbell and the unique id of the entity, so the entities are not `unknown` after a restart"""

RESTORE_LAST_EVENT_DELAY_SECONDS = 10
"""Home Assistant needs some time to create the entities from the discovery messages, and an event published
before it subscribes to the topic is lost"""

MOTION_CLEAR_SECONDS = 15
"""Reset the outdoor motion binary sensor back to OFF this many seconds after the last motion event"""

def _load_persistent_data() -> dict[str, Any]:
    try:
        with open(PERSISTENT_DATA_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        logger.warning("Unable to read {}: {}", PERSISTENT_DATA_FILE, err)
        return {}

def _load_last_event(doorbell_name: str, unique_id: str) -> dict[str, Any]:
    return _load_persistent_data().get(doorbell_name, {}).get("last_events", {}).get(unique_id, {})

def _save_last_event(doorbell_name: str, unique_id: str, last_event: dict[str, Any]) -> None:
    data = _load_persistent_data()
    data.setdefault(doorbell_name, {}).setdefault("last_events", {})[unique_id] = last_event
    try:
        os.makedirs(os.path.dirname(PERSISTENT_DATA_FILE), exist_ok=True)
        with open(PERSISTENT_DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except OSError as err:
        logger.warning("Unable to save the last event to {}: {}", PERSISTENT_DATA_FILE, err)


_mqtt_broker_online = True
"""Global flag tracking whether the MQTT broker connection is currently up, used to avoid duplicate log lines"""

CONNECT_TIMEOUT_SECONDS = 10

_shared_clients: dict[str, mqtt.Client] = {}
"""MQTT clients indexed by the name of the doorbell, each one is shared by all the entities of its doorbell"""

_registered_entities: dict[str, Discoverable] = {}

def _availability_topic(doorbell_name: str) -> str:
    """A client can have a single last will, so the entities of a doorbell share the availability topic"""
    return f"hmd/hikvision_doorbell/{clean_string(doorbell_name)}/availability"

_generate_config = Discoverable.generate_config

def _generate_config_with_shared_availability(entity: Discoverable) -> dict[str, Any]:
    config = _generate_config(entity)
    if "availability_topic" in config:
        # Entities of a separate device (e.g. the users) set `doorbell_name`, they are available as their doorbell
        config["availability_topic"] = _availability_topic(getattr(entity, "doorbell_name", entity._entity.device.name))
    return config

# The library only supports a separate availability topic for each entity
Discoverable.generate_config = _generate_config_with_shared_availability

def _use_tls(config: AppConfig.MQTT) -> bool:
    """Whether to connect with TLS. Older versions ignored the ssl option, so configurations with ssl enabled on the
    plain-text port 1883 used to work. Trying TLS there makes the broker drop the connection, so keep it plain"""
    if not config.ssl:
        return False
    if config.port == 1883:
        logger.warning("MQTT ssl is enabled but port 1883 is the plain-text MQTT port, connecting without TLS. "
                       "Disable ssl, or set port 8883 to use TLS")
        return False
    return True

def get_shared_client(config: AppConfig.MQTT, doorbell_name: str) -> mqtt.Client:
    """Return the connected client of the given doorbell. Raise an OSError if it cannot connect to the broker"""
    if doorbell_name not in _shared_clients:
        client = mqtt.Client(userdata=doorbell_name)
        # An error while handling a command must not stop the thread that handles all of them, only log it
        client.suppress_exceptions = True
        client.enable_logger()
        client.will_set(_availability_topic(doorbell_name), "offline", qos=1, retain=True)
        if config.username:
            client.username_pw_set(config.username, config.password)
        if _use_tls(config):
            client.tls_set()
        client.on_connect = _on_connect
        client.on_disconnect = _on_disconnect
        client.connect(config.host, config.port)
        client.loop_start()
        # Entities that are created before the client is connected may not subscribe to their command topic
        deadline = time.monotonic() + CONNECT_TIMEOUT_SECONDS
        while not client.is_connected():
            if time.monotonic() > deadline:
                client.disconnect()
                client.loop_stop()
                raise ConnectionError(f"Unable to log in to the MQTT broker {config.host}:{config.port}")
            time.sleep(0.05)
        _shared_clients[doorbell_name] = client
    return _shared_clients[doorbell_name]

def _on_connect(client, doorbell_name, *args):
    global _mqtt_broker_online
    if not _mqtt_broker_online:
        logger.info("MQTT broker connection restored, entities back online")
    _mqtt_broker_online = True
    for e in list(_registered_entities.values()):
        if e.mqtt_client is client and hasattr(e, '_command_topic'):
            client.subscribe(e._command_topic, qos=1)
    client.publish(_availability_topic(doorbell_name), "online", qos=1, retain=True)

def _on_disconnect(client, userdata, *args):
    global _mqtt_broker_online
    if _mqtt_broker_online:
        logger.info("MQTT broker connection lost, entities will be unavailable until it reconnects")
    _mqtt_broker_online = False

def _register_reconnect_handler(entity: Discoverable) -> None:
    _registered_entities[entity.config_topic] = entity
    entity.mqtt_client.on_connect = _on_connect
    entity.mqtt_client.on_disconnect = _on_disconnect

def get_mqtt_settings(config: AppConfig.MQTT, doorbell: Doorbell) -> Settings.MQTT:
    """Settings for the entities of the given doorbell"""
    return Settings.MQTT(
        host=config.host,
        port=config.port,
        username=config.username,
        password=config.password,
        client=get_shared_client(config, doorbell._config.name)
    )

def extract_device_info(doorbell: Doorbell) -> DeviceInfo:
    """Build and instance of DeviceInfo from the ISAPI /deviceinfo endpoint, if available, otherwise skip populating additional fields"""
    try:
        device_info = doorbell.get_device_info()
    except (SDKError, ET.ParseError):
        # Cannot get device info using ISAPI, fallback to empty `device_info` XML element
        device_info = ET.Element("")

    # Dict to contain the extracted device information
    parsed_device_info: dict[str, Optional[str]] = {}
    model_element = device_info.find('{*}model')
    parsed_device_info["model"] = model_element.text if model_element is not None and model_element.text else None
    firmware_element = device_info.find('{*}firmwareVersion')
    parsed_device_info["firmware"] = firmware_element.text if firmware_element is not None and firmware_element.text else None
    hw_element = device_info.find('{*}hardwareVersion')
    parsed_device_info["hardware"] = hw_element.text if hw_element is not None and hw_element.text else None

    # Define the device struct
    return DeviceInfo(
        name=doorbell._config.name,
        identifiers=doorbell._device_info.serialNumber(),
        manufacturer="Hikvision",
        model=parsed_device_info["model"],
        sw_version=parsed_device_info["firmware"],
        hw_version=parsed_device_info["hardware"]
    )

class DeviceTriggerMetadata(TypedDict):
    """
    Helper dict class defining the information of a device trigger.
    Used when building the DeviceTrigger entity
    """
    name: str
    """Name of this device trigger"""
    type: str
    """Displayed in the HA UI"""
    subtype: str
    """Displayed in the HA UI"""
    payload: dict[str, str]
    """Optional payload sent in the trigger"""    

DEVICE_TRIGGERS_DEFINITIONS: dict[VideoInterComAlarmType, DeviceTriggerMetadata] = {
    VideoInterComAlarmType.TAMPERING_ALARM: DeviceTriggerMetadata(name='tampering_alarm', type='alarm', subtype='tampering'),
    VideoInterComAlarmType.HIJACKING_ALARM: DeviceTriggerMetadata(name='hijacking_alarm', type='alarm', subtype='hijacking'),
    VideoInterComAlarmType.MULTIPLE_PASSWORD_UNLOCK_FAILURE_ALARM: DeviceTriggerMetadata(name='multiple_passwords_unlock_failure', type='alarm', subtype='password unlock failures'),
    VideoInterComAlarmType.SOS: DeviceTriggerMetadata(name='sos', type='SOS', subtype=''),
    VideoInterComAlarmType.INTERCOM: DeviceTriggerMetadata(name='intercom', type='Intercom', subtype=''),
    VideoInterComAlarmType.SMART_LOCK_FINGERPRINT_ALARM: DeviceTriggerMetadata(name='smart_lock_fingerprint_alarm', type='smart lock alarm', subtype='fingerprint'),
    VideoInterComAlarmType.SMART_LOCK_PASSWORD_ALARM: DeviceTriggerMetadata(name='smart_lock_password_alarm', type='smart lock alarm', subtype='password'),
    VideoInterComAlarmType.SMART_LOCK_DOOR_PRYING_ALARM: DeviceTriggerMetadata(name='smart_lock_door_prying_alarm', type='smart lock alarm', subtype='door prying'),
    VideoInterComAlarmType.SMART_LOCK_DOOR_LOCK_ALARM: DeviceTriggerMetadata(name='smart_lock_door_lock_alarm', type='smart lock alarm', subtype='door lock'),
    VideoInterComAlarmType.SMART_LOCK_LOW_BATTERY_ALARM: DeviceTriggerMetadata(name='smart_lock_low_battery_alarm', type='smart lock alarm', subtype='low battery'),
    VideoInterComAlarmType.BLACKLIST_ALARM: DeviceTriggerMetadata(name='smart_lock_blacklist_alarm', type='alarm', subtype='blacklist'),
    VideoInterComAlarmType.SMART_LOCK_DISCONNECTED: DeviceTriggerMetadata(name='smart_lock_disconnected', type='smart lock disconnected', subtype=''),
    VideoInterComAlarmType.ACCESS_CONTROL_TAMPERING_ALARM: DeviceTriggerMetadata(name='access_control_tampering_alarm', type='alarm', subtype='access control tampering alarm'),
    VideoInterComAlarmType.SOS_CANCELLED: DeviceTriggerMetadata(name='sos_cancelled', type='alarm', subtype='sos cancelled'),
    VideoInterComAlarmType.NO_MASK_ALARM: DeviceTriggerMetadata(name='no_mask_alarm', type='alarm', subtype='no mask alarm'),
    VideoInterComAlarmType.FIRE_INPUT_ALARM: DeviceTriggerMetadata(name='fire_input_alarm', type='alarm', subtype='fire input alarm'),
    VideoInterComAlarmType.FIRE_INPUT_RESTORED: DeviceTriggerMetadata(name='fire_input_restored', type='alarm', subtype='fire input restored'),
    VideoInterComAlarmType.TOILET_ALARM: DeviceTriggerMetadata(name='toilet_alarm', type='alarm', subtype='toilet alarm'),
    VideoInterComAlarmType.TOILET_ALARM_CANCELLED: DeviceTriggerMetadata(name='toilet_alarm_cancelled', type='alarm', subtype='toilet alarm cancelled'),
    VideoInterComAlarmType.DRESSING_REMINDER: DeviceTriggerMetadata(name='dressing_reminder', type='alarm', subtype='dressing reminder'),
    VideoInterComAlarmType.FACE_TEMPERATURE_ALARM: DeviceTriggerMetadata(name='face_temperature_alarm', type='alarm', subtype='face temperature alarm'),
    VideoInterComAlarmType.DRESSING_REMINDER_CANCELLED: DeviceTriggerMetadata(name='dressing_reminder_cancelled', type='force', subtype='dressing reminder cancelled'),
}
"""Define the attributes of each DeviceTrigger entity, indexing them by the enum VideoInterComAlarmType"""

DEVICE_TRIGGERS_DEFINITIONS_EVENT: dict[VideoInterComEventType, DeviceTriggerMetadata] = {
    VideoInterComEventType.AUTHENTICATION_LOG: DeviceTriggerMetadata(name='authentication_log', type='event', subtype='authentication log'),
    VideoInterComEventType.ANNOUNCEMENT_READING_RECEIPT: DeviceTriggerMetadata(name='announcement_reading_receipt', type='event', subtype='announcement reading receipt'),
    VideoInterComEventType.UPLOAD_PLATE_INFO: DeviceTriggerMetadata(name='upload_plate_info', type='event', subtype='upload plate info'),
    VideoInterComEventType.DOOR_STATION_ISSUED_CARD_LOG: DeviceTriggerMetadata(name='door_station_issued_card_log', type='event', subtype='door station issued card log'),
    VideoInterComEventType.MASK_DETECT_EVENT: DeviceTriggerMetadata(name='mask_detect_event', type='event', subtype='mask detect event'),
}
"""Define the attributes of each DeviceTrigger entity, indexing them by the enum VideoInterComEventType"""

EVENT_ENTITIES: dict[str, tuple[str, Optional[str], list[str]]] = {
    "ring": ("Ring", "doorbell", ["ring", "ringing"]),
    "video_intercom_alarm": ("Video intercom alarm", None, [metadata['name'] for metadata in DEVICE_TRIGGERS_DEFINITIONS.values()]),
    "video_intercom_event": ("Video intercom event", None, [metadata['name'] for metadata in DEVICE_TRIGGERS_DEFINITIONS_EVENT.values()]),
    "acs_alarm": ("Access control alarm", None, ["major_event minor_legal_card_pass", "major_event minor_face_verify_pass", "major_event minor_fingerprint_compare_pass"]),
    "isapi_alarm": ("ISAPI alarm", None, ["ISAPI isapi_event"]),
    "motion_detection": ("Motion detection", "motion", ["motion_detection"]),
}
"""Event entities of each doorbell, indexed by the category of the events they fire: name, device class and the event types
known in advance. The other types, like the zone alarms, are added when they are fired for the first time"""

class MQTTHandler(EventHandler):
    name = 'MQTT'

    def __init__(self, config: AppConfig.MQTT, doorbells: Registry) -> None:
        super().__init__()
        logger.info("Setting up event handler: {}", self.name)

        global _current_mqtt_handler
        _current_mqtt_handler = self

        # Keep references to the Discoverable entities created for each doorbell, indexed by their name
        self._sensors: dict[Doorbell, dict[str, Discoverable[Any]]] = {}
        # Initialize task storage at the start
        self._call_sensor_tasks: dict[Doorbell, asyncio.Task] = {}
        self._call_states: dict[Doorbell, str] = {}
        self._call_state_versions: dict[Doorbell, int] = {}
        self._snapshot_tasks: dict[Doorbell, asyncio.Task] = {}
        self._motion_clear_tasks: dict[Doorbell, asyncio.Task] = {}
        self._restore_timers: list[threading.Timer] = []
        self._door_relock_timers: dict[tuple[Doorbell, int], threading.Timer] = {}
        self._poll_error_logged: set[Doorbell] = set()
        
        # Save the MQTT config, needed when a doorbell that was offline is set up later
        self._mqtt_config = config
        # Create the sensors for each doorbell:
        for doorbell in doorbells.values():
            self.setup_doorbell(doorbell)

    def setup_doorbell(self, doorbell: Doorbell) -> None:
        """Create MQTT discovery entities and polling tasks for a single doorbell."""
        config = self._mqtt_config
        # Cancel any previous call polling task for this doorbell before recreating it
        prev_task = self._call_sensor_tasks.pop(doorbell, None)
        if prev_task is not None:
            prev_task.cancel()

        logger.debug("Setting up entities for {}", doorbell._config.name)
        # Create an empty dict to hold the sensors
        self._sensors[doorbell] = {}
        doorbell_name = doorbell._config.name
        mqtt_settings = get_mqtt_settings(config, doorbell)
        # Get the device information using ISAPI
        device = extract_device_info(doorbell)

        # Remove spaces and - from doorbell name
        sanitized_doorbell_name = sanitize_doorbell_name(doorbell_name)

        # No Callsensor for indoor
        # if not doorbell._type is DeviceType.INDOOR:
            
        ##################
        # Call state
        call_sensor_info = SensorInfo(
            name="Call state",
            unique_id=f"{device.identifiers}-call_state",
            device=device,
            default_entity_id=f"{sanitized_doorbell_name}_call_state",
            icon="mdi:bell")

        settings = Settings(mqtt=mqtt_settings, entity=call_sensor_info, manual_availability=True)
        call_sensor = Sensor(settings)
        call_sensor.set_state("idle")
        call_sensor.set_availability(True)
        _register_reconnect_handler(call_sensor)
        self._sensors[doorbell]['call'] = call_sensor

        ##################
        # Last activity (diagnostic sensor)
        activity_sensor_info = SensorInfo(
            name="Last activity",
            unique_id=f"{device.identifiers}-last_activity",
            device=device,
            default_entity_id=f"{sanitized_doorbell_name}_last_activity",
            icon="mdi:history",
            entity_category="diagnostic",
            force_update=True,
        )
        activity_settings = Settings(mqtt=mqtt_settings, entity=activity_sensor_info, manual_availability=True)
        activity_sensor = Sensor(activity_settings)
        activity_sensor.set_availability(True)
        _register_reconnect_handler(activity_sensor)
        self._sensors[doorbell]['last_activity'] = activity_sensor
        self.record_activity(
            doorbell,
            f"Connected ({doorbell._type.name}, {device.model or doorbell._config.ip})",
            level="info",
        )

        # Motion binary sensor (outdoor stations only)
        if doorbell._type is not DeviceType.INDOOR:
            motion_sensor_info = BinarySensorInfo(
                name="Motion",
                unique_id=f"{device.identifiers}-motion",
                device=device,
                device_class="motion",
                default_entity_id=f"{sanitized_doorbell_name}_motion",
            )
            motion_sensor = BinarySensor(Settings(mqtt=mqtt_settings, entity=motion_sensor_info, manual_availability=True))
            motion_sensor.off()
            motion_sensor.set_availability(True)
            _register_reconnect_handler(motion_sensor)
            self._sensors[doorbell]['motion'] = motion_sensor

        # Event entities, one for each category of events, fired together with the device triggers
        for category, (event_name, device_class, event_types) in EVENT_ENTITIES.items():
            event_unique_id = f"{device.identifiers}-event_{category}"
            # Keep the event types learned at runtime, otherwise the discovery config changes at every restart
            known_types = list(event_types)
            known_types += [t for t in _load_last_event(device.name, event_unique_id).get("event_types", []) if t not in known_types]
            if device_class == "doorbell":
                known_types = [event_type for event_type in known_types if event_type in ("ring", "ringing")]
            event_info = EventInfo(name=event_name, device=device, device_class=device_class, event_types=known_types,
                                   unique_id=event_unique_id)
            event_entity = Event(Settings(mqtt=mqtt_settings, entity=event_info, manual_availability=True))
            event_entity.set_availability(True)
            _register_reconnect_handler(event_entity)
            self._sensors[doorbell][f'event_{category}'] = event_entity
            timer = self._schedule_restore_last_event(event_entity)
            if timer is not None:
                self._restore_timers.append(timer)

        # If polling is defined, create a loop to update the call state periodically

        if not doorbell._config.call_state_poll is None:

            call_state_poll_sec = doorbell._config.call_state_poll

            if call_state_poll_sec == 0:
                logger.warning("call_state_poll_sec is 0. Automatically setting it to 15 seconds.")
                call_state_poll_sec = 15

            async def poll_call_sensor(d=doorbell, c=call_sensor, poll_interval=call_state_poll_sec):

                url = "/ISAPI/VideoIntercom/callStatus?format=json"
                requestBody = ""
                poll_error_logged = False
                while True:
                    try:
                        logger.debug("Trying to get call status for doorbell: {} every {} sec", d._config.name, poll_interval)
                        response = d._call_isapi("GET", url, requestBody)
                        data = json.loads(response)
                        
                        # Use .get() to avoid KeyErrors if the device returns an error object
                        call_status_obj = data.get("CallStatus")
                        if call_status_obj:
                            call_state = call_status_obj.get("status")
                            if call_state:
                                self._set_call_state(d, call_state)
                                logger.info("Call sensor polling for : {} changed to {}", d._config.name, call_state)
                        else:
                            logger.warning("Unexpected ISAPI response from {}: {}", d._config.name, response)
                        poll_error_logged = False
                            
                    except (SDKError, json.JSONDecodeError) as err:
                        logger.error("Communication error with {}: {}", d._config.name, err)
                        if not poll_error_logged:
                            poll_error_logged = True
                            if hasattr(self, "record_activity"):
                                self.record_activity(d, f"Warning: Error polling call state ({format_sdk_error(err)})", level="warning")
                    except Exception as e:
                        logger.exception("Unexpected error in polling loop: {}", e)
                        if not poll_error_logged:
                            poll_error_logged = True
                            if hasattr(self, "record_activity"):
                                self.record_activity(d, f"Warning: Error polling call state ({e})", level="warning")
                        
                    await asyncio.sleep(poll_interval)
                    
            loop = asyncio.get_event_loop()
            self._call_sensor_tasks[doorbell] = loop.create_task(poll_call_sensor())

        if doorbell._config.online_sensor:
            online_sensor_info = SensorInfo(
                name="Online state",
                unique_id=f"{device.identifiers}-online_state",
                device=device,
                default_entity_id=f"{sanitized_doorbell_name}_online_state",
                icon="mdi:cloud-check"
            )

            online_settings = Settings(mqtt=mqtt_settings, entity=online_sensor_info, manual_availability=True)
            online_sensor = Sensor(online_settings)
            online_sensor.set_state("online")
            online_sensor.set_availability(True)
            _register_reconnect_handler(online_sensor)
            self._sensors[doorbell]['online'] = online_sensor
        
        ##################
        # Doors
        # Create switches for output relays used to open doors

        if not doorbell._type is DeviceType.INDOOR:
            num_doors = doorbell.get_num_outputs()
        else:
            num_doors = doorbell.get_num_outputs_indoor()
        logger.debug("Configuring {} door switches", num_doors)
        for door_id in range(num_doors):
            door_switch_info = SwitchInfo(
                name=f"Door {door_id+1} relay",
                unique_id=f"{device.identifiers}-door_relay_{door_id}",
                device=device,
                default_entity_id=f"{sanitized_doorbell_name}_door_relay_{door_id}")
            settings = Settings(mqtt=mqtt_settings, entity=door_switch_info, manual_availability=True)
            door_switch = Switch(settings, lambda client, _, message, d=doorbell, i=door_id: self.door_switch_callback(client, (d, i), message))
            door_switch.off()
            door_switch.set_availability(True)
            _register_reconnect_handler(door_switch)
            self._sensors[doorbell][f'door_{door_id}'] = door_switch

            door_lock_info = LockInfo(
                name=f"Door {door_id+1} lock",
                unique_id=f"{device.identifiers}-door_lock_{door_id}",
                device=device,
                object_id=f"{sanitized_doorbell_name}_door_lock_{door_id}",
            )
            lock_settings = Settings(mqtt=mqtt_settings, entity=door_lock_info, manual_availability=True)
            door_lock = Lock(lock_settings, lambda client, _, message, d=doorbell, i=door_id: self.door_lock_callback(client, (d, i), message))
            door_lock.locked()
            door_lock.set_availability(True)
            _register_reconnect_handler(door_lock)
            self._sensors[doorbell][f'door_lock_{door_id}'] = door_lock

        ##################
        # Output ports
        # Create com1 and com2 ports for indoor stations

        if doorbell._type is DeviceType.INDOOR:
            
            num_coms = doorbell.get_num_coms_indoor()
            logger.debug("Configuring {} COM relays", num_coms)
            for com_id in range(num_coms):
                com_switch_info = SwitchInfo(
                    name=f"Com {com_id+1} relay",
                    unique_id=f"{device.identifiers}-com_relay_{com_id}",
                    device=device,
                    default_entity_id=f"{sanitized_doorbell_name}_com_relay_{com_id}")
                settings = Settings(mqtt=mqtt_settings, entity=com_switch_info, manual_availability=True, assume_state=False)
                # Change the lambda to capture doorbell and com_id as defaults
                com_switch = Switch(settings, lambda client, _, message, d=doorbell, i=com_id: self.com_switch_callback(client, (d, i), message))
                com_switch.off()
                com_switch.set_availability(True)
                _register_reconnect_handler(com_switch)
                self._sensors[doorbell][f'com_{com_id}'] = com_switch

                com_lock_info = LockInfo(
                    name=f"Com {com_id+1} lock",
                    unique_id=f"{device.identifiers}-com_lock_{com_id}",
                    device=device,
                    object_id=f"{sanitized_doorbell_name}_com_lock_{com_id}",
                )
                com_lock_settings = Settings(mqtt=mqtt_settings, entity=com_lock_info, manual_availability=True)
                com_lock = Lock(com_lock_settings, lambda client, _, message, d=doorbell, i=com_id: self.com_lock_callback(client, (d, i), message))
                com_lock.locked()
                com_lock.set_availability(True)
                _register_reconnect_handler(com_lock)
                self._sensors[doorbell][f'com_lock_{com_id}'] = com_lock

    def close(self) -> None:
        """Cancel background polling tasks, motion timers, and pending event-restore timers."""
        for task_dict in (self._call_sensor_tasks, self._snapshot_tasks, self._motion_clear_tasks):
            for task in list(task_dict.values()):
                task.cancel()
            task_dict.clear()
        for timer in self._restore_timers:
            timer.cancel()
        self._restore_timers.clear()
        for timer in list(self._door_relock_timers.values()):
            timer.cancel()
        self._door_relock_timers.clear()

    def record_activity(
        self,
        doorbell: Doorbell,
        message: str,
        *,
        level: str = "info",
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        """Update the doorbell's Last activity diagnostic sensor (safely capped to 255 chars)."""
        sensors = getattr(self, "_sensors", None)
        if not sensors or doorbell not in sensors:
            return
        activity_sensor = sensors[doorbell].get("last_activity")
        if activity_sensor is None:
            return
        clean = " ".join(str(message).split())
        if not clean:
            return
        state = clean if len(clean) <= _MAX_ACTIVITY_STATE_LEN else f"{clean[: _MAX_ACTIVITY_STATE_LEN - 1]}…"
        attrs: dict[str, Any] = {
            "level": level,
            "message": clean,
            "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        if details:
            attrs["details"] = details
        try:
            cast(Sensor, activity_sensor).set_attributes(attrs)
            cast(Sensor, activity_sensor).set_state(state)
        except Exception as err:
            logger.debug("Unable to publish last_activity for {}: {}", doorbell._config.name, err)

    @staticmethod
    def _schedule_restore_last_event(event_entity: Event) -> threading.Timer:
        def restore():
            try:
                if event_entity.restore_last_event():
                    logger.info("Restored the last event of {}", event_entity._entity.name)
            except Exception as err:
                logger.warning("Unable to restore the last event of {}: {}", event_entity._entity.name, err)
        timer = threading.Timer(RESTORE_LAST_EVENT_DELAY_SECONDS, restore)
        timer.daemon = True
        timer.start()
        return timer

    def _set_call_state(self, doorbell: Doorbell, state: str) -> int:
        """Keep public state values and take one opt-in snapshot per ring edge."""
        previous = self._call_states.get(doorbell)
        if previous != state:
            self._call_state_versions[doorbell] = self._call_state_versions.get(doorbell, 0) + 1
        self._call_states[doorbell] = state
        self._sensors[doorbell]['call'].set_state(state)
        ringing = ('ring', 'ringing')
        if state in ringing and previous not in ringing:
            self._fire_event(doorbell, 'ring', 'ringing')
        if state in ringing and previous not in ringing and doorbell._config.snapshot is True:
            pending = self._snapshot_tasks.get(doorbell)
            if pending is None or pending.done():
                self._snapshot_tasks[doorbell] = asyncio.create_task(self._publish_call_snapshot(doorbell))
            else:
                logger.warning("Skipping overlapping snapshot for {}", doorbell._config.name)
        return self._call_state_versions.get(doorbell, 0)

    async def _publish_call_snapshot(self, doorbell: Doorbell):
        """Shared snapshot path for a new SDK or polled incoming call."""
        try:
            from mqtt_input import get_mqtt_input
            snapshot_path = doorbell.take_snapshot()
            mqtt_input = get_mqtt_input()
            if snapshot_path and os.path.exists(snapshot_path):
                if mqtt_input:
                    mqtt_input._last_snapshot_paths[doorbell] = snapshot_path
                    mqtt_input._publish_snapshot_image(doorbell, snapshot_path)
                    logger.info("Auto-snapshot published to MQTT: {}", snapshot_path)
                else:
                    logger.warning("MQTTInput not available, snapshot saved but not published: {}", snapshot_path)
            else:
                logger.warning("Auto-snapshot failed or file not created")
                if hasattr(self, "record_activity"):
                    self.record_activity(doorbell, "Warning: Auto-snapshot failed", level="warning")
        except Exception as err:
            logger.error("Failed to take auto-snapshot: {}", err)
            if hasattr(self, "record_activity"):
                self.record_activity(doorbell, f"Error: Auto-snapshot failed ({format_sdk_error(err)})", level="error")

    def _cancel_door_relock_timer(self, doorbell: Doorbell, door_id: int) -> None:
        timer = self._door_relock_timers.pop((doorbell, door_id), None)
        if timer is not None:
            timer.cancel()

    def _pulse_door_lock_unlocked(self, doorbell: Doorbell, door_id: int, duration: float = 2.0) -> None:
        """Briefly show a momentary door lock as unlocked and automatically return it to locked."""
        self._cancel_door_relock_timer(doorbell, door_id)
        door_lock = cast(Optional[Lock], self._sensors.get(doorbell, {}).get(f"door_lock_{door_id}"))
        if door_lock is None:
            return
        door_lock.unlocked()

        def _relock() -> None:
            self._door_relock_timers.pop((doorbell, door_id), None)
            try:
                door_lock.locked()
            except Exception as err:
                logger.debug("Unable to relock Door {} lock on {}: {}", door_id + 1, doorbell._config.name, err)

        timer = threading.Timer(duration, _relock)
        timer.daemon = True
        self._door_relock_timers[(doorbell, door_id)] = timer
        timer.start()

    def com_switch_callback(self, client, user_data: tuple[Doorbell, int], message: MQTTMessage):
        doorbell, com_id = user_data
        command = message.payload.decode("utf-8")
        logger.debug("Received command: {}, com_id: {}, doorbell: {}", command, com_id, doorbell._config.name)

        try:
            com_switch = cast(Optional[Switch], self._sensors.get(doorbell, {}).get(f"com_{com_id}"))
            com_lock = cast(Optional[Lock], self._sensors.get(doorbell, {}).get(f"com_lock_{com_id}"))
            match command:
                case "ON":
                    doorbell.unlock_com(com_id)
                    if com_switch is not None:
                        com_switch.on()
                    if com_lock is not None:
                        com_lock.unlocked()
                case "OFF":
                    doorbell.lock_com(com_id)
                    if com_switch is not None:
                        com_switch.off()
                    if com_lock is not None:
                        com_lock.locked()

        except SDKError as e:
            logger.error("Failed to control COM {}, doorbell {}: {}",com_id,doorbell._config.name,e)
            self.record_activity(doorbell, f"Error: Failed to control COM {com_id + 1} ({format_sdk_error(e)})", level="error")
        except Exception as e:
            logger.error("Unexpected error controlling COM {}, doorbell {}",com_id,doorbell._config.name)
            self.record_activity(doorbell, f"Error: Failed to control COM {com_id + 1} ({e})", level="error")

    def com_lock_callback(self, client, user_data: tuple[Doorbell, int], message: MQTTMessage):
        if message.retain:
            return
        doorbell, com_id = user_data
        command = message.payload.decode("utf-8").strip().upper()
        logger.debug("Received lock command: {}, com_id: {}, doorbell: {}", command, com_id, doorbell._config.name)

        try:
            com_switch = cast(Optional[Switch], self._sensors.get(doorbell, {}).get(f"com_{com_id}"))
            com_lock = cast(Optional[Lock], self._sensors.get(doorbell, {}).get(f"com_lock_{com_id}"))
            match command:
                case "UNLOCK":
                    doorbell.unlock_com(com_id)
                    if com_lock is not None:
                        com_lock.unlocked()
                    if com_switch is not None:
                        com_switch.on()
                case "LOCK":
                    doorbell.lock_com(com_id)
                    if com_lock is not None:
                        com_lock.locked()
                    if com_switch is not None:
                        com_switch.off()

        except SDKError as e:
            logger.error("Failed to control COM {} lock, doorbell {}: {}", com_id, doorbell._config.name, e)
            self.record_activity(doorbell, f"Error: Failed to control COM {com_id + 1} ({format_sdk_error(e)})", level="error")
        except Exception as e:
            logger.error("Unexpected error controlling COM {} lock, doorbell {}", com_id, doorbell._config.name)
            self.record_activity(doorbell, f"Error: Failed to control COM {com_id + 1} ({e})", level="error")

    def door_switch_callback(self, client, user_data: tuple[Doorbell, int], message: MQTTMessage):
        doorbell, door_id = user_data
        command = message.payload.decode("utf-8")
        logger.debug("Received command: {}, door_id: {}, doorbell: {}", command, door_id, doorbell._config.name)
        match command:
            case "ON":
                try:
                    doorbell.unlock_door(door_id)
                    last_unlocked = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    attributes = {"last_unlocked": last_unlocked}
                    door_switch = self._sensors.get(doorbell, {}).get(f"door_{door_id}")
                    if door_switch:
                        door_switch.set_attributes(attributes)
                    door_lock = self._sensors.get(doorbell, {}).get(f"door_lock_{door_id}")
                    if door_lock:
                        door_lock.set_attributes(attributes)
                        self._pulse_door_lock_unlocked(doorbell, door_id)

                except SDKError as e:
                    logger.error("Failed to unlock door {}, doorbell {}: {}",door_id,doorbell._config.name, e)
                    self.record_activity(doorbell, f"Error: Failed to unlock Door {door_id + 1} ({format_sdk_error(e)})", level="error")
                except Exception as e:
                    logger.error("Unexpected error controlling the doorbell {}",doorbell._config.name)
                    self.record_activity(doorbell, f"Error: Failed to unlock Door {door_id + 1} ({e})", level="error")

    def door_lock_callback(self, client, user_data: tuple[Doorbell, int], message: MQTTMessage):
        if message.retain:
            return
        doorbell, door_id = user_data
        command = message.payload.decode("utf-8").strip().upper()
        logger.debug("Received lock command: {}, door_id: {}, doorbell: {}", command, door_id, doorbell._config.name)
        match command:
            case "UNLOCK":
                try:
                    doorbell.unlock_door(door_id)
                    last_unlocked = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    attributes = {"last_unlocked": last_unlocked}
                    door_switch = self._sensors.get(doorbell, {}).get(f"door_{door_id}")
                    if door_switch:
                        door_switch.set_attributes(attributes)
                    door_lock = self._sensors.get(doorbell, {}).get(f"door_lock_{door_id}")
                    if door_lock:
                        door_lock.set_attributes(attributes)
                        self._pulse_door_lock_unlocked(doorbell, door_id)
                except SDKError as e:
                    logger.error("Failed to unlock door {} lock, doorbell {}: {}", door_id, doorbell._config.name, e)
                    self.record_activity(doorbell, f"Error: Failed to unlock Door {door_id + 1} ({format_sdk_error(e)})", level="error")
                except Exception as e:
                    logger.error("Unexpected error unlocking door {} lock on {}", door_id, doorbell._config.name)
                    self.record_activity(doorbell, f"Error: Failed to unlock Door {door_id + 1} ({e})", level="error")
            case "LOCK":
                self._cancel_door_relock_timer(doorbell, door_id)
                door_lock = cast(Optional[Lock], self._sensors.get(doorbell, {}).get(f"door_lock_{door_id}"))
                if door_lock is not None:
                    door_lock.locked()
                door_switch = cast(Optional[Switch], self._sensors.get(doorbell, {}).get(f"door_{door_id}"))
                if door_switch is not None:
                    door_switch.off()
                
    @override
    async def motion_detection(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_ALARMINFO_V30,
            buffer_length,
            user_pointer: c_void_p):
        now = datetime.datetime.now()
        attributes = {'motion_detected': now.strftime("%Y-%m-%d %H:%M:%S")}
        motion_sensor = self._sensors.get(doorbell, {}).get('motion')
        if motion_sensor is not None:
            cast(BinarySensor, motion_sensor).set_attributes(attributes)
            cast(BinarySensor, motion_sensor).on()
            pending = self._motion_clear_tasks.get(doorbell)
            if pending is not None and not pending.done():
                pending.cancel()

            async def clear_motion(sensor=cast(BinarySensor, motion_sensor)):
                try:
                    await asyncio.sleep(MOTION_CLEAR_SECONDS)
                    sensor.off()
                except asyncio.CancelledError:
                    pass

            self._motion_clear_tasks[doorbell] = asyncio.create_task(clear_motion())
        metadata = DeviceTriggerMetadata(name="motion_detection", type="Motion detected", subtype="motion_detection", payload=attributes)
        self.record_activity(doorbell, "Motion detected", level="info")
        self.handle_device_trigger(doorbell, metadata, "motion_detection")

    @override
    async def acs_alarm(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_ACS_ALARM_INFO,
            buffer_length,
            user_pointer: c_void_p):
        
        # Extract the type of alarm as a Python enum
        try:
            major = alarm_info.dwMajor
            minor = alarm_info.dwMinor
            door_id = alarm_info.struAcsEventInfo.dwDoorNo
            employee_id = alarm_info.struAcsEventInfo.dwEmployeeNo
            logger.debug("Access control event occured, trying to find the event for Major: {} : Minor: {}", major, minor)
            major_alarm = AcsAlarmInfoMajor(major)
            match major:
                case AcsAlarmInfoMajor.MAJOR_ALARM.value:
                    minor_alarm = AcsAlarmInfoMajorAlarm(minor)
                case AcsAlarmInfoMajor.MAJOR_EXCEPTION.value:
                    minor_alarm = AcsAlarmInfoMajorException(minor)
                case AcsAlarmInfoMajor.MAJOR_OPERATION.value:
                    minor_alarm = AcsAlarmInfoMajorOperation(minor)
                case AcsAlarmInfoMajor.MAJOR_EVENT.value:
                    minor_alarm = AcsAlarmInfoMajorEvent(minor)
            logger.info("Access control event: {} found with event: {}", major_alarm.name.lower(), minor_alarm.name.lower())
            major_clean = major_alarm.name.removeprefix("MAJOR_").replace("_", " ").lower()
            minor_clean = minor_alarm.name.removeprefix("MINOR_").replace("_", " ").lower()
            acs_msg = f"Access control ({major_clean}): {minor_clean}"
            if door_id:
                acs_msg += f" on Door {door_id}"

            match minor_alarm.name:
                case "MINOR_LEGAL_CARD_PASS":
                    card_no = bytes(alarm_info.struAcsEventInfo.byCardNo).split(b'\0', 1)[0].decode('utf-8', errors='ignore')
                    privacy = doorbell._config.privacy_mode is True
                    if privacy:
                        logger.debug("Legal card pass on door {}", door_id)
                    else:
                        logger.debug("Legal card pass on door {} with card number: {}", door_id, card_no)
                    attributes = {
                        'event': 'legal_card_pass',
                        'door': door_id,
                    }
                    if not privacy:
                        attributes['card_no'] = card_no
                        if card_no:
                            acs_msg += f" (card {card_no})"
                    self.record_activity(doorbell, acs_msg, level="info", details=attributes)
                    trigger = DeviceTriggerMetadata(name=f"{major_alarm.name.lower()} {minor_alarm.name.lower()}", type=f"", subtype=f"{major_alarm.name.lower()} {minor_alarm.name.lower()}", payload=attributes)
                    self.handle_device_trigger(doorbell, trigger, "acs_alarm")
                case "MINOR_FACE_VERIFY_PASS":
                    logger.debug("Minor control event: {} found on door {} with employee id: {}", minor_alarm.name.lower(), door_id, employee_id)
                    attributes = {
                        'employee_id': employee_id,
                    }
                    if employee_id:
                        acs_msg += f" (employee {employee_id})"
                    self.record_activity(doorbell, acs_msg, level="info", details=attributes)
                    trigger = DeviceTriggerMetadata(name=f"{major_alarm.name.lower()} {minor_alarm.name.lower()}", type=f"", subtype=f"{major_alarm.name.lower()} {minor_alarm.name.lower()}", payload=attributes)
                    self.handle_device_trigger(doorbell, trigger, "acs_alarm")
                case "MINOR_FINGERPRINT_COMPARE_PASS":
                    logger.debug("Minor control event: {} found on door {} with employee id: {}", minor_alarm.name.lower(), door_id, employee_id)
                    attributes = {
                        'employee_id': employee_id,
                    }
                    if employee_id:
                        acs_msg += f" (employee {employee_id})"
                    self.record_activity(doorbell, acs_msg, level="info", details=attributes)
                    trigger = DeviceTriggerMetadata(name=f"{major_alarm.name.lower()} {minor_alarm.name.lower()}", type=f"", subtype=f"{major_alarm.name.lower()} {minor_alarm.name.lower()}", payload=attributes)
                    self.handle_device_trigger(doorbell, trigger, "acs_alarm")
                case _:
                    if employee_id:
                        acs_msg += f" (employee {employee_id})"
                    self.record_activity(doorbell, acs_msg, level="info")
                    trigger = DeviceTriggerMetadata(name=f"{major_alarm.name.lower()} {minor_alarm.name.lower()}", type=f"", subtype=f"{major_alarm.name.lower()} {minor_alarm.name.lower()}")
                    self.handle_device_trigger(doorbell, trigger, "acs_alarm")
        except Exception:
            logger.warning("Received unknown Access control event with Major: {} Minor: {}", major, minor)
            self.record_activity(doorbell, f"Warning: Unknown access control event (major={major}, minor={minor})", level="warning")
            return

    @override
    async def isapi_alarm(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_ALARM_ISAPI_INFO,
            buffer_length,
            user_pointer: c_void_p):
        
        if alarm_info.dwAlarmDataLen > 0:
            alarmData = alarm_info.pAlarmData.decode('utf-8', errors='ignore')
            data_type = "JSON" if alarm_info.byDataType == 1 else "XML"
            logged_data = redact_card_numbers(alarmData) if doorbell._config.privacy_mode is True else alarmData
            logger.info(f"Isapi alarm ({data_type}) from {doorbell._config.name}: with Alarm Data: {logged_data}") 
            extra: list[str] = []
            try:
                parsed_json = json.loads(alarmData)
                event_name = parsed_json.get("eventType", "isapi_event")
                if parsed_json.get("channelID") is not None:
                    extra.append(f"channel {parsed_json['channelID']}")
                if parsed_json.get("eventState"):
                    extra.append(str(parsed_json["eventState"]))
                if parsed_json.get("eventDescription"):
                    extra.append(str(parsed_json["eventDescription"]))
            except Exception:
                event_name = "isapi_event"

            isapi_msg = f"ISAPI alarm: {event_name}" + (f" ({', '.join(extra)})" if extra else "")
            self.record_activity(doorbell, isapi_msg, level="info")
            trigger = DeviceTriggerMetadata(name=f"ISAPI {event_name}", type="isapi_alarm", subtype=event_name, payload={"data": alarmData})
            self.handle_device_trigger(doorbell, trigger, "isapi_alarm")
            
        else:
            # Handle empty data scenarios
            logger.warning(f"Isapi alarm received from {doorbell._config.name} but dwAlarmDataLen is 0")

    @override
    async def video_intercom_event(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_VIDEO_INTERCOM_EVENT,
            buffer_length,
            user_pointer: c_void_p):

        async def update_door_entities(door_id: str, control_source: str, control_source_decoded: str, unlock_name: str, card_user_id: int, user_name: Optional[str] = None):
            """
            Helper function to update the sensor and device trigger of a given door
            """
            privacy = doorbell._config.privacy_mode is True
            actor = (user_name or unlock_name) if privacy else control_source
            logger.info("Door {} unlocked by {} , updating sensor and device trigger", door_id+1, actor)
            entity_id = f'door_{door_id}'
            door_sensor = cast(Switch, self._sensors[doorbell].get(entity_id))
            door_lock = cast(Optional[Lock], self._sensors[doorbell].get(f'door_lock_{door_id}'))
            last_unlocked = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            attributes: dict[str, Any] = {
                'unlock_type': unlock_name,
                'card_user_id': card_user_id,
                'last_unlocked': last_unlocked,
            }
            if not privacy:
                attributes['control_source'] = control_source
                attributes['number'] = control_source_decoded
            if user_name:
                attributes['name'] = user_name
            door_sensor.set_attributes(attributes)
            door_sensor.on()
            if door_lock is not None:
                self._cancel_door_relock_timer(doorbell, door_id)
                door_lock.set_attributes(attributes)
                door_lock.unlocked()
            logger.debug("Doorbell updating sensor {}", door_sensor)
            unlock_msg = f"Door {door_id + 1} unlocked via {unlock_name}"
            if user_name:
                unlock_msg += f" by {user_name}"
            if not privacy:
                detail = control_source_decoded or control_source
                if detail:
                    unlock_msg += f" ({detail})"
            self.record_activity(doorbell, unlock_msg, level="info", details=attributes)
            trigger = DeviceTriggerMetadata(name=f"Door unlocked", type="door open", subtype=f"door {door_id}", payload=attributes)
            self.handle_device_trigger(doorbell, trigger, "video_intercom_event")

            # Wait some seconds, then turn off the switch/lock entity (since the door relay in the doorbell is momentary)
            await asyncio.sleep(2)
            door_sensor.off()
            if door_lock is not None:
                door_lock.locked()
            
        # Extract the type of event as a Python enum
        try:
            event_type = VideoInterComEventType(alarm_info.byEventType)
        except ValueError:
            logger.warning("Received unknown Event type: {}", alarm_info.byEventType)
            return
        
        picture = getattr(alarm_info, 'picture', None)
        if isinstance(picture, bytes) and doorbell._config.event_snapshot is True:
            logger.debug("Event picture of {} bytes received for event {} on {}", len(picture), event_type.name.lower(), doorbell._config.name)
            self._publish_event_picture(doorbell, picture)

        match event_type:
            case VideoInterComEventType.UNLOCK_LOG:
                door_id = alarm_info.uEventInfo.struUnlockRecord.wLockID
                control_source = alarm_info.uEventInfo.struUnlockRecord.controlSource()
                control_source_decoded = alarm_info.uEventInfo.struUnlockRecord.controlSource_decoded()
                unlock_type = alarm_info.uEventInfo.struUnlockRecord.byUnlockType
                card_user_id = alarm_info.uEventInfo.struUnlockRecord.dwCardUserID

                try:
                    unlock_name = UnlockType(unlock_type).name
                    logger.debug("Unlock Method: {}", unlock_name)
                except ValueError:
                    logger.warning("Received unknown unlock type: {}", unlock_type)
                    unlock_name = "Unknown"

                # The control source holds the card number for card unlocks, and also for face unlocks of
                # users who have a card. For other face unlocks it holds the employee number.
                employee_no = None
                if unlock_name in (UnlockType.FACE.name, UnlockType.CARD.name) and control_source_decoded:
                    employee_no = doorbell.get_card_employee_no(control_source_decoded)
                    if not employee_no and unlock_name == UnlockType.FACE.name:
                        employee_no = control_source_decoded
                user_name = doorbell.get_user_name(employee_no) if employee_no else None

                # card_number = alarm_info.uEventInfo.struAuthInfo.cardNo()
                # Name of the entity inside the dict array containing all the sensors
                entity_id = f'door_{door_id}'
                # Extract the sensor entity from the dict and cast to know type
                door_sensor = cast(Switch, self._sensors[doorbell].get(entity_id))
                # If the SDK returns a lock ID that is not starting from 0, 
                # we don't know what switch to update in HA -> trigger both of them
                # Make sure the switch is back in "OFF" position in case it was trigger by the switch
                if not door_sensor:
                    logger.warning("Received unknown lockID: {}", door_id)
                    # logger.debug("Changing switches back to OFF position")
                    num_doors = doorbell.get_num_outputs()
                    for door_id in range(num_doors):
                        await update_door_entities(door_id, control_source, control_source_decoded, unlock_name, card_user_id, user_name)
                    return
                await update_door_entities(door_id, control_source, control_source_decoded, unlock_name, card_user_id, user_name)

            case VideoInterComEventType.ILLEGAL_CARD_SWIPING_EVENT:
                control_source = alarm_info.uEventInfo.struUnlockRecord.controlSource()
                privacy = doorbell._config.privacy_mode is True
                attributes = {} if privacy else {
                    'control_source': control_source,
                }
                self.record_activity(
                    doorbell,
                    "Illegal card swiped" if (privacy or not control_source) else f"Illegal card swiped (source: {control_source})",
                    level="warning",
                    details=attributes or None,
                )
                trigger = DeviceTriggerMetadata(name='illegal_card_swiping_event', type='event', subtype='illegal card_swiping event', payload=attributes)
                self.handle_device_trigger(doorbell, trigger, "video_intercom_event")

            case VideoInterComEventType.MAGNETIC_DOOR_STATUS:
                door_id = alarm_info.uEventInfo.struUnlockRecord.wLockID
                logger.info("Magnetic door event detected on door {}", door_id + 1)
                attributes = {
                    'door_id': door_id + 1,
                }
                self.record_activity(doorbell, f"Magnetic door status changed on Door {door_id + 1}", level="info", details=attributes)
                trigger = DeviceTriggerMetadata(name='magnetic door status', type='event', subtype='magnetic_door_status', payload=attributes)
                self.handle_device_trigger(doorbell, trigger, "video_intercom_event")

            case _:
                """Generic event: create the device trigger entity according to the information inside the DEVICE_TRIGGERS_DEFINITIONS dict"""
                
                logger.info("Video intercom event {} detected on {}", event_type.name.lower(), doorbell._config.name)
                meta = DEVICE_TRIGGERS_DEFINITIONS_EVENT[event_type]
                self.record_activity(doorbell, f"Video intercom event: {meta.get('subtype') or event_type.name.replace('_', ' ').lower()}", level="info")
                self.handle_device_trigger(doorbell, meta, "video_intercom_event")

    def _publish_event_picture(self, doorbell: Doorbell, picture: bytes):
        """Show the picture the device took for the event in the Latest Snapshot image entity"""
        from mqtt_input import get_mqtt_input
        mqtt_input = get_mqtt_input()
        if mqtt_input and doorbell in mqtt_input._sensors:
            logger.debug("Publishing {} byte event picture for {}", len(picture), doorbell._config.name)
            mqtt_input.publish_image(doorbell, picture)

    @override
    async def video_intercom_alarm(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info: NET_DVR_VIDEO_INTERCOM_ALARM,
            buffer_length,
            user_pointer: c_void_p):
        
        # if not doorbell._type is DeviceType.INDOOR:
        call_sensor = cast(Sensor, self._sensors[doorbell]['call'])

        # Extract the type of alarm as a Python enum
        try:
            alarm_type = VideoInterComAlarmType(alarm_info.byAlarmType)
        except ValueError:
            logger.warning("Received unknown alarm type: {}", alarm_info.byAlarmType)
            return
        
        match alarm_type:
            case VideoInterComAlarmType.DOORBELL_RINGING:
                try:
                    raw_bytes = bytes(alarm_info.byDevNumber)
                    dev_number = raw_bytes.split(b'\x00')[0].decode('utf-8')
                except (UnicodeDecodeError, AttributeError, ValueError) as e:
                    dev_number = "unknown_device"
                    logger.error(f"Error decoding device numbers: {e}")
                logger.info("Doorbell ringing, button press from button: {}, updating sensor", dev_number)
                logger.debug("Doorbell updating sensor {}", call_sensor)
                attributes = {
                    'device_number': dev_number,   
                }
                call_sensor.set_attributes(attributes)
                ring_msg = f"Doorbell ringing (device {dev_number})" if dev_number and dev_number != "unknown_device" else "Doorbell ringing"
                self.record_activity(doorbell, ring_msg, level="info", details=attributes)
                state_version = self._set_call_state(doorbell, 'ringing')

                # After 60 seconds, put the sensor back to idle
                await asyncio.sleep(60)
                # Do not let this old timer reset a later call or onCall state.
                if (self._call_state_versions.get(doorbell) == state_version
                        and self._call_states.get(doorbell) in ('ring', 'ringing')):
                    logger.info("Updating doorbell sensor back to 'idle' after 60 seconds")
                    self._set_call_state(doorbell, 'idle')
            case VideoInterComAlarmType.DISMISS_INCOMING_CALL:
                logger.info("Call dismissed, updating sensor")
                logger.debug("Doorbell updating sensor {}", call_sensor)
                self.record_activity(doorbell, "Incoming call dismissed", level="info")
                self._set_call_state(doorbell, 'dismissed')
                # Put sensor back to idle
                self._set_call_state(doorbell, 'idle')
            case VideoInterComAlarmType.ZONE_ALARM:
                #zone_name = str(alarm_info.uAlarmInfo.struZoneAlarm.byZoneName,'UTF-8')
                zone_type_id = alarm_info.uAlarmInfo.struZoneAlarm.byZoneType
                zone_number = alarm_info.uAlarmInfo.struZoneAlarm.dwZonendex
                match zone_type_id:
                    case 0:
                        zone_type= "Panic button"
                    case 1:
                        zone_type= "Door magnetic"
                    case 2:
                        zone_type= "Smoke detector"
                    case 3:
                        zone_type= "Active infrared"
                    case 4:
                        zone_type= "Passive infrared"
                    case 11:
                        zone_type= "Gas detector"
                    case 21:
                        zone_type= "Doorbell"                                                                                                 
                    case _:
                        zone_type= f"Unknown type {zone_type_id}"
                
                logger.info("Zone alarm detected on doorbell {}, zone type: {}, zone number: {} ", doorbell._config.name, zone_type, (zone_number+1))
                self.record_activity(doorbell, f"Zone {zone_number + 1} alarm ({zone_type})", level="warning", details={"zone_number": zone_number + 1, "zone_type": zone_type})
                trigger = DeviceTriggerMetadata(name=f"Zone {zone_number+1}", type="alarm", subtype=f"alarm_{zone_number+1}")
                self.handle_device_trigger(doorbell, trigger, "video_intercom_alarm")
            case VideoInterComAlarmType.DOOR_NOT_OPEN | VideoInterComAlarmType.DOOR_NOT_CLOSED:
                # Get information about the door that caused this alarm
                door_id = alarm_info.wLockID
                logger.info("Alarm {} detected on door {}", alarm_info.uAlarmInfo, door_id)
                
                # Create the key to extract the entity from the `sensors` dict, depending on the alarm type
                # use `subtype` to display doors starting from index 1 in the UI
                if alarm_info.byAlarmType == VIDEO_INTERCOM_ALARM_ALARMTYPE_DOOR_NOT_OPEN:
                    trigger = DeviceTriggerMetadata(name=f"door_not_open_{door_id}", type="not open", subtype=f"Door {door_id+1}")
                    self.record_activity(doorbell, f"Door {door_id + 1} alarm: not open", level="warning")
                else:
                    trigger = DeviceTriggerMetadata(name=f"door_not_closed_{door_id}", type="not closed", subtype=f"Door {door_id+1}")
                    self.record_activity(doorbell, f"Door {door_id + 1} alarm: not closed", level="warning")

                self.handle_device_trigger(doorbell, trigger, "video_intercom_alarm")
                
            case VideoInterComAlarmType.DOOR_OPEN_BY_EXTERNAL_FORCE:
                # Get information about the door that caused this alarm
                door_id = alarm_info.wLockID
                logger.info("External force detected on door {}", door_id + 1)
                attributes = {
                    'door_id': door_id + 1,
                }
                self.record_activity(doorbell, f"Door {door_id + 1} opened by external force", level="warning", details=attributes)
                trigger = DeviceTriggerMetadata(name='door open by external force', type='event', subtype='door_open_by_external_force', payload=attributes)
                self.handle_device_trigger(doorbell, trigger, "video_intercom_alarm")

            case _:
                """Generic alarm: create the device trigger entity according to the information inside the DEVICE_TRIGGERS_DEFINITIONS dict"""
                
                logger.info("Video intercom alarm {} detected on {}", alarm_type.name.lower(), doorbell._config.name)
                meta = DEVICE_TRIGGERS_DEFINITIONS[alarm_type]
                kind = meta.get("type", "")
                sub = meta.get("subtype", "")
                alarm_msg = f"{kind.capitalize()}: {sub}" if (kind and sub and kind.lower() not in sub.lower()) else f"Video intercom alarm: {sub or kind or alarm_type.name.replace('_', ' ').lower()}"
                self.record_activity(doorbell, alarm_msg, level="warning")
                self.handle_device_trigger(doorbell, meta, "video_intercom_alarm")

    @override
    async def unhandled_event(
            self,
            doorbell: Doorbell,
            command: int,
            device: NET_DVR_ALARMER,
            alarm_info_pointer,
            buffer_length,
            user_pointer: c_void_p):
        logger.warning("Unknown event from {}", doorbell._config.name)

    def handle_device_trigger(self, doorbell: Doorbell, trigger: DeviceTriggerMetadata, category: Optional[str] = None):
        """
        Generate a device trigger event, and fire it on the event entity of its category too.
        Create the device trigger entity if it doesn't exist, and save it as part of the `sensors` dict
        """
        # Get the device trigger from the `sensors` dict, if it exists
        device_trigger = self._sensors[doorbell].get(trigger['name'])
        # If it doesn't exist, create it
        if not device_trigger:
            device_info = extract_device_info(doorbell)

            # This is the first time we encounter this alarm, first create the Python entity
            device_trigger_info = DeviceTriggerInfo(name=trigger['name'], 
                                                    device=device_info,
                                                    type=trigger['type'], 
                                                    subtype=trigger["subtype"],
                                                    unique_id=f"{device_info.identifiers}-{trigger['name']}")
            settings = Settings(mqtt=get_mqtt_settings(self._mqtt_config, doorbell), entity=device_trigger_info)
            device_trigger = DeviceTrigger(settings)
            # Save the entity in the dict for future reference
            self._sensors[doorbell][trigger["name"]] = device_trigger

        # Cast to know type DeviceTrigger
        device_trigger = cast(DeviceTrigger, device_trigger)
        # Trigger the event
        logger.info("Invoking device trigger automation{}", trigger)
        
        # Serialize the payload, if provided as part of the trigger
        json_payload = json.dumps(trigger['payload']) if trigger.get('payload') else None
        device_trigger.trigger(json_payload)

        if category:
            self._fire_event(doorbell, category, trigger['name'], {'type': trigger['type'], 'subtype': trigger['subtype'], **(trigger.get('payload') or {})})

    def _fire_event(self, doorbell: Doorbell, category: str, event_type: str, attributes: Optional[dict[str, Any]] = None):
        """Fire an event of the event entity of the given category"""
        logger.info("Firing event {} on the {} event entity of {}", event_type, category, doorbell._config.name)
        cast(Event, self._sensors[doorbell][f'event_{category}']).fire(event_type, attributes)

def get_mqtt_handler():
    """Get the current MQTTHandler instance"""
    global _current_mqtt_handler
    return _current_mqtt_handler
