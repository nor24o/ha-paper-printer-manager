"""Zero-dependency pure-Python SNMP v2c GET client tailored for Brother DCP-L2550DN."""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

logger = logging.getLogger(__name__)

# Standard Printer-MIB & Brother Enterprise OIDs
OID_SYS_DESCR = "1.3.6.1.2.1.1.1.0"
OID_SYS_UPTIME = "1.3.6.1.2.1.1.3.0"
OID_LIFETIME_PAGES = "1.3.6.1.2.1.43.10.2.1.4.1.1"
OID_LCD_DISPLAY = "1.3.6.1.2.1.43.16.5.1.2.1.1"
OID_SUPPLY_1_DESC = "1.3.6.1.2.1.43.11.1.1.6.1.1"
OID_SUPPLY_1_MAX = "1.3.6.1.2.1.43.11.1.1.8.1.1"
OID_SUPPLY_1_LEVEL = "1.3.6.1.2.1.43.11.1.1.9.1.1"
OID_SUPPLY_2_DESC = "1.3.6.1.2.1.43.11.1.1.6.1.2"
OID_SUPPLY_2_MAX = "1.3.6.1.2.1.43.11.1.1.8.1.2"
OID_SUPPLY_2_LEVEL = "1.3.6.1.2.1.43.11.1.1.9.1.2"
OID_BROTHER_MAINTENANCE = "1.3.6.1.4.1.2435.2.3.9.4.2.1.5.5.8.0"


# ----------------------------------------------------------------------
# Minimal ASN.1 BER encoder / decoder for SNMP v2c GetRequest/GetResponse
# ----------------------------------------------------------------------
def _ber_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    chunks: list[int] = []
    while n > 0:
        chunks.append(n & 0xFF)
        n >>= 8
    chunks.reverse()
    return bytes([0x80 | len(chunks)] + chunks)


def _ber_tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _ber_len(len(body)) + body


def _ber_int(value: int) -> bytes:
    if value == 0:
        raw = b"\x00"
    else:
        length = (value.bit_length() + 8) // 8
        raw = value.to_bytes(length, byteorder="big", signed=True)
    return _ber_tlv(0x02, raw)


def _ber_octet_string(value: bytes | str) -> bytes:
    b = value.encode("utf-8") if isinstance(value, str) else value
    return _ber_tlv(0x04, b)


def _ber_oid(oid: str) -> bytes:
    parts = [int(x) for x in oid.strip(".").split(".")]
    if len(parts) < 2:
        raise ValueError(f"Invalid OID: {oid}")
    out = bytearray([40 * parts[0] + parts[1]])
    for num in parts[2:]:
        if num == 0:
            out.append(0)
            continue
        encoded: list[int] = []
        while num > 0:
            encoded.append(num & 0x7F)
            num >>= 7
        encoded.reverse()
        for i, byte in enumerate(encoded):
            out.append(byte | 0x80 if i < len(encoded) - 1 else byte)
    return _ber_tlv(0x06, bytes(out))


def build_snmp_get_request(oids: list[str], community: str = "public", request_id: int | None = None) -> bytes:
    req_id = request_id if request_id is not None else random.randint(1, 0x7FFFFFFF)
    varbinds = b"".join(_ber_tlv(0x30, _ber_oid(oid) + b"\x05\x00") for oid in oids)
    pdu_body = _ber_int(req_id) + _ber_int(0) + _ber_int(0) + _ber_tlv(0x30, varbinds)
    pdu = _ber_tlv(0xA0, pdu_body)  # GetRequest-PDU
    # SNMP v2c -> version = 1
    msg_body = _ber_int(1) + _ber_octet_string(community) + pdu
    return _ber_tlv(0x30, msg_body)


def _read_ber(buf: bytes, pos: int) -> tuple[int, bytes, int]:
    if pos >= len(buf):
        raise ValueError("Unexpected EOF in BER stream")
    tag = buf[pos]
    pos += 1
    if pos >= len(buf):
        raise ValueError("Unexpected EOF reading BER length")
    first_len = buf[pos]
    pos += 1
    if first_len < 0x80:
        length = first_len
    else:
        num_bytes = first_len & 0x7F
        if pos + num_bytes > len(buf):
            raise ValueError("BER length exceeds buffer")
        length = int.from_bytes(buf[pos : pos + num_bytes], "big")
        pos += num_bytes
    if pos + length > len(buf):
        raise ValueError("BER value exceeds buffer")
    val = buf[pos : pos + length]
    return tag, val, pos + length


def _decode_oid(raw: bytes) -> str:
    if not raw:
        return ""
    first = raw[0]
    parts = [first // 40, first % 40]
    val = 0
    for b in raw[1:]:
        val = (val << 7) | (b & 0x7F)
        if not (b & 0x80):
            parts.append(val)
            val = 0
    return ".".join(str(p) for p in parts)


def _decode_snmp_value(tag: int, raw: bytes) -> Any:
    if tag == 0x02:  # INTEGER
        return int.from_bytes(raw, "big", signed=True) if raw else 0
    if tag in (0x41, 0x42, 0x43, 0x46):  # Counter32, Gauge32, TimeTicks, Counter64
        return int.from_bytes(raw, "big", signed=False) if raw else 0
    if tag == 0x04:  # OCTET STRING (return raw bytes so TLV parsers work cleanly)
        return raw
    if tag == 0x06:  # OID
        return _decode_oid(raw)
    if tag in (0x05, 0x80, 0x81, 0x82):  # NULL, noSuchObject, noSuchInstance, endOfMibView
        return None
    return raw


def parse_snmp_response(packet: bytes) -> dict[str, Any]:
    """Decode an SNMP GetResponse packet into {oid: value}."""
    tag, msg_body, _ = _read_ber(packet, 0)
    if tag != 0x30:
        raise ValueError("Expected SNMP SEQUENCE")
    pos = 0
    _, _, pos = _read_ber(msg_body, pos)  # version
    _, _, pos = _read_ber(msg_body, pos)  # community
    pdu_tag, pdu_body, _ = _read_ber(msg_body, pos)
    if pdu_tag != 0xA2:  # GetResponse-PDU
        raise ValueError(f"Unexpected SNMP PDU tag: 0x{pdu_tag:02x}")

    ppos = 0
    _, _, ppos = _read_ber(pdu_body, ppos)  # request-id
    _, _, ppos = _read_ber(pdu_body, ppos)  # error-status
    _, _, ppos = _read_ber(pdu_body, ppos)  # error-index
    vb_tag, vb_body, _ = _read_ber(pdu_body, ppos)
    if vb_tag != 0x30:
        raise ValueError("Expected VarBindList SEQUENCE")

    results: dict[str, Any] = {}
    vpos = 0
    while vpos < len(vb_body):
        item_tag, item_body, vpos = _read_ber(vb_body, vpos)
        if item_tag != 0x30:
            continue
        ipos = 0
        oid_tag, oid_raw, ipos = _read_ber(item_body, ipos)
        val_tag, val_raw, _ = _read_ber(item_body, ipos)
        if oid_tag == 0x06:
            results[_decode_oid(oid_raw)] = _decode_snmp_value(val_tag, val_raw)
    return results


def parse_brother_maintenance_tlv(raw: bytes) -> dict[str, Any]:
    """Decode Brother proprietary brInfoMaintenance (1.3.6.1.4.1.2435.2.3.9.4.2.1.5.5.8.0) TLV payload."""
    parsed: dict[str, Any] = {}
    i = 0
    n = len(raw)
    while i <= n - 7:
        ident = raw[i]
        if raw[i + 1 : i + 3] == b"\x01\x04":
            val = int.from_bytes(raw[i + 3 : i + 7], "big")
            if ident in (0x6F, 0x81) and "toner_level" not in parsed:
                if 0 <= val <= 10000:
                    parsed["toner_level"] = round(val / 100.0, 1)
            elif ident in (0x41, 0x31) and "drum_level" not in parsed:
                if 0 <= val <= 10000:
                    parsed["drum_level"] = round(val / 100.0, 1)
            elif ident == 0x63:
                parsed["drum_remaining_pages"] = val
            elif ident == 0x64:
                parsed["drum_counter"] = val
            i += 7
        else:
            i += 1
    return parsed


class _SnmpProtocol(asyncio.DatagramProtocol):
    def __init__(self, future: asyncio.Future[bytes]) -> None:
        self.future = future

    def datagram_received(self, data: bytes, addr: Any) -> None:
        if not self.future.done():
            self.future.set_result(data)

    def error_received(self, exc: Exception) -> None:
        if not self.future.done():
            self.future.set_exception(exc)


async def snmp_get(host: str, oids: list[str], community: str = "public", port: int = 161, timeout: float = 3.0) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[bytes] = loop.create_future()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _SnmpProtocol(fut),
        remote_addr=(host, port),
    )
    try:
        packet = build_snmp_get_request(oids, community=community)
        transport.sendto(packet)
        response = await asyncio.wait_for(fut, timeout=timeout)
        return parse_snmp_response(response)
    finally:
        transport.close()


def _safe_text(val: Any) -> str:
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace").strip("\x00 \r\n\t")
    if val is None:
        return ""
    return str(val).strip()


async def poll_brother_snmp(host: str, community: str = "public", timeout: float = 3.0) -> dict[str, Any]:
    """Query Brother DCP-L2550DN telemetry via SNMP v2c (Printer-MIB + Brother maintenance TLV)."""
    oids = [
        OID_SYS_DESCR,
        OID_SYS_UPTIME,
        OID_LIFETIME_PAGES,
        OID_LCD_DISPLAY,
        OID_SUPPLY_1_DESC,
        OID_SUPPLY_1_MAX,
        OID_SUPPLY_1_LEVEL,
        OID_SUPPLY_2_DESC,
        OID_SUPPLY_2_MAX,
        OID_SUPPLY_2_LEVEL,
        OID_BROTHER_MAINTENANCE,
    ]
    data = await snmp_get(host, oids, community=community, timeout=timeout)

    result: dict[str, Any] = {
        "snmp_ok": True,
        "sys_descr": _safe_text(data.get(OID_SYS_DESCR)),
        "uptime_seconds": int(data[OID_SYS_UPTIME]) // 100 if isinstance(data.get(OID_SYS_UPTIME), int) else None,
        "lifetime_pages": int(data[OID_LIFETIME_PAGES]) if isinstance(data.get(OID_LIFETIME_PAGES), int) else None,
        "lcd_display": _safe_text(data.get(OID_LCD_DISPLAY)),
        "toner_level": None,
        "drum_level": None,
        "drum_remaining_pages": None,
        "drum_counter": None,
    }

    # Prefer Brother proprietary TLV percentages (much more accurate on DCP-L2550DN)
    maint = data.get(OID_BROTHER_MAINTENANCE)
    if isinstance(maint, bytes) and len(maint) >= 7:
        tlv = parse_brother_maintenance_tlv(maint)
        for k, v in tlv.items():
            if v is not None:
                result[k] = v

    # Fallback to standard Printer-MIB supplies if TLV lacked either metric
    for desc_oid, max_oid, lvl_oid in (
        (OID_SUPPLY_1_DESC, OID_SUPPLY_1_MAX, OID_SUPPLY_1_LEVEL),
        (OID_SUPPLY_2_DESC, OID_SUPPLY_2_MAX, OID_SUPPLY_2_LEVEL),
    ):
        desc = _safe_text(data.get(desc_oid)).lower()
        max_cap = data.get(max_oid)
        lvl = data.get(lvl_oid)
        if isinstance(max_cap, int) and isinstance(lvl, int) and max_cap > 0 and lvl >= 0:
            pct = round(min(100.0, (lvl / max_cap) * 100.0), 1)
            if "toner" in desc and result["toner_level"] is None:
                result["toner_level"] = pct
            elif "drum" in desc and result["drum_level"] is None:
                result["drum_level"] = pct

    return result
