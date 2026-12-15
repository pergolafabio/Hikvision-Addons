"""User and door-password management for Hikvision outdoor stations (native HA)."""

from __future__ import annotations

import datetime
import json
import logging
import threading
from typing import Any, Callable, Optional
import xml.etree.ElementTree as ET

from .doorbell import Doorbell
from .sdk.utils import SDKError

_LOGGER = logging.getLogger(__name__)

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

PAGE_SIZE = 10
MAX_PAGES = 200
PASSWORD_MASK = "********"
READ_ONLY_USER_FIELDS = ("numOfFace", "numOfFP", "numOfCard", "dynamicCode")
NO_LIMIT_BEGIN = "2000-01-01T00:00:00"
NO_LIMIT_END = "2037-12-31T23:59:59"
TIME_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d")


class UserManagementError(Exception):
    """An error to show in the Last result sensor."""


def parse_time(text: str) -> Optional[str]:
    """Convert ISO 8601 or plain local text to device local format YYYY-MM-DDTHH:MM:SS."""
    text = text.strip()
    if not text or text.lower() == "none":
        return None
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
    """Convert device local time to readable local text."""
    try:
        return datetime.datetime.strptime(
            (device_time or "").replace(" ", ""), "%Y-%m-%dT%H:%M:%S"
        ).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ""


def to_ha_datetime(device_time: Optional[str]) -> Optional[datetime.datetime]:
    """Convert device local time (or form string) to timezone-aware datetime for HA."""
    cleaned = (device_time or "").strip()
    if not cleaned:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(cleaned.replace("T ", "T"), fmt)
            return dt.astimezone()
        except ValueError:
            continue
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
        return dt if dt.tzinfo is not None else dt.astimezone()
    except ValueError:
        return None


class UserManager:
    """Native HA state container & ISAPI controller for users and door passwords."""

    def __init__(
        self,
        doorbell: Doorbell,
        *,
        users_supported: bool = True,
        passwords_supported: bool = True,
        on_update: Optional[Callable[[], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._doorbell = doorbell
        self._lock = threading.Lock()
        self.users_supported = users_supported
        self.passwords_supported = passwords_supported
        self._on_update = on_update
        self._on_error = on_error

        # User management state
        self.form: dict[str, str] = {
            "employee_no": "",
            "name": "",
            "card_no": "",
            "valid_from": "",
            "valid_until": "",
        }
        self.users: dict[str, dict[str, Any]] = {}
        self.cards: dict[str, list[str]] = {}
        self.user_options: list[str] = [NEW_USER]
        self.selected_user: str = NEW_USER
        self.always_valid: bool = True
        self.user_locks: dict[str, bool] = {"1": True, "2": False}
        self.users_count: int = 0
        self.users_attributes: dict[str, Any] = {"users": []}
        self.users_last_result: str = "Ready"
        self.users_last_result_attrs: dict[str, Any] = {}

        # Password management state
        self.password_type: str = ""
        self.password_options_map: dict[str, str] = {}
        self.password_options: list[str] = [SELECT_PASSWORD_SLOT]
        self.selected_password_slot: str = SELECT_PASSWORD_SLOT
        self.password_slots: dict[str, dict[str, Any]] = {}
        self.password_configured: dict[str, bool] = {}
        self.password_form: dict[str, str] = {"new_password": "", "remarks": ""}
        self.password_locks: dict[str, bool] = {"1": False, "0": False}
        self.passwords_count: int = 0
        self.passwords_attributes: dict[str, Any] = {}
        self.passwords_last_result: str = "Ready"
        self.passwords_last_result_attrs: dict[str, Any] = {}

    def _notify(self) -> None:
        if self._on_update is not None:
            self._on_update()

    def _privacy_mode(self) -> bool:
        return self._doorbell._config.privacy_mode is True

    @staticmethod
    def is_users_supported(doorbell: Doorbell) -> bool:
        """Whether the device supports access-control user management."""
        try:
            response = doorbell._call_isapi("GET", URL_CAPABILITIES)
            data = json.loads(response) if response and response.strip() else {}
        except (SDKError, RuntimeError, ValueError) as err:
            _LOGGER.info("User management is not available on %s: %s", doorbell._config.name, err)
            return False
        supported = bool(data) and data.get("statusCode", 1) == 1
        if not supported:
            _LOGGER.info("User management is not supported on %s", doorbell._config.name)
        return supported

    @staticmethod
    def is_passwords_supported(doorbell: Doorbell) -> bool:
        """Whether the device supports door privilege-password management."""
        try:
            response = doorbell._call_isapi("GET", URL_PASSWORD_STATUS)
            root = ET.fromstring(response) if response and response.strip() else None
        except (SDKError, RuntimeError, ET.ParseError) as err:
            _LOGGER.info(
                "Door password management is not available on %s: %s",
                doorbell._config.name,
                err,
            )
            return False
        if root is None:
            _LOGGER.info("Door password management is not supported on %s", doorbell._config.name)
            return False
        supported = any(
            element.tag.split("}")[-1].endswith("Configured")
            and element.tag.split("}")[-1][: -len("Configured")] in PASSWORD_TYPE_IDS
            and bool(element.text)
            for element in root
        )
        if not supported:
            _LOGGER.info("Door password management is not supported on %s", doorbell._config.name)
        return supported

    # ------------------------------------------------------------------
    # Form setters (called from HA entities)
    # ------------------------------------------------------------------

    def set_text_field(self, key: str, value: str) -> None:
        self.form[key] = value.strip()
        if key == "card_no" and self._privacy_mode():
            _LOGGER.info("Updated user badges field on %s", self._doorbell._config.name)
        else:
            _LOGGER.info("Updated user field '%s' to '%s' on %s", key, self.form[key], self._doorbell._config.name)
        self._notify()

    def set_datetime_field(self, key: str, dt: Optional[datetime.datetime]) -> None:
        if dt is None:
            self.form[key] = ""
        else:
            local_dt = dt.astimezone() if dt.tzinfo is not None else dt
            self.form[key] = local_dt.strftime("%Y-%m-%d %H:%M")
        _LOGGER.info("Updated user date '%s' to '%s' on %s", key, self.form[key], self._doorbell._config.name)
        self._notify()

    def get_datetime_field(self, key: str) -> Optional[datetime.datetime]:
        return to_ha_datetime(self.form.get(key))

    def set_always_valid(self, enabled: bool) -> None:
        self.always_valid = enabled
        _LOGGER.info(
            "Set user 'Always valid' to %s on %s",
            "ON" if enabled else "OFF",
            self._doorbell._config.name,
        )
        self._notify()

    def set_user_lock(self, door_id: str, enabled: bool) -> None:
        if enabled:
            for key in self.user_locks:
                self.user_locks[key] = key == door_id
        else:
            self.user_locks[door_id] = False
        _LOGGER.info(
            "Set user '%s' to %s on %s",
            USER_LOCK_LABELS.get(door_id, door_id),
            "ON" if enabled else "OFF",
            self._doorbell._config.name,
        )
        self._notify()

    def set_password_value(self, value: str) -> None:
        self.password_form["new_password"] = value.strip()
        _LOGGER.info(
            "Updated door password input (%s) on %s",
            "set" if self.password_form["new_password"] else "cleared",
            self._doorbell._config.name,
        )
        self._notify()

    @property
    def masked_password_display(self) -> str:
        return PASSWORD_MASK if self.password_form["new_password"] else ""

    def set_password_remarks(self, value: str) -> None:
        self.password_form["remarks"] = value.strip()
        _LOGGER.info(
            "Updated door password remarks to '%s' on %s",
            self.password_form["remarks"],
            self._doorbell._config.name,
        )
        self._notify()

    def set_password_lock(self, lock_id: str, enabled: bool) -> None:
        if enabled:
            for key in self.password_locks:
                self.password_locks[key] = key == lock_id
        else:
            self.password_locks[lock_id] = False
        _LOGGER.info(
            "Set door password '%s' to %s on %s",
            LOCK_LABELS.get(lock_id, lock_id),
            "ON" if enabled else "OFF",
            self._doorbell._config.name,
        )
        self._notify()

    def _clear_form(self) -> None:
        for key in self.form:
            self.form[key] = ""
        self.always_valid = True
        self.user_locks = {"1": True, "2": False}

    def _clear_password_form(self) -> None:
        self.password_form["new_password"] = ""
        self.password_form["remarks"] = ""
        self.password_locks = {"1": False, "0": False}

    # ------------------------------------------------------------------
    # ISAPI helpers
    # ------------------------------------------------------------------

    def _isapi(self, method: str, url: str, body: Optional[dict] = None) -> dict:
        response = self._doorbell._call_isapi(
            method, url, json.dumps(body) if body is not None else ""
        )
        data = json.loads(response) if response.strip() else {}
        if data.get("statusCode", 1) != 1:
            raise UserManagementError(
                data.get("subStatusCode") or data.get("statusString") or "request refused"
            )
        return data

    def _search(
        self, url: str, root: str, items: str, condition: dict[str, Any]
    ) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            cond = {
                "searchID": "1",
                "searchResultPosition": len(found),
                "maxResults": PAGE_SIZE,
                **condition,
            }
            result = self._isapi("POST", url, {f"{root}Cond": cond}).get(root, {})
            page = result.get(items) or []
            found += page
            if not page or result.get("responseStatusStrg") != "MORE":
                break
        return found

    def _search_cards(self, employee_no: Optional[str] = None) -> list[dict[str, Any]]:
        condition = {"EmployeeNoList": [{"employeeNo": employee_no}]} if employee_no else {}
        return self._search(URL_CARD_SEARCH, "CardInfoSearch", "CardInfo", condition)

    # ------------------------------------------------------------------
    # Synchronized execution wrapper
    # ------------------------------------------------------------------

    def _run_user_action(self, action: Callable[[], str], raise_on_error: bool = False) -> None:
        if not self._lock.acquire(blocking=False):
            self.users_last_result = "Error: Busy"
            self._notify()
            if raise_on_error:
                raise UserManagementError("Another user management operation is already in progress")
            return
        try:
            msg = action()
            _LOGGER.info("User management on %s: %s", self._doorbell._config.name, msg)
            self.users_last_result = msg
        except (UserManagementError, SDKError, RuntimeError, ValueError) as err:
            _LOGGER.error("User management error on %s: %s", self._doorbell._config.name, err)
            self.users_last_result = f"Error: {err}"
            if raise_on_error:
                raise
            if self._on_error is not None:
                self._on_error(f"User management error: {err}")
        finally:
            self._lock.release()
            self._notify()

    def _run_password_action(self, action: Callable[[], str], raise_on_error: bool = False) -> None:
        if not self._lock.acquire(blocking=False):
            self.passwords_last_result = "Error: Busy"
            self._notify()
            if raise_on_error:
                raise UserManagementError("Another password management operation is already in progress")
            return
        try:
            msg = action()
            _LOGGER.info("Password management on %s: %s", self._doorbell._config.name, msg)
            self.passwords_last_result = msg
        except (UserManagementError, SDKError, RuntimeError, ValueError) as err:
            _LOGGER.error("Password management error on %s: %s", self._doorbell._config.name, err)
            self.passwords_last_result = f"Error: {err}"
            if raise_on_error:
                raise
            if self._on_error is not None:
                self._on_error(f"Password management error: {err}")
        finally:
            self._lock.release()
            self._notify()

    # ------------------------------------------------------------------
    # Public blocking actions (invoke via hass.async_add_executor_job)
    # ------------------------------------------------------------------

    def refresh_users(self, raise_on_error: bool = False) -> None:
        self._run_user_action(self._refresh_users, raise_on_error=raise_on_error)

    def load_user(self, option: str, raise_on_error: bool = False) -> None:
        self._run_user_action(lambda: self._load(option), raise_on_error=raise_on_error)

    def save_user(self, raise_on_error: bool = False) -> None:
        self._run_user_action(self._save, raise_on_error=raise_on_error)

    def delete_user(self, raise_on_error: bool = False) -> None:
        self._run_user_action(self._delete, raise_on_error=raise_on_error)

    def refresh_password_status(self, raise_on_error: bool = False) -> None:
        self._run_password_action(self._refresh_password_status, raise_on_error=raise_on_error)

    def load_password_slot(self, option: str, raise_on_error: bool = False) -> None:
        self._run_password_action(
            lambda: self._load_password_slot(option), raise_on_error=raise_on_error
        )

    def save_password_slot(self, raise_on_error: bool = False) -> None:
        self._run_password_action(self._save_password_slot, raise_on_error=raise_on_error)

    def delete_password_slot(self, raise_on_error: bool = False) -> None:
        self._run_password_action(self._delete_password_slot, raise_on_error=raise_on_error)

    # ------------------------------------------------------------------
    # Core User actions
    # ------------------------------------------------------------------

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

    def _next_employee_no(self) -> str:
        numeric = [int(number) for number in self.users if number.isdigit()]
        return str(max(numeric) + 1) if numeric else "1"

    def _refresh_users(self) -> str:
        users = self._search(URL_USER_SEARCH, "UserInfoSearch", "UserInfo", {})
        cards: dict[str, list[str]] = {}
        for card in self._search_cards():
            cards.setdefault(str(card.get("employeeNo")), []).append(str(card.get("cardNo")))
        self.users = {str(user["employeeNo"]): user for user in users if "employeeNo" in user}
        self.cards = cards

        self.user_options = [NEW_USER] + [self._label(user) for user in self.users.values()]
        emp = self.form["employee_no"]
        self.selected_user = self._label(self.users[emp]) if emp in self.users else NEW_USER

        privacy = self._privacy_mode()
        self.users_count = len(self.users)
        user_entries = []
        for number, user in self.users.items():
            valid = user.get("Valid") or {}
            enabled = bool(valid.get("enable"))
            entry: dict[str, Any] = {
                "employee_no": number,
                "name": user.get("name"),
                "lock": USER_LOCK_LABELS.get(
                    str(self._user_door_no(user)), f"Lock {self._user_door_no(user)}"
                ),
                "always_valid": not enabled,
                "valid_from": format_time(valid.get("beginTime")) if enabled else "",
                "valid_until": format_time(valid.get("endTime")) if enabled else "",
            }
            if privacy:
                entry["badge_count"] = len(self.cards.get(number, []))
            else:
                entry["badges"] = self.cards.get(number, [])
            user_entries.append(entry)
        self.users_attributes = {"users": user_entries}
        return f"{len(self.users)} users"

    def _load(self, option: str) -> str:
        self._clear_form()
        if option == NEW_USER:
            self.selected_user = NEW_USER
            return "New user"
        employee_no = option.split(" - ", 1)[0]
        user = self.users.get(employee_no)
        if user is None:
            raise UserManagementError(f"Unknown user {employee_no}, refresh the users")
        valid = user.get("Valid") or {}
        limited = bool(valid.get("enable"))
        self.always_valid = not limited
        door_str = str(self._user_door_no(user))
        for key in self.user_locks:
            self.user_locks[key] = key == door_str
        self.form["employee_no"] = employee_no
        self.form["name"] = str(user.get("name", ""))
        self.form["valid_from"] = format_time(valid.get("beginTime")) if limited else ""
        self.form["valid_until"] = format_time(valid.get("endTime")) if limited else ""
        self.form["card_no"] = ", ".join(self.cards.get(employee_no, []))
        self.selected_user = option
        return f"Loaded {option}"

    def _save(self) -> str:
        employee_no, name = self.form["employee_no"], self.form["name"]
        if not name:
            raise UserManagementError("Name is required")
        if not employee_no:
            employee_no = self._next_employee_no()
            _LOGGER.info(
                "Auto-assigned next employee number '%s' on %s",
                employee_no,
                self._doorbell._config.name,
            )
        if self.always_valid:
            begin, end = NO_LIMIT_BEGIN, NO_LIMIT_END
        else:
            begin, end = parse_time(self.form["valid_from"]), parse_time(self.form["valid_until"])
            if not begin or not end:
                raise UserManagementError(
                    "Start and end time are required unless Always valid is enabled"
                )
            if begin >= end:
                raise UserManagementError("Valid from must be earlier than Valid until")

        selected_door = next(
            (int(door_id) for door_id, enabled in self.user_locks.items() if enabled), None
        )
        if selected_door is None:
            raise UserManagementError("Select Lock 1 or Lock 2")
        lock_label = USER_LOCK_LABELS[str(selected_door)]

        card_nos = list(
            dict.fromkeys(card.strip() for card in self.form["card_no"].split(",") if card.strip())
        )
        existing_user = self.users.get(employee_no)
        existing_cards = self.cards.get(employee_no, [])
        cards_to_delete = [card for card in existing_cards if card not in card_nos]
        cards_to_add = [card for card in card_nos if card not in existing_cards]
        validity_text = (
            "always valid"
            if self.always_valid
            else f"valid {format_time(begin)} to {format_time(end)}"
        )

        privacy = self._privacy_mode()
        changes: list[str] = []
        if existing_user is None:
            badges_text = (
                f"{len(card_nos)} badge(s)"
                if privacy
                else (", ".join(card_nos) if card_nos else "none")
            )
            action_summary = (
                f"Created user {employee_no} '{name}' ({lock_label}, {validity_text}, badges: {badges_text})"
            )
            _LOGGER.info("Creating %s on %s", action_summary, self._doorbell._config.name)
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
            old_validity = (
                "always valid"
                if old_always
                else f"valid {format_time(old_valid.get('beginTime'))} to {format_time(old_valid.get('endTime'))}"
            )
            if validity_text != old_validity:
                changes.append(f"{old_validity} -> {validity_text}")
            if cards_to_add:
                changes.append(
                    f"adding {len(cards_to_add)} badge(s)"
                    if privacy
                    else f"adding badges [{', '.join(cards_to_add)}]"
                )
            if cards_to_delete:
                changes.append(
                    f"removing {len(cards_to_delete)} badge(s)"
                    if privacy
                    else f"removing badges [{', '.join(cards_to_delete)}]"
                )
            summary = ", ".join(changes) if changes else "no changes"
            action_summary = f"Updated user {employee_no} '{name}': {summary}"
            _LOGGER.info("Updating %s on %s", action_summary, self._doorbell._config.name)

        user = {
            key: value
            for key, value in (existing_user or {"userType": "normal"}).items()
            if key not in READ_ONLY_USER_FIELDS
        }
        for field in ("roomNumber", "floorNumber"):
            if not user.get(field):
                user.pop(field, None)
        existing_plan = (existing_user or {}).get("RightPlan") or []
        plan_template = (
            existing_plan[0].get("planTemplateNo")
            if existing_plan
            and isinstance(existing_plan[0], dict)
            and existing_plan[0].get("planTemplateNo")
            else "1"
        )
        user.update(
            {
                "employeeNo": employee_no,
                "name": name,
                "doorRight": str(selected_door),
                "RightPlan": [{"doorNo": selected_door, "planTemplateNo": plan_template}],
                "Valid": {
                    "enable": not self.always_valid,
                    "beginTime": begin,
                    "endTime": end,
                    "timeType": "local",
                },
            }
        )
        self._isapi("PUT", URL_USER_SETUP, {"UserInfo": user})

        if cards_to_delete:
            self._isapi(
                "PUT",
                URL_CARD_DELETE,
                {"CardInfoDelCond": {"CardNoList": [{"cardNo": card} for card in cards_to_delete]}},
            )
        for card in cards_to_add:
            self._isapi(
                "POST",
                URL_CARD_RECORD,
                {"CardInfo": {"employeeNo": employee_no, "cardNo": card, "cardType": "normalCard"}},
            )

        self._refresh_users()
        self._load(self._label({"employeeNo": employee_no, "name": name}))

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
        self.users_last_result_attrs = attrs
        return f"Saved {employee_no} - {name}"

    def _delete(self) -> str:
        employee_no = self.form["employee_no"]
        if employee_no not in self.users:
            raise UserManagementError(f"Unknown user '{employee_no}', pick it in the User select")
        privacy = self._privacy_mode()
        user_name = str(self.users[employee_no].get("name", ""))
        existing_cards = self.cards.get(employee_no, [])
        badges_text = (
            f"{len(existing_cards)} badge(s)"
            if privacy
            else (", ".join(existing_cards) if existing_cards else "none")
        )
        _LOGGER.info(
            "Deleting user %s '%s' (badges: %s) on %s",
            employee_no,
            user_name,
            badges_text,
            self._doorbell._config.name,
        )
        cards = [{"cardNo": card} for card in existing_cards]
        if cards:
            self._isapi("PUT", URL_CARD_DELETE, {"CardInfoDelCond": {"CardNoList": cards}})
        self._isapi(
            "PUT",
            URL_USER_DELETE,
            {"UserInfoDelCond": {"EmployeeNoList": [{"employeeNo": employee_no}]}},
        )
        self._clear_form()
        self._refresh_users()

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
        self.users_last_result_attrs = delete_attrs
        return f"Deleted {employee_no} - {user_name}" if user_name else f"Deleted {employee_no}"

    # ------------------------------------------------------------------
    # Core Door Password actions
    # ------------------------------------------------------------------

    def _refresh_password_status(self) -> str:
        try:
            root = ET.fromstring(self._doorbell._call_isapi("GET", URL_PASSWORD_STATUS))
        except (SDKError, RuntimeError, ET.ParseError) as err:
            _LOGGER.warning(
                "Unable to read door password status of %s: %s",
                self._doorbell._config.name,
                err,
            )
            raise UserManagementError("Unable to read door password status") from err

        configured: dict[str, bool] = {}
        for element in root:
            tag = element.tag.split("}")[-1]
            if tag.endswith("Configured") and element.text:
                name = tag[: -len("Configured")]
                if name in PASSWORD_TYPE_IDS:
                    configured[name] = element.text.strip().lower() == "true"
        if not configured:
            raise UserManagementError("The device returned no door password status")

        slots: dict[str, dict[str, Any]] = {}
        for info in root.iter():
            if info.tag.split("}")[-1] != "passwordInfo":
                continue
            password_type = info.findtext("{*}passwordType")
            if not password_type:
                continue
            lock_list = info.find("{*}lockIDList")
            lock_ids: list[str] = []
            if lock_list is not None:
                lock_values = [
                    item.text.strip()
                    for item in lock_list.iter()
                    if item is not lock_list and item.text and item.text.strip()
                ]
                if not lock_values and lock_list.text and lock_list.text.strip():
                    lock_values = [lock_list.text.strip()]
                lock_ids = [
                    lock_id.strip()
                    for value in lock_values
                    for lock_id in value.split(",")
                    if lock_id.strip()
                ]
            slots[password_type] = {
                "locks": [LOCK_LABELS.get(lock_id, f"Lock {lock_id}") for lock_id in lock_ids],
                "remarks": info.findtext("{*}passwordAlias") or info.findtext("{*}remarks") or "",
            }

        self.password_slots = slots
        self.password_configured = configured
        self.password_options_map = {
            PASSWORD_TYPE_LABELS[name]: name for name in PASSWORD_TYPE_IDS if name in configured
        }
        self.password_options = [SELECT_PASSWORD_SLOT, *self.password_options_map]
        selected = next(
            (
                label
                for label, name in self.password_options_map.items()
                if name == self.password_type
            ),
            SELECT_PASSWORD_SLOT,
        )
        if selected == SELECT_PASSWORD_SLOT:
            self.password_type = ""
            self._clear_password_form()
        self.selected_password_slot = selected

        configured_labels = [
            PASSWORD_TYPE_LABELS[name] for name, value in configured.items() if value
        ]
        self.passwords_count = len(configured_labels)
        self.passwords_attributes = {
            "configured": [name for name, value in configured.items() if value],
            "not_configured": [name for name, value in configured.items() if not value],
            "slots": [
                {
                    "password_type": name,
                    "configured": value,
                    **slots.get(name, {"locks": [], "remarks": ""}),
                }
                for name, value in configured.items()
            ],
        }
        _LOGGER.info(
            "Refreshed door passwords on %s: %d configured (%s)",
            self._doorbell._config.name,
            len(configured_labels),
            ", ".join(configured_labels) or "none",
        )
        return f"{len(configured_labels)} door password slots configured"

    def _load_password_slot(self, option: str) -> str:
        self._clear_password_form()
        if option == SELECT_PASSWORD_SLOT:
            self.password_type = ""
            self.selected_password_slot = option
            return "Select a door password slot"
        password_type = self.password_options_map.get(option)
        if password_type is None:
            raise UserManagementError(
                f"Unknown door password slot '{option}', refresh password status"
            )
        self.password_type = password_type
        slot = self.password_slots.get(password_type, {})
        self.password_form["remarks"] = str(slot.get("remarks", ""))
        locks = slot.get("locks", [])
        self.password_locks["1"] = "Lock 1" in locks
        self.password_locks["0"] = "Lock 2" in locks
        self.selected_password_slot = option
        return f"Loaded {option}"

    def _next_password_type(self) -> str:
        if not self.password_configured:
            return "public1"
        for name in PASSWORD_TYPE_IDS:
            if name in self.password_configured and not self.password_configured[name]:
                return name
        raise UserManagementError(
            "All door password slots are already configured, select a slot to update"
        )

    def _save_password_slot(self) -> str:
        password = self.password_form["new_password"]
        if not password:
            raise UserManagementError("Enter a new 4-6 digit door password")
        remarks = self.password_form["remarks"]
        lock_ids = [int(lock_id) for lock_id, enabled in self.password_locks.items() if enabled]
        if not lock_ids:
            raise UserManagementError("Select at least one lock")

        password_type = self.password_type
        if password_type not in PASSWORD_TYPE_IDS:
            password_type = self._next_password_type()
            self.password_type = password_type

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
            raise UserManagementError(
                "The device returned incomplete door password capabilities"
            ) from err
        if PASSWORD_TYPE_IDS[password_type] not in password_types:
            raise UserManagementError(
                f"The device does not support {PASSWORD_TYPE_LABELS[password_type]}"
            )
        if not password.isdigit() or not password_min <= len(password) <= password_max:
            raise UserManagementError(f"Door password must be {password_min}-{password_max} digits")
        if not lock_min <= len(lock_ids) <= lock_max:
            raise UserManagementError(f"Select {lock_min}-{lock_max} locks")
        if not alias_min <= len(remarks) <= alias_max:
            raise UserManagementError(f"Remarks must be {alias_min}-{alias_max} characters")

        label = PASSWORD_TYPE_LABELS[password_type]
        new_locks = [LOCK_LABELS.get(str(lock_id), f"Lock {lock_id}") for lock_id in lock_ids]
        is_new_slot = not self.password_configured.get(password_type)
        changes: list[str] = []
        if is_new_slot:
            action_summary = (
                f"Created door password '{label}' (locks: {', '.join(new_locks)}, remarks: '{remarks}')"
            )
        else:
            existing_slot = self.password_slots.get(password_type, {})
            changes = ["password updated"]
            old_locks = existing_slot.get("locks", [])
            if new_locks != old_locks:
                changes.append(
                    f"locks [{', '.join(old_locks) or 'none'}] -> [{', '.join(new_locks)}]"
                )
            old_remarks = str(existing_slot.get("remarks", ""))
            if remarks != old_remarks:
                changes.append(f"remarks '{old_remarks}' -> '{remarks}'")
            action_summary = f"Updated door password '{label}': {', '.join(changes)}"

        self._isapi(
            "PUT",
            URL_PASSWORD_CONFIG,
            {
                "PrivilegePasswordCfg": {
                    "passwordType": PASSWORD_TYPE_IDS[password_type],
                    "newPassword": password,
                    "lockIDList": lock_ids,
                    "passwordAlias": remarks,
                }
            },
        )
        _LOGGER.info("%s on %s", action_summary, self._doorbell._config.name)
        self.password_form["new_password"] = ""
        self._refresh_password_status()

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
        self.passwords_last_result_attrs = attrs
        return f"Saved {label} door password"

    def _delete_password_slot(self) -> str:
        password_type = self.password_type
        if password_type not in PASSWORD_TYPE_IDS:
            raise UserManagementError("Select a door password slot to delete")
        label = PASSWORD_TYPE_LABELS[password_type]
        if not self.password_configured.get(password_type):
            raise UserManagementError(f"{label} is not configured")
        self._isapi(
            "PUT",
            URL_PASSWORD_CONFIG,
            {
                "PrivilegePasswordCfg": {
                    "passwordType": PASSWORD_TYPE_IDS[password_type],
                    "newPassword": "",
                    "lockIDList": [0, 0],
                    "passwordAlias": "",
                }
            },
        )
        _LOGGER.info("Deleted door password '%s' on %s", label, self._doorbell._config.name)
        self.password_type = ""
        self._clear_password_form()
        self._refresh_password_status()
        self.passwords_last_result_attrs = {
            "action": "password_deleted",
            "slot": label,
            "summary": f"Deleted door password '{label}'",
            "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        return f"Deleted {label} door password"
