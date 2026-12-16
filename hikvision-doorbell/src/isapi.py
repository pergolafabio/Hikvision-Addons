"""ISAPI requests sent by aiohikvision through port 8000, instead of by Hikvision's SDK.

The requests are the ones the SDK tunnels (`NET_DVR_STDXMLConfig`), so a device does not need its port 80 open.

aiohikvision is asynchronous, while the add-on calls ISAPI from synchronous code, in the main loop and in the
threads of the MQTT client. The requests run in an event loop of their own, in a thread shared by all the doorbells.
"""
import asyncio
import sys
import threading
from typing import Any, Coroutine, Optional, TypeVar

import aiohttp
from aiohikvision import BadCredentials, DeviceRejected, Forbidden, HikvisionError, LockedOut, Unreachable, Unsupported
from aiohikvision.isapi.wire.faults import AuthHiccup
from aiohikvision.isapi.wire.link import Endpoint
from aiohikvision.sdk.link import SdkLink
from loguru import logger

from sdk.utils import SDKError, redact_card_numbers, redact_passwords

# Error numbers of the SDK (NET_DVR_GetLastError): the add-on decides what to do by them
NET_DVR_PASSWORD_ERROR = 1
NET_DVR_NOENOUGHPRI = 2
NET_DVR_NETWORK_FAIL_CONNECT = 7
NET_DVR_NETWORK_RECV_TIMEOUT = 10
NET_DVR_NETWORK_ERRORDATA = 11
NET_DVR_NOSUPPORT = 23
NET_DVR_BUSY = 24
NET_DVR_DVROPRATEFAILED = 29
NET_DVR_USER_LOCKED = 153

# Seconds for a request, its wait for the ones before it and a login included. The library bounds each step
# (10 to connect, 15 to read, 20 to write): this one only keeps a caller from waiting forever.
CALL_WITHIN = 60
# Seconds to end the session on the device when closing
CLOSE_WITHIN = 10

T = TypeVar("T")

_loop: Optional[asyncio.AbstractEventLoop] = None
_loop_thread: Optional[threading.Thread] = None
_loop_lock = threading.Lock()


class IsapiError(SDKError):
    """An ISAPI request that failed, with the same `args` as an error of the SDK: message, number, description."""

    def __init__(self, user_message: str, error_code: int, error_message: str) -> None:
        # Not SDKError.__init__: it asks the SDK for its last error, which is about another call
        RuntimeError.__init__(self, user_message, error_code, error_message)


def sdk_error_code(err: HikvisionError) -> int:
    """Return the error number the SDK gives for the same failure."""
    if isinstance(err, Unsupported):
        return NET_DVR_NOSUPPORT
    # Before Unreachable, which it is for the library: the device did answer, and refused the login
    if isinstance(err, (AuthHiccup, BadCredentials)):
        return NET_DVR_PASSWORD_ERROR
    if isinstance(err, Unreachable):
        # Refused or without a route: the request never left. Anything else is a device that stopped answering,
        # as one does while it reboots.
        cause = err.__cause__
        never_left = isinstance(cause, OSError) and not isinstance(cause, (TimeoutError, ConnectionResetError))
        return NET_DVR_NETWORK_FAIL_CONNECT if never_left else NET_DVR_NETWORK_RECV_TIMEOUT
    if isinstance(err, LockedOut):
        return NET_DVR_USER_LOCKED
    if isinstance(err, Forbidden):
        return NET_DVR_NOENOUGHPRI
    if isinstance(err, DeviceRejected):
        return NET_DVR_BUSY if err.retryable else NET_DVR_DVROPRATEFAILED
    return NET_DVR_NETWORK_ERRORDATA


def describe(err: HikvisionError) -> str:
    """Say what went wrong, with the detail the device gave."""
    sub_status = getattr(err, "sub_status", None)
    said = " ".join(part for part in (str(err), sub_status) if part)
    return f"{type(err).__name__}: {said}" if said else type(err).__name__


def _background_loop() -> asyncio.AbstractEventLoop:
    """Return the event loop of the requests, starting its thread the first time."""
    global _loop, _loop_thread
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            _loop_thread = threading.Thread(target=_loop.run_forever, name="aiohikvision", daemon=True)
            _loop_thread.start()
        return _loop


def _wait_for(coroutine: Coroutine[Any, Any, T], within: Optional[float]) -> T:
    """Run a coroutine in the loop of the requests, and wait for its result."""
    future = asyncio.run_coroutine_threadsafe(coroutine, _background_loop())
    try:
        return future.result(within)
    except TimeoutError:
        future.cancel()
        raise


class IsapiClient:
    """The ISAPI requests of a device, in one session of its port 8000 that the first request opens."""

    def __init__(self, ip: str, port: int, username: str, password: str, redact_cards: bool = False) -> None:
        self._endpoint = Endpoint(ip, port)
        self._username = username
        self._password = password
        self._redact_cards = redact_cards
        self._session: Optional[aiohttp.ClientSession] = None
        self._link: Optional[SdkLink] = None

    def call(self, http_method: str, url: str, request_body: str = "") -> str:
        """Send a request and return the body of its answer.

        Raises:
            IsapiError: the device refused the request or did not answer
        """
        logger.debug("Call ISAPI through aiohikvision, request method url body: {} {} {}",
                     http_method, url, self._redacted(redact_passwords(request_body)))
        response = self._run(f"Error while calling ISAPI {url}",
                             self._request(http_method.upper(), url, request_body), CALL_WITHIN)
        logger.debug("Response output: {}", self._redacted(response))
        return response

    def close(self) -> None:
        """End the session on the device, if there is one. A later request opens another."""
        if self._link is None or sys.is_finalizing():
            return
        if threading.current_thread() is _loop_thread:
            # The garbage collector may run here: waiting for this very thread would never end
            asyncio.run_coroutine_threadsafe(self._close(), _background_loop())
            return
        try:
            _wait_for(self._close(), CLOSE_WITHIN)
        except (HikvisionError, TimeoutError) as err:
            logger.debug("The ISAPI session did not end cleanly: {}", err)

    def _run(self, message: str, coroutine: Coroutine[Any, Any, T], within: Optional[float]) -> T:
        """Run a coroutine and wait for its result; a failure is an IsapiError that starts with `message`."""
        try:
            return _wait_for(coroutine, within)
        except HikvisionError as err:
            raise IsapiError(message, sdk_error_code(err), describe(err)) from err
        except TimeoutError as err:
            raise IsapiError(message, NET_DVR_NETWORK_RECV_TIMEOUT, "no answer in time") from err

    def _redacted(self, text: str) -> str:
        return redact_card_numbers(text) if self._redact_cards else text

    async def _linked(self) -> SdkLink:
        """Return the link to the device, made the first time; its first command logs in."""
        if self._link is None:
            self._session = aiohttp.ClientSession()
            self._link = SdkLink(self._session, self._endpoint, self._username, self._password)
        return self._link

    async def _request(self, http_method: str, url: str, request_body: str) -> str:
        link = await self._linked()
        is_json = request_body.lstrip().startswith(("{", "["))
        reply = await link.call(
            http_method,
            url,
            body=request_body or None,
            content_type="application/json" if is_json else "application/xml; charset=UTF-8",
        )
        return reply.text

    async def _close(self) -> None:
        link, self._link = self._link, None
        session, self._session = self._session, None
        try:
            if link is not None:
                await link.close()
        finally:
            if session is not None:
                await session.close()
