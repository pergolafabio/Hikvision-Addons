"""The error of a command the device refused or did not answer, and the numbers that tell why."""
from enum import IntEnum


class ErrorNumber(IntEnum):
    """Why a command failed, by the numbers Hikvision gives its errors: the add-on decides what to do by them"""
    PASSWORD = 1
    NO_PERMISSION = 2
    CONNECTION_FAILED = 7
    NO_ANSWER = 10
    BAD_DATA = 11
    NOT_SUPPORTED = 23
    BUSY = 24
    OPERATION_FAILED = 29
    USER_LOCKED = 153


class DeviceError(RuntimeError):
    """A command that failed.

    Its `args` are the message for the user, the number of the error and its description.
    This exception should be appropriately trapped and explained to the user where it is raised.
    """

    def __init__(self, user_message: str, error_code: int, error_message: str) -> None:
        super().__init__(user_message, int(error_code), error_message)
