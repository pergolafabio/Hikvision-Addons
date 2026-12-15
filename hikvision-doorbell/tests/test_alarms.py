"""What the entities and the triggers show of the alarms: the automations of the users depend on it"""
import json

import pytest
from aiohikvision.sdk.document_frames import DocumentAlarm, read_document

import alarms


def document(text: str, content_type: str) -> DocumentAlarm:
    """An ISAPI event, as a device sends it"""
    body = text.encode()
    return read_document(b"Content-Type: multipart/form-data; boundary=limit\r\n\r\n"
                         b"--limit\r\nContent-Type: " + content_type.encode() +
                         b"\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body + b"\r\n--limit--\r\n")


@pytest.mark.parametrize("source, attribute", [
    ("abcd", "979899100"),  # A door opened by the add-on
    ("2", "500"),
    ("12", "49500"),
    ("", "00"),
    ("x" * 40, "120" * 31 + "1200"),  # Cut to the 32 bytes of a device
])
def test_control_source(source, attribute):
    assert alarms.control_source(source) == attribute


def test_control_source_of_an_illegal_card_misses_its_start():
    assert alarms.illegal_card_source("1234567890") == "53545556574800"
    assert alarms.illegal_card_source("") == "00"


def test_serial_identifier():
    assert alarms.serial_identifier("DS-12") == "688345495"


@pytest.mark.parametrize("employee, number", [("", 0), ("12", 12), ("A12", "A12")])
def test_employee_id(employee, number):
    assert alarms.employee_id(employee) == number


def test_json_document():
    event = {"eventType": "AccessControllerEvent", "eventDescription": "Accès"}

    text = alarms.document_text(document(json.dumps(event), "application/json"))

    assert json.loads(text) == event
    assert "Accès" in text


def test_xml_document_is_as_the_device_wrote_it():
    xml = ('<EventNotificationAlert version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">'
           '<eventType>VMD</eventType></EventNotificationAlert>')

    assert alarms.document_text(document(xml, "application/xml")) == xml
