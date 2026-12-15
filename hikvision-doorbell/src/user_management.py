"""Manage the users (employee, badges and time access) and door passwords of an outdoor station from Home Assistant.

The entities are grouped on linked child devices and prefixed with `Users -` or `Passwords -`.
"""
import datetime
import json
import threading
import xml.etree.ElementTree as ET
from typing import Any, Callable, Optional

from ha_mqtt_discoverable import DeviceInfo, EntityInfo, Settings, Subscriber
from ha_mqtt_discoverable.sensors import (Button, ButtonInfo, Select, SelectInfo, Sensor, SensorInfo, Switch, SwitchInfo,
                                          Text, TextInfo)
from ha_mqtt_discoverable.utils import clean_string
from loguru import logger
from paho.mqtt.client import MQTT_ERR_SUCCESS, MQTTMessage

from doorbell import Doorbell, sanitize_doorbell_name
from mqtt import _register_reconnect_handler, get_mqtt_settings
from errors import DeviceError

URL_PASSWORD_STATUS = "/ISAPI/VideoIntercom/PrivilegePasswordStatus"
URL_PASSWORD_CAPABILITIES = "/ISAPI/VideoIntercom/PrivilegePasswordCfg/capabilities?format=json"
URL_PASSWORD_CONFIG = "/ISAPI/VideoIntercom/PrivilegePasswordCfg?format=json"
URL_CAPABILITIES = "/ISAPI/AccessControl/UserInfo/capabilities?format=json"
URL_USER_SEARCH = "/ISAPI/AccessControl/UserInfo/Search?format=json"
URL_USER_SETUP = "/ISAPI/AccessControl/UserInfo/SetUp?format=json"
URL_USER_DELETE = "/ISAPI/AccessControl/UserInfo/Delete?format=json"
URL_CARD_SEARCH = "/ISAPI/AccessControl/CardInfo/Search?format=json"
URL_CARD_RECORD = "/ISAPI/AccessControl/CardInfo/Record?format=json"
URL_CARD_DELETE = "/ISAPI/AccessControl/CardInfo/Delete?format=json"
LOCK_LABELS = {"1": "Lock 1", "0": "Lock 2"}
USER_LOCK_LABELS = {"1": "Lock 1", "2": "Lock 2"}
PASSWORD_TYPE_IDS = {f"public{number}": number + 5 for number in range(1, 17)}
PASSWORD_TYPE_LABELS = {f"public{number}": f"Public {number}" for number in range(1, 17)}
SELECT_PASSWORD_SLOT = "Select password slot"

NEW_USER = "New user"
"""Option of the `User` select to fill the form with a new user"""
PAGE_SIZE = 10
MAX_PAGES = 200
PASSWORD_MASK = "********"
"""The password is only kept in memory and never published, this is what the text entity shows"""
READ_ONLY_USER_FIELDS = ("numOfFace", "numOfFP", "numOfCard", "dynamicCode")
"""Returned by the device in the search, but they are not settings"""
NO_LIMIT_BEGIN = "2000-01-01T00:00:00"
NO_LIMIT_END = "2037-12-31T23:59:59"
TIME_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d")


class DateTimeInfo(EntityInfo):
    """Information about an MQTT datetime entity, not supported by the version of the library in use"""

    component: str = "datetime"
    retain: bool | None = None


class DateTime(Subscriber[DateTimeInfo]):
    """Implements an MQTT datetime entity:
    https://www.home-assistant.io/integrations/datetime.mqtt/
    """

    def set_datetime(self, iso_datetime: Optional[str]) -> None:
        """Update the datetime displayed by this entity (ISO 8601 with timezone, or None to clear)"""
        self._update_state(iso_datetime if iso_datetime else "None")


class UserManagementError(Exception):
    """An error to show in the `Last result` sensor"""


def parse_time(text: str) -> Optional[str]:
    """Convert an ISO 8601 datetime from Home Assistant (including UTC/offset) or plain local text
    (`2030-12-31 23:59`, `2030-12-31`) to the local format of the device (`YYYY-MM-DDTHH:MM:SS`)"""
    text = text.strip()
    if not text or text.lower() == "none":
        return None
    # Try ISO 8601 first (Home Assistant MQTT datetime sends UTC ISO 8601, e.g. 2030-12-31T22:59:00+00:00 or ...Z)
    iso_candidate = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        pass
    for time_format in TIME_FORMATS:
        try:
            return datetime.datetime.strptime(text, time_format).strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
    raise UserManagementError(f"Invalid date '{text}', use YYYY-MM-DD HH:MM")


def format_time(device_time: Optional[str]) -> str:
    """Convert the time of the device to readable local text. The device may return garbage like
    `NaN-aN-aNTaN:aN:aN` or `2023-06-21T 00:00:00` when no date is set, they are shown as empty"""
    try:
        return datetime.datetime.strptime((device_time or "").replace(" ", ""), "%Y-%m-%dT%H:%M:%S").strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ""


def to_ha_datetime(device_time: Optional[str]) -> Optional[str]:
    """Convert a device local time (`YYYY-MM-DDTHH:MM:SS`) to timezone-aware ISO 8601 for HA MQTT datetime"""
    cleaned = (device_time or "").replace(" ", "")
    if not cleaned:
        return None
    try:
        dt = datetime.datetime.strptime(cleaned, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    return dt.astimezone().isoformat()


class UserManager:
    """The user and door-password management entities of a doorbell. Create it for outdoor stations only"""

    TEXT_FIELDS = {
        # key: (name, icon)
        "name": ("Name", "mdi:account"),
        "card_no": ("Badge numbers (comma-separated)", "mdi:card-account-details"),
    }
    DATETIME_FIELDS = {
        # key: (name, icon)
        "valid_from": ("Valid from (when not always valid)", "mdi:calendar-start"),
        "valid_until": ("Valid until (when not always valid)", "mdi:calendar-end"),
    }
    FIELDS = {**TEXT_FIELDS, **DATETIME_FIELDS}

    def __init__(self, doorbell: Doorbell, device: DeviceInfo, config,
                 *, users_supported: bool = True, passwords_supported: bool = True) -> None:
        self._doorbell = doorbell
        self._lock = threading.Lock()
        self._users_supported = users_supported
        self._passwords_supported = passwords_supported
        self._form: dict[str, str] = {"employee_no": "", **{key: "" for key in self.FIELDS}}
        self._users: dict[str, dict[str, Any]] = {}
        """Users of the device by employee number, as of the last refresh"""
        self._cards: dict[str, list[str]] = {}
        """Badge numbers of each employee number, as of the last refresh"""
        name = doorbell._config.name
        prefix = f"{sanitize_doorbell_name(name)}_users"
        self._device = device
        parent_identifier = device.identifiers[0] if isinstance(device.identifiers, list) else device.identifiers
        self._user_device = DeviceInfo(
            name=f"{name} Users",
            identifiers=f"{parent_identifier}_users",
            manufacturer=device.manufacturer,
            model="User Management",
            sw_version=device.sw_version,
            via_device=parent_identifier,
        )
        self._password_device = DeviceInfo(
            name=f"{name} Passwords",
            identifiers=f"{parent_identifier}_passwords",
            manufacturer=device.manufacturer,
            model="Door Password Management",
            sw_version=device.sw_version,
            via_device=parent_identifier,
        )
        self._mqtt_settings = get_mqtt_settings(config, doorbell)
        self._prefix = prefix
        self._remove_legacy_entities(device)

        self._texts: dict[str, Text] = {}
        self._datetimes: dict[str, DateTime] = {}
        self._result_sensor: Optional[Sensor] = None
        self._password_result_sensor: Optional[Sensor] = None

        if self._users_supported:
            self._setup_user_entities(prefix)
        if self._passwords_supported:
            self._setup_password_entities(prefix)

        if self._users_supported:
            threading.Thread(target=self._run(self._refresh_users, self._result_sensor), daemon=True).start()
        if self._passwords_supported:
            threading.Thread(target=self._run(self._refresh_password_status, self._password_result_sensor), daemon=True).start()

    def _setup_user_entities(self, prefix: str) -> None:
        for key, (field_name, icon) in self.TEXT_FIELDS.items():
            info = TextInfo(name=f"Users - {field_name}", unique_id=f"{prefix}_{key}", device=self._user_device, icon=icon,
                            default_entity_id=f"{prefix}_{key}")
            self._texts[key] = self._register(Text(self._settings(info), self._text_callback(key)))

        for key, (field_name, icon) in self.DATETIME_FIELDS.items():
            info = DateTimeInfo(name=f"Users - {field_name}", unique_id=f"{prefix}_{key}", device=self._user_device, icon=icon,
                                default_entity_id=f"{prefix}_{key}")
            self._datetimes[key] = self._register(DateTime(self._settings(info), self._datetime_callback(key)))

        select_info = SelectInfo(name="Users - Select user", unique_id=f"{prefix}_user", device=self._user_device, icon="mdi:account-search",
                                 default_entity_id=f"{prefix}_user", options=[NEW_USER])
        self._select = self._register(Select(self._settings(select_info), self._select_callback))

        self._always_valid = True
        validity_info = SwitchInfo(name="Users - Always valid", unique_id=f"{prefix}_always_valid",
                                   device=self._user_device, icon="mdi:calendar-check",
                                   default_entity_id=f"{prefix}_always_valid")
        self._always_valid_switch = self._register(
            Switch(self._settings(validity_info), self._always_valid_callback))

        self._user_locks = {"1": True, "2": False}
        for door_id, label in USER_LOCK_LABELS.items():
            lock_info = SwitchInfo(name=f"Users - {label}", unique_id=f"{prefix}_lock_{door_id}",
                                   device=self._user_device, icon="mdi:lock",
                                   default_entity_id=f"{prefix}_lock_{door_id}")
            setattr(self, f"_user_lock_{door_id}", self._register(
                Switch(self._settings(lock_info), self._user_lock_callback(door_id))))

        users_info = SensorInfo(name="Users - Count", unique_id=f"{prefix}_count", device=self._user_device, icon="mdi:account-group",
                                default_entity_id=f"{prefix}_count")
        self._users_sensor = self._register(Sensor(self._settings(users_info)))
        result_info = SensorInfo(name="Users - Last result", unique_id=f"{prefix}_last_result", device=self._user_device,
                                 icon="mdi:information-outline", default_entity_id=f"{prefix}_last_result")
        self._result_sensor = self._register(Sensor(self._settings(result_info)))

        self._button(f"{prefix}_save", "Users - Save user", "mdi:content-save",
                     self._run(self._save, self._result_sensor), self._user_device)
        self._button(f"{prefix}_delete", "Users - Delete user", "mdi:account-remove",
                     self._run(self._delete, self._result_sensor), self._user_device)
        self._button(f"{prefix}_refresh", "Users - Refresh users", "mdi:refresh",
                     self._run(self._refresh_users, self._result_sensor), self._user_device)

        self._clear_form()
        self._select.select_option(NEW_USER)
        self._result_sensor.set_state("Ready")

    def _setup_password_entities(self, prefix: str) -> None:
        passwords_info = SensorInfo(name="Passwords - Door password status", unique_id=f"{prefix}_door_passwords", device=self._password_device,
                                    icon="mdi:form-textbox-password", default_entity_id=f"{prefix}_door_passwords")
        self._passwords_sensor = self._register(Sensor(self._settings(passwords_info)))
        password_result_info = SensorInfo(name="Passwords - Last result", unique_id=f"{prefix}_passwords_last_result",
                                          device=self._password_device, icon="mdi:information-outline",
                                          default_entity_id=f"{prefix}_passwords_last_result")
        self._password_result_sensor = self._register(Sensor(self._settings(password_result_info)))

        self._password_type = ""
        self._password_options: dict[str, str] = {}
        self._password_slots: dict[str, dict[str, Any]] = {}
        self._password_configured: dict[str, bool] = {}
        self._password_form = {"new_password": "", "remarks": ""}
        self._password_locks = {"1": False, "0": False}
        password_select_info = SelectInfo(name="Passwords - Select door password", unique_id=f"{prefix}_password_slot",
                                          device=self._password_device, icon="mdi:form-textbox-password",
                                          default_entity_id=f"{prefix}_password_slot", options=[SELECT_PASSWORD_SLOT])
        self._password_select = self._register(
            Select(self._settings(password_select_info), self._password_select_callback))
        password_info = TextInfo(name="Passwords - New door password", unique_id=f"{prefix}_new_door_password",
                                 device=self._password_device, icon="mdi:form-textbox-password",
                                 default_entity_id=f"{prefix}_new_door_password", mode="password")
        self._password_text = self._register(
            Text(self._settings(password_info), self._password_text_callback))
        remarks_info = TextInfo(name="Passwords - Remarks", unique_id=f"{prefix}_password_remarks",
                                device=self._password_device, icon="mdi:note-text",
                                default_entity_id=f"{prefix}_password_remarks")
        self._password_remarks = self._register(
            Text(self._settings(remarks_info), self._password_remarks_callback))
        for lock_id, label in (("1", "Lock 1"), ("0", "Lock 2")):
            lock_info = SwitchInfo(name=f"Passwords - {label}", unique_id=f"{prefix}_password_lock_{lock_id}",
                                   device=self._password_device, icon="mdi:lock",
                                   default_entity_id=f"{prefix}_password_lock_{lock_id}")
            self._password_locks[lock_id] = False
            setattr(self, f"_password_lock_{lock_id}", self._register(
                Switch(self._settings(lock_info), self._password_lock_callback(lock_id))))
        self._clear_password_form()
        self._password_select.select_option(SELECT_PASSWORD_SLOT)
        self._button(f"{prefix}_refresh_passwords", "Passwords - Refresh door password status", "mdi:refresh",
                     self._run(self._refresh_password_status, self._password_result_sensor), self._password_device)
        self._button(f"{prefix}_save_door_password", "Passwords - Save door password", "mdi:content-save",
                     self._run(self._save_password_slot, self._password_result_sensor), self._password_device)
        self._button(f"{prefix}_delete_door_password", "Passwords - Delete door password", "mdi:delete",
                     self._run(self._delete_password_slot, self._password_result_sensor), self._password_device)
        self._password_result_sensor.set_state("Ready")

    @staticmethod
    def is_users_supported(doorbell: Doorbell) -> bool:
        """Whether the device supports access-control user management"""
        try:
            response = doorbell._call_isapi("GET", URL_CAPABILITIES)
            data = json.loads(response) if response and response.strip() else {}
        except (DeviceError, ValueError) as err:
            logger.info("User management is not available on {}: {}", doorbell._config.name, err)
            return False
        supported = bool(data) and data.get("statusCode", 1) == 1
        if not supported:
            logger.info("User management is not supported on {}", doorbell._config.name)
        return supported

    @staticmethod
    def is_passwords_supported(doorbell: Doorbell) -> bool:
        """Whether the device supports door privilege-password management"""
        try:
            response = doorbell._call_isapi("GET", URL_PASSWORD_STATUS)
            root = ET.fromstring(response) if response and response.strip() else None
        except (DeviceError, ET.ParseError) as err:
            logger.info("Door password management is not available on {}: {}", doorbell._config.name, err)
            return False
        if root is None:
            logger.info("Door password management is not supported on {}", doorbell._config.name)
            return False
        supported = any(
            element.tag.split("}")[-1].endswith("Configured")
            and element.tag.split("}")[-1][:-len("Configured")] in PASSWORD_TYPE_IDS
            and bool(element.text)
            for element in root
        )
        if not supported:
            logger.info("Door password management is not supported on {}", doorbell._config.name)
        return supported

    @staticmethod
    def is_supported(doorbell: Doorbell) -> bool:
        """Whether the device supports user or door-password management"""
        return UserManager.is_users_supported(doorbell) or UserManager.is_passwords_supported(doorbell)

    ##################
    # Entities

    def _settings(self, info) -> Settings:
        # Home Assistant rejects `entity_category: config` on sensor entities; sensors must use `diagnostic`
        category = "diagnostic" if isinstance(info, SensorInfo) else "config"
        info = info.model_copy(update={"entity_category": category})
        return Settings(mqtt=self._mqtt_settings, entity=info, manual_availability=True)

    def _register(self, entity):
        # The availability is the one of the doorbell, not the one of this device
        entity.doorbell_name = self._doorbell._config.name
        entity.set_availability(True)
        _register_reconnect_handler(entity)
        return entity

    def _button(self, unique_id: str, name: str, icon: str, action: Callable[[], None],
                device: Optional[DeviceInfo] = None) -> None:
        info = ButtonInfo(name=name, unique_id=unique_id, device=device or self._user_device, icon=icon,
                          default_entity_id=unique_id)

        def callback(client, user_data, message: MQTTMessage) -> None:
            if message.retain or message.dup or message.payload != b"PRESS":
                logger.debug("Ignoring button '{}' message on {} (retain={}, dup={}, payload={!r})",
                             name, self._doorbell._config.name, message.retain, message.dup, message.payload)
                return
            logger.info("Button '{}' pressed on {}", name, self._doorbell._config.name)
            action()

        self._register(Button(self._settings(info), callback))

    def _remove_legacy_entities(self, device: DeviceInfo) -> None:
        client = self._mqtt_settings.client
        if client is None:
            logger.warning("Unable to remove obsolete user-management entities: MQTT client is unavailable")
            return
        obsolete = (
            ("text", device.name, "Users - Set user password"),
            ("text", self._user_device.name, "Users - Employee number"),
            ("event", self._user_device.name, "Users - Last action"),
            ("event", self._password_device.name, "Passwords - Last action"),
        )
        for component, device_name, entity_name in obsolete:
            entity_topic = f"{component}/{clean_string(device_name)}/{clean_string(entity_name)}"
            config_topic = f"{self._mqtt_settings.discovery_prefix}/{entity_topic}/config"
            result = client.publish(config_topic, "", retain=True)
            if result.rc != MQTT_ERR_SUCCESS:
                logger.warning("Unable to remove obsolete entity '{}' from MQTT discovery (MQTT result {})",
                               entity_name, result.rc)

    def _privacy_mode(self) -> bool:
        return getattr(self._doorbell._config, "privacy_mode", False) is True

    def _text_callback(self, key: str):
        def callback(client, user_data, message: MQTTMessage):
            value = message.payload.decode("utf-8").strip()
            if key == "card_no" and self._privacy_mode():
                logger.info("User field 'card_no' {} on {}", "updated" if value else "cleared", self._doorbell._config.name)
            else:
                logger.info("User field '{}' updated to '{}' on {}", key, value, self._doorbell._config.name)
            self._set_field(key, value)
        return callback

    def _datetime_callback(self, key: str):
        def callback(client, user_data, message: MQTTMessage):
            payload = message.payload.decode("utf-8").strip()
            logger.info("User datetime field '{}' updated to '{}' on {}", key, payload, self._doorbell._config.name)
            self._run(lambda: self._set_datetime_from_payload(key, payload), self._result_sensor)()
        return callback

    def _select_callback(self, client, user_data, message: MQTTMessage):
        option = message.payload.decode("utf-8")
        logger.info("Selected user '{}' on {}", option, self._doorbell._config.name)
        self._run(lambda: self._load(option), self._result_sensor)()

    def _always_valid_callback(self, client, user_data, message: MQTTMessage) -> None:
        payload = message.payload.decode("utf-8")
        logger.info("User 'Always valid' set to '{}' on {}", payload, self._doorbell._config.name)
        self._run(lambda: self._set_always_valid_from_payload(payload), self._result_sensor)()

    def _user_lock_callback(self, door_id: str):
        def callback(client, user_data, message: MQTTMessage) -> None:
            payload = message.payload.decode("utf-8")
            logger.info("User {} set to '{}' on {}", USER_LOCK_LABELS[door_id], payload, self._doorbell._config.name)
            self._run(lambda: self._set_user_lock_from_payload(door_id, payload), self._result_sensor)()
        return callback

    def _password_select_callback(self, client, user_data, message: MQTTMessage) -> None:
        option = message.payload.decode("utf-8")
        logger.info("Selected door password slot '{}' on {}", option, self._doorbell._config.name)
        self._run(lambda: self._load_password_slot(option), self._password_result_sensor)()

    def _password_text_callback(self, client, user_data, message: MQTTMessage) -> None:
        value = message.payload.decode("utf-8").strip()
        logger.info("Door password value {} on {}", "updated" if value else "cleared", self._doorbell._config.name)
        self._set_password_field("new_password", value)

    def _password_remarks_callback(self, client, user_data, message: MQTTMessage) -> None:
        value = message.payload.decode("utf-8").strip()
        logger.info("Door password remarks updated to '{}' on {}", value, self._doorbell._config.name)
        self._set_password_field("remarks", value)

    def _password_lock_callback(self, lock_id: str):
        def callback(client, user_data, message: MQTTMessage) -> None:
            payload = message.payload.decode("utf-8")
            logger.info("Door password {} set to '{}' on {}", LOCK_LABELS[lock_id], payload, self._doorbell._config.name)
            self._run(lambda: self._set_password_lock_from_payload(lock_id, payload), self._password_result_sensor)()
        return callback

    def _set_datetime_from_payload(self, key: str, payload: str) -> str:
        parsed = parse_time(payload)
        self._set_field(key, parsed or "")
        label = self.DATETIME_FIELDS[key][0].split(" (", 1)[0]
        return f"{label} set to {format_time(parsed)}" if parsed else f"{label} cleared"

    def _set_password_lock_from_payload(self, lock_id: str, payload: str) -> str:
        if payload not in ("ON", "OFF"):
            raise UserManagementError(f"Invalid lock value '{payload}'")
        enabled = payload == "ON"
        if enabled:
            # A door password can only be assigned to Lock 1 OR Lock 2, never both
            for other_id in self._password_locks:
                if other_id != lock_id and self._password_locks[other_id]:
                    self._password_locks[other_id] = False
                    getattr(self, f"_password_lock_{other_id}").off()
        self._password_locks[lock_id] = enabled
        switch = getattr(self, f"_password_lock_{lock_id}")
        (switch.on if enabled else switch.off)()
        return f"{LOCK_LABELS[lock_id]} {'enabled' if enabled else 'disabled'}"

    def _set_always_valid_from_payload(self, payload: str) -> str:
        if payload not in ("ON", "OFF"):
            raise UserManagementError(f"Invalid Always valid value '{payload}'")
        self._set_always_valid(payload == "ON")
        return "Always valid" if self._always_valid else "Date range enabled"

    def _set_always_valid(self, enabled: bool) -> None:
        self._always_valid = enabled
        (self._always_valid_switch.on if enabled else self._always_valid_switch.off)()

    def _set_user_lock_from_payload(self, door_id: str, payload: str) -> str:
        if payload not in ("ON", "OFF"):
            raise UserManagementError(f"Invalid lock value '{payload}'")
        enabled = payload == "ON"
        if enabled:
            # A user can only be assigned to Lock 1 OR Lock 2
            for other_id in self._user_locks:
                if other_id != door_id and self._user_locks[other_id]:
                    self._user_locks[other_id] = False
                    getattr(self, f"_user_lock_{other_id}").off()
        self._user_locks[door_id] = enabled
        switch = getattr(self, f"_user_lock_{door_id}")
        (switch.on if enabled else switch.off)()
        return f"{USER_LOCK_LABELS[door_id]} {'enabled' if enabled else 'disabled'}"

    def _set_user_lock(self, door_id: str) -> None:
        target = door_id if door_id in self._user_locks else "1"
        for lock_id in self._user_locks:
            enabled = lock_id == target
            self._user_locks[lock_id] = enabled
            switch = getattr(self, f"_user_lock_{lock_id}", None)
            if switch is not None:
                (switch.on if enabled else switch.off)()

    def _set_field(self, key: str, value: str) -> None:
        self._form[key] = value
        if key in self._datetimes:
            iso_value = to_ha_datetime(value)
            if not iso_value and value:
                try:
                    iso_value = to_ha_datetime(parse_time(value))
                except UserManagementError:
                    iso_value = None
            self._datetimes[key].set_datetime(iso_value)
        elif key in self._texts:
            self._texts[key].set_text(value[:255])

    def _clear_form(self) -> None:
        self._form["employee_no"] = ""
        for key in self.FIELDS:
            self._set_field(key, "")
        self._set_always_valid(True)
        self._set_user_lock("1")

    def _set_password_field(self, key: str, value: str) -> None:
        self._password_form[key] = value
        shown = PASSWORD_MASK if key == "new_password" and value else value
        entity = self._password_text if key == "new_password" else self._password_remarks
        entity.set_text(shown[:255])

    def _clear_password_form(self) -> None:
        self._set_password_field("new_password", "")
        self._set_password_field("remarks", "")
        for lock_id in self._password_locks:
            self._password_locks[lock_id] = False
            switch = getattr(self, f"_password_lock_{lock_id}", None)
            if switch is not None:
                switch.off()

    def _run(self, action: Callable[[], Any], result_sensor: Optional[Sensor] = None) -> Callable[[], None]:
        """Run an action, one at a time, and show its result. A failure must not stop the MQTT thread"""
        def run() -> None:
            sensor = result_sensor or self._result_sensor or self._password_result_sensor
            with self._lock:
                try:
                    result = action()
                    message = result or "OK"
                    logger.info("User management on {}: {}", self._doorbell._config.name, message)
                    self._set_result(message, sensor)
                except (DeviceError, UserManagementError, ValueError) as err:
                    logger.error("User management error on {}: {}", self._doorbell._config.name, err)
                    self._set_result(f"Error: {err}", sensor)
                except Exception as err:
                    logger.exception("Unexpected user management error on {}: {}", self._doorbell._config.name, err)
                    self._set_result(f"Error: {type(err).__name__}", sensor)
        return run

    def _set_result(self, text: str, sensor: Optional[Sensor] = None) -> None:
        target = sensor or self._result_sensor or self._password_result_sensor
        if target is not None:
            target.set_state(text[:255])

    ##################
    # ISAPI

    def _isapi(self, method: str, url: str, body: Optional[dict] = None) -> dict:
        response = self._doorbell._call_isapi(method, url, json.dumps(body) if body is not None else "")
        data = json.loads(response) if response.strip() else {}
        if data.get("statusCode", 1) != 1:
            raise UserManagementError(data.get("subStatusCode") or data.get("statusString") or "request refused")
        return data

    def _search(self, url: str, root: str, items: str, condition: dict[str, Any]) -> list[dict[str, Any]]:
        """Collect all the pages of a search"""
        found: list[dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            cond = {"searchID": "1", "searchResultPosition": len(found), "maxResults": PAGE_SIZE, **condition}
            result = self._isapi("POST", url, {f"{root}Cond": cond}).get(root, {})
            page = result.get(items) or []
            found += page
            if not page or result.get("responseStatusStrg") != "MORE":
                break
        return found

    def _search_cards(self, employee_no: Optional[str] = None) -> list[dict[str, Any]]:
        condition = {"EmployeeNoList": [{"employeeNo": employee_no}]} if employee_no else {}
        return self._search(URL_CARD_SEARCH, "CardInfoSearch", "CardInfo", condition)

    ##################
    # Actions

    def _refresh_users(self) -> str:
        users = self._search(URL_USER_SEARCH, "UserInfoSearch", "UserInfo", {})
        cards: dict[str, list[str]] = {}
        for card in self._search_cards():
            cards.setdefault(str(card.get("employeeNo")), []).append(str(card.get("cardNo")))
        self._users = {str(user["employeeNo"]): user for user in users if "employeeNo" in user}
        self._cards = cards

        options = [NEW_USER] + [self._label(user) for user in self._users.values()]
        self._select._entity.options = options
        self._select.write_config()
        self._select.select_option(self._label(self._users[self._form["employee_no"]]) if self._form["employee_no"] in self._users else NEW_USER)
        privacy = self._privacy_mode()
        self._users_sensor.set_state(len(self._users))
        user_entries = []
        for number, user in self._users.items():
            entry: dict[str, Any] = {
                "employee_no": number,
                "name": user.get("name"),
                "lock": USER_LOCK_LABELS.get(str(self._user_door_no(user)), f"Lock {self._user_door_no(user)}"),
                "always_valid": not bool((user.get("Valid") or {}).get("enable")),
                "valid_from": format_time((user.get("Valid") or {}).get("beginTime")) if (user.get("Valid") or {}).get("enable") else "",
                "valid_until": format_time((user.get("Valid") or {}).get("endTime")) if (user.get("Valid") or {}).get("enable") else "",
            }
            if privacy:
                entry["badge_count"] = len(self._cards.get(number, []))
            else:
                entry["badges"] = self._cards.get(number, [])
            user_entries.append(entry)
        self._users_sensor.set_attributes({"users": user_entries})
        return f"{len(self._users)} users"

    def _refresh_password_status(self) -> str:
        """Show which door password slots are configured; password values are not returned by the device"""
        try:
            root = ET.fromstring(self._doorbell._call_isapi("GET", URL_PASSWORD_STATUS))
        except (DeviceError, ET.ParseError) as err:
            logger.warning("Unable to read the door password status of {}: {}", self._doorbell._config.name, err)
            raise UserManagementError("Unable to read door password status") from err
        configured = {}
        for element in root:
            tag = element.tag.split("}")[-1]
            if tag.endswith("Configured") and element.text:
                name = tag[:-len("Configured")]
                if name in PASSWORD_TYPE_IDS:
                    configured[name] = element.text.strip().lower() == "true"
        if not configured:
            raise UserManagementError("The device returned no door password status")
        slots = {}
        for info in root.iter():
            if info.tag.split("}")[-1] != "passwordInfo":
                continue
            password_type = info.findtext("{*}passwordType")
            if not password_type:
                continue
            lock_list = info.find("{*}lockIDList")
            lock_ids = []
            if lock_list is not None:
                lock_values = [item.text.strip() for item in lock_list.iter()
                               if item is not lock_list and item.text and item.text.strip()]
                if not lock_values and lock_list.text and lock_list.text.strip():
                    lock_values = [lock_list.text.strip()]
                lock_ids = [lock_id.strip() for value in lock_values for lock_id in value.split(",") if lock_id.strip()]
            slots[password_type] = {
                "locks": [LOCK_LABELS.get(lock_id, f"Lock {lock_id}") for lock_id in lock_ids],
                "remarks": info.findtext("{*}passwordAlias") or info.findtext("{*}remarks") or "",
            }
        self._password_slots = slots
        self._password_configured = configured
        self._password_options = {
            PASSWORD_TYPE_LABELS[name]: name
            for name in PASSWORD_TYPE_IDS
            if name in configured
        }
        self._password_select._entity.options = [SELECT_PASSWORD_SLOT, *self._password_options]
        self._password_select.write_config()
        selected = next((label for label, name in self._password_options.items()
                         if name == self._password_type), SELECT_PASSWORD_SLOT)
        if selected == SELECT_PASSWORD_SLOT:
            self._password_type = ""
            self._clear_password_form()
        self._password_select.select_option(selected)
        configured_labels = [PASSWORD_TYPE_LABELS[name] for name, value in configured.items() if value]
        logger.info("Refreshed door passwords on {}: {} configured ({})",
                    self._doorbell._config.name, len(configured_labels),
                    ", ".join(configured_labels) if configured_labels else "none")
        self._passwords_sensor.set_state(len(configured_labels))
        self._passwords_sensor.set_attributes({"configured": [name for name, value in configured.items() if value],
                                               "not_configured": [name for name, value in configured.items() if not value],
                                               "slots": [
                                                   {"password_type": name, "configured": value,
                                                    **slots.get(name, {"locks": [], "remarks": ""})}
                                                   for name, value in configured.items()]})
        return f"{len(configured_labels)} door password slots configured"

    def _load_password_slot(self, option: str) -> str:
        self._clear_password_form()
        if option == SELECT_PASSWORD_SLOT:
            self._password_type = ""
            self._password_select.select_option(option)
            return "Select a door password slot"
        password_type = self._password_options.get(option)
        if password_type is None:
            raise UserManagementError(f"Unknown door password slot '{option}', refresh password status")
        self._password_type = password_type
        slot = self._password_slots.get(password_type, {})
        remarks = str(slot.get("remarks", ""))
        self._set_password_field("remarks", remarks)
        locks = slot.get("locks", [])
        self._set_password_lock_from_payload("1", "ON" if "Lock 1" in locks else "OFF")
        self._set_password_lock_from_payload("0", "ON" if "Lock 2" in locks else "OFF")
        self._password_select.select_option(option)
        status = "configured" if self._password_configured.get(password_type) else "not configured"
        logger.info("Loaded door password '{}' on {} ({}, locks: {}, remarks: '{}')",
                    option, self._doorbell._config.name, status, ", ".join(locks) if locks else "none", remarks)
        return f"Loaded {option}"

    def _next_password_type(self) -> str:
        """Return the first unconfigured public door password slot"""
        if not self._password_configured:
            return "public1"
        for name in PASSWORD_TYPE_IDS:
            if name in self._password_configured and not self._password_configured[name]:
                return name
        raise UserManagementError("All door password slots are already configured, select a slot to update")

    def _save_password_slot(self) -> str:
        password = self._password_form["new_password"]
        if not password:
            raise UserManagementError("Enter a new 4-6 digit door password")
        remarks = self._password_form["remarks"]
        lock_ids = [int(lock_id) for lock_id, enabled in self._password_locks.items() if enabled]
        if not lock_ids:
            raise UserManagementError("Select at least one lock")

        password_type = self._password_type
        if password_type not in PASSWORD_TYPE_IDS:
            password_type = self._next_password_type()
            self._password_type = password_type
            logger.info("Auto-assigned next door password slot '{}' on {}",
                        PASSWORD_TYPE_LABELS[password_type], self._doorbell._config.name)

        capabilities = self._isapi("GET", URL_PASSWORD_CAPABILITIES).get("PrivilegePasswordCfg", {})
        password_types = (capabilities.get("passwordType") or {}).get("@opt")
        password_range = capabilities.get("newPassword") or {}
        lock_range = capabilities.get("lockIDList") or {}
        alias_range = capabilities.get("passwordAlias") or {}
        if not isinstance(password_types, list):
            raise UserManagementError("The device returned no supported door password types")
        try:
            password_min, password_max = int(password_range["@min"]), int(password_range["@max"])
            lock_min, lock_max = int(lock_range["@min"]), int(lock_range["@max"])
            alias_min, alias_max = int(alias_range["@min"]), int(alias_range["@max"])
        except (KeyError, TypeError, ValueError) as err:
            raise UserManagementError("The device returned incomplete door password capabilities") from err
        if PASSWORD_TYPE_IDS[password_type] not in password_types:
            raise UserManagementError(f"The device does not support {PASSWORD_TYPE_LABELS[password_type]}")
        if not password.isdigit() or not password_min <= len(password) <= password_max:
            raise UserManagementError(f"Door password must be {password_min}-{password_max} digits")
        if not lock_min <= len(lock_ids) <= lock_max:
            raise UserManagementError(f"Select {lock_min}-{lock_max} locks")
        if not alias_min <= len(remarks) <= alias_max:
            raise UserManagementError(f"Remarks must be {alias_min}-{alias_max} characters")

        label = PASSWORD_TYPE_LABELS[password_type]
        new_locks = [LOCK_LABELS.get(str(lock_id), f"Lock {lock_id}") for lock_id in lock_ids]
        is_new_slot = not self._password_configured.get(password_type)
        changes: list[str] = []
        if is_new_slot:
            action_summary = f"Created door password '{label}' (locks: {', '.join(new_locks)}, remarks: '{remarks}')"
            logger.info("Creating door password '{}' on {} (locks: {}, remarks: '{}')",
                        label, self._doorbell._config.name, ", ".join(new_locks), remarks)
        else:
            existing_slot = self._password_slots.get(password_type, {})
            changes = ["password updated"]
            old_locks = existing_slot.get("locks", [])
            if new_locks != old_locks:
                changes.append(f"locks [{', '.join(old_locks) or 'none'}] -> [{', '.join(new_locks)}]")
            old_remarks = str(existing_slot.get("remarks", ""))
            if remarks != old_remarks:
                changes.append(f"remarks '{old_remarks}' -> '{remarks}'")
            action_summary = f"Updated door password '{label}': {', '.join(changes)}"
            logger.info("Updating door password '{}' on {}: {}", label, self._doorbell._config.name, ", ".join(changes))
        self._isapi("PUT", URL_PASSWORD_CONFIG, {
            "PrivilegePasswordCfg": {
                "passwordType": PASSWORD_TYPE_IDS[password_type],
                "newPassword": password,
                "lockIDList": lock_ids,
                "passwordAlias": remarks,
            },
        })
        self._set_password_field("new_password", "")
        self._refresh_password_status()
        if self._password_result_sensor is not None:
            attrs: dict[str, Any] = {
                "action": "password_created" if is_new_slot else "password_updated",
                "slot": label,
                "locks": new_locks,
                "remarks": remarks,
                "summary": action_summary,
                "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            if changes:
                attrs["changes"] = changes
            self._password_result_sensor.set_attributes(attrs)
        return f"Saved {label} door password"

    def _delete_password_slot(self) -> str:
        password_type = self._password_type
        if password_type not in PASSWORD_TYPE_IDS:
            raise UserManagementError("Select a door password slot to delete")
        label = PASSWORD_TYPE_LABELS[password_type]
        if not self._password_configured.get(password_type):
            raise UserManagementError(f"{label} is not configured")
        logger.info("Deleting door password '{}' on {}", label, self._doorbell._config.name)
        self._isapi("PUT", URL_PASSWORD_CONFIG, {
            "PrivilegePasswordCfg": {
                "passwordType": PASSWORD_TYPE_IDS[password_type],
                "newPassword": "",
                "lockIDList": [0, 0],
                "passwordAlias": "",
            },
        })
        self._password_type = ""
        self._clear_password_form()
        self._refresh_password_status()
        if self._password_result_sensor is not None:
            self._password_result_sensor.set_attributes({
                "action": "password_deleted",
                "slot": label,
                "summary": f"Deleted door password '{label}'",
                "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            })
        return f"Deleted {label} door password"

    @staticmethod
    def _label(user: dict[str, Any]) -> str:
        return f"{user.get('employeeNo')} - {user.get('name', '')}"

    @staticmethod
    def _user_door_no(user: dict[str, Any]) -> int:
        right_plan = user.get("RightPlan") or []
        if right_plan and isinstance(right_plan[0], dict) and right_plan[0].get("doorNo"):
            try:
                return int(right_plan[0]["doorNo"])
            except (TypeError, ValueError):
                pass
        return 1

    def _load(self, option: str) -> str:
        self._clear_form()
        if option == NEW_USER:
            self._select.select_option(NEW_USER)
            return "New user"
        employee_no = option.split(" - ", 1)[0]
        user = self._users.get(employee_no)
        if user is None:
            raise UserManagementError(f"Unknown user {employee_no}, refresh the users")
        valid = user.get("Valid") or {}
        limited = bool(valid.get("enable"))
        self._set_always_valid(not limited)
        self._set_user_lock(str(self._user_door_no(user)))
        self._set_field("employee_no", employee_no)
        self._set_field("name", str(user.get("name", "")))
        self._set_field("valid_from", format_time(valid.get("beginTime")) if limited else "")
        self._set_field("valid_until", format_time(valid.get("endTime")) if limited else "")
        self._set_field("card_no", ", ".join(self._cards.get(employee_no, [])))
        self._select.select_option(option)
        return f"Loaded {option}"

    def _next_employee_no(self) -> str:
        """Return the next unused numeric employee number (max existing + 1, or '1' if none)"""
        numeric = [int(number) for number in self._users if number.isdigit()]
        return str(max(numeric) + 1) if numeric else "1"

    def _save(self) -> str:
        form = self._form
        employee_no, name = form["employee_no"], form["name"]
        if not name:
            raise UserManagementError("Name is required")
        if not employee_no:
            employee_no = self._next_employee_no()
            logger.info("Auto-assigned next employee number '{}' on {}", employee_no, self._doorbell._config.name)
        if self._always_valid:
            begin, end = NO_LIMIT_BEGIN, NO_LIMIT_END
        else:
            begin, end = parse_time(form["valid_from"]), parse_time(form["valid_until"])
            if not begin or not end:
                raise UserManagementError("Start and end time are required unless Always valid is enabled")
            if begin >= end:
                raise UserManagementError("Valid from must be earlier than Valid until")
        selected_door = next((int(door_id) for door_id, enabled in self._user_locks.items() if enabled), None)
        if selected_door is None:
            raise UserManagementError("Select Lock 1 or Lock 2")
        lock_label = USER_LOCK_LABELS[str(selected_door)]

        card_nos = list(dict.fromkeys(card.strip() for card in form["card_no"].split(",") if card.strip()))

        existing_user = self._users.get(employee_no)
        existing_cards = self._cards.get(employee_no, [])
        cards_to_delete = [card for card in existing_cards if card not in card_nos]
        cards_to_add = [card for card in card_nos if card not in existing_cards]
        validity_text = "always valid" if self._always_valid else f"valid {format_time(begin)} to {format_time(end)}"

        privacy = self._privacy_mode()
        changes: list[str] = []
        if existing_user is None:
            badges_text = f"{len(card_nos)} badge(s)" if privacy else (", ".join(card_nos) if card_nos else "none")
            action_summary = f"Created user {employee_no} '{name}' ({lock_label}, {validity_text}, badges: {badges_text})"
            logger.info("Creating user {} '{}' on {} ({}, {}, badges: {})",
                        employee_no, name, self._doorbell._config.name, lock_label, validity_text, badges_text)
        else:
            old_name = str(existing_user.get("name", ""))
            if name != old_name:
                changes.append(f"name '{old_name}' -> '{name}'")
            old_door = self._user_door_no(existing_user)
            if selected_door != old_door:
                old_lock = USER_LOCK_LABELS.get(str(old_door), f"Lock {old_door}")
                changes.append(f"lock {old_lock} -> {lock_label}")
            old_valid = existing_user.get("Valid") or {}
            old_always = not bool(old_valid.get("enable"))
            old_validity = "always valid" if old_always else (
                f"valid {format_time(old_valid.get('beginTime'))} to {format_time(old_valid.get('endTime'))}")
            if validity_text != old_validity:
                changes.append(f"{old_validity} -> {validity_text}")
            if cards_to_add:
                changes.append(f"adding {len(cards_to_add)} badge(s)" if privacy else f"adding badges [{', '.join(cards_to_add)}]")
            if cards_to_delete:
                changes.append(f"removing {len(cards_to_delete)} badge(s)" if privacy else f"removing badges [{', '.join(cards_to_delete)}]")
            summary = ", ".join(changes) if changes else "no changes"
            action_summary = f"Updated user {employee_no} '{name}': {summary}"
            logger.info("Updating user {} '{}' on {}: {}", employee_no, name, self._doorbell._config.name, summary)

        # Start from the user of the device to keep what the form doesn't edit (room, call numbers...)
        user = {key: value for key, value in (existing_user or {"userType": "normal"}).items()
                if key not in READ_ONLY_USER_FIELDS}
        # Search returns 0 for unset room/floor numbers, which SetUp rejects as roomNoInvalid
        for field in ("roomNumber", "floorNumber"):
            if not user.get(field):
                user.pop(field, None)
        existing_plan = (existing_user or {}).get("RightPlan") or []
        plan_template = (existing_plan[0].get("planTemplateNo")
                         if existing_plan and isinstance(existing_plan[0], dict) and existing_plan[0].get("planTemplateNo")
                         else "1")
        user.update({"employeeNo": employee_no, "name": name,
                     "doorRight": str(selected_door),
                     "RightPlan": [{"doorNo": selected_door, "planTemplateNo": plan_template}],
                     "Valid": {"enable": not self._always_valid, "beginTime": begin,
                               "endTime": end, "timeType": "local"}})
        self._isapi("PUT", URL_USER_SETUP, {"UserInfo": user})

        if cards_to_delete:
            if privacy:
                logger.info("Removing {} badge(s) from user {} '{}' on {}",
                            len(cards_to_delete), employee_no, name, self._doorbell._config.name)
            else:
                logger.info("Removing badges {} from user {} '{}' on {}",
                            ", ".join(cards_to_delete), employee_no, name, self._doorbell._config.name)
            self._isapi("PUT", URL_CARD_DELETE, {"CardInfoDelCond": {"CardNoList": [{"cardNo": card} for card in cards_to_delete]}})
        for card in cards_to_add:
            if privacy:
                logger.info("Adding badge to user {} '{}' on {}", employee_no, name, self._doorbell._config.name)
            else:
                logger.info("Adding badge {} to user {} '{}' on {}", card, employee_no, name, self._doorbell._config.name)
            self._isapi("POST", URL_CARD_RECORD, {"CardInfo": {"employeeNo": employee_no, "cardNo": card, "cardType": "normalCard"}})

        self._refresh_users()
        self._load(self._label({"employeeNo": employee_no, "name": name}))
        if self._result_sensor is not None:
            attrs: dict[str, Any] = {
                "action": "user_created" if existing_user is None else "user_updated",
                "employee_no": employee_no,
                "name": name,
                "lock": lock_label,
                "validity": validity_text,
                "summary": action_summary,
                "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            if privacy:
                attrs["badge_count"] = len(card_nos)
            else:
                attrs["badges"] = card_nos
            if changes:
                attrs["changes"] = changes
            self._result_sensor.set_attributes(attrs)
        return f"Saved {employee_no} - {name}"

    def _delete(self) -> str:
        employee_no = self._form["employee_no"]
        if employee_no not in self._users:
            raise UserManagementError(f"Unknown user '{employee_no}', pick it in the User select")
        privacy = self._privacy_mode()
        user_name = str(self._users[employee_no].get("name", ""))
        existing_cards = self._cards.get(employee_no, [])
        badges_text = f"{len(existing_cards)} badge(s)" if privacy else (", ".join(existing_cards) if existing_cards else "none")
        logger.info("Deleting user {} '{}' (badges: {}) on {}",
                    employee_no, user_name, badges_text, self._doorbell._config.name)
        # Remove the badges too, they would stay on the device without a user
        cards = [{"cardNo": card} for card in existing_cards]
        if cards:
            self._isapi("PUT", URL_CARD_DELETE, {"CardInfoDelCond": {"CardNoList": cards}})
        self._isapi("PUT", URL_USER_DELETE, {"UserInfoDelCond": {"EmployeeNoList": [{"employeeNo": employee_no}]}})
        self._clear_form()
        self._refresh_users()
        if self._result_sensor is not None:
            delete_attrs: dict[str, Any] = {
                "action": "user_deleted",
                "employee_no": employee_no,
                "name": user_name,
                "summary": f"Deleted user {employee_no} '{user_name}' (badges: {badges_text})",
                "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            if privacy:
                delete_attrs["badge_count"] = len(existing_cards)
            else:
                delete_attrs["badges"] = existing_cards
            self._result_sensor.set_attributes(delete_attrs)
        return f"Deleted {employee_no} - {user_name}" if user_name else f"Deleted {employee_no}"
