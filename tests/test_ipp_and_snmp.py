"""Tests for pure-Python IPP, SNMP (Brother TLV), and Android/Mopria Avahi mDNS XML."""

from __future__ import annotations

import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "paper_printer_manager"))

from app.config import AppConfig, is_tailscale_ip
from app.ipp_client import (
    OP_GET_JOBS,
    OP_GET_PRINTER_ATTRIBUTES,
    TAG_END_OF_ATTRIBUTES,
    TAG_ENUM,
    TAG_INTEGER,
    TAG_JOB_ATTRIBUTES,
    TAG_KEYWORD,
    TAG_NAME_WITHOUT_LANGUAGE,
    TAG_OPERATION_ATTRIBUTES,
    TAG_PRINTER_ATTRIBUTES,
    TAG_URI,
    _encode_attr,
    build_ipp_request,
    parse_ipp_response,
)
from app.mdns_manager import render_avahi_service_xml
from app.snmp_client import (
    OID_BROTHER_MAINTENANCE,
    OID_LIFETIME_PAGES,
    _ber_int,
    _ber_octet_string,
    _ber_oid,
    _ber_tlv,
    build_snmp_get_request,
    parse_brother_maintenance_tlv,
    parse_snmp_response,
)


def test_ipp_request_and_response_parsing() -> None:
    req = build_ipp_request(
        OP_GET_PRINTER_ATTRIBUTES,
        [
            (TAG_URI, "printer-uri", "ipp://192.168.1.50:631/ipp/print"),
            (TAG_KEYWORD, "requested-attributes", ["printer-state", "marker-levels"]),
        ],
        request_id=42,
    )
    assert req[:8] == struct.pack(">BBHI", 2, 0, OP_GET_PRINTER_ATTRIBUTES, 42)
    assert req.endswith(bytes([TAG_END_OF_ATTRIBUTES]))

    # Construct synthetic Brother IPP Get-Printer-Attributes response with multi-valued markers
    resp_buf = bytearray(struct.pack(">BBHI", 2, 0, 0x0000, 42))
    resp_buf.append(TAG_OPERATION_ATTRIBUTES)
    resp_buf.extend(_encode_attr(TAG_KEYWORD, "status-message", "successful-ok"))
    resp_buf.append(TAG_PRINTER_ATTRIBUTES)
    resp_buf.extend(_encode_attr(TAG_ENUM, "printer-state", 3))
    resp_buf.extend(_encode_attr(TAG_NAME_WITHOUT_LANGUAGE, "marker-names", "Black Toner"))
    resp_buf.extend(_encode_attr(TAG_NAME_WITHOUT_LANGUAGE, "", "Drum Unit"))
    resp_buf.extend(_encode_attr(TAG_INTEGER, "marker-levels", 78))
    resp_buf.extend(_encode_attr(TAG_INTEGER, "", 91))
    resp_buf.append(TAG_END_OF_ATTRIBUTES)

    parsed = parse_ipp_response(bytes(resp_buf))
    assert parsed.ok is True
    assert parsed.request_id == 42
    assert parsed.printer_attributes["printer-state"] == 3
    assert parsed.printer_attributes["marker-names"] == ["Black Toner", "Drum Unit"]
    assert parsed.printer_attributes["marker-levels"] == [78, 91]


def test_ipp_multiple_job_groups() -> None:
    resp_buf = bytearray(struct.pack(">BBHI", 2, 0, 0x0000, 7))
    resp_buf.append(TAG_OPERATION_ATTRIBUTES)
    resp_buf.append(TAG_JOB_ATTRIBUTES)
    resp_buf.extend(_encode_attr(TAG_INTEGER, "job-id", 101))
    resp_buf.extend(_encode_attr(TAG_NAME_WITHOUT_LANGUAGE, "job-name", "Android Invoice.pdf"))
    resp_buf.append(TAG_JOB_ATTRIBUTES)
    resp_buf.extend(_encode_attr(TAG_INTEGER, "job-id", 102))
    resp_buf.extend(_encode_attr(TAG_NAME_WITHOUT_LANGUAGE, "job-name", "Tailscale Boarding Pass"))
    resp_buf.append(TAG_END_OF_ATTRIBUTES)

    parsed = parse_ipp_response(bytes(resp_buf))
    assert len(parsed.job_attributes) == 2
    assert parsed.job_attributes[0]["job-id"] == 101
    assert parsed.job_attributes[1]["job-name"] == "Tailscale Boarding Pass"


def test_snmp_v2c_roundtrip_and_brother_tlv() -> None:
    pkt = build_snmp_get_request([OID_LIFETIME_PAGES, OID_BROTHER_MAINTENANCE], community="public", request_id=99)
    assert pkt[0] == 0x30

    # Build a synthetic Brother maintenance TLV payload:
    # 0x6F (Black Toner) = 6450 (64.5%), 0x41 (Drum Unit) = 8200 (82.0%), 0x63 (Drum remaining pages) = 9840
    tlv_blob = (
        b"\x6f\x01\x04" + (6450).to_bytes(4, "big")
        + b"\x41\x01\x04" + (8200).to_bytes(4, "big")
        + b"\x63\x01\x04" + (9840).to_bytes(4, "big")
    )
    vb1 = _ber_tlv(0x30, _ber_oid(OID_LIFETIME_PAGES) + _ber_tlv(0x41, (4321).to_bytes(2, "big")))
    vb2 = _ber_tlv(0x30, _ber_oid(OID_BROTHER_MAINTENANCE) + _ber_octet_string(tlv_blob))
    pdu = _ber_tlv(0xA2, _ber_int(99) + _ber_int(0) + _ber_int(0) + _ber_tlv(0x30, vb1 + vb2))
    response_pkt = _ber_tlv(0x30, _ber_int(1) + _ber_octet_string("public") + pdu)

    decoded = parse_snmp_response(response_pkt)
    assert decoded[OID_LIFETIME_PAGES] == 4321
    parsed_tlv = parse_brother_maintenance_tlv(decoded[OID_BROTHER_MAINTENANCE])
    assert parsed_tlv["toner_level"] == 64.5
    assert parsed_tlv["drum_level"] == 82.0
    assert parsed_tlv["drum_remaining_pages"] == 9840


def test_avahi_service_xml_has_android_mopria_and_airprint_fields() -> None:
    cfg = AppConfig(
        printer_host="192.168.1.50",
        printer_name="Brother DCP-L2550DN (Manager)",
        queue_name="brother_dcp_l2550dn",
        cups_port=631,
        web_port=8099,
    )
    xml_str = render_avahi_service_xml(cfg, lan_ip="192.168.1.20")
    root = ET.fromstring(xml_str)
    service = root.find("service")
    assert service is not None
    assert service.findtext("type") == "_ipp._tcp"
    assert service.findtext("subtype") == "_universal._sub._ipp._tcp"
    assert service.findtext("port") == "631"

    txt_records = {el.text.split("=", 1)[0]: el.text.split("=", 1)[1] for el in service.findall("txt-record") if el.text}
    assert txt_records["rp"] == "printers/brother_dcp_l2550dn"
    assert "application/pdf" in txt_records["pdl"]
    assert "image/pwg-raster" in txt_records["pdl"]
    assert "image/urf" in txt_records["pdl"]
    assert txt_records["Duplex"] == "T"
    assert txt_records["Color"] == "F"


def test_tailscale_cgnat_detection() -> None:
    assert is_tailscale_ip("100.64.12.34") is True
    assert is_tailscale_ip("100.127.255.1") is True
    assert is_tailscale_ip("192.168.1.50") is False
    assert is_tailscale_ip("10.0.0.5") is False
    assert is_tailscale_ip("not-an-ip") is False


def test_universal_color_printer_avahi_and_tlv_supplies() -> None:
    cfg = AppConfig(
        printer_host="192.168.1.88",
        printer_name="HP Color LaserJet (Manager)",
        queue_name="hp_color_laserjet",
        printer_color_mode="auto",
        printer_duplex_mode="auto",
        cups_port=631,
        web_port=8099,
    )
    xml_str = render_avahi_service_xml(
        cfg,
        lan_ip="192.168.1.20",
        make_and_model="HP Color LaserJet Pro M454dw",
        supports_color=True,
        supports_duplex=True,
    )
    root = ET.fromstring(xml_str)
    service = root.find("service")
    assert service is not None
    txt = {el.text.split("=", 1)[0]: el.text.split("=", 1)[1] for el in service.findall("txt-record") if el.text}
    assert txt["Color"] == "T"
    assert txt["Duplex"] == "T"
    assert txt["usb_MFG"] == "HP"
    assert txt["product"] == "(HP Color LaserJet Pro M454dw)"

    # Verify color Brother TLV decodes CMYK + Drum cleanly
    color_tlv = (
        b"\x6f\x01\x04" + (8000).to_bytes(4, "big")
        + b"\x70\x01\x04" + (5500).to_bytes(4, "big")
        + b"\x71\x01\x04" + (4000).to_bytes(4, "big")
        + b"\x72\x01\x04" + (9000).to_bytes(4, "big")
        + b"\x41\x01\x04" + (7500).to_bytes(4, "big")
    )
    parsed = parse_brother_maintenance_tlv(color_tlv)
    roles = {s["role"]: s["level"] for s in parsed["supplies"]}
    assert roles == {"black": 80.0, "cyan": 55.0, "magenta": 40.0, "yellow": 90.0, "drum": 75.0}
