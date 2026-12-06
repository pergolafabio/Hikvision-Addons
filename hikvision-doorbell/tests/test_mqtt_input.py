
import pytest
from pytest_mock import MockerFixture
from config import AppConfig
from doorbell import DeviceType, Doorbell, Registry
from mqtt_input import MQTTInput
from ha_mqtt_discoverable import DeviceInfo
from paho.mqtt.client import Client


@pytest.fixture
def mock_doorbell(mocker: MockerFixture) -> Doorbell:
    # Create a fake doorbell
    mocked_doorbell = mocker.patch('doorbell.Doorbell')
    mocked_doorbell._type = DeviceType.INDOOR
    mocked_doorbell._config.name = "Test doorbell"
    mocked_doorbell._device_info.serialNumber = lambda: "123"

    return mocked_doorbell


def test_init(mock_doorbell: Doorbell, mocker: MockerFixture):
    registry = Registry()

    registry[0] = mock_doorbell
    
    # Mock call to get DeviceInfo
    extract_device_info = mocker.patch('mqtt_input.extract_device_info', autospec=True)
    dev_info = DeviceInfo(name="test", identifiers="id")
    extract_device_info.return_value = dev_info
    
    # Mock the client and the entities so no MQTT connection is made
    mocker.patch("mqtt.get_shared_client", return_value=Client())
    mocker.patch("mqtt_input.Button")
    mocker.patch("mqtt_input.Text")
    mocker.patch("mqtt_input.Image")

    # Fake MQTT settings
    mqtt_config = AppConfig.MQTT(host="localhost")

    input = MQTTInput(mqtt_config, registry)
    assert input is not None


def _send_isapi_text(mocker: MockerFixture, mock_doorbell: Doorbell, text: str):
    """Run the ISAPI input callback with a fake MQTT message and return the mocked doorbell"""
    mqtt_input = object.__new__(MQTTInput)
    mqtt_input._sensors = {mock_doorbell: {'isapi_text': mocker.Mock()}}
    mocker.patch.object(MQTTInput, '_get_doorbell_from_args', return_value=mock_doorbell)
    message = mocker.Mock()
    message.payload = text.encode('utf-8')
    mock_doorbell._call_isapi.return_value = "ok"
    mqtt_input._isapi_input_callback(None, mock_doorbell, message)
    return mock_doorbell


def test_isapi_input_keeps_spaces_and_unicode_in_body(mock_doorbell: Doorbell, mocker: MockerFixture):
    body = '{"UserInfo":{"employeeNo":"00000003","name":"Andreas__Schlüssel alt"}}'
    doorbell = _send_isapi_text(mocker, mock_doorbell, f'PUT /ISAPI/AccessControl/UserInfo/Modify?format=json {body}')
    doorbell._call_isapi.assert_called_once_with('PUT', '/ISAPI/AccessControl/UserInfo/Modify?format=json', body)


def test_isapi_input_without_body(mock_doorbell: Doorbell, mocker: MockerFixture):
    doorbell = _send_isapi_text(mocker, mock_doorbell, 'GET /ISAPI/System/deviceInfo')
    doorbell._call_isapi.assert_called_once_with('GET', '/ISAPI/System/deviceInfo', '')
