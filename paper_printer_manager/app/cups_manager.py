"""CUPS queue controller, job watcher, spool archiver, document converter, and Brother hardware poller."""

from __future__ import annotations

import asyncio
import gzip
import io
import logging
import re
import shutil
import subprocess
import textwrap
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .config import AppConfig, is_tailscale_ip
from .database import Database, utc_now_iso
from .ipp_client import JOB_STATE_MAP, IppClient
from .mdns_manager import write_avahi_service_file
from .snmp_client import poll_printer_snmp

logger = logging.getLogger(__name__)

MEDIA_MAP = {
    "a4": "iso_a4_210x297mm",
    "iso_a4_210x297mm": "iso_a4_210x297mm",
    "letter": "na_letter_8.5x11in",
    "na_letter_8.5x11in": "na_letter_8.5x11in",
    "legal": "na_legal_8.5x14in",
    "na_legal_8.5x14in": "na_legal_8.5x14in",
    "a5": "iso_a5_148x210mm",
    "iso_a5_148x210mm": "iso_a5_148x210mm",
}

CUPS_MEDIA_KEYWORD = {
    "iso_a4_210x297mm": "A4",
    "na_letter_8.5x11in": "Letter",
    "na_legal_8.5x14in": "Legal",
    "iso_a5_148x210mm": "A5",
}

MEDIA_PAGE_PIXELS_150DPI = {
    "iso_a4_210x297mm": (1240, 1754),
    "na_letter_8.5x11in": (1275, 1650),
    "na_legal_8.5x14in": (1275, 2100),
    "iso_a5_148x210mm": (874, 1240),
}

SIDES_VALID = {
    "one-sided",
    "two-sided-long-edge",
    "two-sided-short-edge",
}

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}


def normalize_media(media: str | None) -> str:
    if not media:
        return "iso_a4_210x297mm"
    return MEDIA_MAP.get(media.strip().lower(), "iso_a4_210x297mm")


def normalize_sides(sides: str | None) -> str:
    if not sides:
        return "one-sided"
    val = sides.strip().lower()
    if val in SIDES_VALID:
        return val
    if val in {"duplex", "long", "long-edge", "two-sided"}:
        return "two-sided-long-edge"
    if val in {"short", "short-edge", "tumble"}:
        return "two-sided-short-edge"
    return "one-sided"


def detect_document_type(data: bytes, filename: str | None = None) -> tuple[str, str]:
    """Detect (extension, mime_type) from magic bytes with filename fallback."""
    head = data[:32]
    if head.startswith(b"%PDF-"):
        return ".pdf", "application/pdf"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if head.startswith(b"RaS2"):
        return ".pwg", "image/pwg-raster"
    if head.startswith(b"UNIRAST"):
        return ".urf", "image/urf"
    if head.startswith(b"%!PS"):
        return ".ps", "application/postscript"

    if filename:
        ext = Path(filename).suffix.lower()
        if ext == ".pdf":
            return ".pdf", "application/pdf"
        if ext in {".jpg", ".jpeg"}:
            return ".jpg", "image/jpeg"
        if ext == ".png":
            return ".png", "image/png"
        if ext == ".txt":
            return ".txt", "text/plain"

    # Heuristic check for UTF-8 plain text
    try:
        data[:1024].decode("utf-8")
        if b"\x00" not in data[:1024]:
            return ".txt", "text/plain"
    except UnicodeDecodeError:
        pass
    return ".bin", "application/octet-stream"


def count_pdf_pages(pdf_bytes: bytes) -> int | None:
    """Count pages in a PDF using pdfinfo if available, else a safe PDF structural fallback."""
    if shutil.which("pdfinfo"):
        try:
            proc = subprocess.run(
                ["pdfinfo", "-"],
                input=pdf_bytes,
                capture_output=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                m = re.search(rb"Pages:\s+(\d+)", proc.stdout)
                if m:
                    return int(m.group(1))
        except Exception:
            pass
    # Pure-Python fallback: count leaf /Type /Page objects (excluding /Pages)
    matches = re.findall(rb"/Type\s*/Page(?![sA-Za-z])", pdf_bytes)
    return len(matches) if matches else 1


def image_bytes_to_pdf(
    image_bytes: bytes,
    *,
    media: str = "iso_a4_210x297mm",
    orientation: str = "auto",
) -> bytes:
    """Convert any Pillow-supported image to a properly sized, centered single-page PDF."""
    img = Image.open(io.BytesIO(image_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "P":
            img = img.convert("RGBA")
        bg.paste(img, mask=img.split()[-1] if img.mode in ("RGBA", "LA") else None)
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")

    pw, ph = MEDIA_PAGE_PIXELS_150DPI.get(media, (1240, 1754))
    if orientation == "landscape" or (orientation == "auto" and img.width > img.height * 1.15):
        pw, ph = ph, pw

    margin = 48
    max_w = pw - 2 * margin
    max_h = ph - 2 * margin
    scale = min(max_w / img.width, max_h / img.height)
    new_w = max(1, int(img.width * scale))
    new_h = max(1, int(img.height * scale))
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    canvas = Image.new("RGB", (pw, ph), (255, 255, 255))
    offset_x = (pw - new_w) // 2
    offset_y = (ph - new_h) // 2
    canvas.paste(resized, (offset_x, offset_y))

    out = io.BytesIO()
    canvas.save(out, format="PDF", resolution=150.0)
    return out.getvalue()


def text_to_pdf(
    text: str,
    *,
    title: str = "",
    media: str = "iso_a4_210x297mm",
) -> tuple[bytes, int]:
    """Render plain UTF-8 text into a crisp multi-page PDF using Pillow."""
    pw, ph = MEDIA_PAGE_PIXELS_150DPI.get(media, (1240, 1754))
    margin_x = 80
    margin_y = 85
    line_height = 28

    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 20)
        title_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 26)
    except OSError:
        font = ImageFont.load_default()
        title_font = font

    chars_per_line = max(40, (pw - 2 * margin_x) // 12)
    wrapped_lines: list[str] = []
    for raw_line in text.replace("\r\n", "\n").split("\n"):
        if not raw_line.strip():
            wrapped_lines.append("")
        else:
            wrapped_lines.extend(textwrap.wrap(raw_line, width=chars_per_line, break_long_words=True) or [""])

    if not wrapped_lines:
        wrapped_lines = [" "]

    max_lines_first = max(10, (ph - 2 * margin_y - (55 if title else 0)) // line_height)
    max_lines_next = max(10, (ph - 2 * margin_y) // line_height)

    pages: list[Image.Image] = []
    idx = 0
    page_num = 0
    while idx < len(wrapped_lines):
        page_num += 1
        limit = max_lines_first if page_num == 1 else max_lines_next
        chunk = wrapped_lines[idx : idx + limit]
        idx += limit

        canvas = Image.new("RGB", (pw, ph), (255, 255, 255))
        draw = ImageDraw.Draw(canvas)
        y = margin_y
        if page_num == 1 and title:
            draw.text((margin_x, y), title[:90], fill=(15, 23, 42), font=title_font)
            y += 42
            draw.line([(margin_x, y), (pw - margin_x, y)], fill=(180, 180, 180), width=2)
            y += 18

        for line in chunk:
            draw.text((margin_x, y), line, fill=(20, 20, 20), font=font)
            y += line_height

        footer = f"Page {page_num}"
        draw.text((pw - margin_x - 80, ph - 45), footer, fill=(130, 130, 130), font=font)
        pages.append(canvas)

    out = io.BytesIO()
    pages[0].save(
        out,
        format="PDF",
        resolution=150.0,
        save_all=True,
        append_images=pages[1:],
    )
    return out.getvalue(), len(pages)


def prepare_printable_document(
    raw_bytes: bytes,
    filename: str | None = None,
    *,
    media: str = "iso_a4_210x297mm",
    orientation: str = "auto",
) -> tuple[bytes, str, str, int | None]:
    """Normalize uploaded files into printable format (converting images/text to PDF).

    Returns (prepared_bytes, extension, mime_type, page_count).
    """
    ext, mime = detect_document_type(raw_bytes, filename)
    if ext == ".pdf":
        return raw_bytes, ".pdf", "application/pdf", count_pdf_pages(raw_bytes)
    if ext in IMAGE_EXTENSIONS or (filename and Path(filename).suffix.lower() in IMAGE_EXTENSIONS):
        pdf = image_bytes_to_pdf(raw_bytes, media=media, orientation=orientation)
        return pdf, ".pdf", "application/pdf", 1
    if ext == ".txt":
        text = raw_bytes.decode("utf-8", errors="replace")
        pdf, pages = text_to_pdf(text, title=Path(filename).name if filename else "", media=media)
        return pdf, ".pdf", "application/pdf", pages
    return raw_bytes, ext, mime, None


class CupsPrintManager:
    """Orchestrates CUPS queue management, Brother hardware polling, job sync, and archival."""

    def __init__(
        self,
        cfg: AppConfig,
        db: Database,
        event_callback: Callable[[str, dict[str, Any]], Coroutine[Any, Any, None]] | None = None,
        *,
        printer_id: int | None = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.printer_id = printer_id
        self.ipp = IppClient(timeout=8.0)
        self.event_callback = event_callback

        self.cups_available: bool = False
        self.cups_driver_mode: str = "uninitialized"
        self.detected_ipp_url: str | None = None
        self._last_mdns_sig: tuple[Any, ...] | None = None
        self.queue_paused: bool = False
        self.hold_new_jobs: bool = cfg.hold_new_jobs_by_default
        self.hardware_status: dict[str, Any] = {
            "online": False,
            "state": "unknown",
            "state_reasons": [],
            "state_message": "Not polled yet",
            "make_and_model": cfg.printer_name or "Network Printer",
            "lcd_display": "",
            "toner_level": None,
            "drum_level": None,
            "drum_remaining_pages": None,
            "lifetime_pages": None,
            "uptime_seconds": None,
            "accepting_jobs": False,
            "supports_color": cfg.printer_color_mode == "color",
            "supports_duplex": cfg.printer_duplex_mode != "simplex",
            "supplies": [],
            "markers": [],
            "ipp_ok": False,
            "snmp_ok": False,
            "protocols": [],
            "detected_uri": cfg.effective_printer_uri,
            "cups_available": False,
            "cups_driver_mode": "uninitialized",
            "queue_paused": False,
            "hold_new_jobs": cfg.hold_new_jobs_by_default,
            "last_polled_at": None,
        }
        self._sync_lock = asyncio.Lock()

    @property
    def active_ipp_url(self) -> str:
        return self.detected_ipp_url or self.cfg.brother_ipp_url

    @property
    def active_cups_uri(self) -> str:
        if self.cfg.printer_uri.strip():
            return self.cfg.printer_uri.strip()
        if self.detected_ipp_url:
            if self.detected_ipp_url.startswith("http://"):
                return "ipp://" + self.detected_ipp_url[len("http://") :]
            if self.detected_ipp_url.startswith("https://"):
                return "ipps://" + self.detected_ipp_url[len("https://") :]
        return self.cfg.effective_printer_uri

    async def initialize(self) -> None:
        """Load persisted runtime switches and check CUPS availability."""
        if self.printer_id is not None:
            rec = await self.db.get_printer(self.printer_id)
            if rec:
                self.queue_paused = bool(rec.get("queue_paused"))
                self.hold_new_jobs = bool(rec.get("hold_new_jobs"))
        else:
            saved_paused = await self.db.get_setting("queue_paused", False)
            saved_hold = await self.db.get_setting("hold_new_jobs", self.cfg.hold_new_jobs_by_default)
            self.queue_paused = bool(saved_paused)
            self.hold_new_jobs = bool(saved_hold)

        self.cups_available = await self._check_cups_running()
        self.hardware_status["queue_paused"] = self.queue_paused
        self.hardware_status["hold_new_jobs"] = self.hold_new_jobs
        self.hardware_status["cups_available"] = self.cups_available
        if self.cups_available:
            await self.ensure_cups_queue()
            await self._apply_hold_policy_to_cups(self.hold_new_jobs)
            if self.queue_paused:
                await self._run_cmd(["cupsdisable", self.cfg.queue_name])
            else:
                await self._run_cmd(["cupsenable", self.cfg.queue_name])
            self.hardware_status["cups_driver_mode"] = self.cups_driver_mode

    async def _run_cmd(self, cmd: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
        if not shutil.which(cmd[0]):
            return 127, "", f"Command not found: {cmd[0]}"
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return proc.returncode or 0, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")
        except Exception as exc:
            return 1, "", str(exc)

    async def _check_cups_running(self) -> bool:
        rc, _, _ = await self._run_cmd(["lpstat", "-r"], timeout=5.0)
        return rc == 0

    async def ensure_cups_queue(self, force_reconfigure: bool = False) -> dict[str, Any]:
        """Provision or refresh the universal CUPS print queue (IPP Everywhere + multi-vendor fallback)."""
        self.cups_available = await self._check_cups_running()
        if not self.cups_available:
            return {"ok": False, "mode": "direct_ipp", "message": "CUPS scheduler is not running"}

        rc_exists, _, _ = await self._run_cmd(["lpstat", "-p", self.cfg.queue_name], timeout=5.0)
        if rc_exists == 0 and not force_reconfigure and self.cups_driver_mode == "everywhere":
            return {"ok": True, "mode": self.cups_driver_mode, "message": "Queue already configured"}

        # If no custom printer_uri is forced, probe standard IPP endpoints (/ipp/print, /ipp/printer, /ipp, /)
        if not self.cfg.printer_uri.strip() and not self.detected_ipp_url:
            probed = await self.ipp.probe_printer_ipp_url(self.cfg.printer_host)
            if probed:
                self.detected_ipp_url = probed

        uri = self.active_cups_uri
        base_args = [
            "lpadmin",
            "-p",
            self.cfg.queue_name,
            "-E",
            "-v",
            uri,
            "-D",
            self.cfg.printer_name,
            "-L",
            self.cfg.printer_location,
            "-o",
            "printer-is-shared=true",
            "-o",
            "printer-error-policy=retry-job",
        ]

        # 1. Preferred: IPP Everywhere (works driverlessly across HP, Canon, Epson, Brother, Xerox, Kyocera, Ricoh, Samsung)
        if uri.startswith(("ipp://", "ipps://")):
            rc, _, err = await self._run_cmd(base_args + ["-m", "everywhere"], timeout=12.0)
            if rc == 0:
                self.cups_driver_mode = "everywhere"
                await self._finalize_queue()
                logger.info("Configured CUPS queue '%s' via IPP Everywhere -> %s", self.cfg.queue_name, uri)
                return {"ok": True, "mode": "everywhere", "message": "Configured via IPP Everywhere"}
            logger.warning("IPP Everywhere setup deferred (%s); trying fallback driver", err.strip())

        # 2. Universal fallback: match detected model/vendor PPD if available, else Generic PDF/PCL/PS
        rc_lpinfo, out_lpinfo, _ = await self._run_cmd(["lpinfo", "-m"], timeout=10.0)
        fallback_model = "drv:///sample.drv/generic.ppd"
        if rc_lpinfo == 0:
            model_hint = f"{self.hardware_status.get('make_and_model', '')} {self.cfg.printer_name}".lower()
            search_patterns: list[str] = []
            if "brother" in model_hint:
                search_patterns.extend(["dcp-l2550", "dcp-l2540", "hl-l2350", "brlaser"])
            elif "epson" in model_hint:
                search_patterns.extend(["escpr"])
            elif "samsung" in model_hint or "xerox" in model_hint:
                search_patterns.extend(["splix"])
            search_patterns.extend(["generic-pdf", "generpcl.ppd", "generic.ppd"])

            for pattern in search_patterns:
                for line in out_lpinfo.splitlines():
                    if pattern in line.lower():
                        fallback_model = line.split()[0]
                        break
                else:
                    continue
                break

        rc, _, err = await self._run_cmd(base_args + ["-m", fallback_model], timeout=12.0)
        if rc == 0:
            self.cups_driver_mode = f"fallback:{fallback_model}"
            await self._finalize_queue()
            logger.info("Configured CUPS queue '%s' with fallback '%s' -> %s", self.cfg.queue_name, fallback_model, uri)
            return {"ok": True, "mode": self.cups_driver_mode, "message": f"Configured with {fallback_model}"}

        # 3. Last resort: raw queue
        rc_raw, _, err_raw = await self._run_cmd(base_args + ["-m", "raw"], timeout=10.0)
        if rc_raw == 0:
            self.cups_driver_mode = "raw"
            await self._finalize_queue()
            return {"ok": True, "mode": "raw", "message": "Configured as raw queue"}

        return {"ok": False, "mode": "failed", "message": err_raw.strip() or err.strip()}

    async def _finalize_queue(self, *, set_as_default: bool = False) -> None:
        if set_as_default:
            await self._run_cmd(["lpadmin", "-d", self.cfg.queue_name])
        await self._run_cmd(["cupsaccept", self.cfg.queue_name])
        if not self.queue_paused:
            await self._run_cmd(["cupsenable", self.cfg.queue_name])
        await self._apply_hold_policy_to_cups(self.hold_new_jobs)

    async def remove_cups_queue(self) -> None:
        if self.cups_available:
            await self._run_cmd(["lpadmin", "-x", self.cfg.queue_name])

    async def set_cups_default(self) -> None:
        if self.cups_available:
            await self._run_cmd(["lpadmin", "-d", self.cfg.queue_name])

    async def _apply_hold_policy_to_cups(self, hold: bool) -> None:
        if not self.cups_available:
            return
        val = "indefinite" if hold else "no-hold"
        await self._run_cmd(["lpadmin", "-p", self.cfg.queue_name, "-o", f"job-hold-until-default={val}"])

    # ------------------------------------------------------------------
    # Queue Controls (Pause / Resume / Hold-for-Approval)
    # ------------------------------------------------------------------
    async def set_queue_paused(self, paused: bool) -> dict[str, Any]:
        self.queue_paused = bool(paused)
        self.hardware_status["queue_paused"] = self.queue_paused
        if self.printer_id is not None:
            await self.db.update_printer(self.printer_id, queue_paused=self.queue_paused)
        else:
            await self.db.set_setting("queue_paused", self.queue_paused)
        if self.cups_available:
            cmd = ["cupsdisable", self.cfg.queue_name] if self.queue_paused else ["cupsenable", self.cfg.queue_name]
            await self._run_cmd(cmd)
        action = "paused" if self.queue_paused else "resumed"
        await self.db.log_activity("queue", f"[{self.cfg.printer_name}] Print queue {action}")
        return {"queue_paused": self.queue_paused, "printer_id": self.printer_id}

    async def set_hold_new_jobs(self, hold: bool) -> dict[str, Any]:
        self.hold_new_jobs = bool(hold)
        self.hardware_status["hold_new_jobs"] = self.hold_new_jobs
        if self.printer_id is not None:
            await self.db.update_printer(self.printer_id, hold_new_jobs=self.hold_new_jobs)
        else:
            await self.db.set_setting("hold_new_jobs", self.hold_new_jobs)
        await self._apply_hold_policy_to_cups(self.hold_new_jobs)
        state_str = "enabled" if self.hold_new_jobs else "disabled"
        await self.db.log_activity("queue", f"[{self.cfg.printer_name}] Hold-for-approval mode {state_str}")
        return {"hold_new_jobs": self.hold_new_jobs, "printer_id": self.printer_id}

    # ------------------------------------------------------------------
    # Hardware Telemetry Polling (Universal IPP + SNMP)
    # ------------------------------------------------------------------
    async def poll_hardware(self) -> dict[str, Any]:
        """Poll any IPP / SNMP network printer and merge supplies, status, and capabilities."""
        ipp_data: dict[str, Any] | None = None
        snmp_data: dict[str, Any] | None = None

        try:
            ipp_data = await self.ipp.get_printer_status(self.active_ipp_url)
        except Exception as exc:
            logger.debug("Printer IPP poll failed (%s): %s", self.active_ipp_url, exc)
            # If default path failed and user didn't force a custom URI, probe alternate standard IPP paths
            if not self.cfg.printer_uri.strip():
                probed = await self.ipp.probe_printer_ipp_url(self.cfg.printer_host)
                if probed and probed != self.active_ipp_url:
                    self.detected_ipp_url = probed
                    try:
                        ipp_data = await self.ipp.get_printer_status(probed)
                    except Exception:
                        pass

        if self.cfg.snmp_enabled:
            try:
                snmp_data = await poll_printer_snmp(
                    self.cfg.printer_host,
                    community=self.cfg.snmp_community,
                    timeout=3.0,
                )
            except Exception as exc:
                logger.debug("Printer SNMP poll failed (%s): %s", self.cfg.printer_host, exc)

        online = bool(ipp_data or snmp_data)
        prev = self.hardware_status

        # Upgrade fallback CUPS driver automatically once the printer comes online
        if ipp_data and self.cups_available and self.cups_driver_mode.startswith("fallback"):
            asyncio.create_task(self.ensure_cups_queue(force_reconfigure=True))

        # Merge supplies: prefer SNMP when populated with levels, else IPP markers with levels
        snmp_supplies = [s for s in (snmp_data or {}).get("supplies", []) if s.get("level") is not None]
        ipp_supplies = [m for m in (ipp_data or {}).get("markers", []) if m.get("level") is not None]
        supplies = snmp_supplies if snmp_supplies else (ipp_supplies if ipp_supplies else prev.get("supplies", []))

        toner = (
            snmp_data.get("toner_level")
            if snmp_data and snmp_data.get("toner_level") is not None
            else (ipp_data.get("toner_level") if ipp_data else prev.get("toner_level"))
        )
        drum = (
            snmp_data.get("drum_level")
            if snmp_data and snmp_data.get("drum_level") is not None
            else (ipp_data.get("drum_level") if ipp_data else prev.get("drum_level"))
        )
        lifetime_pages = (
            snmp_data.get("lifetime_pages")
            if snmp_data and snmp_data.get("lifetime_pages") is not None
            else prev.get("lifetime_pages")
        )
        lcd_display = (snmp_data.get("lcd_display") if snmp_data else "") or ""

        make_and_model = (
            (ipp_data or {}).get("make_and_model")
            or (snmp_data or {}).get("device_descr")
            or (snmp_data or {}).get("sys_descr")
            or prev.get("make_and_model")
            or self.cfg.printer_name
            or "Network Printer"
        )

        detected_color = bool(
            (ipp_data or {}).get("supports_color")
            or any(s.get("role") in ("cyan", "magenta", "yellow") for s in supplies)
        )
        if self.cfg.printer_color_mode == "color":
            supports_color = True
        elif self.cfg.printer_color_mode == "mono":
            supports_color = False
        else:
            supports_color = detected_color

        if self.cfg.printer_duplex_mode == "duplex":
            supports_duplex = True
        elif self.cfg.printer_duplex_mode == "simplex":
            supports_duplex = False
        else:
            supports_duplex = bool((ipp_data or {}).get("supports_duplex", prev.get("supports_duplex", True)))

        # Refresh Avahi XML automatically if detected printer model/color/duplex changed
        mdns_sig = (make_and_model, supports_color, supports_duplex)
        if online and self.cfg.enable_mdns and self.cfg.avahi_active and mdns_sig != self._last_mdns_sig:
            self._last_mdns_sig = mdns_sig
            write_avahi_service_file(
                self.cfg,
                make_and_model=make_and_model,
                supports_color=supports_color,
                supports_duplex=supports_duplex,
            )

        state = "offline"
        reasons: list[str] = []
        state_msg = ""
        if ipp_data:
            state = ipp_data.get("state", "idle")
            reasons = ipp_data.get("state_reasons", [])
            state_msg = ipp_data.get("state_message") or lcd_display
        elif snmp_data:
            state = "sleep" if "sleep" in lcd_display.lower() else "idle"
            state_msg = lcd_display

        if self.queue_paused and online and state == "idle":
            state = "paused"

        problem_keywords = ("jam", "empty", "open", "error", "fault", "offline", "stopped", "toner-empty", "ink-empty")
        has_problem = (not online) or any(
            any(kw in r.lower() for kw in problem_keywords) for r in reasons
        )

        protocols = []
        if ipp_data is not None:
            protocols.append("IPP")
        if snmp_data is not None:
            protocols.append("SNMP")

        self.hardware_status = {
            "online": online,
            "state": state,
            "state_reasons": reasons,
            "state_message": state_msg,
            "problem": has_problem,
            "make_and_model": make_and_model,
            "lcd_display": lcd_display,
            "toner_level": toner,
            "drum_level": drum,
            "drum_remaining_pages": (snmp_data or {}).get("drum_remaining_pages", prev.get("drum_remaining_pages")),
            "lifetime_pages": lifetime_pages,
            "uptime_seconds": (snmp_data or {}).get("uptime_seconds") or (ipp_data or {}).get("uptime_seconds"),
            "accepting_jobs": bool((ipp_data or {}).get("accepting_jobs", online)),
            "supports_color": supports_color,
            "supports_duplex": supports_duplex,
            "supplies": supplies,
            "markers": (ipp_data or {}).get("markers", []),
            "ipp_ok": ipp_data is not None,
            "snmp_ok": snmp_data is not None,
            "protocols": protocols,
            "detected_uri": self.active_cups_uri,
            "cups_available": self.cups_available,
            "cups_driver_mode": self.cups_driver_mode,
            "queue_paused": self.queue_paused,
            "hold_new_jobs": self.hold_new_jobs,
            "last_polled_at": utc_now_iso(),
        }
        return self.hardware_status

    # ------------------------------------------------------------------
    # Submit Print Jobs (Web UI / Home Assistant / API / Reprint)
    # ------------------------------------------------------------------
    async def submit_print_job(
        self,
        raw_bytes: bytes,
        *,
        title: str,
        filename: str | None = None,
        source: str = "web_ui",
        origin_user: str = "manager",
        origin_host: str = "local",
        copies: int = 1,
        sides: str = "one-sided",
        media: str = "iso_a4_210x297mm",
        color_mode: str = "auto",
        page_ranges: str | None = None,
        orientation: str = "auto",
        fit_to_page: bool = True,
        hold: bool | None = None,
        raw_passthrough: bool = False,
    ) -> dict[str, Any]:
        """Convert (unless raw), archive, and dispatch a document to CUPS (or direct IPP fallback)."""
        norm_media = normalize_media(media)
        norm_sides = normalize_sides(sides)
        norm_color = color_mode if color_mode in ("auto", "color", "monochrome") else "auto"
        copies = max(1, min(99, int(copies)))

        if raw_passthrough:
            ext, mime = detect_document_type(raw_bytes, filename)
            doc_bytes = raw_bytes
            pages = count_pdf_pages(doc_bytes) if ext == ".pdf" else None
        else:
            doc_bytes, ext, mime, pages = prepare_printable_document(
                raw_bytes,
                filename=filename,
                media=norm_media,
                orientation=orientation,
            )

        archive_rel: str | None = None
        if self.cfg.archive_enabled:
            self.cfg.archive_dir.mkdir(parents=True, exist_ok=True)
            archive_rel = f"job_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
            (self.cfg.archive_dir / archive_rel).write_bytes(doc_bytes)

        should_hold = self.hold_new_jobs if hold is None else bool(hold)

        # Create DB record first so the CUPS watcher links seamlessly without duplicating
        job = await self.db.create_job(
            title=title or filename or "Untitled Document",
            source=source,
            printer_id=self.printer_id,
            printer_name=self.cfg.printer_name,
            origin_user=origin_user,
            origin_host=origin_host,
            status="held" if should_hold else "pending",
            copies=copies,
            sides=norm_sides,
            media=norm_media,
            pages=pages,
            file_size=len(doc_bytes),
            document_format=mime,
            archive_path=archive_rel,
            original_filename=filename or f"{title}{ext}",
        )

        # Write temp file if archive disabled so `lp` can read it
        temp_file: Path | None = None
        if archive_rel:
            submit_path = self.cfg.archive_dir / archive_rel
        else:
            temp_file = self.cfg.data_dir / f"tmp_print_{uuid.uuid4().hex}{ext}"
            temp_file.write_bytes(doc_bytes)
            submit_path = temp_file

        try:
            if self.cups_available:
                cups_job_id = await self._submit_via_cups(
                    submit_path,
                    title=job["title"],
                    copies=copies,
                    sides=norm_sides,
                    media=norm_media,
                    color_mode=norm_color,
                    page_ranges=page_ranges,
                    fit_to_page=fit_to_page,
                    hold=should_hold,
                    raw_passthrough=raw_passthrough and ext in {".pwg", ".urf", ".bin"},
                )
                job = await self.db.update_job(
                    job["id"],
                    cups_job_id=cups_job_id,
                    status="held" if should_hold else "pending",
                    status_message="Queued in CUPS" + (" (held for approval)" if should_hold else ""),
                )
            elif should_hold:
                job = await self.db.update_job(
                    job["id"],
                    status="held",
                    status_message="Held in manager (waiting for approval)",
                )
            else:
                # Direct IPP fallback (useful in non-CUPS / dev / lightweight environments)
                res = await self.ipp.print_document_direct(
                    self.active_ipp_url,
                    doc_bytes,
                    title=job["title"],
                    user=origin_user or "paper-printer-manager",
                    document_format=mime,
                    copies=copies,
                    sides=norm_sides,
                    media=norm_media,
                    color_mode=norm_color,
                )
                job = await self.db.update_job(
                    job["id"],
                    status="completed",
                    status_message=f"Sent directly via IPP (printer job #{res.get('job_id')})",
                )
        except Exception as exc:
            logger.error("Print submission failed for job #%s: %s", job["id"], exc)
            job = await self.db.update_job(
                job["id"],
                status="failed",
                status_message=str(exc),
            )
            raise
        finally:
            if temp_file:
                temp_file.unlink(missing_ok=True)

        await self.db.log_activity(
            "print",
            f"Submitted '{job['title']}' ({copies}x, {norm_sides}) via {source}",
            {"job_id": job["id"], "cups_job_id": job.get("cups_job_id")},
        )
        if self.cfg.archive_enabled:
            await self.db.prune_archives(
                self.cfg.archive_dir,
                self.cfg.archive_max_jobs,
                self.cfg.archive_max_mb,
            )
        await self._emit("print_submitted", job)
        return job

    async def _submit_via_cups(
        self,
        file_path: Path,
        *,
        title: str,
        copies: int,
        sides: str,
        media: str,
        color_mode: str = "auto",
        page_ranges: str | None,
        fit_to_page: bool,
        hold: bool,
        raw_passthrough: bool,
    ) -> int | None:
        cmd = [
            "lp",
            "-h",
            f"127.0.0.1:{self.cfg.cups_port}",
            "-d",
            self.cfg.queue_name,
            "-t",
            title[:120],
            "-n",
            str(copies),
            "-o",
            f"sides={sides}",
            "-o",
            f"media={CUPS_MEDIA_KEYWORD.get(media, 'A4')}",
        ]
        if color_mode in ("color", "monochrome"):
            cmd.extend(["-o", f"print-color-mode={color_mode}"])
        if fit_to_page and not raw_passthrough:
            cmd.extend(["-o", "fit-to-page"])
        if page_ranges and page_ranges.strip():
            cmd.extend(["-P", page_ranges.strip()])
        if hold:
            cmd.extend(["-o", "job-hold-until=indefinite"])
        else:
            cmd.extend(["-o", "job-hold-until=no-hold"])
        if raw_passthrough:
            cmd.extend(["-o", "raw"])
        cmd.append(str(file_path))

        rc, out, err = await self._run_cmd(cmd, timeout=20.0)
        if rc != 0:
            raise RuntimeError(f"CUPS lp failed: {err.strip() or out.strip()}")

        # Output format: "request id is brother_dcp_l2550dn-42 (1 file(s))"
        m = re.search(r"-(\d+)\s", out)
        return int(m.group(1)) if m else None

    # ------------------------------------------------------------------
    # Individual Job Controls (Cancel / Hold / Release / Reprint)
    # ------------------------------------------------------------------
    async def cancel_job(self, job_id: int) -> dict[str, Any]:
        job = await self.db.get_job(job_id)
        if not job:
            raise KeyError(f"Job {job_id} not found")
        if self.cups_available and job.get("cups_job_id"):
            try:
                await self.ipp.cancel_job(self.cfg.cups_queue_url, int(job["cups_job_id"]))
            except Exception:
                await self._run_cmd(["cancel", f"{self.cfg.queue_name}-{job['cups_job_id']}"])
        updated = await self.db.update_job(job_id, status="canceled", status_message="Canceled by manager")
        await self.db.log_activity("queue", f"Canceled job #{job_id} ({job['title']})")
        return updated  # type: ignore[return-value]

    async def hold_job(self, job_id: int) -> dict[str, Any]:
        job = await self.db.get_job(job_id)
        if not job:
            raise KeyError(f"Job {job_id} not found")
        if self.cups_available and job.get("cups_job_id"):
            await self.ipp.hold_job(self.cfg.cups_queue_url, int(job["cups_job_id"]))
        updated = await self.db.update_job(job_id, status="held", status_message="Held by manager")
        await self.db.log_activity("queue", f"Held job #{job_id} ({job['title']})")
        return updated  # type: ignore[return-value]

    async def release_job(self, job_id: int) -> dict[str, Any]:
        job = await self.db.get_job(job_id)
        if not job:
            raise KeyError(f"Job {job_id} not found")
        if self.cups_available and job.get("cups_job_id"):
            await self.ipp.release_job(self.cfg.cups_queue_url, int(job["cups_job_id"]))
            updated = await self.db.update_job(job_id, status="pending", status_message="Released for printing")
        elif job.get("archive_path"):
            # Direct-IPP held job: dispatch now
            fpath = self.cfg.archive_dir / job["archive_path"]
            if not fpath.exists():
                raise FileNotFoundError("Archived document no longer exists")
            res = await self.ipp.print_document_direct(
                self.active_ipp_url,
                fpath.read_bytes(),
                title=job["title"],
                copies=job["copies"],
                sides=job["sides"],
                media=job["media"],
                document_format=job["document_format"],
            )
            updated = await self.db.update_job(
                job_id,
                status="completed",
                status_message=f"Released & sent via IPP (printer job #{res.get('job_id')})",
            )
        else:
            raise RuntimeError("Job cannot be released without CUPS job ID or archived file")
        await self.db.log_activity("queue", f"Released job #{job_id} ({job['title']})")
        return updated  # type: ignore[return-value]

    async def reprint_job(
        self,
        job_id: int,
        *,
        copies: int | None = None,
        sides: str | None = None,
        media: str | None = None,
        color_mode: str = "auto",
        origin_host: str = "reprint",
    ) -> dict[str, Any]:
        job = await self.db.get_job(job_id)
        if not job:
            raise KeyError(f"Job {job_id} not found")
        if not job.get("archive_path"):
            raise FileNotFoundError("No archived document available for this job")
        fpath = self.cfg.archive_dir / job["archive_path"]
        if not fpath.exists():
            raise FileNotFoundError("Archived file missing on disk")
        raw = fpath.read_bytes()
        is_raw_raster = fpath.suffix.lower() in {".pwg", ".urf", ".ps", ".bin"}
        return await self.submit_print_job(
            raw,
            title=f"{job['title']} (Reprint)",
            filename=job.get("original_filename") or fpath.name,
            source="reprint",
            origin_user="manager",
            origin_host=origin_host,
            copies=copies if copies is not None else int(job.get("copies") or 1),
            sides=sides or job.get("sides") or "one-sided",
            media=media or job.get("media") or "iso_a4_210x297mm",
            color_mode=color_mode,
            hold=False,
            raw_passthrough=is_raw_raster,
        )

    # ------------------------------------------------------------------
    # CUPS Background Watcher (Captures Android / Tailscale / OS prints!)
    # ------------------------------------------------------------------
    async def sync_cups_jobs(self) -> int:
        """Synchronize CUPS jobs (LAN/Android/Tailscale/OS/Web) into SQLite and archive spool files."""
        if not self.cups_available:
            return 0
        async with self._sync_lock:
            try:
                cups_jobs = await self.ipp.get_jobs(self.cfg.cups_queue_url, which_jobs="all", limit=200)
            except Exception as exc:
                logger.debug("CUPS Get-Jobs poll failed: %s", exc)
                return 0

            synced = 0
            for cj in cups_jobs:
                cups_id = cj.get("job-id")
                if not isinstance(cups_id, int):
                    continue

                state = JOB_STATE_MAP.get(cj.get("job-state"), "pending")
                state_msg = str(cj.get("job-state-message") or "")
                pages_done = cj.get("job-impressions-completed") or cj.get("job-media-sheets-completed")
                pages_val = int(pages_done) if isinstance(pages_done, int) and pages_done > 0 else None
                origin_host = str(cj.get("job-originating-host-name") or "")
                origin_user = str(cj.get("job-originating-user-name") or "")
                title = str(cj.get("job-name") or f"CUPS Job #{cups_id}")
                copies = int(cj.get("copies") or 1)
                sides = normalize_sides(str(cj.get("sides") or "one-sided"))
                media = normalize_media(str(cj.get("media") or "iso_a4_210x297mm"))
                doc_fmt = str(cj.get("document-format") or "application/octet-stream")
                k_octets = cj.get("job-k-octets")
                file_size = int(k_octets) * 1024 if isinstance(k_octets, int) and k_octets > 0 else None

                existing = await self.db.get_job_by_cups_id(cups_id)
                if existing is None:
                    # Brand-new external job (e.g., Android Default Print Service, Tailscale IPP, Windows, Mac)
                    source = self._classify_external_source(origin_host, origin_user, doc_fmt)
                    created_ts = cj.get("time-at-creation")
                    created_iso = (
                        datetime.fromtimestamp(int(created_ts), tz=timezone.utc).isoformat(timespec="seconds")
                        if isinstance(created_ts, int) and created_ts > 0
                        else utc_now_iso()
                    )
                    archive_rel, detected_size, detected_mime, detected_pages = self._archive_cups_spool_file(
                        cups_id, title
                    )
                    new_job = await self.db.create_job(
                        cups_job_id=cups_id,
                        printer_id=self.printer_id,
                        printer_name=self.cfg.printer_name,
                        title=title,
                        source=source,
                        origin_user=origin_user,
                        origin_host=origin_host,
                        status=state,
                        status_message=state_msg,
                        copies=copies,
                        sides=sides,
                        media=media,
                        pages=pages_val or detected_pages,
                        file_size=detected_size or file_size,
                        document_format=detected_mime or doc_fmt,
                        archive_path=archive_rel,
                        original_filename=title,
                        created_at=created_iso,
                    )
                    await self.db.log_activity(
                        "print",
                        f"Captured {source} job '{title}' from {origin_host or origin_user or 'network'}",
                        {"job_id": new_job["id"], "cups_job_id": cups_id},
                    )
                    await self._emit("print_captured", new_job)
                    synced += 1
                else:
                    updates: dict[str, Any] = {}
                    prev_status = existing["status"]
                    if prev_status != state:
                        updates["status"] = state
                    if state_msg and state_msg != existing.get("status_message"):
                        updates["status_message"] = state_msg
                    if pages_val and (existing.get("pages") is None or pages_val > int(existing["pages"])):
                        updates["pages"] = pages_val
                    if not existing.get("archive_path") and self.cfg.archive_enabled:
                        archive_rel, detected_size, detected_mime, detected_pages = self._archive_cups_spool_file(
                            cups_id, existing["title"]
                        )
                        if archive_rel:
                            updates["archive_path"] = archive_rel
                            if detected_size:
                                updates["file_size"] = detected_size
                            if detected_mime:
                                updates["document_format"] = detected_mime
                            if detected_pages and not existing.get("pages"):
                                updates["pages"] = detected_pages

                    if updates:
                        updated = await self.db.update_job(existing["id"], **updates)
                        if prev_status != "completed" and state == "completed" and updated:
                            await self.db.log_activity(
                                "print",
                                f"Completed job #{updated['id']} ({updated['title']})",
                                {"job_id": updated["id"], "pages": updated.get("pages")},
                            )
                            await self._emit("print_completed", updated)
                        synced += 1

            if synced and self.cfg.archive_enabled:
                await self.db.prune_archives(
                    self.cfg.archive_dir,
                    self.cfg.archive_max_jobs,
                    self.cfg.archive_max_mb,
                )
            return synced

    @staticmethod
    def _classify_external_source(origin_host: str, origin_user: str, doc_fmt: str) -> str:
        if is_tailscale_ip(origin_host):
            return "tailscale_ipp"
        lower_user = origin_user.lower()
        lower_fmt = doc_fmt.lower()
        if "android" in lower_user or "mobile" in lower_user or lower_fmt == "image/pwg-raster":
            return "android_ipp"
        if lower_fmt == "image/urf":
            return "airprint"
        if origin_host in {"localhost", "127.0.0.1", "::1", ""}:
            return "local_cups"
        return "lan_ipp"

    def _archive_cups_spool_file(
        self, cups_job_id: int, title: str
    ) -> tuple[str | None, int | None, str | None, int | None]:
        """Copy /var/spool/cups/dXXXXX-001 into our persistent archive directory."""
        if not self.cfg.archive_enabled:
            return None, None, None, None
        spool_file = self.cfg.cups_spool_dir / f"d{cups_job_id:05d}-001"
        if not spool_file.exists():
            return None, None, None, None
        try:
            raw = spool_file.read_bytes()
            if not raw:
                return None, None, None, None
            # CUPS sometimes gzips spooled documents
            if raw[:2] == b"\x1f\x8b":
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            ext, mime = detect_document_type(raw, title)
            pages = count_pdf_pages(raw) if ext == ".pdf" else None
            self.cfg.archive_dir.mkdir(parents=True, exist_ok=True)
            rel = f"cups_{cups_job_id:05d}_{uuid.uuid4().hex[:6]}{ext}"
            (self.cfg.archive_dir / rel).write_bytes(raw)
            return rel, len(raw), mime, pages
        except OSError as exc:
            logger.debug("Could not archive spool file %s: %s", spool_file, exc)
            return None, None, None, None

    async def _emit(self, event_name: str, payload: dict[str, Any]) -> None:
        if self.event_callback:
            try:
                await self.event_callback(event_name, payload)
            except Exception as exc:
                logger.debug("Event callback failed for %s: %s", event_name, exc)
