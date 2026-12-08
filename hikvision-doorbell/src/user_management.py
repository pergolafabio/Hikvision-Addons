"""Manage the users (employee, badge, password and time access) of an outdoor station from Home Assistant.

All is done with entities, grouped in a separate device `<doorbell> Users`: fill the form (employee number, name,
badge number, validity period, password), then press a button. Pick a user in the `User` select to load it in the form.
"""
import datetime
import json
import threading
import xml.etree.ElementTree as ET
from typing import Any, Callable, Optional

from ha_mqtt_discoverable import DeviceInfo, Settings
from ha_mqtt_discoverable.sensors import (Button, ButtonInfo, Select, SelectInfo, Sensor, SensorInfo, Text, TextInfo)
from loguru import logger
from paho.mqtt.client import MQTTMessage

from doorbell import Doorbell, sanitize_doorbell_name
from mqtt import _register_reconnect_handler, get_mqtt_settings
from sdk.utils import SDKError

URL_PASSWORD_STATUS = "/ISAPI/VideoIntercom/PrivilegePasswordStatus"
URL_CAPABILITIES = "/ISAPI/AccessControl/UserInfo/capabilities?format=json"
URL_USER_SEARCH = "/ISAPI/AccessControl/UserInfo/Search?format=json"
URL_USER_SETUP = "/ISAPI/AccessControl/UserInfo/SetUp?format=json"
URL_USER_DELETE = "/ISAPI/AccessControl/UserInfo/Delete?format=json"
URL_CARD_SEARCH = "/ISAPI/AccessControl/CardInfo/Search?format=json"
URL_CARD_RECORD = "/ISAPI/AccessControl/CardInfo/Record?format=json"
URL_CARD_DELETE = "/ISAPI/AccessControl/CardInfo/Delete?format=json"

NEW_USER = "New user"
"""Option of the `User` select to fill the form with a new user"""
PAGE_SIZE = 30
MAX_PAGES = 100
PASSWORD_MASK = "********"
"""The password is only kept in memory and never published, this is what the text entity shows"""
READ_ONLY_USER_FIELDS = ("numOfFace", "numOfFP", "numOfCard", "dynamicCode")
"""Returned by the device in the search, but they are not settings"""
NO_LIMIT_BEGIN = "2000-01-01T00:00:00"
NO_LIMIT_END = "2037-12-31T23:59:59"
TIME_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d")


class UserManagementError(Exception):
    """An error to show in the `Last result` sensor"""


def parse_time(text: str) -> Optional[str]:
    """Convert the text of the form (`2030-12-31 23:59`, a date alone is also fine) to the format of the device"""
    text = text.strip()
    if not text:
        return None
    for time_format in TIME_FORMATS:
        try:
            return datetime.datetime.strptime(text, time_format).strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
    raise UserManagementError(f"Invalid date '{text}', use YYYY-MM-DD HH:MM")


def format_time(device_time: Optional[str]) -> str:
    """Convert the time of the device to the text of the form. The device may return garbage like
    `NaN-aN-aNTaN:aN:aN` or `2023-06-21T 00:00:00` when no date is set, they are shown as empty"""
    try:
        return datetime.datetime.strptime((device_time or "").replace(" ", ""), "%Y-%m-%dT%H:%M:%S").strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ""


class UserManager:
    """The user management entities of a doorbell. Create it for the outdoor stations only"""

    FIELDS = {
        # key: (name, icon)
        "employee_no": ("Employee number", "mdi:identifier"),
        "name": ("Name", "mdi:account"),
        "card_no": ("Badge number", "mdi:card-account-details"),
        "valid_from": ("Valid from", "mdi:calendar-start"),
        "valid_until": ("Valid until", "mdi:calendar-end"),
        "password": ("Password", "mdi:form-textbox-password"),
    }

    def __init__(self, doorbell: Doorbell, device: DeviceInfo, config) -> None:
        self._doorbell = doorbell
        self._lock = threading.Lock()
        self._form: dict[str, str] = {key: "" for key in self.FIELDS}
        self._users: dict[str, dict[str, Any]] = {}
        """Users of the device by employee number, as of the last refresh"""
        self._cards: dict[str, list[str]] = {}
        """Badge numbers of each employee number, as of the last refresh"""
        self._loaded_card = ""
        """Badge the form was loaded with, it is replaced or removed when the field changes"""

        name = doorbell._config.name
        prefix = f"{sanitize_doorbell_name(name)}_users"
        # A separate device, shown as its own section linked to the doorbell
        self._device = DeviceInfo(name=f"{name} Users", identifiers=f"{device.identifiers}-users",
                                  via_device=device.identifiers, manufacturer=device.manufacturer, model=device.model)
        self._mqtt_settings = get_mqtt_settings(config, doorbell)
        self._prefix = prefix

        self._texts: dict[str, Text] = {}
        for key, (field_name, icon) in self.FIELDS.items():
            info = TextInfo(name=field_name, unique_id=f"{prefix}_{key}", device=self._device, icon=icon,
                            default_entity_id=f"{prefix}_{key}", mode="password" if key == "password" else "text")
            self._texts[key] = self._register(Text(self._settings(info), self._text_callback(key)))

        select_info = SelectInfo(name="User", unique_id=f"{prefix}_user", device=self._device, icon="mdi:account-search",
                                 default_entity_id=f"{prefix}_user", options=[NEW_USER])
        self._select = self._register(Select(self._settings(select_info), self._select_callback))

        self._button(f"{prefix}_save", "Save user", "mdi:content-save", self._run(self._save))
        self._button(f"{prefix}_delete", "Delete user", "mdi:account-remove", self._run(self._delete))
        self._button(f"{prefix}_refresh", "Refresh users", "mdi:refresh", self._run(self._refresh))

        users_info = SensorInfo(name="Users", unique_id=f"{prefix}_count", device=self._device, icon="mdi:account-group",
                                default_entity_id=f"{prefix}_count")
        self._users_sensor = self._register(Sensor(self._settings(users_info)))
        result_info = SensorInfo(name="Last result", unique_id=f"{prefix}_last_result", device=self._device,
                                 icon="mdi:information-outline", default_entity_id=f"{prefix}_last_result")
        self._result_sensor = self._register(Sensor(self._settings(result_info)))

        passwords_info = SensorInfo(name="Door passwords", unique_id=f"{prefix}_door_passwords", device=self._device,
                                    icon="mdi:form-textbox-password", default_entity_id=f"{prefix}_door_passwords")
        self._passwords_sensor = self._register(Sensor(self._settings(passwords_info)))

        self._clear_form()
        self._select.select_option(NEW_USER)
        self._result_sensor.set_state("Ready")
        threading.Thread(target=self._run(self._refresh), daemon=True).start()

    @staticmethod
    def is_supported(doorbell: Doorbell) -> bool:
        """Whether the device manages users, indoor stations and old firmwares don't"""
        try:
            data = json.loads(doorbell._call_isapi("GET", URL_CAPABILITIES) or "{}")
        except (SDKError, ValueError) as err:
            logger.info("User management is not available on {}: {}", doorbell._config.name, err)
            return False
        return data.get("statusCode", 1) == 1

    ##################
    # Entities

    def _settings(self, info) -> Settings:
        return Settings(mqtt=self._mqtt_settings, entity=info, manual_availability=True)

    def _register(self, entity):
        # The availability is the one of the doorbell, not the one of this device
        entity.doorbell_name = self._doorbell._config.name
        entity.set_availability(True)
        _register_reconnect_handler(entity)
        return entity

    def _button(self, unique_id: str, name: str, icon: str, action: Callable[[], None]) -> None:
        info = ButtonInfo(name=name, unique_id=unique_id, device=self._device, icon=icon, default_entity_id=unique_id)
        self._register(Button(self._settings(info), lambda client, user_data, message: action()))

    def _text_callback(self, key: str):
        def callback(client, user_data, message: MQTTMessage):
            self._set_field(key, message.payload.decode("utf-8").strip())
        return callback

    def _select_callback(self, client, user_data, message: MQTTMessage):
        option = message.payload.decode("utf-8")
        self._run(lambda: self._load(option))()

    def _set_field(self, key: str, value: str) -> None:
        self._form[key] = value
        # Never publish the password, only whether there is one
        shown = (PASSWORD_MASK if value else "") if key == "password" else value
        self._texts[key].set_text(shown[:255])

    def _clear_form(self) -> None:
        for key in self.FIELDS:
            self._set_field(key, "")
        self._loaded_card = ""

    def _run(self, action: Callable[[], None]) -> Callable[[], None]:
        """Run an action, one at a time, and show its result. A failure must not stop the MQTT thread"""
        def run() -> None:
            with self._lock:
                try:
                    result = action()
                    self._set_result(result or "OK")
                except (SDKError, UserManagementError, ValueError) as err:
                    logger.error("User management error on {}: {}", self._doorbell._config.name, err)
                    self._set_result(f"Error: {err}")
                except Exception as err:
                    logger.exception("Unexpected user management error on {}: {}", self._doorbell._config.name, err)
                    self._set_result(f"Error: {type(err).__name__}")
        return run

    def _set_result(self, text: str) -> None:
        self._result_sensor.set_state(text[:255])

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

    def _refresh(self) -> str:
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
        self._refresh_door_passwords()
        self._users_sensor.set_state(len(self._users))
        self._users_sensor.set_attributes({"users": [
            {"employee_no": number, "name": user.get("name"), "badges": self._cards.get(number, []),
             "valid_until": format_time((user.get("Valid") or {}).get("endTime")) if (user.get("Valid") or {}).get("enable") else ""}
            for number, user in self._users.items()]})
        return f"{len(self._users)} users"

    def _refresh_door_passwords(self) -> None:
        """Show which door passwords (engineering, public 1-16...) are configured, the device never returns them"""
        try:
            root = ET.fromstring(self._doorbell._call_isapi("GET", URL_PASSWORD_STATUS))
        except (SDKError, ET.ParseError) as err:
            logger.debug("Unable to read the door passwords status of {}: {}", self._doorbell._config.name, err)
            return
        configured = {}
        for element in root:
            tag = element.tag.split("}")[-1]
            if tag.endswith("Configured") and element.text:
                configured[tag[:-len("Configured")]] = element.text.strip().lower() == "true"
        self._passwords_sensor.set_state(sum(configured.values()))
        self._passwords_sensor.set_attributes({"configured": [name for name, value in configured.items() if value],
                                               "not_configured": [name for name, value in configured.items() if not value]})

    @staticmethod
    def _label(user: dict[str, Any]) -> str:
        return f"{user.get('employeeNo')} - {user.get('name', '')}"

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
        self._set_field("employee_no", employee_no)
        self._set_field("name", str(user.get("name", "")))
        self._set_field("valid_from", format_time(valid.get("beginTime")) if limited else "")
        self._set_field("valid_until", format_time(valid.get("endTime")) if limited else "")
        # The device allows several badges, the form shows the first one
        self._loaded_card = (self._cards.get(employee_no) or [""])[0]
        self._set_field("card_no", self._loaded_card)
        self._select.select_option(option)
        return f"Loaded {option}"

    def _save(self) -> str:
        form = self._form
        employee_no, name, card_no = form["employee_no"], form["name"], form["card_no"]
        if not employee_no or not name:
            raise UserManagementError("Employee number and name are required")
        begin, end = parse_time(form["valid_from"]), parse_time(form["valid_until"])

        # Start from the user of the device to keep what the form doesn't edit (doors, schedule...)
        user = {key: value for key, value in (self._users.get(employee_no) or {
            "userType": "normal", "doorRight": "1", "RightPlan": [{"doorNo": 1, "planTemplateNo": "1"}]}).items()
            if key not in READ_ONLY_USER_FIELDS}
        user.update({"employeeNo": employee_no, "name": name,
                     "Valid": {"enable": bool(begin or end), "beginTime": begin or NO_LIMIT_BEGIN,
                               "endTime": end or NO_LIMIT_END, "timeType": "local"}})
        if form["password"]:
            user["password"] = form["password"]
        self._isapi("PUT", URL_USER_SETUP, {"UserInfo": user})

        if card_no != self._loaded_card:
            if self._loaded_card:
                self._isapi("PUT", URL_CARD_DELETE, {"CardInfoDelCond": {"CardNoList": [{"cardNo": self._loaded_card}]}})
            if card_no:
                self._isapi("POST", URL_CARD_RECORD, {"CardInfo": {"employeeNo": employee_no, "cardNo": card_no, "cardType": "normalCard"}})

        # The password is not needed anymore
        self._set_field("password", "")
        self._refresh()
        self._load(self._label({"employeeNo": employee_no, "name": name}))
        return f"Saved {employee_no} - {name}"

    def _delete(self) -> str:
        employee_no = self._form["employee_no"]
        if employee_no not in self._users:
            raise UserManagementError(f"Unknown user '{employee_no}', pick it in the User select")
        # Remove the badges too, they would stay on the device without a user
        cards = [{"cardNo": card} for card in self._cards.get(employee_no, [])]
        if cards:
            self._isapi("PUT", URL_CARD_DELETE, {"CardInfoDelCond": {"CardNoList": cards}})
        self._isapi("PUT", URL_USER_DELETE, {"UserInfoDelCond": {"EmployeeNoList": [{"employeeNo": employee_no}]}})
        self._clear_form()
        self._refresh()
        return f"Deleted {employee_no}"
