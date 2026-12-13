"""Hikvision HCNetSDK ctypes loader and ISAPI helper."""

from __future__ import annotations

from ctypes import (
    CDLL,
    POINTER,
    Structure,
    addressof,
    byref,
    c_char,
    c_char_p,
    c_int,
    c_long,
    c_void_p,
    cdll,
    create_string_buffer,
    sizeof,
)
from enum import IntEnum
import logging
import os
import platform
import re
from typing import Optional, TypedDict

from .hcnetsdk import (
    DWORD,
    LONG,
    NET_DVR_DEVICEINFO_V30,
    NET_DVR_SETUPALARM_PARAM_V50,
    NET_DVR_XML_CONFIG_INPUT,
    NET_DVR_XML_CONFIG_OUTPUT,
    WORD,
    fMessageCallBack,
)

_LOGGER = logging.getLogger(__name__)

# NET_DVR_SetSDKInitCfg enum values
NET_SDK_INIT_CFG_SDK_PATH = 2
NET_SDK_INIT_CFG_LIBEAY_PATH = 3
NET_SDK_INIT_CFG_SSLEAY_PATH = 4


class NET_DVR_LOCAL_SDK_PATH(Structure):
    """Struct for NET_DVR_SetSDKInitCfg(NET_SDK_INIT_CFG_SDK_PATH, ...)."""

    _fields_ = [
        ("sPath", c_char * 256),
        ("byRes", c_char * 128),
    ]


class SDKLogLevel(IntEnum):
    """Define the level of verbosity of the SDK."""

    NONE = 0
    ERROR = 1
    INFO = 2
    DEBUG = 3


class SDKConfig(TypedDict):
    """Configuration for the SDK."""

    log_level: SDKLogLevel
    log_dir: str


def get_sdk_lib_dir() -> str:
    """Return the absolute path to the architecture-specific SDK libs folder."""
    base_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "libs")
    system = platform.uname()[0]
    arch = platform.uname()[4]
    if system == "Linux":
        if arch == "x86_64":
            return os.path.join(base_dir, "lib-amd64")
        if arch in ("aarch64", "arm64"):
            return os.path.join(base_dir, "lib-aarch64")
        raise RuntimeError(f"No supported Linux library found for architecture: {arch}")
    raise RuntimeError(f"Unsupported operating system: {system}")


def loadSDK() -> CDLL:
    """Load the Hikvision SDK library with ctypes wrapper and return it.

    setupSDK() must be called before the library can be used.
    """
    _LOGGER.info("Using OS: %s with architecture: %s", platform.uname()[0], platform.uname()[4])
    lib_dir = get_sdk_lib_dir()
    hcnetsdk_path = os.path.join(lib_dir, "libhcnetsdk.so")
    if not os.path.exists(hcnetsdk_path):
        raise RuntimeError(f"Hikvision SDK library not found at {hcnetsdk_path}")

    _LOGGER.debug("Loading library from %s", hcnetsdk_path)
    lib = cdll.LoadLibrary(hcnetsdk_path)
    setupFunctionTypes(lib)
    return lib


def setupFunctionTypes(lib: CDLL) -> None:
    """Define argument and return types for ctypes SDK calls."""
    lib.NET_DVR_Login_V30.argtypes = [
        c_char_p,
        WORD,
        c_char_p,
        c_char_p,
        POINTER(NET_DVR_DEVICEINFO_V30),
    ]
    lib.NET_DVR_Logout_V30.argtypes = [c_int]
    lib.NET_DVR_GetErrorMsg.argtypes = [POINTER(c_long)]
    lib.NET_DVR_SetDVRMessageCallBack_V50.argtypes = [c_int, fMessageCallBack, c_void_p]
    lib.NET_DVR_SetupAlarmChan_V50.argtypes = [
        LONG,
        NET_DVR_SETUPALARM_PARAM_V50,
        c_char_p,
        DWORD,
    ]
    lib.NET_DVR_RemoteControl.argtypes = [LONG, DWORD, c_void_p, DWORD]
    lib.NET_DVR_STDXMLConfig.argtypes = [
        LONG,
        POINTER(NET_DVR_XML_CONFIG_INPUT),
        POINTER(NET_DVR_XML_CONFIG_OUTPUT),
    ]
    lib.NET_DVR_GetDeviceAbility.argtypes = [
        LONG,
        DWORD,
        c_char_p,
        DWORD,
        c_char_p,
        DWORD,
    ]
    lib.NET_DVR_GetErrorMsg.restype = c_char_p


def setupSDK(sdk: CDLL, config: Optional[SDKConfig] = None) -> None:
    """Initialize the SDK. Must be called before any method of it is invoked."""
    _LOGGER.debug("Initializing Hikvision SDK")

    # Point HCNetSDK to our bundled lib directory (HCNetSDKCom, libcrypto, libssl)
    try:
        lib_dir = get_sdk_lib_dir()
        sdk_path_cfg = NET_DVR_LOCAL_SDK_PATH()
        sdk_path_cfg.sPath = lib_dir.encode("utf-8")
        sdk.NET_DVR_SetSDKInitCfg(NET_SDK_INIT_CFG_SDK_PATH, byref(sdk_path_cfg))

        libcrypto_path = os.path.join(lib_dir, "libcrypto.so")
        libssl_path = os.path.join(lib_dir, "libssl.so")
        if os.path.exists(libcrypto_path):
            sdk.NET_DVR_SetSDKInitCfg(
                NET_SDK_INIT_CFG_LIBEAY_PATH,
                create_string_buffer(libcrypto_path.encode("utf-8")),
            )
        if os.path.exists(libssl_path):
            sdk.NET_DVR_SetSDKInitCfg(
                NET_SDK_INIT_CFG_SSLEAY_PATH,
                create_string_buffer(libssl_path.encode("utf-8")),
            )
    except Exception as err:
        _LOGGER.debug("NET_DVR_SetSDKInitCfg skipped/failed: %s", err)

    sdk_init_result = sdk.NET_DVR_Init()
    if not sdk_init_result:
        raise RuntimeError(f"Unable to initialize SDK, init returned {sdk_init_result}")

    if config:
        log_dir = config["log_dir"]
        if config["log_level"] != SDKLogLevel.NONE:
            os.makedirs(log_dir, exist_ok=True)
        result = sdk.NET_DVR_SetLogToFile(
            config["log_level"].value, bytes(log_dir, "utf-8"), False
        )
        if not result:
            _LOGGER.warning("Cannot configure SDK logs, returned %s", result)

    valid_ip_result = sdk.NET_DVR_SetValidIP(0, True)
    if not valid_ip_result:
        _LOGGER.warning("SDK setValidIP returned %s", valid_ip_result)

    _LOGGER.debug("Hikvision SDK initialized")


def shutdownSDK(sdk: CDLL) -> None:
    """Release the resources held by the SDK."""
    _LOGGER.debug("Shutting down Hikvision SDK")
    sdk.NET_DVR_Cleanup()


def redact_card_numbers(text: str) -> str:
    """Redact JSON `cardNo` values from log output when privacy mode is enabled."""
    return re.sub(r'("cardNo"\s*:\s*")(?:[^"\\]|\\.)*', r"\1***", text, flags=re.IGNORECASE)


def call_ISAPI(
    sdk: CDLL,
    user_id: int,
    http_method: str,
    url: str,
    requestBody: str = "",
    redact_cards: bool = False,
) -> NET_DVR_XML_CONFIG_OUTPUT:
    """Call the specified ISAPI endpoint using the SDK."""
    inUrl = f"{http_method} {url}"

    logged_body = re.sub(
        r'("(?:newPassword|password)"\s*:\s*")(?:[^"\\]|\\.)*',
        r"\1***",
        requestBody,
        flags=re.IGNORECASE,
    )
    if redact_cards:
        logged_body = redact_card_numbers(logged_body)
    _LOGGER.debug("Call ISAPI request: %s %s %s", http_method, url, logged_body)

    inputStruct = NET_DVR_XML_CONFIG_INPUT()
    urlSize = (c_char * 256)()

    requestUrlBuffer = create_string_buffer(inUrl.encode("utf-8"))
    inputStruct.lpRequestUrl = addressof(requestUrlBuffer)
    inputStruct.dwRequestUrlLen = len(urlSize)

    requestBodyBytes = requestBody.encode("utf-8")
    inputBuffer = create_string_buffer(requestBodyBytes)
    inputStruct.lpInBuffer = addressof(inputBuffer)
    inputStruct.dwInBufferSize = len(requestBodyBytes)
    inputStruct.dwSize = sizeof(inputStruct)

    outputStruct = NET_DVR_XML_CONFIG_OUTPUT()
    outputBufferSize = 1024 * 1024
    responseStatusBuffer = (c_char * outputBufferSize)()
    outputStruct.lpStatusBuffer = addressof(responseStatusBuffer)
    outputStruct.dwStatusSize = outputBufferSize

    outputSize = 1024 * 1024
    outputBuffer = (c_char * outputSize)()
    outputStruct.lpOutBuffer = addressof(outputBuffer)
    outputStruct.dwOutBufferSize = outputSize
    outputStruct.dwSize = sizeof(outputStruct)
    outputStruct._buffers = (outputBuffer, responseStatusBuffer, requestUrlBuffer, inputBuffer)

    result = sdk.NET_DVR_STDXMLConfig(user_id, inputStruct, outputStruct)

    if not result:
        _LOGGER.debug(
            "Response status: %s",
            responseStatusBuffer.value.decode("utf-8", errors="replace"),
        )
        raise SDKError(sdk, f"Error while calling ISAPI {url}")

    response_output = outputBuffer.value.decode("utf-8", errors="replace")
    if redact_cards:
        response_output = redact_card_numbers(response_output)
    _LOGGER.debug("Response output: %s", response_output)

    return outputStruct


class SDKError(RuntimeError):
    """Exception raised when a Hikvision SDK call returns an error."""

    def __init__(self, sdk: CDLL, user_message: str, *args: object) -> None:
        super().__init__(*args)
        error_code = sdk.NET_DVR_GetLastError()
        error_message: str = sdk.NET_DVR_GetErrorMsg(c_long(error_code)).decode(
            "utf-8", errors="replace"
        )
        self.args = (user_message, error_code, error_message, *self.args)
