"""Zero-dependency pure-Python SNMP v2c GET client for universal Printer-MIB + Brother TLV telemetry."""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

from .ipp_client import infer_supply_color, infer_supply_role

logger = logging.getLogger(__name__)

# Standard Printer-MIB (RFC 3805) & Host-Resources-MIB OIDs (HP, Canon, Epson, Brother, Xerox, Kyocera, Ricoh, Samsung)
OID_SYS_DESCR = "1.3.6.1.2.1.1.1.0"
OID_SYS_UPTIME = "1.3.6.1.2.1.1.3.0"
OID_HR_DEVICE_DESCR = "1.3.6.1.2.1.25.3.2.1.3.1"
OID_LIFETIME_PAGES = "1.3.6.1.2.1.43.10.2.1.4.1.1"
OID_LCD_DISPLAY = "1.3.6.1.2.1.43.16.5.1.2.1.1"
OID_BROTHER_MAINTENANCE = "1.3.6.1.4.1.2435.2.3.9.4.2.1.5.5.8.0"
OID_BROTHER_COUNTERS = "1.3.6.1.4.1.2435.2.3.9.4.2.1.5.5.10.0"
OID_BROTHER_SCAN_ADF = "1.3.6.1.4.1.2435.2.3.9.4.2.1.5.5.54.2.2.1.3.1"
OID_BROTHER_SCAN_FLATBED = "1.3.6.1.4.1.2435.2.3.9.4.2.1.5.5.54.2.2.1.3.2"

SUPPLY_INDEXES = (1, 2, 3, 4, 5, 6)
OID_SUPPLY_DESC_BASE = "1.3.6.1.2.1.43.11.1.1.6.1"
OID_SUPPLY_MAX_BASE = "1.3.6.1.2.1.43.11.1.1.8.1"
OID_SUPPLY_LVL_BASE = "1.3.6.1.2.1.43.11.1.1.9.1"

# Backwards-compatible aliases
OID_SUPPLY_1_DESC = f"{OID_SUPPLY_DESC_BASE}.1"
OID_SUPPLY_1_MAX = f"{OID_SUPPLY_MAX_BASE}.1"
OID_SUPPLY_1_LEVEL = f"{OID_SUPPLY_LVL_BASE}.1"
OID_SUPPLY_2_DESC = f"{OID_SUPPLY_DESC_BASE}.2"
OID_SUPPLY_2_MAX = f"{OID_SUPPLY_MAX_BASE}.2"
OID_SUPPLY_2_LEVEL = f"{OID_SUPPLY_LVL_BASE}.2"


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
    supplies: list[dict[str, Any]] = []
    seen_roles: set[str] = set()

    color_map = {
        0x6F: ("Black Toner", "black", "#60a5fa"),
        0x81: ("Black Toner", "black", "#60a5fa"),
        0x70: ("Cyan Toner", "cyan", "#06b6d4"),
        0x82: ("Cyan Toner", "cyan", "#06b6d4"),
        0x71: ("Magenta Toner", "magenta", "#ec4899"),
        0x83: ("Magenta Toner", "magenta", "#ec4899"),
        0x72: ("Yellow Toner", "yellow", "#eab308"),
        0x84: ("Yellow Toner", "yellow", "#eab308"),
        0x41: ("Drum Unit", "drum", "#10b981"),
        0x31: ("Drum Unit", "drum", "#10b981"),
        0x69: ("Belt Unit", "belt", "#a855f7"),
        0x6A: ("Fuser Unit", "fuser", "#f97316"),
    }

    i = 0
    n = len(raw)
    while i <= n - 7:
        ident = raw[i]
        if raw[i + 1 : i + 3] == b"\x01\x04":
            val = int.from_bytes(raw[i + 3 : i + 7], "big")
            if ident in color_map and 0 <= val <= 10000:
                name, role, color_hex = color_map[ident]
                pct = round(val / 100.0, 1)
                if role not in seen_roles:
                    seen_roles.add(role)
                    supplies.append({"name": name, "role": role, "color": color_hex, "level": pct})
                if role == "black" and "toner_level" not in parsed:
                    parsed["toner_level"] = pct
                elif role == "drum" and "drum_level" not in parsed:
                    parsed["drum_level"] = pct
            elif ident == 0x63:
                parsed["drum_remaining_pages"] = val
            elif ident == 0x64:
                parsed["drum_counter"] = val
            i += 7
        else:
            i += 1

    if supplies:
        parsed["supplies"] = supplies
    return parsed


def parse_brother_counters_tlv(raw: bytes) -> dict[str, int]:
    """Decode Brother brInfoCounter (1.3.6.1.4.1.2435.2.3.9.4.2.1.5.5.10.0) 7-byte TLV page counters."""
    parsed: dict[str, int] = {}
    tag_map = {
        0x00: "total_pages",
        0x01: "bw_pages",
        0x02: "color_pages",
        0x06: "duplex_pages",
    }
    i = 0
    n = len(raw)
    while i <= n - 7:
        ident = raw[i]
        if raw[i + 1 : i + 3] == b"\x01\x04":
            val = int.from_bytes(raw[i + 3 : i + 7], "big")
            if ident in tag_map and tag_map[ident] not in parsed:
                parsed[tag_map[ident]] = val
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


async def poll_printer_snmp(host: str, community: str = "public", timeout: float = 3.0) -> dict[str, Any]:
    """Query universal Printer-MIB (RFC 3805) + optional Brother maintenance TLV telemetry via SNMP v2c."""
    base_oids = [
        OID_SYS_DESCR,
        OID_SYS_UPTIME,
        OID_HR_DEVICE_DESCR,
        OID_LIFETIME_PAGES,
        OID_LCD_DISPLAY,
        OID_BROTHER_MAINTENANCE,
        OID_BROTHER_COUNTERS,
        OID_BROTHER_SCAN_ADF,
        OID_BROTHER_SCAN_FLATBED,
    ]
    supply_oids: list[str] = []
    for idx in SUPPLY_INDEXES:
        supply_oids.extend(
            [
                f"{OID_SUPPLY_DESC_BASE}.{idx}",
                f"{OID_SUPPLY_MAX_BASE}.{idx}",
                f"{OID_SUPPLY_LVL_BASE}.{idx}",
            ]
        )

    data = await snmp_get(host, base_oids, community=community, timeout=timeout)
    try:
        supply_data = await snmp_get(host, supply_oids, community=community, timeout=timeout)
        data.update(supply_data)
    except Exception as exc:
        logger.debug("SNMP supplies table query skipped/failed (%s): %s", host, exc)

    sys_descr = _safe_text(data.get(OID_SYS_DESCR))
    hr_descr = _safe_text(data.get(OID_HR_DEVICE_DESCR))

    # Parse Brother proprietary counters TLV (total / bw / color / duplex) + scan counters if supported
    counters_raw = data.get(OID_BROTHER_COUNTERS)
    brother_counters = parse_brother_counters_tlv(counters_raw) if isinstance(counters_raw, bytes) and len(counters_raw) >= 7 else {}

    scan_adf = data.get(OID_BROTHER_SCAN_ADF)
    scan_flatbed = data.get(OID_BROTHER_SCAN_FLATBED)
    scan_parts = [v for v in (scan_adf, scan_flatbed) if isinstance(v, int) and v >= 0]
    device_scans_total = sum(scan_parts) if scan_parts else None

    lifetime = int(data[OID_LIFETIME_PAGES]) if isinstance(data.get(OID_LIFETIME_PAGES), int) else brother_counters.get("total_pages")

    result: dict[str, Any] = {
        "snmp_ok": True,
        "sys_descr": sys_descr,
        "device_descr": hr_descr,
        "uptime_seconds": int(data[OID_SYS_UPTIME]) // 100 if isinstance(data.get(OID_SYS_UPTIME), int) else None,
        "lifetime_pages": lifetime,
        "bw_pages": brother_counters.get("bw_pages"),
        "color_pages": brother_counters.get("color_pages"),
        "duplex_pages": brother_counters.get("duplex_pages"),
        "device_scans_total": device_scans_total,
        "scan_adf_count": scan_adf if isinstance(scan_adf, int) and scan_adf >= 0 else None,
        "scan_flatbed_count": scan_flatbed if isinstance(scan_flatbed, int) and scan_flatbed >= 0 else None,
        "lcd_display": _safe_text(data.get(OID_LCD_DISPLAY)),
        "toner_level": None,
        "drum_level": None,
        "drum_remaining_pages": None,
        "drum_counter": None,
        "supplies": [],
    }

    # Parse Brother proprietary TLV when present (gives exact % on Brother laser printers)
    tlv_supplies: list[dict[str, Any]] = []
    maint = data.get(OID_BROTHER_MAINTENANCE)
    if isinstance(maint, bytes) and len(maint) >= 7:
        tlv = parse_brother_maintenance_tlv(maint)
        tlv_supplies = list(tlv.pop("supplies", []))
        for k, v in tlv.items():
            if v is not None:
                result[k] = v

    # Parse standard RFC 3805 Printer-MIB supplies (works across HP, Canon, Epson, Xerox, Kyocera, Ricoh, Brother)
    mib_supplies: list[dict[str, Any]] = []
    for idx in SUPPLY_INDEXES:
        desc = _safe_text(data.get(f"{OID_SUPPLY_DESC_BASE}.{idx}"))
        max_cap = data.get(f"{OID_SUPPLY_MAX_BASE}.{idx}")
        lvl = data.get(f"{OID_SUPPLY_LVL_BASE}.{idx}")
        if not desc and not isinstance(lvl, int):
            continue
        pct: float | None = None
        if isinstance(max_cap, int) and isinstance(lvl, int) and max_cap > 0 and lvl >= 0:
            pct = round(min(100.0, (lvl / max_cap) * 100.0), 1)
        elif isinstance(lvl, int) and 0 <= lvl <= 100 and (not isinstance(max_cap, int) or max_cap <= 0):
            pct = float(lvl)

        label = desc or f"Supply {idx}"
        role = infer_supply_role(label)
        color_hex = infer_supply_color(label)
        if pct is not None:
            mib_supplies.append({"name": label, "role": role, "color": color_hex, "level": pct})
            if role in ("black", "toner", "ink") and result["toner_level"] is None:
                result["toner_level"] = pct
            elif role == "drum" and result["drum_level"] is None:
                result["drum_level"] = pct

    # Prefer TLV supplies for Brother if populated, otherwise standard Printer-MIB supplies
    result["supplies"] = tlv_supplies if tlv_supplies else mib_supplies
    if result["toner_level"] is None:
        for sup in result["supplies"]:
            if sup.get("level") is not None and sup.get("role") not in ("drum", "waste", "fuser", "belt"):
                result["toner_level"] = sup["level"]
                break

    return result


# Backwards-compatible alias
async def poll_brother_snmp(host: str, community: str = "public", timeout: float = 3.0) -> dict[str, Any]:
    return await poll_printer_snmp(host, community=community, timeout=timeout)
