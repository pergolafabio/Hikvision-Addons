"""Tests for Virtual Indoor Extension & Station (SIP + MQTT Discovery) in the MQTT add-on."""

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from paho.mqtt.client import Client
from pydantic import ValidationError
from ruamel.yaml import YAML

from config import AppConfig
from doorbell import DeviceType, Registry
from indoor_extension import (
    IndoorExtensionManager,
    SIPPacket,
    _SharedSIPSocket,
    _build_sip_message_response_body,
    _fill_via_rport,
    parse_sip_invite_originator,
)
from virtual_indoor_mqtt import (
    VirtualIndoorCoordinator,
    _extract_optional_call_id,
)


def test_app_config_backwards_compatible_and_virtual_indoors():
    """Existing configs stay valid; new optional virtual_indoors and doorbell flags work."""
    AppConfig.default_files = []
    cfg = AppConfig(
        doorbells=[{"name": "Front", "ip": "192.168.0.70", "username": "admin", "password": "pw"}],
        system={"log_level": "INFO", "sdk_log_level": "NONE"},
    )
    assert cfg.doorbells[0].register_indoor_extension is False
    assert cfg.doorbells[0].register_virtual_indoor is False
    assert cfg.doorbells[0].extension_reregister_interval == 5
    assert cfg.virtual_indoors == []

    cfg2 = AppConfig(
        doorbells=[],
        virtual_indoors=[
            {"name": "Ext", "ip": "192.168.0.71"},
            {
                "name": "Station",
                "ip": "192.168.0.70",
                "mode": "station",
                "auto_provision_http": True,
                "http_password": "secret",
                "local_ip": "192.168.0.50",
            },
        ],
        system={"log_level": "INFO", "sdk_log_level": "NONE"},
    )
    assert cfg2.virtual_indoors[0].mode == "extension"
    assert cfg2.virtual_indoors[1].mode == "station"
    assert cfg2.virtual_indoors[1].auto_provision_http is True
    assert cfg2.virtual_indoors[1].local_ip == "192.168.0.50"

    with pytest.raises(ValidationError):
        AppConfig.VirtualIndoor(name="Bad", ip="192.168.0.70", mode="invalid")


def test_addon_config_yaml_files_have_host_network_and_schema():
    yaml = YAML(typ="safe")
    repo_root = Path(__file__).resolve().parents[2]
    for rel in (
        "doorbell/config.yaml",
        "doorbell_beta/config.yaml",
        "hikvision-doorbell/default_config.yaml",
    ):
        data = yaml.load((repo_root / rel).read_text(encoding="utf-8"))
        assert data["host_network"] is True, rel
        assert data["options"]["virtual_indoors"] == [], rel
        assert "register_indoor_extension" in data["schema"]["doorbells"][0], rel
        assert "register_virtual_indoor" in data["schema"]["doorbells"][0], rel
        assert "virtual_indoors" in data["schema"], rel


def test_extract_optional_call_id():
    assert _extract_optional_call_id(b"") is None
    assert _extract_optional_call_id(b"PRESS") is None
    assert _extract_optional_call_id(b'{"call_id": "993425408"}') == "993425408"
    assert _extract_optional_call_id(b"1220152490") == "1220152490"


def test_sip_originator_prefers_sdp_c_over_o_and_resolves_name():
    raw = (
        "INVITE sip:10000000005@192.168.0.17:5060 SIP/2.0\r\n"
        "Via: SIP/2.0/UDP 192.168.0.71:5060;rport;branch=z9hG4bK999\r\n"
        "From: Front Door <sip:10010100000@192.168.0.71>;tag=111\r\n"
        "To: <sip:10000000005@192.168.0.17:5060>\r\n"
        "Call-ID: 123456\r\n"
        "CSeq: 20 INVITE\r\n"
        "Contact: <sip:10010100000@192.168.0.71:5060>\r\n"
        "User-Agent: HKVS/2.0.0\r\n"
        "\r\n"
        "v=0\r\n"
        "o=J99229904 0 0 IN IP4 192.168.0.71\r\n"
        "s=Talk session\r\n"
        "c=IN IP4 192.168.0.70\r\n"
        "a=doorFloor:0\r\n"
        "a=doorType:1\r\n"
        "a=lockNum:1\r\n"
        "m=audio 9654 RTP/AVP 0\r\n"
        "m=video 9856 RTP/AVP 96\r\n"
    ).encode("utf-8")
    pkt = SIPPacket.parse(raw)
    info = parse_sip_invite_originator(
        pkt,
        ("192.168.0.71", 5060),
        panel_ip="192.168.0.71",
        resolved_name_fn=lambda ip: "DS-KD8003" if ip == "192.168.0.70" else None,
    )
    assert info["originator_ip"] == "192.168.0.70"
    assert info["originator_name"] == "DS-KD8003"
    assert info["originator_number"] == "10010100000"
    assert info["originator"] == "DS-KD8003 (10010100000 @ 192.168.0.70)"
    assert info["door_floor"] == 0
    assert info["door_type"] == 1
    assert info["lock_num"] == 1


def test_sip_helpers_rport_and_message_xml():
    via = "SIP/2.0/UDP 192.168.0.71:5060;rport;branch=z9hG4bK123"
    assert _fill_via_rport(via, 5060) == "SIP/2.0/UDP 192.168.0.71:5060;rport=5060;branch=z9hG4bK123"

    req = "<sipMsg><header><msgId>abc123</msgId><uri>/SIP/Control/ExIndoorInfo</uri></header></sipMsg>"
    resp = _build_sip_message_response_body(
        req, serial_number="Q12345678", local_ip="192.168.0.17", reg_number="10000000005"
    )
    assert resp is not None
    assert "<uri>/SIP/Response/ExIndoorInfo</uri>" in resp
    assert "<Result>Success</Result>" in resp


def test_sip_register_invite_answer_hangup_and_401_guard():
    async def run():
        sent: list[tuple[SIPPacket, tuple[str, int]]] = []

        class FakeTransport:
            def is_closing(self):
                return False

            def sendto(self, data: bytes, addr: tuple[str, int]):
                sent.append((SIPPacket.parse(data), addr))

            def close(self):
                pass

        events: list[tuple[str, dict]] = []
        rings: list[dict] = []

        mgr = IndoorExtensionManager(
            name="Virtual Ext",
            panel_ip="192.168.0.71",
            identity_seed="test_seed",
            standalone=True,
            reg_number="10000000005",
            serial_number="Q12345678",
            sip_password="Password01",
            local_ip_override="192.168.0.17",
            on_ring=lambda attrs: rings.append(attrs),
            on_event=lambda ev, attrs: events.append((ev, attrs)),
        )
        mgr._transport = FakeTransport()  # type: ignore[assignment]
        mgr.local_ip = "192.168.0.17"
        mgr.sip_port = 5060

        # 1. REGISTER -> 401 -> Digest REGISTER -> 200 OK
        reg_task = asyncio.create_task(mgr._async_perform_register(expires=600))
        await asyncio.sleep(0.02)
        assert len(sent) == 1 and sent[0][0].method == "REGISTER"
        call_id = sent[0][0].get_header("Call-ID")

        unauth = (
            "SIP/2.0 401 Unauthorized\r\n"
            f"Call-ID: {call_id}\r\n"
            "CSeq: 1 REGISTER\r\n"
            'WWW-Authenticate: Digest realm="Hikvision", nonce="deadbeef", algorithm=MD5\r\n'
            "\r\n"
        ).encode()
        mgr._on_sip_datagram(unauth, ("192.168.0.71", 5065))
        await asyncio.sleep(0.02)
        assert len(sent) == 2 and sent[1][0].get_header("Authorization").startswith("Digest ")

        ok200 = (
            "SIP/2.0 200 OK\r\n"
            f"Call-ID: {call_id}\r\n"
            "CSeq: 2 REGISTER\r\n"
            "\r\n"
        ).encode()
        mgr._on_sip_datagram(ok200, ("192.168.0.71", 5065))
        assert await reg_task is True
        assert mgr.connected is True
        assert mgr.registration_status == "registered"

        # 2. Second 401 after auth fails immediately without looping
        sent.clear()
        reg_task2 = asyncio.create_task(mgr._async_perform_register(expires=600))
        await asyncio.sleep(0.02)
        cid2 = sent[0][0].get_header("Call-ID")
        mgr._on_sip_datagram(
            (
                "SIP/2.0 401 Unauthorized\r\n"
                f"Call-ID: {cid2}\r\n"
                "CSeq: 1 REGISTER\r\n"
                'WWW-Authenticate: Digest realm="Hikvision", nonce="n1", algorithm=MD5\r\n\r\n'
            ).encode(),
            ("192.168.0.71", 5065),
        )
        mgr._on_sip_datagram(
            (
                "SIP/2.0 401 Unauthorized\r\n"
                f"Call-ID: {cid2}\r\n"
                "CSeq: 2 REGISTER\r\n"
                'WWW-Authenticate: Digest realm="Hikvision", nonce="n2", algorithm=MD5\r\n\r\n'
            ).encode(),
            ("192.168.0.71", 5065),
        )
        assert await reg_task2 is False
        assert mgr.registration_status == "auth_failed"
        assert len(sent) == 2

        # 3. Incoming INVITE -> 100 + 180 -> Answer (200 OK with m=video 0) -> Hangup (BYE)
        sent.clear()
        invite = (
            "INVITE sip:10000000005@192.168.0.17:5060 SIP/2.0\r\n"
            "Via: SIP/2.0/UDP 192.168.0.71:5060;rport;branch=z9hG4bK555\r\n"
            "From: Front <sip:10010100000@192.168.0.71>;tag=t1\r\n"
            "To: <sip:10000000005@192.168.0.17:5060>\r\n"
            "Call-ID: call-99\r\n"
            "CSeq: 20 INVITE\r\n"
            "Contact: <sip:10010100000@192.168.0.71:5060>\r\n\r\n"
            "v=0\r\nc=IN IP4 192.168.0.70\r\nm=audio 9654 RTP/AVP 0\r\nm=video 9856 RTP/AVP 96\r\n"
        ).encode()
        mgr._on_sip_datagram(invite, ("192.168.0.71", 5060))
        assert mgr.call_state == "ringing"
        assert len(rings) == 1
        assert [p.status_code for p, _ in sent] == [100, 180]
        assert ";rport=5060" in sent[1][0].get_header("Via")

        sent.clear()
        await mgr.async_answer()
        assert mgr.call_state == "answered"
        assert sent[0][0].status_code == 200
        assert "m=video 0 " in sent[0][0].body

        sent.clear()
        await mgr.async_hangup()
        assert mgr.call_state == "idle"
        assert sent[0][0].method == "BYE"
        assert mgr.last_call_result == "answered"

        # 4. Incoming INVITE -> CANCEL -> 487 + missed result
        sent.clear()
        invite2 = invite.replace(b"call-99", b"call-100")
        mgr._on_sip_datagram(invite2, ("192.168.0.71", 5060))
        sent.clear()
        cancel = (
            "CANCEL sip:10000000005@192.168.0.17:5060 SIP/2.0\r\n"
            "Via: SIP/2.0/UDP 192.168.0.71:5060;rport;branch=z9hG4bK555\r\n"
            "From: Front <sip:10010100000@192.168.0.71>;tag=t1\r\n"
            "To: <sip:10000000005@192.168.0.17:5060>\r\n"
            "Call-ID: call-100\r\n"
            "CSeq: 20 CANCEL\r\n\r\n"
        ).encode()
        mgr._on_sip_datagram(cancel, ("192.168.0.71", 5060))
        assert [p.status_code for p, _ in sent] == [200, 487]
        assert mgr.last_call_result == "missed"

    asyncio.run(run())


def test_shared_sip_socket_routes_between_two_managers():
    sock = _SharedSIPSocket()
    seen_a: list[str] = []
    seen_b: list[str] = []

    mgr_a = IndoorExtensionManager(
        name="ExtA", panel_ip="192.168.0.71", identity_seed="a", standalone=True, reg_number="10000000005"
    )
    mgr_b = IndoorExtensionManager(
        name="StaB", panel_ip="192.168.0.70", identity_seed="b", standalone=True, reg_number="10010110001"
    )
    mgr_a._on_sip_datagram = (  # type: ignore[method-assign]
        lambda d, a: seen_a.append(SIPPacket.parse(d).get_header("Call-ID"))
    )
    mgr_b._on_sip_datagram = (  # type: ignore[method-assign]
        lambda d, a: seen_b.append(SIPPacket.parse(d).get_header("Call-ID"))
    )
    sock._managers = [mgr_a, mgr_b]

    pkt_b = (
        "INVITE sip:10010110001@192.168.0.17:5060 SIP/2.0\r\n"
        "To: <sip:10010110001@192.168.0.17:5060>\r\n"
        "Call-ID: cid-b\r\n\r\n"
    ).encode()
    sock.dispatch(pkt_b, ("192.168.0.70", 5060))
    assert seen_b == ["cid-b"]
    assert seen_a == []


def test_virtual_indoor_mqtt_device_and_coordinator(mocker):
    client = Client()
    published: list[tuple[str, str]] = []
    mocker.patch.object(
        client,
        "publish",
        side_effect=lambda topic, payload="", **kw: published.append((topic, str(payload))),
    )
    mocker.patch("virtual_indoor_mqtt.get_shared_client", return_value=client)

    mqtt_cfg = AppConfig.MQTT(host="localhost", port=1883)
    db_cfg = AppConfig.Doorbell(
        name="DS-KH9510",
        ip="192.168.0.71",
        username="admin",
        password="pw",
        register_indoor_extension=True,
    )
    outdoor_cfg = AppConfig.Doorbell(
        name="Front Door",
        ip="192.168.0.70",
        username="admin",
        password="pw",
    )

    fake_db = MagicMock()
    fake_db._config = db_cfg
    fake_db._type = DeviceType.INDOOR
    fake_db._device_info.serialNumber.return_value = "J99229904"

    registry = Registry()
    registry[0] = fake_db

    async def run():
        coord = VirtualIndoorCoordinator(
            mqtt_config=mqtt_cfg,
            doorbell_configs=[db_cfg, outdoor_cfg],
            doorbell_registry=registry,
        )
        assert coord.resolve_originator_name("192.168.0.70") == "Front Door"

        # Avoid real socket bind during discovery test
        mocker.patch.object(IndoorExtensionManager, "async_start", return_value=None)
        mgr = await coord.async_add_linked_doorbell(fake_db)
        assert mgr is not None
        assert len(coord.managers) == 1

        topics = [t.lower() for t, _ in published]
        assert any("binary_sensor/" in t and "connected/config" in t for t in topics)
        assert any("sensor/" in t and "registration-status/config" in t for t in topics)
        assert any("sensor/" in t and "call-state/config" in t for t in topics)
        assert any("sensor/" in t and "last-call-result/config" in t for t in topics)
        assert any("sensor/" in t and "last-activity/config" in t for t in topics)
        assert any("event/" in t and "/ring/config" in t for t in topics)
        assert any("event/" in t and "extension-event/config" in t for t in topics)
        assert any("button/" in t and "answer-call/config" in t for t in topics)
        assert any("button/" in t and "reject-call/config" in t for t in topics)
        assert any("button/" in t and "hangup-call/config" in t for t in topics)
        assert any("button/" in t and "re-register/config" in t for t in topics)

        # Verify linked device carries via_device pointing to parent serial & shares availability
        config_payloads = [p for t, p in published if t.endswith("/config")]
        assert any('"via_device": "J99229904"' in p for p in config_payloads)
        assert any("hmd/hikvision_doorbell/DS-KH9510/availability" in p for p in config_payloads)

        await coord.async_shutdown()

    asyncio.run(run())
