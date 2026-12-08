import json
import threading

import pytest
from ha_mqtt_discoverable import DeviceInfo, Settings
from ha_mqtt_discoverable.sensors import TextInfo
from paho.mqtt.client import Client
from paho.mqtt.enums import CallbackAPIVersion
from pytest_mock import MockerFixture

from config import AppConfig
from doorbell import DeviceType
from sdk.utils import SDKError
from user_management import NEW_USER, UserManager, format_time, parse_time


PASSWORD_STATUS = """<PrivilegePasswordStatus version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">
<engineeringConfigured>true</engineeringConfigured>
<setupAlarmConfigured>false</setupAlarmConfigured>
<public1Configured>true</public1Configured>
<public2Configured>false</public2Configured>
<passwordInfoList><passwordInfo><passwordType>public1</passwordType><passwordAlias>Front entrance</passwordAlias><lockIDList>1,0</lockIDList></passwordInfo></passwordInfoList>
</PrivilegePasswordStatus>"""


class FakeDevice:
    """Behaves like the ISAPI of a door station, keeping its users and badges"""

    def __init__(self):
        self.users: dict[str, dict] = {}
        self.cards: dict[str, str] = {}
        """Employee number of each badge number"""
        self.calls: list[tuple[str, str, dict]] = []
        self.password_updates: list[dict] = []

    def call(self, method: str, url: str, body: str = "") -> str:
        data = json.loads(body) if body else {}
        self.calls.append((method, url, data))
        ok = json.dumps({"statusCode": 1, "statusString": "OK", "subStatusCode": "ok"})
        if url.endswith("/PrivilegePasswordStatus"):
            return PASSWORD_STATUS
        if "PrivilegePasswordCfg/capabilities" in url:
            return json.dumps({"PrivilegePasswordCfg": {
                "passwordType": {"@opt": [5, 6, 7, *range(9, 22)]},
                "newPassword": {"@min": 4, "@max": 6},
                "lockIDList": {"@size": 1, "@min": 1, "@max": 2},
                "passwordAlias": {"@min": 0, "@max": 64},
            }})
        if url.startswith("/ISAPI/VideoIntercom/PrivilegePasswordCfg?") and method == "PUT":
            self.password_updates.append(data["PrivilegePasswordCfg"])
            return ok
        if "UserInfo/capabilities" in url:
            return json.dumps({"UserInfo": {}})
        if "UserInfo/Search" in url:
            cond = data["UserInfoSearchCond"]
            page = list(self.users.values())[cond["searchResultPosition"]:][:cond["maxResults"]]
            more = cond["searchResultPosition"] + len(page) < len(self.users)
            return json.dumps({"UserInfoSearch": {"responseStatusStrg": "MORE" if more else "OK", "UserInfo": page}})
        if "UserInfo/SetUp" in url:
            user = data["UserInfo"]
            self.users[user["employeeNo"]] = user
            return ok
        if "UserInfo/Delete" in url:
            for employee in data["UserInfoDelCond"]["EmployeeNoList"]:
                self.users.pop(employee["employeeNo"])
            return ok
        if "CardInfo/Search" in url:
            cards = [{"employeeNo": e, "cardNo": c} for c, e in self.cards.items()]
            return json.dumps({"CardInfoSearch": {"responseStatusStrg": "OK", "CardInfo": cards}})
        if "CardInfo/Record" in url:
            self.cards[data["CardInfo"]["cardNo"]] = data["CardInfo"]["employeeNo"]
            return ok
        if "CardInfo/Delete" in url:
            for card in data["CardInfoDelCond"]["CardNoList"]:
                self.cards.pop(card["cardNo"])
            return ok
        raise AssertionError(f"Unexpected request {method} {url}")


@pytest.fixture
def device() -> FakeDevice:
    return FakeDevice()


@pytest.fixture
def manager(mocker: MockerFixture, device: FakeDevice) -> UserManager:
    doorbell = mocker.Mock()
    doorbell._config.name = "Front door"
    doorbell._type = DeviceType.OUTDOOR
    doorbell._call_isapi.side_effect = device.call
    mqtt_client = Client(callback_api_version=CallbackAPIVersion.VERSION2)
    mocker.patch.object(mqtt_client, "publish")
    mqtt_client.publish.return_value.rc = 0
    mocker.patch("user_management.get_mqtt_settings",
                 return_value=Settings.MQTT(host="localhost", client=mqtt_client))
    for entity in ("Text", "Select", "Button", "Sensor", "Switch"):
        mocker.patch(f"user_management.{entity}", side_effect=lambda *args, **kwargs: mocker.Mock())
    mocker.patch("user_management._register_reconnect_handler")
    # The first refresh runs in a thread, call it directly in the tests
    mocker.patch.object(threading, "Thread")
    info = DeviceInfo(name="Front door", identifiers="serial", manufacturer="Hikvision", model="DS-KD8003")
    return UserManager(doorbell, info, AppConfig.MQTT(host="localhost"))


def fill(manager: UserManager, **fields: str) -> None:
    for key, value in fields.items():
        manager._set_field(key, value)


def result(manager: UserManager) -> str:
    return manager._result_sensor.set_state.call_args.args[0]


def test_user_entities_are_grouped_on_the_doorbell_device(manager: UserManager):
    assert manager._device.name == "Front door"
    assert manager._device.identifiers == "serial"
    assert manager._user_device.name == "Front door Users"
    assert manager._user_device.via_device == "serial"
    assert manager._password_device.name == "Front door Passwords"
    assert manager._password_device.via_device == "serial"


def test_entities_are_available_as_the_doorbell(manager: UserManager):
    assert manager._select.doorbell_name == "Front door"


def test_user_management_entities_use_home_assistants_configuration_category(manager: UserManager):
    info = TextInfo(name="Test", unique_id="test", device=manager._device)
    assert manager._settings(info).entity.entity_category == "config"


def test_legacy_user_password_entity_is_removed_from_mqtt_discovery(manager: UserManager):
    manager._mqtt_settings.client.publish.assert_any_call(
        "homeassistant/text/Front-door/Users---Set-user-password/config", "", retain=True)


def test_user_editor_does_not_expose_a_password_field(manager: UserManager):
    assert "password" not in manager._form
    assert "password" not in manager._texts


def test_support_is_checked_with_the_capabilities(mocker: MockerFixture, device: FakeDevice):
    doorbell = mocker.Mock()
    doorbell._call_isapi.side_effect = device.call
    assert UserManager.is_supported(doorbell) is True

    sdk = mocker.Mock()
    sdk.NET_DVR_GetLastError.return_value = 23
    sdk.NET_DVR_GetErrorMsg.return_value = b"not supported"
    doorbell._call_isapi.side_effect = SDKError(sdk, "not supported")
    assert UserManager.is_supported(doorbell) is False


def test_save_creates_a_user_with_badge_and_time_access(manager: UserManager, device: FakeDevice):
    manager._set_always_valid(False)
    fill(manager, employee_no="5", name="Alice", card_no="1234", valid_from="2030-01-01 08:00", valid_until="2030-12-31")
    manager._run(manager._save)()

    user = device.users["5"]
    assert user["name"] == "Alice"
    assert user["Valid"] == {"enable": True, "beginTime": "2030-01-01T08:00:00", "endTime": "2030-12-31T00:00:00", "timeType": "local"}
    assert "password" not in user
    assert device.cards == {"1234": "5"}
    assert result(manager) == "Saved 5 - Alice"
    manager._users_sensor.set_state.assert_called_with(1)


def test_user_without_dates_has_no_time_limit(manager: UserManager, device: FakeDevice):
    fill(manager, employee_no="5", name="Alice")
    manager._run(manager._save)()
    assert device.users["5"]["Valid"]["enable"] is False


def test_save_keeps_the_fields_of_the_user_that_are_not_in_the_form(manager: UserManager, device: FakeDevice):
    device.users["5"] = {"employeeNo": "5", "name": "Alice", "doorRight": "2", "RightPlan": [{"doorNo": 2, "planTemplateNo": "3"}]}
    manager._run(manager._refresh_users)()
    fill(manager, employee_no="5", name="Alice B")
    manager._run(manager._save)()

    assert device.users["5"]["name"] == "Alice B"
    assert device.users["5"]["doorRight"] == "2"
    assert device.users["5"]["RightPlan"] == [{"doorNo": 2, "planTemplateNo": "3"}]


def test_changing_the_badge_replaces_it(manager: UserManager, device: FakeDevice):
    device.users["5"] = {"employeeNo": "5", "name": "Alice"}
    device.cards = {"1111": "5"}
    manager._run(manager._refresh_users)()
    manager._run(lambda: manager._load("5 - Alice"))()
    assert manager._form["card_no"] == "1111"

    fill(manager, card_no="2222")
    manager._run(manager._save)()
    assert device.cards == {"2222": "5"}


def test_multiple_badges_are_listed_and_updated(manager: UserManager, device: FakeDevice):
    device.users["5"] = {"employeeNo": "5", "name": "Alice"}
    device.cards = {"1111": "5", "2222": "5", "9999": "6"}
    manager._run(manager._refresh_users)()
    manager._run(lambda: manager._load("5 - Alice"))()

    assert manager._form["card_no"] == "1111, 2222"
    manager._users_sensor.set_attributes.assert_called_with({"users": [
        {"employee_no": "5", "name": "Alice", "badges": ["1111", "2222"], "always_valid": True,
         "valid_from": "", "valid_until": ""}
    ]})

    fill(manager, card_no="1111, 3333, 3333")
    manager._run(manager._save)()
    assert device.cards == {"1111": "5", "9999": "6", "3333": "5"}


def test_clearing_the_badge_removes_it(manager: UserManager, device: FakeDevice):
    device.users["5"] = {"employeeNo": "5", "name": "Alice"}
    device.cards = {"1111": "5"}
    manager._run(manager._refresh_users)()
    manager._run(lambda: manager._load("5 - Alice"))()

    fill(manager, card_no="")
    manager._run(manager._save)()
    assert device.cards == {}


def test_save_requires_employee_number_and_name(manager: UserManager, device: FakeDevice):
    fill(manager, name="Alice")
    manager._run(manager._save)()
    assert result(manager).startswith("Error")
    assert device.users == {}


def test_invalid_date_is_reported_without_saving(manager: UserManager, device: FakeDevice):
    manager._set_always_valid(False)
    fill(manager, employee_no="5", name="Alice", valid_until="tomorrow")
    manager._run(manager._save)()
    assert "Invalid date" in result(manager)
    assert device.users == {}


def test_date_range_requires_both_start_and_end(manager: UserManager, device: FakeDevice):
    manager._set_always_valid(False)
    fill(manager, employee_no="5", name="Alice", valid_from="2030-01-01")
    manager._run(manager._save)()
    assert result(manager) == "Error: Start and end time are required unless Always valid is enabled"
    assert device.users == {}


def test_refresh_lists_all_the_pages_in_the_select_and_sensor(manager: UserManager, device: FakeDevice):
    for number in range(1, 71):
        device.users[str(number)] = {"employeeNo": str(number), "name": f"User {number}"}
    manager._run(manager._refresh_users)()

    options = manager._select._entity.options
    assert options[0] == NEW_USER and len(options) == 71
    manager._users_sensor.set_state.assert_called_with(70)
    manager._select.write_config.assert_called()


def test_selecting_a_user_fills_the_form_and_new_user_clears_it(manager: UserManager, device: FakeDevice):
    device.users["5"] = {"employeeNo": "5", "name": "Alice", "Valid": {"enable": True, "beginTime": "2030-01-01T08:00:00", "endTime": "2030-12-31T23:59:59"}}
    device.cards = {"1111": "5"}
    manager._run(manager._refresh_users)()
    manager._run(lambda: manager._load("5 - Alice"))()

    assert manager._form == {"employee_no": "5", "name": "Alice", "card_no": "1111",
                             "valid_from": "2030-01-01 08:00", "valid_until": "2030-12-31 23:59"}
    assert manager._always_valid is False
    manager._run(lambda: manager._load(NEW_USER))()
    assert all(value == "" for value in manager._form.values())
    assert manager._always_valid is True


def test_delete_removes_the_user_and_the_badges(manager: UserManager, device: FakeDevice):
    device.users = {"5": {"employeeNo": "5", "name": "Alice"}, "6": {"employeeNo": "6", "name": "Bob"}}
    device.cards = {"1111": "5", "2222": "6"}
    manager._run(manager._refresh_users)()
    fill(manager, employee_no="5")
    manager._run(manager._delete)()

    assert list(device.users) == ["6"]
    assert device.cards == {"2222": "6"}
    assert manager._form["employee_no"] == ""


def test_delete_of_an_unknown_user_does_nothing(manager: UserManager, device: FakeDevice):
    device.users = {"6": {"employeeNo": "6", "name": "Bob"}}
    fill(manager, employee_no="9")
    manager._run(manager._delete)()
    assert list(device.users) == ["6"]
    assert result(manager).startswith("Error")


def test_refused_request_is_reported(manager: UserManager, device: FakeDevice, mocker: MockerFixture):
    manager._doorbell._call_isapi.side_effect = lambda *args: json.dumps({"statusCode": 4, "subStatusCode": "employeeNoAlreadyExist"})
    fill(manager, employee_no="5", name="Alice")
    manager._run(manager._save)()
    assert result(manager) == "Error: employeeNoAlreadyExist"


def test_password_is_not_logged_by_isapi_calls(mocker: MockerFixture):
    from sdk import utils
    logged = []
    mocker.patch.object(utils.logger, "debug", side_effect=lambda *args: logged.append(args))
    mocker.patch.object(utils, "NET_DVR_XML_CONFIG_INPUT", side_effect=RuntimeError("stop here"))
    request_body = '{"UserInfo":{"name":"A","password":"s3cr\\"et"},"newPassword":"new-secret"}'
    with pytest.raises(RuntimeError):
        utils.call_ISAPI(mocker.Mock(), 1, "PUT", "/ISAPI/x", request_body)
    logged_request = " ".join(str(arg) for arg in logged[0])
    assert "s3cr" not in logged_request and "new-secret" not in logged_request
    assert logged_request.count("***") == 2


def test_time_conversions():
    assert parse_time("") is None
    assert parse_time("2030-12-31 23:59") == "2030-12-31T23:59:00"
    assert parse_time("2030-12-31T23:59:59") == "2030-12-31T23:59:59"
    assert format_time("2030-12-31T23:59:59") == "2030-12-31 23:59"
    assert format_time(None) == ""


def test_refresh_shows_which_door_passwords_are_configured(manager: UserManager):
    manager._run(manager._refresh_password_status)()

    manager._passwords_sensor.set_state.assert_called_with(2)
    attributes = manager._passwords_sensor.set_attributes.call_args.args[0]
    assert attributes == {
        "configured": ["engineering", "public1"],
        "not_configured": ["setupAlarm", "public2"],
        "slots": [
            {"password_type": "engineering", "configured": True, "locks": [], "remarks": ""},
            {"password_type": "setupAlarm", "configured": False, "locks": [], "remarks": ""},
            {"password_type": "public1", "configured": True, "locks": ["Lock 1", "Lock 2"], "remarks": "Front entrance"},
            {"password_type": "public2", "configured": False, "locks": [], "remarks": ""},
        ],
    }
    assert result(manager) == "2 door password slots configured"


def test_refreshing_users_does_not_refresh_door_password_status(manager: UserManager, device: FakeDevice):
    manager._run(manager._refresh_users)()
    assert not any(url.endswith("/PrivilegePasswordStatus") for _, url, _ in device.calls)
    manager._run(manager._refresh_password_status)()
    assert any(url.endswith("/PrivilegePasswordStatus") for _, url, _ in device.calls)


def test_saving_a_door_password_sends_the_selected_slot_locks_and_remarks(manager: UserManager, device: FakeDevice):
    manager._run(manager._refresh_password_status)()
    manager._run(lambda: manager._load_password_slot("Public 1"))()
    manager._set_password_field("new_password", "2468")
    manager._set_password_field("remarks", "Front entrance")
    manager._set_password_lock_from_payload("1", "ON")
    manager._set_password_lock_from_payload("0", "ON")

    manager._run(manager._save_password_slot)()

    assert device.password_updates == [{
        "passwordType": 9,
        "newPassword": "2468",
        "lockIDList": [1, 0],
        "passwordAlias": "Front entrance",
    }]
    assert manager._password_form["new_password"] == ""
    assert result(manager) == "Saved Public 1 door password"


def test_door_password_save_validates_the_device_password_length(manager: UserManager, device: FakeDevice):
    manager._run(manager._refresh_password_status)()
    manager._run(lambda: manager._load_password_slot("Public 1"))()
    manager._set_password_field("new_password", "123")
    manager._set_password_lock_from_payload("1", "ON")

    manager._run(manager._save_password_slot)()

    assert device.password_updates == []
    assert result(manager) == "Error: Door password must be 4-6 characters"


def test_unsupported_door_passwords_are_reported_separately(manager: UserManager, device: FakeDevice):
    call = device.call
    device.call = lambda method, url, body="": "not xml" if url.endswith("/PrivilegePasswordStatus") else call(method, url, body)
    manager._doorbell._call_isapi.side_effect = device.call
    device.users["5"] = {"employeeNo": "5", "name": "Alice"}
    manager._run(manager._refresh_users)()
    assert result(manager) == "1 users"
    manager._run(manager._refresh_password_status)()
    assert result(manager) == "Error: Unable to read door password status"


def test_garbage_dates_of_the_device_are_shown_as_empty(manager: UserManager, device: FakeDevice):
    device.users["9"] = {"employeeNo": "9", "name": "Pierre", "Valid": {"enable": True, "beginTime": "2023-06-21T 00:00:00", "endTime": "NaN-aN-aNTaN:aN:aN"}}
    manager._run(manager._refresh_users)()
    manager._run(lambda: manager._load("9 - Pierre"))()
    assert manager._form["valid_from"] == "2023-06-21 00:00"
    assert manager._form["valid_until"] == ""
    assert format_time("NaN-aN-aNTaN:aN:aN") == ""


def test_save_does_not_send_the_read_only_fields_of_the_search(manager: UserManager, device: FakeDevice):
    device.users["6"] = {"employeeNo": "6", "name": "Fabio", "RightPlan": [{"doorNo": 1}], "roomNumber": 1, "callNumbers": ["1-1-1-1"],
                         "numOfFace": 0, "numOfFP": 0, "numOfCard": 1, "dynamicCode": "NULL", "localUIRight": False}
    manager._run(manager._refresh_users)()
    fill(manager, employee_no="6", name="Fabio P")
    manager._run(manager._save)()

    sent = [body for method, url, body in device.calls if "UserInfo/SetUp" in url][0]["UserInfo"]
    assert sent["name"] == "Fabio P" and sent["roomNumber"] == 1 and sent["callNumbers"] == ["1-1-1-1"]
    assert not {"numOfFace", "numOfFP", "numOfCard", "dynamicCode"} & set(sent)
