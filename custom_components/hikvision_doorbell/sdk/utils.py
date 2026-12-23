"""Hikvision HCNetSDK ctypes loader and ISAPI helper."""

from __future__ import annotations

from ctypes import (
    CDLL,
    POINTER,
    RTLD_GLOBAL,
    addressof,
    byref,
    c_char,
    c_char_p,
    c_int,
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
    BOOL,
    DWORD,
    LONG,
    NET_DVR_DEVICEINFO_V30,
    NET_DVR_SETUPALARM_PARAM_V50,
    NET_DVR_XML_CONFIG_INPUT,
    NET_DVR_XML_CONFIG_OUTPUT,
    WORD,
    fExceptionCallBack,
    fMessageCallBack,
)

_LOGGER = logging.getLogger(__name__)
_PRELOADED_LIBS: list[CDLL] = []


def _is_musl_runtime() -> bool:
    if platform.libc_ver()[0].lower() == "musl":
        return True
    return any(
        os.path.exists(path)
        for path in (
            "/lib/ld-musl-aarch64.so.1",
            "/lib/ld-musl-x86_64.so.1",
            "/usr/lib/ld-musl-aarch64.so.1",
            "/usr/lib/ld-musl-x86_64.so.1",
        )
    )


def _is_aarch64_runtime() -> bool:
    return platform.uname()[4] in ("aarch64", "arm64")


def _preload_sdk_libraries(lib_dir: str) -> None:
    """Preload bundled OpenSSL, core, and HCNetSDKCom libraries single-threaded.

    On musl (Alpine / Home Assistant OS), lazy dlopen() of HCNetSDKCom/*.so inside
    NET_DVR_SetupAlarmChan_V50 / NET_DVR_STDXMLConfig runs concurrently with SDK
    background threads started by NET_DVR_Init() / NET_DVR_Login_V30. Preloading
    them eagerly while the worker is still single-threaded avoids dynamic-linker
    and C++ static-init races.
    """
    rtld_now = getattr(os, "RTLD_NOW", 2)
    com_dir = os.path.join(lib_dir, "HCNetSDKCom")

    if _is_musl_runtime() and _is_aarch64_runtime():
        gcompat_path = os.path.join(lib_dir, "libgcompat.so.0")
        if os.path.exists(gcompat_path):
            try:
                _PRELOADED_LIBS.append(CDLL(gcompat_path, mode=RTLD_GLOBAL | rtld_now))
                _LOGGER.info("Preloaded arm64 musl glibc compatibility library: %s", gcompat_path)
            except OSError as err:
                _LOGGER.warning("Cannot preload arm64 glibc compatibility library: %s", err)

    # Preload bundled OpenSSL + core libs first
    global_libs = [
        "libcrypto.so.1.0.0",
        "libcrypto.so.1.1",
        "libssl.so.1.1",
        "libssl.so",
        "libhpr.so",
        "libHCCore.so",
    ]
    for name in global_libs:
        path = os.path.join(lib_dir, name)
        if os.path.exists(path):
            try:
                _PRELOADED_LIBS.append(CDLL(path, mode=RTLD_GLOBAL | rtld_now))
                _LOGGER.debug("Preloaded %s", name)
            except OSError as err:
                _LOGGER.debug("Skipping preload of %s: %s", name, err)

    # Preload HCNetSDKCom modules before NET_DVR_Init spawns background threads
    com_libs = [
        "libHCCoreDevCfg.so",
        "libHCAlarm.so",
        "libHCGeneralCfgMgr.so",
        "libHCPreview.so",
        "libHCPlayBack.so",
        "libHCDisplay.so",
        "libHCVoiceTalk.so",
        "libHCIndustry.so",
    ]
    for name in com_libs:
        path = os.path.join(com_dir, name)
        if os.path.exists(path):
            try:
                _PRELOADED_LIBS.append(CDLL(path, mode=rtld_now))
                _LOGGER.debug("Preloaded HCNetSDKCom/%s", name)
            except OSError as err:
                _LOGGER.debug("Skipping preload of HCNetSDKCom/%s: %s", name, err)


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

    _LOGGER.info("Preloading bundled Hikvision SDK libraries from %s", lib_dir)
    _preload_sdk_libraries(lib_dir)

    _LOGGER.info("Loading Hikvision SDK library from %s", hcnetsdk_path)
    lib = CDLL(hcnetsdk_path, mode=getattr(os, "RTLD_NOW", 2))
    setupFunctionTypes(lib)
    _LOGGER.info("Hikvision SDK library loaded successfully")
    return lib


def setupFunctionTypes(lib: CDLL) -> None:
    """Define argument and return types for ctypes SDK calls."""
    lib.NET_DVR_Init.argtypes = []
    lib.NET_DVR_Init.restype = BOOL
    lib.NET_DVR_Cleanup.argtypes = []
    lib.NET_DVR_Cleanup.restype = BOOL
    lib.NET_DVR_GetLastError.argtypes = []
    lib.NET_DVR_GetLastError.restype = DWORD
    lib.NET_DVR_GetErrorMsg.argtypes = [POINTER(LONG)]
    lib.NET_DVR_GetErrorMsg.restype = c_char_p
    lib.NET_DVR_Login_V30.argtypes = [
        c_char_p,
        WORD,
        c_char_p,
        c_char_p,
        POINTER(NET_DVR_DEVICEINFO_V30),
    ]
    lib.NET_DVR_Login_V30.restype = LONG
    lib.NET_DVR_Logout_V30.argtypes = [LONG]
    lib.NET_DVR_Logout_V30.restype = BOOL
    lib.NET_DVR_SetDVRMessageCallBack_V50.argtypes = [c_int, fMessageCallBack, c_void_p]
    lib.NET_DVR_SetDVRMessageCallBack_V50.restype = BOOL
    lib.NET_DVR_SetExceptionCallBack_V30.argtypes = [
        DWORD,
        c_void_p,
        fExceptionCallBack,
        c_void_p,
    ]
    lib.NET_DVR_SetExceptionCallBack_V30.restype = BOOL
    lib.NET_DVR_SetupAlarmChan_V50.argtypes = [
        LONG,
        POINTER(NET_DVR_SETUPALARM_PARAM_V50),
        c_char_p,
        DWORD,
    ]
    lib.NET_DVR_SetupAlarmChan_V50.restype = LONG
    lib.NET_DVR_CloseAlarmChan_V30.argtypes = [LONG]
    lib.NET_DVR_CloseAlarmChan_V30.restype = BOOL
    lib.NET_DVR_RemoteControl.argtypes = [LONG, DWORD, c_void_p, DWORD]
    lib.NET_DVR_RemoteControl.restype = BOOL
    lib.NET_DVR_STDXMLConfig.argtypes = [
        LONG,
        POINTER(NET_DVR_XML_CONFIG_INPUT),
        POINTER(NET_DVR_XML_CONFIG_OUTPUT),
    ]
    lib.NET_DVR_STDXMLConfig.restype = BOOL
    lib.NET_DVR_GetDeviceAbility.argtypes = [
        LONG,
        DWORD,
        c_char_p,
        DWORD,
        c_char_p,
        DWORD,
    ]
    lib.NET_DVR_GetDeviceAbility.restype = BOOL
    lib.NET_DVR_GetDVRConfig.argtypes = [
        LONG,
        DWORD,
        LONG,
        c_void_p,
        DWORD,
        POINTER(DWORD),
    ]
    lib.NET_DVR_GetDVRConfig.restype = BOOL
    lib.NET_DVR_SetDVRConfig.argtypes = [LONG, DWORD, LONG, c_void_p, DWORD]
    lib.NET_DVR_SetDVRConfig.restype = BOOL
    lib.NET_DVR_GetDeviceStatus.argtypes = [
        LONG,
        DWORD,
        DWORD,
        c_void_p,
        DWORD,
        c_void_p,
        c_void_p,
        DWORD,
    ]
    lib.NET_DVR_GetDeviceStatus.restype = BOOL
    lib.NET_DVR_CaptureJPEGPicture_NEW.argtypes = [
        LONG,
        LONG,
        c_void_p,
        c_char_p,
        DWORD,
        POINTER(DWORD),
    ]
    lib.NET_DVR_CaptureJPEGPicture_NEW.restype = BOOL
    lib.NET_DVR_StartRemoteConfig.argtypes = [
        LONG,
        DWORD,
        c_void_p,
        DWORD,
        c_void_p,
        c_void_p,
    ]
    lib.NET_DVR_StartRemoteConfig.restype = LONG
    lib.NET_DVR_SendRemoteConfig.argtypes = [LONG, DWORD, c_void_p, DWORD]
    lib.NET_DVR_SendRemoteConfig.restype = BOOL
    lib.NET_DVR_StopRemoteConfig.argtypes = [LONG]
    lib.NET_DVR_StopRemoteConfig.restype = BOOL
    lib.NET_DVR_SetLogToFile.argtypes = [DWORD, c_char_p, BOOL]
    lib.NET_DVR_SetLogToFile.restype = BOOL
    lib.NET_DVR_SetValidIP.argtypes = [DWORD, BOOL]
    lib.NET_DVR_SetValidIP.restype = BOOL


def setupSDK(sdk: CDLL, config: Optional[SDKConfig] = None) -> None:
    """Initialize the SDK. Must be called before any method of it is invoked."""
    _LOGGER.info("Calling NET_DVR_Init()")

    sdk_init_result = sdk.NET_DVR_Init()
    _LOGGER.info("NET_DVR_Init() returned %s", sdk_init_result)
    if not sdk_init_result:
        raise RuntimeError(f"Unable to initialize SDK, init returned {sdk_init_result}")

    if config:
        log_dir = config["log_dir"]
        if config["log_level"] != SDKLogLevel.NONE:
            os.makedirs(log_dir, exist_ok=True)
        _LOGGER.debug("Calling NET_DVR_SetLogToFile(level=%s, dir=%s)", config["log_level"].name, log_dir)
        result = sdk.NET_DVR_SetLogToFile(
            config["log_level"].value, bytes(log_dir, "utf-8"), False
        )
        if not result:
            _LOGGER.warning("Cannot configure SDK logs, returned %s", result)

    _LOGGER.debug("Calling NET_DVR_SetValidIP(0, True)")
    valid_ip_result = sdk.NET_DVR_SetValidIP(0, True)
    if not valid_ip_result:
        _LOGGER.warning("SDK setValidIP returned %s", valid_ip_result)

    _LOGGER.info("Hikvision SDK initialized successfully")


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

    requestUrlBytes = inUrl.encode("utf-8")
    requestUrlBuffer = create_string_buffer(requestUrlBytes, max(256, len(requestUrlBytes) + 1))
    inputStruct.lpRequestUrl = addressof(requestUrlBuffer)
    inputStruct.dwRequestUrlLen = len(requestUrlBytes)

    requestBodyBytes = requestBody.encode("utf-8")
    inputBuffer = create_string_buffer(requestBodyBytes, max(1, len(requestBodyBytes) + 1))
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

    result = sdk.NET_DVR_STDXMLConfig(user_id, byref(inputStruct), byref(outputStruct))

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
        err_val = LONG(error_code)
        raw_msg = sdk.NET_DVR_GetErrorMsg(byref(err_val))
        error_message: str = (
            raw_msg.decode("utf-8", errors="replace") if raw_msg else "Unknown SDK error"
        )
        self.args = (user_message, error_code, error_message, *self.args)
