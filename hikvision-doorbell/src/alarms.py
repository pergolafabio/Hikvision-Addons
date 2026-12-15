"""What the entities and the triggers show of the alarms, in the form they always had.

The automations of the users depend on these values: they stay as they were when Hikvision's SDK gave them.
"""
import copy
import json
import re
import xml.etree.ElementTree as ET
from typing import Union

from aiohikvision.sdk.document_frames import DocumentAlarm

CONTROL_SOURCE_SIZE = 32
"""Bytes a device has for what opened a door"""
SKIPPED_OF_AN_ILLEGAL_CARD = 4
"""Bytes missing at the start of the control source of an illegal card: always so, see `illegal_card_source`"""


def control_source(source: str) -> str:
    """Return what opened a door as the `control_source` attribute: the number of each byte, one after the other"""
    return _control_source(source.encode("utf-8"))


def illegal_card_source(card: str) -> str:
    """Return the `control_source` attribute of a card the device does not know.

    It misses the first characters of the card, as it always did: an automation may compare it."""
    return _control_source(card.encode("utf-8")[SKIPPED_OF_AN_ILLEGAL_CARD:])


def serial_identifier(serial: str) -> str:
    """Return the serial number as it is in the identifiers of the MQTT devices and entities"""
    return re.sub(r"0*$", "", _numbers(serial.encode("utf-8")))


def employee_id(employee: str) -> Union[int, str]:
    """Return the employee number of an access control event: a number, 0 without one, or its text when it has letters"""
    if not employee:
        return 0
    return int(employee) if employee.isdecimal() else employee


def document_text(alarm: DocumentAlarm) -> str:
    """Return the JSON or the XML of an ISAPI event; empty when it has none"""
    document = alarm.event.document
    if document is None:
        return ""
    if isinstance(document, dict):
        return json.dumps(document, ensure_ascii=False)
    return _xml_text(document.element)


def _xml_text(element: ET.Element) -> str:
    """Write an XML document as the devices do: its namespace once, at the root, and no prefixes"""
    root = copy.deepcopy(element)
    namespace = root.tag[1:].partition("}")[0] if root.tag.startswith("{") else ""
    for node in root.iter():
        if isinstance(node.tag, str):
            node.tag = node.tag.rpartition("}")[2]
    if namespace:
        root.set("xmlns", namespace)
    return ET.tostring(root, encoding="unicode")


def _control_source(source: bytes) -> str:
    return re.sub(r"0*$", "0", _numbers(source[:CONTROL_SOURCE_SIZE].ljust(CONTROL_SOURCE_SIZE, b"\0")))


def _numbers(data: bytes) -> str:
    """Write each byte as a signed number, all together"""
    return "".join(str(byte - 256 if byte > 127 else byte) for byte in data)
