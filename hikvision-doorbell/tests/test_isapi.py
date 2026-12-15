"""The ISAPI requests sent through aiohikvision, with a stand-in for its link to the device"""
import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from aiohikvision import BadCredentials, DeviceRejected, Forbidden, LockedOut, NotIsapi, Unreachable, Unsupported
from aiohikvision.isapi.wire.faults import AuthHiccup
from pytest_mock import MockerFixture

import isapi
from config import AppConfig
from doorbell import Doorbell
from isapi import IsapiClient, IsapiError
from sdk.utils import SDKError


class FakeLink:
    """Keeps what it is asked, and answers `answer` or raises it"""

    made: list["FakeLink"] = []
    answer: object = "<ok/>"

    def __init__(self, session, endpoint, username, password, *, trusted):
        self.session = session
        self.endpoint = endpoint
        self.account = (username, password)
        self.trusted = trusted
        self.calls: list[tuple] = []
        self.closed = False
        FakeLink.made.append(self)

    async def call(self, method, path, *, body, content_type):
        self.calls.append((method, path, body, content_type))
        self.thread = threading.current_thread().name
        if isinstance(FakeLink.answer, BaseException):
            raise FakeLink.answer
        if FakeLink.answer is None:
            await asyncio.sleep(3600)
        return SimpleNamespace(text=FakeLink.answer)

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def link(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(isapi, "SdkLink", FakeLink)
    monkeypatch.setattr(FakeLink, "made", [])
    monkeypatch.setattr(FakeLink, "answer", "<ok/>")
    return FakeLink


@pytest.fixture
def client():
    client = IsapiClient("192.0.2.10", 8000, "admin", "password")
    yield client
    client.close()


def caused_by(cause: BaseException) -> Unreachable:
    """What the library raises for a failure of the network"""
    err = Unreachable("no answer")
    err.__cause__ = cause
    return err


def test_one_session_for_every_request(client: IsapiClient, link):
    assert client.call("GET", "/ISAPI/System/deviceInfo") == "<ok/>"
    client.call("GET", "/ISAPI/System/IO/outputs")

    assert len(link.made) == 1
    assert (link.made[0].endpoint.host, link.made[0].endpoint.port) == ("192.0.2.10", 8000)
    assert link.made[0].account == ("admin", "password")
    assert link.made[0].thread == "aiohikvision"


@pytest.mark.parametrize("body, sent, content_type", [
    ("", None, "application/xml; charset=UTF-8"),
    ("<a>ü</a>", "<a>ü</a>", "application/xml; charset=UTF-8"),
    ('{"a": 1}', '{"a": 1}', "application/json"),
])
def test_body(client: IsapiClient, link, body, sent, content_type):
    client.call("put", "/ISAPI/X", body)

    assert link.made[0].calls == [("PUT", "/ISAPI/X", sent, content_type)]


@pytest.mark.parametrize("raised, code", [
    (Unsupported("notSupport"), 23),
    (caused_by(ConnectionRefusedError()), 7),
    (caused_by(TimeoutError()), 10),
    (caused_by(ConnectionResetError()), 10),
    (caused_by(EOFError()), 10),
    (BadCredentials("wrong"), 1),
    (AuthHiccup("refused"), 1),
    (LockedOut("locked"), 153),
    (Forbidden("lowPrivilege"), 2),
    (DeviceRejected("Device Busy", 503, "deviceBusy"), 24),
    (DeviceRejected("Device Error", 500, "deviceError", status_code=3), 29),
    (NotIsapi(), 11),
])
def test_errors_have_the_numbers_of_the_sdk(client: IsapiClient, link, raised, code):
    link.answer = raised

    with pytest.raises(SDKError) as err:
        client.call("GET", "/ISAPI/X")

    assert err.value.args[:2] == ("Error while calling ISAPI /ISAPI/X", code)
    assert err.value.args[2].startswith(type(raised).__name__)


def test_says_the_detail_of_the_device(client: IsapiClient, link):
    link.answer = DeviceRejected("Invalid Content", 400, "badParameters")

    with pytest.raises(IsapiError, match="DeviceRejected: Invalid Content badParameters"):
        client.call("GET", "/ISAPI/X")


def test_a_caller_never_waits_forever(client: IsapiClient, link, monkeypatch: pytest.MonkeyPatch):
    link.answer = None
    monkeypatch.setattr(isapi, "CALL_WITHIN", 0.05)

    with pytest.raises(IsapiError) as err:
        client.call("GET", "/ISAPI/X")

    assert err.value.args[1] == 10


def test_called_from_the_main_loop(client: IsapiClient):
    """The sensors call ISAPI inside coroutines of the main loop"""
    async def sensor():
        return client.call("GET", "/ISAPI/X")

    assert asyncio.run(sensor()) == "<ok/>"


def test_close_ends_the_session_and_a_request_opens_another(client: IsapiClient, link):
    client.close()
    assert link.made == []

    client.call("GET", "/ISAPI/X")
    client.close()
    assert link.made[0].closed
    assert link.made[0].session.closed

    client.call("GET", "/ISAPI/X")
    assert len(link.made) == 2


def test_closed_by_the_garbage_collector_in_the_thread_of_the_requests(client: IsapiClient, link):
    """Waiting for its own thread would block every request of the add-on"""
    client.call("GET", "/ISAPI/X")

    async def collected():
        client.close()

    asyncio.run_coroutine_threadsafe(collected(), isapi._background_loop()).result(5)
    client.call("GET", "/ISAPI/X")

    assert link.made[0].closed


def test_secrets_stay_out_of_the_log(link, mocker: MockerFixture):
    debug = mocker.patch("isapi.logger.debug")
    link.answer = json.dumps({"cardNo": "1234567890"})
    client = IsapiClient("192.0.2.10", 8000, "admin", "password", redact_cards=True)

    answer = client.call("PUT", "/ISAPI/X", json.dumps({"newPassword": "hunter2", "cardNo": "1234567890"}))
    client.close()

    assert "1234567890" in answer
    assert "hunter2" not in str(debug.call_args_list)
    assert "1234567890" not in str(debug.call_args_list)


class TestDoorbell:
    @pytest.fixture
    def make_doorbell(self, mocker: MockerFixture):
        def make(**options) -> Doorbell:
            config = AppConfig.Doorbell(name="test", ip="192.0.2.10", username="admin", password="password", **options)
            doorbell = Doorbell(0, config, mocker.Mock())
            doorbell.user_id = 0
            return doorbell

        return make

    def test_through_aiohikvision_when_asked(self, make_doorbell, link):
        doorbell = make_doorbell(aiohikvision=True)

        assert doorbell._call_isapi("GET", "/ISAPI/X") == "<ok/>"
        doorbell._sdk.NET_DVR_STDXMLConfig.assert_not_called()

        doorbell.logout()
        assert link.made[0].closed
        doorbell._sdk.NET_DVR_Logout_V30.assert_called_with(0)

    def test_through_the_sdk_by_default(self, make_doorbell, link):
        doorbell = make_doorbell()

        assert doorbell._call_isapi("GET", "/ISAPI/X") == ""
        doorbell._sdk.NET_DVR_STDXMLConfig.assert_called_once()
        assert link.made == []

    def test_reboot_without_an_answer_is_no_error(self, make_doorbell, link):
        link.answer = caused_by(TimeoutError())
        make_doorbell(aiohikvision=True).reboot_device()

    def test_reboot_refused_is_an_error(self, make_doorbell, link):
        link.answer = Unsupported("notSupport")
        with pytest.raises(SDKError):
            make_doorbell(aiohikvision=True).reboot_device()
