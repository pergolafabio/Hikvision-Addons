
from ctypes import CDLL, c_char_p, cast, string_at
import os
from pathlib import Path

import pytest
from doorbell import Doorbell
from sdk.utils import SDKLogLevel, SDKConfig, call_ISAPI, loadSDK, setupFunctionTypes, setupSDK, shutdownSDK


def test_loadSDK():
    sdk = loadSDK()
    assert sdk is not None


def test_setupFunctionTypes():
    sdk = loadSDK()
    setupFunctionTypes(sdk)


def test_shutdownSDK():
    sdk = loadSDK()
    shutdownSDK(sdk)


def test_setupSDK():
    sdk = loadSDK()
    setupSDK(sdk)


def test_setupSDK_with_config(tmp_path: Path):
    sdk = loadSDK()
    config: SDKConfig = {
        'log_level': SDKLogLevel.INFO,
        'log_dir': str(tmp_path)
    }
    setupSDK(sdk, config)


def test_setupSDK_with_debug(tmp_path: Path):
    sdk = loadSDK()
    config: SDKConfig = {
        'log_level': SDKLogLevel.DEBUG,
        'log_dir': str(tmp_path)
    }
    setupSDK(sdk, config)


def test_setupSDK_with_folder(tmp_path: Path):
    sdk = loadSDK()
    config: SDKConfig = {
        'log_level': SDKLogLevel.DEBUG,
        'log_dir': str(tmp_path)
    }
    setupSDK(sdk, config)


def test_setupSDK_with_dev_null():
    sdk = loadSDK()
    config: SDKConfig = {
        'log_level': SDKLogLevel.DEBUG,
        'log_dir': '/dev/null'
    }
    setupSDK(sdk, config)


@pytest.mark.skipif(os.environ.get("CI") is not None, reason="Cannot run inside CI pipeline")
def test_call_ISAPI(sdk: CDLL, doorbell: Doorbell):
    doorbell.authenticate()
    output = call_ISAPI(sdk, doorbell.user_id, "GET", "/ISAPI/System/DeviceInfo")

    outputBuffer = output.lpOutBuffer
    output_char_p = cast(outputBuffer, c_char_p)
    response_body = output_char_p.value.decode("utf-8")  # type: ignore

    assert output is not None
    assert len(response_body) > 1


def test_call_ISAPI_sends_the_body_as_utf8(mocker):
    sdk = mocker.Mock()
    sent = {}

    def fake_config(user_id, input_struct, output_struct):
        sent['body'] = string_at(input_struct.lpInBuffer, input_struct.dwInBufferSize)
        sent['url'] = string_at(input_struct.lpRequestUrl)
        return True

    sdk.NET_DVR_STDXMLConfig.side_effect = fake_config
    body = '{"name":"Andreas__Schlüssel alt"}'

    call_ISAPI(sdk, 1, "PUT", "/ISAPI/AccessControl/UserInfo/Modify?format=json", body)

    assert sent['body'] == body.encode('utf-8')
    assert sent['url'] == b"PUT /ISAPI/AccessControl/UserInfo/Modify?format=json"
