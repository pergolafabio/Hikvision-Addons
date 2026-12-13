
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


def test_backlight_mode_loads_initial_state_from_device(mock_doorbell: Doorbell, mocker: MockerFixture):
    mock_doorbell._type = DeviceType.OUTDOOR
    mock_doorbell._call_isapi.return_value = '{"backlightMode":"auto","customBacklightTime":{},"hostSyncEnabled":true}'
    registry = Registry()
    registry[0] = mock_doorbell

    mocker.patch("mqtt_input.extract_device_info", return_value=DeviceInfo(name="test", identifiers="id"))
    mocker.patch("mqtt.get_shared_client", return_value=Client())
    mocker.patch("mqtt_input.Button")
    mocker.patch("mqtt_input.Text")
    mocker.patch("mqtt_input.Image")
    mocker.patch("mqtt_input.UserManager.is_users_supported", return_value=False)
    mocker.patch("mqtt_input.UserManager.is_passwords_supported", return_value=False)
    select_mock = mocker.Mock()
    mocker.patch("mqtt_input.Select", return_value=select_mock)

    mqtt_input = MQTTInput(AppConfig.MQTT(host="localhost"), registry)

    mock_doorbell._call_isapi.assert_called_with("GET", "/ISAPI/VideoIntercom/SubModuleBacklight?format=json")
    select_mock.select_option.assert_called_once_with("auto")
    assert mqtt_input._sensors[mock_doorbell]["backlight_mode"] is select_mock


def test_volume_sliders_load_capabilities_and_update_device(mock_doorbell: Doorbell, mocker: MockerFixture):
    mock_doorbell._type = DeviceType.OUTDOOR
    mock_doorbell.get_audio_out_capabilities.return_value = {
        "volume": {"value": 9, "min": 0, "max": 10},
        "talkVolume": {"value": 10, "min": 0, "max": 10},
    }
    mock_doorbell._call_isapi.return_value = '{"backlightMode":"auto"}'
    registry = Registry()
    registry[0] = mock_doorbell

    mocker.patch("mqtt_input.extract_device_info", return_value=DeviceInfo(name="test", identifiers="id"))
    mocker.patch("mqtt.get_shared_client", return_value=Client())
    mocker.patch("mqtt_input.Button")
    mocker.patch("mqtt_input.Text")
    mocker.patch("mqtt_input.Image")
    mocker.patch("mqtt_input.Select")
    mocker.patch("mqtt_input.UserManager.is_users_supported", return_value=False)
    mocker.patch("mqtt_input.UserManager.is_passwords_supported", return_value=False)
    sliders = []
    mocker.patch("mqtt_input.Number", side_effect=lambda *args, **kwargs: sliders.append((args[0].entity, mocker.Mock())) or sliders[-1][1])

    mqtt_input = MQTTInput(AppConfig.MQTT(host="localhost"), registry)

    assert len(sliders) == 2
    assert sliders[0][0].name == "Audio output volume" and sliders[0][0].min == 0 and sliders[0][0].max == 10
    sliders[0][1].set_value.assert_called_once_with(9)
    assert sliders[1][0].name == "Talk volume" and sliders[1][0].min == 0 and sliders[1][0].max == 10
    sliders[1][1].set_value.assert_called_once_with(10)

    # Moving the audio output slider calls set_audio_out_volume(volume=4)
    msg = type("Msg", (), {"payload": b"4", "topic": "hmd/number/Test-doorbell/Audio-output-volume/command"})()
    mqtt_input._volume_callback("volume", "audio_output_volume")(None, mock_doorbell, msg)
    mock_doorbell.set_audio_out_volume.assert_called_once_with(volume=4)
    sliders[0][1].set_value.assert_called_with(4)


def test_motion_detection_switch_and_sensitivity_slider(mock_doorbell: Doorbell, mocker: MockerFixture):
    mock_doorbell._type = DeviceType.OUTDOOR
    mock_doorbell.get_audio_out_capabilities.return_value = None
    mock_doorbell.get_motion_detection_settings.return_value = {
        "enabled": True, "sensitivity": 6, "sensitivity_min": 0, "sensitivity_max": 6,
    }
    mock_doorbell._call_isapi.return_value = '{"backlightMode":"auto"}'
    registry = Registry()
    registry[0] = mock_doorbell

    mocker.patch("mqtt_input.extract_device_info", return_value=DeviceInfo(name="test", identifiers="id"))
    mocker.patch("mqtt.get_shared_client", return_value=Client())
    mocker.patch("mqtt_input.Button")
    mocker.patch("mqtt_input.Text")
    mocker.patch("mqtt_input.Image")
    mocker.patch("mqtt_input.Select")
    mocker.patch("mqtt_input.UserManager.is_users_supported", return_value=False)
    mocker.patch("mqtt_input.UserManager.is_passwords_supported", return_value=False)
    switch_mock = mocker.Mock()
    mocker.patch("mqtt_input.Switch", return_value=switch_mock)
    slider_mock = mocker.Mock()
    number_cls = mocker.patch("mqtt_input.Number", return_value=slider_mock)

    mqtt_input = MQTTInput(AppConfig.MQTT(host="localhost"), registry)

    switch_mock.on.assert_called_once()
    assert number_cls.call_args.args[0].entity.max == 6
    slider_mock.set_value.assert_called_once_with(6)

    msg = type("Msg", (), {"payload": b"OFF", "topic": "hmd/switch/Test-doorbell/Motion-detection/command"})()
    mqtt_input._motion_detection_callback(None, mock_doorbell, msg)
    mock_doorbell.set_motion_detection.assert_called_once_with(False)
    switch_mock.off.assert_called_once()

    sens_msg = type("Msg", (), {"payload": b"3", "topic": "hmd/number/Test-doorbell/Motion-sensitivity/command"})()
    mqtt_input._motion_sensitivity_callback(None, mock_doorbell, sens_msg)
    mock_doorbell.set_motion_sensitivity.assert_called_once_with(3)
    slider_mock.set_value.assert_called_with(3)
