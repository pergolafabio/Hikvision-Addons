import json
import os
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from loguru import logger

import pytest
from pytest_mock import MockerFixture
from config import AppConfig
from doorbell import Doorbell
from intercom import IntercomClient
from errors import DeviceError


@pytest.fixture
def mock_doorbell(mocker: MockerFixture) -> Doorbell:
    """A doorbell whose device answers nothing until a test says what"""
    config = AppConfig.Doorbell(name="test", ip="192.0.2.10", username="admin", password="password")
    doorbell = Doorbell(0, config)
    doorbell._client = mocker.Mock(spec=IntercomClient)
    doorbell._client.count_outputs.side_effect = DeviceError("no", 23, "no")
    return doorbell


@pytest.mark.skipif(os.environ.get("CI") is not None, reason="Cannot run inside CI pipeline")
class TestRealDoorbell:

    def test_connect(self):
        config = AppConfig.Doorbell(name="test", ip="192.168.0.1", username="admin", password="password")
        a = Doorbell(0, config)
        with pytest.raises(RuntimeError):
            a.authenticate()

    def test_listening(self, doorbell: Doorbell):
        doorbell.authenticate()
        doorbell.listen(lambda alarm: None, lambda online: None)

    def test_call_isapi(self, doorbell: Doorbell):
        doorbell.authenticate()
        result = doorbell._call_isapi("GET", "/ISAPI/System/IO/outputs")
        assert len(result) != 0

        root = ET.fromstring(result)

        assert 'IOOutputPortList' in root.tag

    def test_get_num_outputs(self, doorbell: Doorbell):
        doorbell.authenticate()
        outputs = doorbell.get_num_outputs()
        print(outputs)
        assert outputs is not None
    
    def test_get_device_info(self, doorbell: Doorbell):
        doorbell.authenticate()
        info = doorbell.get_device_info()
        print(info)
        assert info is not None

    def test_get_call_status(self, doorbell: Doorbell):
        doorbell.authenticate()
        pytest.skip("This API is still experimental")
        logger.info("Getting the call status")
        status = doorbell.get_call_status()
        logger.info("Call status {}", status)

    def test_reboot(self, doorbell: Doorbell):
        '''This test reboots the doorbell!'''
        doorbell.authenticate()
        pytest.skip("This will reboot the doorbell!")

        doorbell.reboot_device()


class TestGetNumOutputs:
    def test_user_config(self, mock_doorbell: Doorbell):
        '''If the user manually specifies the number of outputs, use it'''
        mock_doorbell._config.output_relays = 1

        assert mock_doorbell.get_num_outputs() == 1

    def test_device_ability(self, mock_doorbell: Doorbell):
        mock_doorbell._client.count_outputs.side_effect = None
        mock_doorbell._client.count_outputs.return_value = 2

        assert mock_doorbell.get_num_outputs() == 2

    def test_isapi_io_outputs(self, mock_doorbell: Doorbell):
        mock_doorbell._client.call.return_value = Path("tests/assets/isapi_system_io_outputs.xml").read_text()

        assert mock_doorbell.get_num_outputs() == 2

    def test_isapi_remote_control(self, mock_doorbell: Doorbell):
        """Fallback to another ISAPI endpoint"""
        mock_doorbell._client.call.side_effect = [
            DeviceError("no", 23, "no"), Path("tests/assets/isapi_remotecontrol_capabilities.xml").read_text()]

        assert mock_doorbell.get_num_outputs() == 2

    def test_no_methods_available(self, mock_doorbell: Doorbell):
        mock_doorbell._client.call.side_effect = DeviceError("no", 23, "no")

        assert mock_doorbell.get_num_outputs() == 1


class TestGetUserName:
    def test_found(self, mock_doorbell: Doorbell, mocker: MockerFixture):
        response = json.dumps({"UserInfoSearch": {"responseStatusStrg": "OK", "numOfMatches": 1,
                                                  "UserInfo": [{"employeeNo": "2", "name": "Bob"}]}})
        call_isapi = mocker.patch.object(mock_doorbell, '_call_isapi', return_value=response)

        assert mock_doorbell.get_user_name("2") == "Bob"
        method, url, body = call_isapi.call_args.args
        assert (method, url) == ("POST", "/ISAPI/AccessControl/UserInfo/Search?format=json")
        assert json.loads(body)["UserInfoSearchCond"]["EmployeeNoList"] == [{"employeeNo": "2"}]

    def test_not_found(self, mock_doorbell: Doorbell, mocker: MockerFixture):
        response = json.dumps({"UserInfoSearch": {"responseStatusStrg": "NO MATCH", "numOfMatches": 0}})
        mocker.patch.object(mock_doorbell, '_call_isapi', return_value=response)

        assert mock_doorbell.get_user_name("9") is None

    def test_not_supported(self, mock_doorbell: Doorbell, mocker: MockerFixture):
        mocker.patch.object(mock_doorbell, '_call_isapi', side_effect=DeviceError("not supported", 23, "not supported"))

        assert mock_doorbell.get_user_name("1") is None

    def test_invalid_response(self, mock_doorbell: Doorbell, mocker: MockerFixture):
        mocker.patch.object(mock_doorbell, '_call_isapi', return_value="")

        assert mock_doorbell.get_user_name("1") is None


class TestGetCardEmployeeNo:
    def test_found(self, mock_doorbell: Doorbell, mocker: MockerFixture):
        response = json.dumps({"CardInfoSearch": {"responseStatusStrg": "OK", "numOfMatches": 1,
                                                  "CardInfo": [{"employeeNo": "1", "cardNo": "1234567890", "cardType": "normalCard"}]}})
        call_isapi = mocker.patch.object(mock_doorbell, '_call_isapi', return_value=response)

        assert mock_doorbell.get_card_employee_no("1234567890") == "1"
        method, url, body = call_isapi.call_args.args
        assert (method, url) == ("POST", "/ISAPI/AccessControl/CardInfo/Search?format=json")
        assert json.loads(body)["CardInfoSearchCond"]["CardNoList"] == [{"cardNo": "1234567890"}]

    def test_not_found(self, mock_doorbell: Doorbell, mocker: MockerFixture):
        response = json.dumps({"CardInfoSearch": {"responseStatusStrg": "NO MATCH", "numOfMatches": 0}})
        mocker.patch.object(mock_doorbell, '_call_isapi', return_value=response)

        assert mock_doorbell.get_card_employee_no("123") is None

    def test_not_supported(self, mock_doorbell: Doorbell, mocker: MockerFixture):
        mocker.patch.object(mock_doorbell, '_call_isapi', side_effect=DeviceError("not supported", 23, "not supported"))

        assert mock_doorbell.get_card_employee_no("123") is None
