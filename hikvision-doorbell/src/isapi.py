"""ISAPI requests sent by aiohikvision through port 8000, so a device does not need its port 80 open.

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

from errors import DeviceError, ErrorNumber
from redaction import redact_card_numbers, redact_passwords

# Seconds for a request, its wait for the ones before it and a login included. The library bounds each step
# (10 to connect, 15 to read, 20 to write): this one only keeps a caller from waiting forever.
CALL_WITHIN = 60
# Seconds to end the session on the device when closing
CLOSE_WITHIN = 10

T = TypeVar("T")

_loop: Optional[asyncio.AbstractEventLoop] = None
_loop_thread: Optional[threading.Thread] = None
_loop_lock = threading.Lock()


def error_number(err: HikvisionError) -> ErrorNumber:
    """Return the number Hikvision gives to a failure."""
    if isinstance(err, Unsupported):
        return ErrorNumber.NOT_SUPPORTED
    # Before Unreachable, which it is for the library: the device did answer, and refused the login
    if isinstance(err, (AuthHiccup, BadCredentials)):
        return ErrorNumber.PASSWORD
    if isinstance(err, Unreachable):
        # Refused or without a route: the request never left. Anything else is a device that stopped answering,
        # as one does while it reboots.
        cause = err.__cause__
        never_left = isinstance(cause, OSError) and not isinstance(cause, (TimeoutError, ConnectionResetError))
        return ErrorNumber.CONNECTION_FAILED if never_left else ErrorNumber.NO_ANSWER
    if isinstance(err, LockedOut):
        return ErrorNumber.USER_LOCKED
    if isinstance(err, Forbidden):
        return ErrorNumber.NO_PERMISSION
    if isinstance(err, DeviceRejected):
        return ErrorNumber.BUSY if err.retryable else ErrorNumber.OPERATION_FAILED
    return ErrorNumber.BAD_DATA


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
            DeviceError: the device refused the request or did not answer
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
        """Run a coroutine and wait for its result; a failure is a DeviceError that starts with `message`."""
        try:
            return _wait_for(coroutine, within)
        except HikvisionError as err:
            raise DeviceError(message, error_number(err), describe(err)) from err
        except TimeoutError as err:
            raise DeviceError(message, ErrorNumber.NO_ANSWER, "no answer in time") from err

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
