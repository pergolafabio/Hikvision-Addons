import json
import threading

import pytest
from ha_mqtt_discoverable import DeviceInfo, Settings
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
<passwordInfoList><passwordInfo><passwordType>public1</passwordType><lockIDList>1</lockIDList></passwordInfo></passwordInfoList>
</PrivilegePasswordStatus>"""


class FakeDevice:
    """Behaves like the ISAPI of a door station, keeping its users and badges"""

    def __init__(self):
        self.users: dict[str, dict] = {}
        self.cards: dict[str, str] = {}
        """Employee number of each badge number"""
        self.calls: list[tuple[str, str, dict]] = []

    def call(self, method: str, url: str, body: str = "") -> str:
        data = json.loads(body) if body else {}
        self.calls.append((method, url, data))
        ok = json.dumps({"statusCode": 1, "statusString": "OK", "subStatusCode": "ok"})
        if url.endswith("/PrivilegePasswordStatus"):
            return PASSWORD_STATUS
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
    mocker.patch("user_management.get_mqtt_settings", return_value=Settings.MQTT(host="localhost"))
    for entity in ("Text", "Select", "Button", "Sensor"):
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


def test_users_are_in_a_separate_device_linked_to_the_doorbell(manager: UserManager):
    assert manager._device.name == "Front door Users"
    assert manager._device.identifiers == "serial-users"
    assert manager._device.via_device == "serial"


def test_entities_are_available_as_the_doorbell(manager: UserManager):
    assert manager._select.doorbell_name == "Front door"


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


def test_save_sets_the_password_and_clears_it(manager: UserManager, device: FakeDevice):
    fill(manager, employee_no="5", name="Alice", password="1234")
    manager._run(manager._save)()

    assert device.users["5"]["password"] == "1234"
    assert manager._form["password"] == ""
    # Only the mask was published, never the password
    shown = [call.args[0] for call in manager._texts["password"].set_text.call_args_list]
    assert "1234" not in shown and "********" in shown


def test_save_keeps_the_fields_of_the_user_that_are_not_in_the_form(manager: UserManager, device: FakeDevice):
    device.users["5"] = {"employeeNo": "5", "name": "Alice", "doorRight": "2", "RightPlan": [{"doorNo": 2, "planTemplateNo": "3"}]}
    manager._run(manager._refresh)()
    fill(manager, employee_no="5", name="Alice B")
    manager._run(manager._save)()

    assert device.users["5"]["name"] == "Alice B"
    assert device.users["5"]["doorRight"] == "2"
    assert device.users["5"]["RightPlan"] == [{"doorNo": 2, "planTemplateNo": "3"}]


def test_changing_the_badge_replaces_it(manager: UserManager, device: FakeDevice):
    device.users["5"] = {"employeeNo": "5", "name": "Alice"}
    device.cards = {"1111": "5"}
    manager._run(manager._refresh)()
    manager._run(lambda: manager._load("5 - Alice"))()
    assert manager._form["card_no"] == "1111"

    fill(manager, card_no="2222")
    manager._run(manager._save)()
    assert device.cards == {"2222": "5"}


def test_clearing_the_badge_removes_it(manager: UserManager, device: FakeDevice):
    device.users["5"] = {"employeeNo": "5", "name": "Alice"}
    device.cards = {"1111": "5"}
    manager._run(manager._refresh)()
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
    fill(manager, employee_no="5", name="Alice", valid_until="tomorrow")
    manager._run(manager._save)()
    assert "Invalid date" in result(manager)
    assert device.users == {}


def test_refresh_lists_all_the_pages_in_the_select_and_sensor(manager: UserManager, device: FakeDevice):
    for number in range(1, 71):
        device.users[str(number)] = {"employeeNo": str(number), "name": f"User {number}"}
    manager._run(manager._refresh)()

    options = manager._select._entity.options
    assert options[0] == NEW_USER and len(options) == 71
    manager._users_sensor.set_state.assert_called_with(70)
    manager._select.write_config.assert_called()


def test_selecting_a_user_fills_the_form_and_new_user_clears_it(manager: UserManager, device: FakeDevice):
    device.users["5"] = {"employeeNo": "5", "name": "Alice", "Valid": {"enable": True, "beginTime": "2030-01-01T08:00:00", "endTime": "2030-12-31T23:59:59"}}
    device.cards = {"1111": "5"}
    fill(manager, password="secret")
    manager._run(manager._refresh)()
    manager._run(lambda: manager._load("5 - Alice"))()

    assert manager._form == {"employee_no": "5", "name": "Alice", "card_no": "1111",
                             "valid_from": "2030-01-01 08:00", "valid_until": "2030-12-31 23:59", "password": ""}
    manager._run(lambda: manager._load(NEW_USER))()
    assert all(value == "" for value in manager._form.values())


def test_delete_removes_the_user_and_the_badges(manager: UserManager, device: FakeDevice):
    device.users = {"5": {"employeeNo": "5", "name": "Alice"}, "6": {"employeeNo": "6", "name": "Bob"}}
    device.cards = {"1111": "5", "2222": "6"}
    manager._run(manager._refresh)()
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
    with pytest.raises(RuntimeError):
        utils.call_ISAPI(mocker.Mock(), 1, "PUT", "/ISAPI/x", '{"UserInfo":{"name":"A","password":"s3cr\\"et"}}')
    assert "s3cr" not in " ".join(str(arg) for arg in logged[0])


def test_time_conversions():
    assert parse_time("") is None
    assert parse_time("2030-12-31 23:59") == "2030-12-31T23:59:00"
    assert parse_time("2030-12-31T23:59:59") == "2030-12-31T23:59:59"
    assert format_time("2030-12-31T23:59:59") == "2030-12-31 23:59"
    assert format_time(None) == ""


def test_refresh_shows_which_door_passwords_are_configured(manager: UserManager):
    manager._run(manager._refresh)()

    manager._passwords_sensor.set_state.assert_called_with(2)
    attributes = manager._passwords_sensor.set_attributes.call_args.args[0]
    assert attributes == {"configured": ["engineering", "public1"], "not_configured": ["setupAlarm", "public2"]}


def test_unsupported_door_passwords_do_not_break_the_refresh(manager: UserManager, device: FakeDevice):
    call = device.call
    device.call = lambda method, url, body="": "not xml" if url.endswith("/PrivilegePasswordStatus") else call(method, url, body)
    manager._doorbell._call_isapi.side_effect = device.call
    device.users["5"] = {"employeeNo": "5", "name": "Alice"}
    manager._run(manager._refresh)()
    assert result(manager) == "1 users"


def test_garbage_dates_of_the_device_are_shown_as_empty(manager: UserManager, device: FakeDevice):
    device.users["9"] = {"employeeNo": "9", "name": "Pierre", "Valid": {"enable": True, "beginTime": "2023-06-21T 00:00:00", "endTime": "NaN-aN-aNTaN:aN:aN"}}
    manager._run(manager._refresh)()
    manager._run(lambda: manager._load("9 - Pierre"))()
    assert manager._form["valid_from"] == "2023-06-21 00:00"
    assert manager._form["valid_until"] == ""
    assert format_time("NaN-aN-aNTaN:aN:aN") == ""


def test_save_does_not_send_the_read_only_fields_of_the_search(manager: UserManager, device: FakeDevice):
    device.users["6"] = {"employeeNo": "6", "name": "Fabio", "RightPlan": [{"doorNo": 1}], "roomNumber": 1, "callNumbers": ["1-1-1-1"],
                         "numOfFace": 0, "numOfFP": 0, "numOfCard": 1, "dynamicCode": "NULL", "localUIRight": False}
    manager._run(manager._refresh)()
    fill(manager, employee_no="6", name="Fabio P")
    manager._run(manager._save)()

    sent = [body for method, url, body in device.calls if "UserInfo/SetUp" in url][0]["UserInfo"]
    assert sent["name"] == "Fabio P" and sent["roomNumber"] == 1 and sent["callNumbers"] == ["1-1-1-1"]
    assert not {"numOfFace", "numOfFP", "numOfCard", "dynamicCode"} & set(sent)
