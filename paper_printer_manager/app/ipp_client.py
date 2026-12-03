"""Pure-Python RFC 8010/8011 IPP client for CUPS and Brother DCP-L2550DN."""

from __future__ import annotations

import logging
import struct
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# IPP Operation IDs
OP_PRINT_JOB = 0x0002
OP_VALIDATE_JOB = 0x0004
OP_CANCEL_JOB = 0x0008
OP_GET_JOB_ATTRIBUTES = 0x0009
OP_GET_JOBS = 0x000A
OP_GET_PRINTER_ATTRIBUTES = 0x000B
OP_HOLD_JOB = 0x000C
OP_RELEASE_JOB = 0x000D
OP_PAUSE_PRINTER = 0x0010
OP_RESUME_PRINTER = 0x0011

# Delimiter Tags
TAG_OPERATION_ATTRIBUTES = 0x01
TAG_JOB_ATTRIBUTES = 0x02
TAG_END_OF_ATTRIBUTES = 0x03
TAG_PRINTER_ATTRIBUTES = 0x04
TAG_UNSUPPORTED_ATTRIBUTES = 0x05

# Value Tags
TAG_INTEGER = 0x21
TAG_BOOLEAN = 0x22
TAG_ENUM = 0x23
TAG_OCTET_STRING = 0x30
TAG_DATETIME = 0x31
TAG_RESOLUTION = 0x32
TAG_RANGE_OF_INTEGER = 0x33
TAG_BEG_COLLECTION = 0x34
TAG_TEXT_WITH_LANGUAGE = 0x35
TAG_NAME_WITH_LANGUAGE = 0x36
TAG_END_COLLECTION = 0x37
TAG_TEXT_WITHOUT_LANGUAGE = 0x41
TAG_NAME_WITHOUT_LANGUAGE = 0x42
TAG_KEYWORD = 0x44
TAG_URI = 0x45
TAG_URI_SCHEME = 0x46
TAG_CHARSET = 0x47
TAG_NATURAL_LANGUAGE = 0x48
TAG_MIME_MEDIA_TYPE = 0x49
TAG_MEMBER_ATTR_NAME = 0x4A

PRINTER_STATE_MAP = {
    3: "idle",
    4: "printing",
    5: "stopped",
}

JOB_STATE_MAP = {
    3: "pending",
    4: "held",
    5: "printing",
    6: "held",  # processing-stopped
    7: "canceled",
    8: "aborted",
    9: "completed",
}


def _encode_attr(tag: int, name: str, value: Any) -> bytes:
    name_b = name.encode("utf-8")
    if tag in (TAG_INTEGER, TAG_ENUM):
        val_b = struct.pack(">i", int(value))
    elif tag == TAG_BOOLEAN:
        val_b = b"\x01" if value else b"\x00"
    elif isinstance(value, bytes):
        val_b = value
    else:
        val_b = str(value).encode("utf-8")
    return struct.pack(">BH", tag, len(name_b)) + name_b + struct.pack(">H", len(val_b)) + val_b


def build_ipp_request(
    operation_id: int,
    op_attributes: list[tuple[int, str, Any]],
    *,
    job_attributes: list[tuple[int, str, Any]] | None = None,
    document_bytes: bytes = b"",
    request_id: int = 1,
    version: tuple[int, int] = (2, 0),
) -> bytes:
    """Encode a binary RFC 8010 IPP request."""
    buf = bytearray()
    buf.extend(struct.pack(">BBHI", version[0], version[1], operation_id, request_id))
    buf.append(TAG_OPERATION_ATTRIBUTES)

    # RFC 8011 mandates attributes-charset and attributes-natural-language first
    buf.extend(_encode_attr(TAG_CHARSET, "attributes-charset", "utf-8"))
    buf.extend(_encode_attr(TAG_NATURAL_LANGUAGE, "attributes-natural-language", "en"))

    for tag, name, val in op_attributes:
        if isinstance(val, (list, tuple)):
            for idx, item in enumerate(val):
                buf.extend(_encode_attr(tag, name if idx == 0 else "", item))
        else:
            buf.extend(_encode_attr(tag, name, val))

    if job_attributes:
        buf.append(TAG_JOB_ATTRIBUTES)
        for tag, name, val in job_attributes:
            if isinstance(val, (list, tuple)):
                for idx, item in enumerate(val):
                    buf.extend(_encode_attr(tag, name if idx == 0 else "", item))
            else:
                buf.extend(_encode_attr(tag, name, val))

    buf.append(TAG_END_OF_ATTRIBUTES)
    if document_bytes:
        buf.extend(document_bytes)
    return bytes(buf)


@dataclass
class IppResponse:
    version: tuple[int, int]
    status_code: int
    request_id: int
    operation_attributes: dict[str, Any]
    printer_attributes: dict[str, Any]
    job_attributes: list[dict[str, Any]]

    @property
    def ok(self) -> bool:
        return self.status_code < 0x0400


def _decode_value(tag: int, raw: bytes) -> Any:
    if tag in (TAG_INTEGER, TAG_ENUM) and len(raw) == 4:
        return struct.unpack(">i", raw)[0]
    if tag == TAG_BOOLEAN and len(raw) == 1:
        return raw[0] != 0
    if tag == TAG_RANGE_OF_INTEGER and len(raw) == 8:
        low, high = struct.unpack(">ii", raw)
        return (low, high)
    if tag == TAG_RESOLUTION and len(raw) == 9:
        cross, feed, unit = struct.unpack(">iiB", raw)
        return {"cross_feed": cross, "feed": feed, "unit": "dpi" if unit == 3 else "dpcm"}
    if tag == TAG_DATETIME and len(raw) == 11:
        year, month, day, hour, minute, sec, deci, direction, tz_h, tz_m = struct.unpack(">HBBBBBBcBB", raw)
        sign = direction.decode("ascii", errors="ignore") or "+"
        return f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{sec:02d}{sign}{tz_h:02d}:{tz_m:02d}"
    if tag in (
        TAG_TEXT_WITHOUT_LANGUAGE,
        TAG_NAME_WITHOUT_LANGUAGE,
        TAG_KEYWORD,
        TAG_URI,
        TAG_URI_SCHEME,
        TAG_CHARSET,
        TAG_NATURAL_LANGUAGE,
        TAG_MIME_MEDIA_TYPE,
        TAG_MEMBER_ATTR_NAME,
    ):
        return raw.decode("utf-8", errors="replace")
    if tag in (TAG_TEXT_WITH_LANGUAGE, TAG_NAME_WITH_LANGUAGE) and len(raw) >= 4:
        lang_len = struct.unpack(">H", raw[0:2])[0]
        idx = 2 + lang_len
        if idx + 2 <= len(raw):
            text_len = struct.unpack(">H", raw[idx : idx + 2])[0]
            return raw[idx + 2 : idx + 2 + text_len].decode("utf-8", errors="replace")
    if tag in (0x10, 0x11, 0x12, 0x13):  # unsupported / unknown / no-value
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.hex()


def parse_ipp_response(data: bytes) -> IppResponse:
    """Parse a binary RFC 8010 IPP response into structured attribute dictionaries."""
    if len(data) < 8:
        raise ValueError(f"IPP response too short ({len(data)} bytes)")

    major, minor, status_code, request_id = struct.unpack(">BBHI", data[:8])
    pos = 8

    op_attrs: dict[str, Any] = {}
    printer_attrs: dict[str, Any] = {}
    job_groups: list[dict[str, Any]] = []

    current_group: dict[str, Any] | None = None
    last_name: str | None = None
    collection_depth = 0

    while pos < len(data):
        tag = data[pos]
        pos += 1

        if tag == TAG_END_OF_ATTRIBUTES:
            break

        # Delimiter tag (0x00 .. 0x0F)
        if tag < 0x10:
            last_name = None
            collection_depth = 0
            if tag == TAG_OPERATION_ATTRIBUTES:
                current_group = op_attrs
            elif tag == TAG_PRINTER_ATTRIBUTES:
                current_group = printer_attrs
            elif tag == TAG_JOB_ATTRIBUTES:
                grp: dict[str, Any] = {}
                job_groups.append(grp)
                current_group = grp
            else:
                current_group = {}
            continue

        if pos + 2 > len(data):
            break
        name_len = struct.unpack(">H", data[pos : pos + 2])[0]
        pos += 2
        if pos + name_len + 2 > len(data):
            break
        name = data[pos : pos + name_len].decode("utf-8", errors="replace")
        pos += name_len

        val_len = struct.unpack(">H", data[pos : pos + 2])[0]
        pos += 2
        if pos + val_len > len(data):
            break
        raw_val = data[pos : pos + val_len]
        pos += val_len

        if tag == TAG_BEG_COLLECTION:
            collection_depth += 1
            if name:
                last_name = name
            continue
        if tag == TAG_END_COLLECTION:
            collection_depth = max(0, collection_depth - 1)
            continue
        if collection_depth > 0:
            # Skip nested collection members cleanly so top-level attributes stay flat and predictable
            continue

        val = _decode_value(tag, raw_val)
        if current_group is None:
            continue

        if name:
            last_name = name
            current_group[name] = val
        elif last_name:
            prev = current_group.get(last_name)
            if isinstance(prev, list):
                prev.append(val)
            else:
                current_group[last_name] = [prev, val]

    return IppResponse(
        version=(major, minor),
        status_code=status_code,
        request_id=request_id,
        operation_attributes=op_attrs,
        printer_attributes=printer_attrs,
        job_attributes=job_groups,
    )


def _as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    if isinstance(val, list):
        return val
    return [val]


def infer_supply_role(name: str, supply_type: str = "") -> str:
    lower = f"{name} {supply_type}".lower()
    if any(k in lower for k in ("drum", "opc", "photoconductor", "imaging")):
        return "drum"
    if any(k in lower for k in ("waste", "maintenance")):
        return "waste"
    if "fuser" in lower:
        return "fuser"
    if "belt" in lower:
        return "belt"
    if "cyan" in lower:
        return "cyan"
    if "magenta" in lower:
        return "magenta"
    if "yellow" in lower:
        return "yellow"
    if "black" in lower or "bk" in lower:
        return "black"
    if "ink" in lower:
        return "ink"
    return "toner"


def infer_supply_color(name: str, supply_type: str = "", raw_color: str = "") -> str:
    if raw_color and raw_color.startswith("#") and len(raw_color) in (4, 7) and raw_color.lower() != "#000000":
        return raw_color
    role = infer_supply_role(name, supply_type)
    palette = {
        "cyan": "#06b6d4",
        "magenta": "#ec4899",
        "yellow": "#eab308",
        "black": "#60a5fa",
        "toner": "#60a5fa",
        "ink": "#38bdf8",
        "drum": "#10b981",
        "belt": "#a855f7",
        "fuser": "#f97316",
        "waste": "#94a3b8",
    }
    return palette.get(role, "#60a5fa")


class IppClient:
    """Async IPP client for communicating with CUPS and Brother DCP-L2550DN."""

    def __init__(self, timeout: float = 8.0) -> None:
        self.timeout = timeout

    async def _send(self, http_url: str, payload: bytes) -> IppResponse:
        headers = {
            "Content-Type": "application/ipp",
            "Accept": "application/ipp",
        }
        async with httpx.AsyncClient(timeout=self.timeout, verify=False) as client:
            resp = await client.post(http_url, content=payload, headers=headers)
            resp.raise_for_status()
            return parse_ipp_response(resp.content)

    @staticmethod
    def _to_ipp_uri(http_url: str) -> str:
        if http_url.startswith("http://"):
            return "ipp://" + http_url[len("http://") :]
        if http_url.startswith("https://"):
            return "ipps://" + http_url[len("https://") :]
        return http_url

    async def get_printer_attributes(
        self,
        http_url: str,
        requested: list[str] | None = None,
    ) -> dict[str, Any]:
        attrs: list[tuple[int, str, Any]] = [
            (TAG_URI, "printer-uri", self._to_ipp_uri(http_url)),
        ]
        if requested:
            attrs.append((TAG_KEYWORD, "requested-attributes", requested))
        payload = build_ipp_request(OP_GET_PRINTER_ATTRIBUTES, attrs)
        res = await self._send(http_url, payload)
        if not res.ok:
            raise RuntimeError(f"IPP Get-Printer-Attributes failed (status=0x{res.status_code:04x})")
        return res.printer_attributes

    async def probe_printer_ipp_url(self, host: str, port: int = 631) -> str | None:
        """Probe standard IPP paths across HP, Canon, Epson, Brother, Xerox, Kyocera, Ricoh, etc."""
        candidates = (
            f"http://{host}:{port}/ipp/print",
            f"http://{host}:{port}/ipp/printer",
            f"http://{host}:{port}/ipp",
            f"http://{host}:{port}/",
        )
        for url in candidates:
            try:
                attrs = await self.get_printer_attributes(url, requested=["printer-state", "printer-make-and-model"])
                if attrs:
                    return url
            except Exception:
                continue
        return None

    async def get_printer_status(self, http_url: str) -> dict[str, Any]:
        """Fetch universal live state, capabilities, and all ink/toner/drum supplies via IPP."""
        attrs = await self.get_printer_attributes(
            http_url,
            requested=[
                "printer-name",
                "printer-info",
                "printer-make-and-model",
                "printer-state",
                "printer-state-reasons",
                "printer-state-message",
                "printer-is-accepting-jobs",
                "printer-up-time",
                "marker-names",
                "marker-types",
                "marker-colors",
                "marker-levels",
                "marker-low-levels",
                "marker-high-levels",
                "queued-job-count",
                "document-format-supported",
                "sides-supported",
                "color-supported",
                "print-color-mode-supported",
            ],
        )

        state_code = attrs.get("printer-state")
        state = PRINTER_STATE_MAP.get(state_code, "unknown")
        reasons = [str(r) for r in _as_list(attrs.get("printer-state-reasons")) if r and r != "none"]

        names = _as_list(attrs.get("marker-names"))
        types = _as_list(attrs.get("marker-types"))
        colors = _as_list(attrs.get("marker-colors"))
        levels = _as_list(attrs.get("marker-levels"))

        toner_level: int | None = None
        drum_level: int | None = None
        markers: list[dict[str, Any]] = []

        for idx, m_name in enumerate(names):
            m_type = str(types[idx]) if idx < len(types) else ""
            m_color = str(colors[idx]) if idx < len(colors) else ""
            m_lvl = levels[idx] if idx < len(levels) else None
            lvl_int = int(m_lvl) if isinstance(m_lvl, int) and 0 <= m_lvl <= 100 else None
            color_hex = infer_supply_color(str(m_name), m_type, m_color)
            role = infer_supply_role(str(m_name), m_type)
            markers.append(
                {
                    "name": str(m_name),
                    "type": m_type,
                    "role": role,
                    "color": color_hex,
                    "level": lvl_int,
                }
            )

            if role in ("black", "toner", "ink") and toner_level is None and lvl_int is not None:
                toner_level = lvl_int
            elif role == "drum" and drum_level is None and lvl_int is not None:
                drum_level = lvl_int

        # Fallback primary supply level if only color/generic markers exist
        if toner_level is None:
            for mk in markers:
                if mk["level"] is not None and mk["role"] not in ("drum", "waste", "fuser", "belt"):
                    toner_level = mk["level"]
                    break

        color_modes = [str(c).lower() for c in _as_list(attrs.get("print-color-mode-supported"))]
        supports_color = bool(attrs.get("color-supported")) or any("color" in c for c in color_modes) or any(
            mk["role"] in ("cyan", "magenta", "yellow") for mk in markers
        )
        supports_duplex = any("two-sided" in str(s) for s in _as_list(attrs.get("sides-supported")))

        return {
            "online": True,
            "state": state,
            "state_reasons": reasons,
            "state_message": str(attrs.get("printer-state-message") or ""),
            "make_and_model": str(attrs.get("printer-make-and-model") or attrs.get("printer-info") or "Network Printer"),
            "accepting_jobs": bool(attrs.get("printer-is-accepting-jobs", True)),
            "queued_job_count": int(attrs.get("queued-job-count") or 0),
            "uptime_seconds": attrs.get("printer-up-time"),
            "toner_level": toner_level,
            "drum_level": drum_level,
            "markers": markers,
            "supports_color": supports_color,
            "supports_duplex": supports_duplex,
        }

    # Backwards-compatible alias
    async def get_brother_status(self, http_url: str) -> dict[str, Any]:
        return await self.get_printer_status(http_url)

    async def get_jobs(self, http_url: str, which_jobs: str = "all", limit: int = 200) -> list[dict[str, Any]]:
        attrs: list[tuple[int, str, Any]] = [
            (TAG_URI, "printer-uri", self._to_ipp_uri(http_url)),
            (TAG_KEYWORD, "which-jobs", which_jobs),
            (TAG_INTEGER, "limit", limit),
            (
                TAG_KEYWORD,
                "requested-attributes",
                [
                    "job-id",
                    "job-name",
                    "job-state",
                    "job-state-reasons",
                    "job-state-message",
                    "job-originating-user-name",
                    "job-originating-host-name",
                    "job-impressions-completed",
                    "job-media-sheets-completed",
                    "job-k-octets",
                    "document-format",
                    "copies",
                    "sides",
                    "media",
                    "time-at-creation",
                    "time-at-completed",
                ],
            ),
        ]
        payload = build_ipp_request(OP_GET_JOBS, attrs)
        res = await self._send(http_url, payload)
        if not res.ok:
            raise RuntimeError(f"IPP Get-Jobs failed (status=0x{res.status_code:04x})")
        return res.job_attributes

    async def job_action(self, http_url: str, operation_id: int, job_id: int, user: str = "root") -> bool:
        attrs: list[tuple[int, str, Any]] = [
            (TAG_URI, "printer-uri", self._to_ipp_uri(http_url)),
            (TAG_INTEGER, "job-id", job_id),
            (TAG_NAME_WITHOUT_LANGUAGE, "requesting-user-name", user),
        ]
        payload = build_ipp_request(operation_id, attrs)
        res = await self._send(http_url, payload)
        return res.ok

    async def cancel_job(self, http_url: str, job_id: int) -> bool:
        return await self.job_action(http_url, OP_CANCEL_JOB, job_id)

    async def hold_job(self, http_url: str, job_id: int) -> bool:
        return await self.job_action(http_url, OP_HOLD_JOB, job_id)

    async def release_job(self, http_url: str, job_id: int) -> bool:
        return await self.job_action(http_url, OP_RELEASE_JOB, job_id)

    async def print_document_direct(
        self,
        http_url: str,
        document_bytes: bytes,
        *,
        title: str = "Print Job",
        user: str = "paper-printer-manager",
        document_format: str = "application/pdf",
        copies: int = 1,
        sides: str = "one-sided",
        media: str = "iso_a4_210x297mm",
        color_mode: str = "auto",
    ) -> dict[str, Any]:
        """Directly submit an IPP Print-Job (used as fallback when CUPS is unavailable)."""
        op_attrs: list[tuple[int, str, Any]] = [
            (TAG_URI, "printer-uri", self._to_ipp_uri(http_url)),
            (TAG_NAME_WITHOUT_LANGUAGE, "requesting-user-name", user),
            (TAG_NAME_WITHOUT_LANGUAGE, "job-name", title),
            (TAG_MIME_MEDIA_TYPE, "document-format", document_format),
        ]
        job_attrs: list[tuple[int, str, Any]] = [
            (TAG_INTEGER, "copies", max(1, int(copies))),
            (TAG_KEYWORD, "sides", sides),
            (TAG_KEYWORD, "media", media),
        ]
        if color_mode in ("color", "monochrome"):
            job_attrs.append((TAG_KEYWORD, "print-color-mode", color_mode))
        payload = build_ipp_request(
            OP_PRINT_JOB,
            op_attrs,
            job_attributes=job_attrs,
            document_bytes=document_bytes,
        )
        res = await self._send(http_url, payload)
        if not res.ok:
            msg = res.operation_attributes.get("status-message", f"IPP status 0x{res.status_code:04x}")
            raise RuntimeError(f"Direct IPP print failed: {msg}")
        job_info = res.job_attributes[0] if res.job_attributes else {}
        return {
            "job_id": job_info.get("job-id"),
            "job_state": JOB_STATE_MAP.get(job_info.get("job-state"), "pending"),
        }
