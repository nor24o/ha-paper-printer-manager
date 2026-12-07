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
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .config import AppConfig, is_tailscale_ip
from .database import Database, utc_now_iso
from .ipp_client import JOB_STATE_MAP, PRINTER_STATE_MAP, IppClient
from .mdns_manager import reload_avahi_daemon, write_avahi_service_file
from .snmp_client import poll_printer_snmp

logger = logging.getLogger(__name__)

ETC_CUPS_DIR = Path("/etc/cups")
CUPS_CONF_PATH = ETC_CUPS_DIR / "cupsd.conf"
CUPS_PRINTERS_CONF_PATH = ETC_CUPS_DIR / "printers.conf"


def normalize_uuid_bare(raw: str | None) -> str:
    """Strip any 'urn:uuid:' prefix and return a lowercase bare UUID string."""
    val = (raw or "").strip()
    if val.lower().startswith("urn:uuid:"):
        val = val[len("urn:uuid:") :]
    return val.lower()


def patch_cups_printers_conf_uuids(
    printers_conf_path: Path,
    queue_uuids: dict[str, str],
) -> bool:
    """Ensure every managed queue in CUPS printers.conf carries its deterministic UUID.

    Must only be called while cupsd is stopped so cupsd does not overwrite the file on flush.
    Returns True if any UUID line was updated or inserted.
    """
    if not queue_uuids or not printers_conf_path.exists():
        return False

    normalized_map = {q: f"urn:uuid:{normalize_uuid_bare(u)}" for q, u in queue_uuids.items() if u}
    original_text = printers_conf_path.read_text(encoding="utf-8", errors="replace")
    lines = original_text.splitlines(keepends=True)

    out_lines: list[str] = []
    current_queue: str | None = None
    uuid_seen = False
    changed = False

    open_re = re.compile(r"^\s*<(?:Default)?Printer\s+([^\s>]+)\s*>\s*$")
    close_re = re.compile(r"^\s*</(?:Default)?Printer>\s*$")
    uuid_re = re.compile(r"^(\s*)UUID\s+(\S+)(.*)$")

    for line in lines:
        m_open = open_re.match(line)
        if m_open:
            current_queue = m_open.group(1)
            uuid_seen = False
            out_lines.append(line)
            continue

        if current_queue is not None:
            if close_re.match(line):
                expected = normalized_map.get(current_queue)
                if expected and not uuid_seen:
                    out_lines.append(f"UUID {expected}\n")
                    changed = True
                current_queue = None
                uuid_seen = False
                out_lines.append(line)
                continue

            expected = normalized_map.get(current_queue)
            m_uuid = uuid_re.match(line)
            if m_uuid:
                uuid_seen = True
                if expected and m_uuid.group(2).strip().lower() != expected.lower():
                    out_lines.append(f"{m_uuid.group(1)}UUID {expected}\n")
                    changed = True
                else:
                    out_lines.append(line)
                continue

        out_lines.append(line)

    new_text = "".join(out_lines)
    if changed and new_text != original_text:
        printers_conf_path.write_text(new_text, encoding="utf-8")
        try:
            printers_conf_path.chmod(0o600)
        except OSError:
            pass
        return True
    return False


def persist_cups_state(
    persist_dir: Path,
    etc_cups_dir: Path = ETC_CUPS_DIR,
) -> bool:
    """Back up CUPS printers.conf and PPDs into persistent /data/cups storage."""
    src_conf = etc_cups_dir / "printers.conf"
    if not src_conf.exists() or src_conf.stat().st_size == 0:
        return False
    try:
        persist_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_conf, persist_dir / "printers.conf")
        src_ppd_dir = etc_cups_dir / "ppd"
        dst_ppd_dir = persist_dir / "ppd"
        if src_ppd_dir.exists():
            dst_ppd_dir.mkdir(parents=True, exist_ok=True)
            for ppd in src_ppd_dir.glob("*.ppd"):
                shutil.copy2(ppd, dst_ppd_dir / ppd.name)
        return True
    except OSError as exc:
        logger.debug("Could not persist CUPS state to %s: %s", persist_dir, exc)
        return False


def restore_cups_state(
    persist_dir: Path,
    etc_cups_dir: Path = ETC_CUPS_DIR,
) -> bool:
    """Restore persisted CUPS printers.conf and PPDs before starting cupsd."""
    src_conf = persist_dir / "printers.conf"
    if not src_conf.exists() or src_conf.stat().st_size == 0:
        return False
    try:
        etc_cups_dir.mkdir(parents=True, exist_ok=True)
        dst_conf = etc_cups_dir / "printers.conf"
        shutil.copy2(src_conf, dst_conf)
        try:
            dst_conf.chmod(0o600)
        except OSError:
            pass
        src_ppd_dir = persist_dir / "ppd"
        dst_ppd_dir = etc_cups_dir / "ppd"
        if src_ppd_dir.exists():
            dst_ppd_dir.mkdir(parents=True, exist_ok=True)
            for ppd in src_ppd_dir.glob("*.ppd"):
                shutil.copy2(ppd, dst_ppd_dir / ppd.name)
        return True
    except OSError as exc:
        logger.debug("Could not restore CUPS state from %s: %s", persist_dir, exc)
        return False


async def is_cups_daemon_running() -> bool:
    """Return True if cupsd responds to `lpstat -r`."""
    if not shutil.which("lpstat"):
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            "lpstat",
            "-r",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        rc = await asyncio.wait_for(proc.wait(), timeout=4.0)
        return rc == 0
    except Exception:
        return False


async def stop_cups_daemon(timeout: float = 6.0) -> bool:
    """Gracefully terminate cupsd so it flushes printers.conf cleanly to disk."""
    import os
    import signal

    pids: list[int] = []
    proc_root = Path("/proc")
    if proc_root.exists():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip()
                if comm == "cupsd":
                    pids.append(int(entry.name))
            except OSError:
                continue

    if not pids:
        return True

    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = False
        for pid in pids:
            if (proc_root / str(pid)).exists():
                alive = True
                break
        if not alive:
            return True
        await asyncio.sleep(0.15)

    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    await asyncio.sleep(0.2)
    return True


async def start_cups_daemon(conf_path: Path = CUPS_CONF_PATH, wait_timeout: float = 10.0) -> bool:
    """Start cupsd and wait until `lpstat -r` reports it ready."""
    cupsd_bin = shutil.which("cupsd") or ("/usr/sbin/cupsd" if Path("/usr/sbin/cupsd").exists() else None)
    if not cupsd_bin:
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            cupsd_bin,
            "-c",
            str(conf_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=8.0)
    except Exception as exc:
        logger.warning("Failed launching cupsd: %s", exc)
        return False

    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        if await is_cups_daemon_running():
            return True
        await asyncio.sleep(0.25)
    return False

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


def infer_device_operation(
    *,
    online: bool,
    state: str,
    lcd_display: str,
    reasons: list[str],
    scanner_processing: bool = False,
) -> str:
    """Classify the real-time physical operation occurring on the device."""
    if not online:
        return "offline"
    lcd = (lcd_display or "").strip().lower()
    reasons_l = " ".join(reasons).lower()

    if any(k in lcd for k in ("copy", "copie")):
        return "copying"
    if scanner_processing or any(k in lcd for k in ("scan", "ftp", "cifs", "email")):
        return "scanning"
    if any(k in lcd for k in ("jam", "no paper", "cover", "error", "fault", "replace", "empty", "open")) or any(
        k in reasons_l for k in ("jam", "empty", "open", "error", "fault", "stopped")
    ):
        return "attention_required"
    if any(k in lcd for k in ("warm", "cool", "calibrat", "clean", "wait", "init")):
        return "warming_up"
    if state == "printing" or any(k in lcd for k in ("print", "receiv", "data", "pc print")):
        return "printing"
    if state == "paused":
        return "paused"
    if state == "sleep" or "sleep" in lcd:
        return "sleep"
    return "idle"


class CupsPrintManager:
    """Orchestrates CUPS queue management, Brother hardware polling, job sync, and archival."""

    def __init__(
        self,
        cfg: AppConfig,
        db: Database,
        event_callback: Callable[[str, dict[str, Any]], Coroutine[Any, Any, None]] | None = None,
        *,
        printer_id: int | None = None,
        on_device_scan: Callable[[], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.printer_id = printer_id
        self.ipp = IppClient(timeout=8.0)
        self.event_callback = event_callback
        self.on_device_scan = on_device_scan

        self.cups_available: bool = False
        self.cups_driver_mode: str = "uninitialized"
        self.cups_printer_uuid: str | None = None
        self.cups_queue_state: str = "unknown"
        self.cups_accepting_jobs: bool = True
        self.detected_ipp_url: str | None = None
        self._last_mdns_sig: tuple[Any, ...] | None = None
        self._driver_upgrade_attempts: int = 0
        self._last_driver_upgrade_ts: float = 0.0
        self.queue_paused: bool = False
        self.hold_new_jobs: bool = cfg.hold_new_jobs_by_default

        # On-device hardware operation & counter reconciliation state
        self._baseline_lifetime_pages: int | None = None
        self._baseline_device_scans: int | None = None
        self._managed_pages_credit: int = 0
        self._managed_scans_credit: int = 0
        self._recent_device_hint: tuple[str, str, float] | None = None  # (kind, label, monotonic_ts)
        self._recent_external_job: tuple[str, str, float] | None = None  # (title, user, monotonic_ts)
        self._last_operation: str = "unknown"
        self._last_lcd_logged: str = ""
        self.last_device_operation: str = ""
        self._fast_poll_until: float = 0.0

        self.hardware_status: dict[str, Any] = {
            "online": False,
            "state": "unknown",
            "state_reasons": [],
            "state_message": "Not polled yet",
            "make_and_model": cfg.printer_name or "Network Printer",
            "lcd_display": "",
            "current_operation": "offline",
            "last_device_operation": "",
            "toner_level": None,
            "drum_level": None,
            "drum_remaining_pages": None,
            "lifetime_pages": None,
            "duplex_pages": None,
            "device_scans_total": None,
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
            "cups_queue_state": "unknown",
            "cups_accepting_jobs": True,
            "cups_printer_uuid": None,
            "uuid_synced": False,
            "queue_paused": False,
            "hold_new_jobs": cfg.hold_new_jobs_by_default,
            "last_polled_at": None,
        }
        self._sync_lock = asyncio.Lock()

    @property
    def effective_mdns_uuid(self) -> str:
        """Return CUPS's live UUID if known, else our deterministic UUID — ensuring Avahi & CUPS always match."""
        return normalize_uuid_bare(self.cups_printer_uuid) or self.cfg.printer_uuid

    @property
    def uuid_synced(self) -> bool:
        if not self.cups_printer_uuid:
            return False
        return normalize_uuid_bare(self.cups_printer_uuid) == self.cfg.printer_uuid.lower()

    @property
    def wants_fast_poll(self) -> bool:
        return time.monotonic() < self._fast_poll_until

    def credit_managed_scan(self, pages: int = 1) -> None:
        self._managed_scans_credit += max(1, int(pages))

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
                if rec.get("last_lifetime_pages") is not None:
                    self._baseline_lifetime_pages = int(rec["last_lifetime_pages"])
                if rec.get("last_device_scans") is not None:
                    self._baseline_device_scans = int(rec["last_device_scans"])
                self.last_device_operation = str(rec.get("last_device_operation") or "")
                self.hardware_status["last_device_operation"] = self.last_device_operation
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
                await self._run_cmd(["cupsaccept", self.cfg.queue_name])
                await self._run_cmd(["cupsenable", self.cfg.queue_name])
            await self.refresh_cups_queue_metadata()
            self.hardware_status["cups_driver_mode"] = self.cups_driver_mode
            self.hardware_status["cups_queue_state"] = self.cups_queue_state
            self.hardware_status["cups_accepting_jobs"] = self.cups_accepting_jobs
            self.hardware_status["cups_printer_uuid"] = self.cups_printer_uuid
            self.hardware_status["uuid_synced"] = self.uuid_synced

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

    async def query_cups_queue_attributes(self) -> dict[str, Any] | None:
        """Query local CUPS queue IPP attributes (printer-uuid, state, accepting-jobs, device-uri)."""
        if not self.cups_available:
            return None
        try:
            return await self.ipp.get_printer_attributes(
                self.cfg.cups_queue_url,
                requested=[
                    "printer-uuid",
                    "printer-state",
                    "printer-state-reasons",
                    "printer-is-accepting-jobs",
                    "device-uri",
                    "printer-make-and-model",
                    "printer-info",
                    "printer-location",
                ],
            )
        except Exception as exc:
            logger.debug("Local CUPS queue attribute query failed for %s: %s", self.cfg.queue_name, exc)
            return None

    async def refresh_cups_queue_metadata(self) -> dict[str, Any] | None:
        """Read live CUPS queue UUID, state, and accepting status into memory."""
        attrs = await self.query_cups_queue_attributes()
        if not attrs:
            return None
        raw_uuid = attrs.get("printer-uuid")
        if raw_uuid:
            self.cups_printer_uuid = str(raw_uuid)
        state_code = attrs.get("printer-state")
        if isinstance(state_code, int):
            self.cups_queue_state = PRINTER_STATE_MAP.get(state_code, "unknown")
        if "printer-is-accepting-jobs" in attrs:
            self.cups_accepting_jobs = bool(attrs["printer-is-accepting-jobs"])
        self.hardware_status["cups_queue_state"] = self.cups_queue_state
        self.hardware_status["cups_accepting_jobs"] = self.cups_accepting_jobs
        self.hardware_status["cups_printer_uuid"] = self.cups_printer_uuid
        self.hardware_status["uuid_synced"] = self.uuid_synced
        return attrs

    async def ensure_queue_healthy(self) -> dict[str, Any]:
        """Auto-heal a CUPS queue if it accidentally entered stopped/rejecting state (e.g. printer deep sleep)."""
        self.cups_available = await self._check_cups_running()
        if not self.cups_available:
            self.cups_queue_state = "offline"
            return {"ok": False, "healed": False, "state": "offline"}

        attrs = await self.refresh_cups_queue_metadata()
        if attrs is None:
            # Queue missing from CUPS scheduler -> recreate it cleanly
            res = await self.ensure_cups_queue()
            await self.refresh_cups_queue_metadata()
            return {"ok": bool(res.get("ok")), "healed": True, "recreated": True, "state": self.cups_queue_state}

        healed = False
        if not self.queue_paused and (self.cups_queue_state == "stopped" or not self.cups_accepting_jobs):
            logger.warning(
                "CUPS queue '%s' unexpectedly became state=%s accepting=%s; auto-recovering",
                self.cfg.queue_name,
                self.cups_queue_state,
                self.cups_accepting_jobs,
            )
            await self._run_cmd(["cupsaccept", self.cfg.queue_name])
            await self._run_cmd(["cupsenable", self.cfg.queue_name])
            await self.refresh_cups_queue_metadata()
            await self.db.log_activity(
                "queue",
                f"[{self.cfg.printer_name}] Auto-recovered CUPS queue so native mobile/LAN printing stays online",
            )
            healed = True
        return {"ok": True, "healed": healed, "state": self.cups_queue_state, "accepting": self.cups_accepting_jobs}

    async def ensure_cups_queue(self, force_reconfigure: bool = False) -> dict[str, Any]:
        """Provision or refresh the universal CUPS print queue (IPP Everywhere + multi-vendor fallback)."""
        self.cups_available = await self._check_cups_running()
        if not self.cups_available:
            return {"ok": False, "mode": "direct_ipp", "message": "CUPS scheduler is not running"}

        rc_exists, _, _ = await self._run_cmd(["lpstat", "-p", self.cfg.queue_name], timeout=5.0)
        if rc_exists == 0 and not force_reconfigure:
            attrs = await self.refresh_cups_queue_metadata()
            if attrs:
                existing_uri = str(attrs.get("device-uri") or "")
                existing_info = str(attrs.get("printer-info") or "")
                existing_loc = str(attrs.get("printer-location") or "")
                existing_model = str(attrs.get("printer-make-and-model") or "").lower()
                uri_matches = (
                    (self.cfg.printer_uri.strip() and existing_uri == self.cfg.printer_uri.strip())
                    or (not self.cfg.printer_uri.strip() and self.cfg.printer_host in existing_uri)
                )
                meta_matches = existing_info == self.cfg.printer_name and existing_loc == self.cfg.printer_location
                is_everywhere = any(k in existing_model for k in ("everywhere", "driverless"))
                if uri_matches and meta_matches and (is_everywhere or self.cups_driver_mode != "uninitialized"):
                    if is_everywhere:
                        self.cups_driver_mode = "everywhere"
                    elif self.cups_driver_mode == "uninitialized":
                        self.cups_driver_mode = "fallback:existing"
                    return {"ok": True, "mode": self.cups_driver_mode, "message": "Queue already configured"}
            elif self.cups_driver_mode == "everywhere":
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
        await self.refresh_cups_queue_metadata()
        persist_cups_state(self.cfg.cups_persist_dir)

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
    async def poll_hardware(self, *, scanner_processing: bool = False) -> dict[str, Any]:
        """Poll any IPP / SNMP network printer, merge telemetry, and reconcile on-device operations."""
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

        # Upgrade fallback CUPS driver automatically once the printer comes online (rate-limited to avoid queue churn)
        if (
            ipp_data
            and self.cups_available
            and self.cups_driver_mode.startswith("fallback")
            and self._driver_upgrade_attempts < 3
            and (time.monotonic() - self._last_driver_upgrade_ts) >= 300.0
        ):
            self._driver_upgrade_attempts += 1
            self._last_driver_upgrade_ts = time.monotonic()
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

        # Refresh Avahi XML automatically if detected printer model/color/duplex/UUID changed
        effective_uuid = self.effective_mdns_uuid
        mdns_sig = (make_and_model, supports_color, supports_duplex, effective_uuid)
        if online and self.cfg.enable_mdns and self.cfg.avahi_active and mdns_sig != self._last_mdns_sig:
            self._last_mdns_sig = mdns_sig
            written = write_avahi_service_file(
                self.cfg,
                make_and_model=make_and_model,
                supports_color=supports_color,
                supports_duplex=supports_duplex,
                printer_uuid=effective_uuid,
            )
            if written is not None:
                await reload_avahi_daemon()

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

        current_operation = infer_device_operation(
            online=online,
            state=state,
            lcd_display=lcd_display,
            reasons=reasons,
            scanner_processing=scanner_processing,
        )

        # Keep fast polling active whenever the device is actively copying/scanning/printing/alerting
        now_mono = time.monotonic()
        if current_operation in ("copying", "scanning", "printing", "warming_up", "attention_required"):
            self._fast_poll_until = max(self._fast_poll_until, now_mono + 30.0)

        # Record live operation hints (used to label counter deltas accurately)
        if current_operation == "copying":
            self._recent_device_hint = ("copy", lcd_display or "Copying", now_mono)
        elif current_operation == "scanning":
            self._recent_device_hint = ("scan", lcd_display or "Scanning", now_mono)

        # Check if any managed job is currently in-flight on this printer
        in_flight_jobs, _ = await self.db.list_jobs(printer_id=self.printer_id, active_only=True, limit=20)
        has_managed_printing = any(j["status"] in ("pending", "printing") for j in in_flight_jobs)

        # Peek physical printer's own IPP active jobs if printer is printing without a managed CUPS job
        if (
            ipp_data is not None
            and not has_managed_printing
            and (state == "printing" or int(ipp_data.get("queued_job_count") or 0) > 0)
        ):
            try:
                ext_jobs = await self.ipp.get_jobs(self.active_ipp_url, which_jobs="not-completed", limit=5)
                if ext_jobs:
                    first = ext_jobs[0]
                    ext_title = str(first.get("job-name") or "").strip()
                    ext_user = str(first.get("job-originating-user-name") or "device").strip()
                    if ext_title:
                        self._recent_external_job = (ext_title, ext_user, now_mono)
            except Exception:
                pass

        # Track meaningful on-device state / LCD transitions
        prev_op = self._last_operation
        self._last_operation = current_operation
        if prev_op != "unknown" and current_operation != prev_op:
            if current_operation in ("copying", "scanning", "attention_required"):
                label_map = {
                    "copying": f"Copying on device{f' ({lcd_display})' if lcd_display else ''}",
                    "scanning": f"Scanning on device{f' ({lcd_display})' if lcd_display else ''}",
                    "attention_required": f"Printer alert: {lcd_display or ', '.join(reasons) or 'Attention required'}",
                }
                op_msg = label_map[current_operation]
                await self._record_device_operation(op_msg, current_operation, lcd_display=lcd_display)
            elif prev_op == "scanning" and current_operation in ("idle", "sleep"):
                # Scan finished on the physical panel -> immediately refresh Local / Remote FTP scans!
                if self.on_device_scan:
                    try:
                        await self.on_device_scan()
                    except Exception:
                        pass

        # Reconcile hardware lifetime page counter (catches physical Copy, Test Page, USB & direct LAN prints!)
        if lifetime_pages is not None:
            await self._reconcile_lifetime_pages(
                int(lifetime_pages),
                has_managed_printing=has_managed_printing,
                now_mono=now_mono,
            )

        # Reconcile Brother / hardware on-device scan counter
        device_scans_total = (snmp_data or {}).get("device_scans_total", prev.get("device_scans_total"))
        if device_scans_total is not None:
            await self._reconcile_device_scans(int(device_scans_total))

        self.hardware_status = {
            "online": online,
            "state": state,
            "state_reasons": reasons,
            "state_message": state_msg,
            "problem": has_problem,
            "make_and_model": make_and_model,
            "lcd_display": lcd_display,
            "current_operation": current_operation,
            "last_device_operation": self.last_device_operation,
            "toner_level": toner,
            "drum_level": drum,
            "drum_remaining_pages": (snmp_data or {}).get("drum_remaining_pages", prev.get("drum_remaining_pages")),
            "lifetime_pages": lifetime_pages,
            "duplex_pages": (snmp_data or {}).get("duplex_pages", prev.get("duplex_pages")),
            "device_scans_total": device_scans_total,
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
            "cups_queue_state": self.cups_queue_state,
            "cups_accepting_jobs": self.cups_accepting_jobs,
            "cups_printer_uuid": self.cups_printer_uuid,
            "uuid_synced": self.uuid_synced,
            "queue_paused": self.queue_paused,
            "hold_new_jobs": self.hold_new_jobs,
            "last_polled_at": utc_now_iso(),
        }
        return self.hardware_status

    async def _record_device_operation(
        self,
        message: str,
        operation: str,
        *,
        pages: int | None = None,
        lcd_display: str = "",
    ) -> None:
        self.last_device_operation = message
        if self.printer_id is not None:
            await self.db.update_printer(self.printer_id, last_device_operation=message)
        await self.db.log_activity(
            "device",
            f"[{self.cfg.printer_name}] {message}",
            {"printer_id": self.printer_id, "operation": operation, "pages": pages, "lcd": lcd_display},
        )
        await self._emit(
            "device_operation",
            {
                "printer_id": self.printer_id,
                "printer_name": self.cfg.printer_name,
                "operation": operation,
                "message": message,
                "pages": pages,
                "lcd_display": lcd_display,
            },
        )

    async def _reconcile_lifetime_pages(
        self,
        lifetime_pages: int,
        *,
        has_managed_printing: bool,
        now_mono: float,
    ) -> None:
        if self._baseline_lifetime_pages is None:
            self._baseline_lifetime_pages = lifetime_pages
            if self.printer_id is not None:
                await self.db.update_printer(self.printer_id, last_lifetime_pages=lifetime_pages)
            return

        if lifetime_pages < self._baseline_lifetime_pages:
            # Counter reset (e.g. different printer IP or service reset)
            self._baseline_lifetime_pages = lifetime_pages
            if self.printer_id is not None:
                await self.db.update_printer(self.printer_id, last_lifetime_pages=lifetime_pages)
            return

        delta = lifetime_pages - self._baseline_lifetime_pages
        if delta <= 0:
            return

        # Defer while a managed CUPS job is actively printing so its page credit is booked first
        if has_managed_printing:
            return

        used_credit = min(delta, self._managed_pages_credit)
        self._managed_pages_credit = max(0, self._managed_pages_credit - used_credit)
        untracked = delta - used_credit

        self._baseline_lifetime_pages = lifetime_pages
        if self.printer_id is not None:
            await self.db.update_printer(self.printer_id, last_lifetime_pages=lifetime_pages)

        if untracked <= 0:
            return

        # Classify whether this was a physical Copy or a Direct USB/LAN Print bypassing CUPS
        is_copy = (
            self._recent_device_hint is not None
            and self._recent_device_hint[0] == "copy"
            and (now_mono - self._recent_device_hint[2]) <= 120.0
        )
        ext_job = (
            self._recent_external_job
            if self._recent_external_job is not None and (now_mono - self._recent_external_job[2]) <= 120.0
            else None
        )
        page_word = "page" if untracked == 1 else "pages"

        if is_copy:
            source = "device_copy"
            title = f"On-Device Copy ({untracked} {page_word})"
            origin_user = "device_panel"
            doc_fmt = "application/x-device-copy"
            op_kind = "copy"
            status_msg = "Detected via physical printer copy & page counter"
            self._recent_device_hint = None
        elif ext_job:
            source = "device_direct"
            title = f"{ext_job[0]} (Direct)"
            origin_user = ext_job[1] or "device"
            doc_fmt = "application/x-device-direct"
            op_kind = "direct_print"
            status_msg = f"Direct print bypassing CUPS ({untracked} {page_word})"
            self._recent_external_job = None
        else:
            source = "device_direct"
            title = f"On-Device Print / Copy ({untracked} {page_word})"
            origin_user = "device_panel"
            doc_fmt = "application/x-device-direct"
            op_kind = "direct_print"
            status_msg = "Detected via hardware lifetime page counter"

        job = await self.db.create_job(
            title=title,
            source=source,
            printer_id=self.printer_id,
            printer_name=self.cfg.printer_name,
            origin_user=origin_user,
            origin_host=self.cfg.printer_host,
            status="completed",
            status_message=status_msg,
            copies=1,
            sides="one-sided",
            pages=untracked,
            document_format=doc_fmt,
        )
        await self._record_device_operation(title, op_kind, pages=untracked)
        await self._emit("print_completed", job)

    async def _reconcile_device_scans(self, device_scans_total: int) -> None:
        if self._baseline_device_scans is None:
            self._baseline_device_scans = device_scans_total
            if self.printer_id is not None:
                await self.db.update_printer(self.printer_id, last_device_scans=device_scans_total)
            return

        if device_scans_total < self._baseline_device_scans:
            self._baseline_device_scans = device_scans_total
            if self.printer_id is not None:
                await self.db.update_printer(self.printer_id, last_device_scans=device_scans_total)
            return

        delta = device_scans_total - self._baseline_device_scans
        if delta <= 0:
            return

        used_credit = min(delta, self._managed_scans_credit)
        self._managed_scans_credit = max(0, self._managed_scans_credit - used_credit)
        untracked = delta - used_credit

        self._baseline_device_scans = device_scans_total
        if self.printer_id is not None:
            await self.db.update_printer(self.printer_id, last_device_scans=device_scans_total)

        if untracked <= 0:
            return

        scan_word = "scan" if untracked == 1 else "scans"
        await self._record_device_operation(f"On-Device Scan ({untracked} {scan_word})", "scan", pages=untracked)
        if self.on_device_scan:
            try:
                await self.on_device_scan()
            except Exception:
                pass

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
                self._managed_pages_credit += max(1, (pages or 1) * copies)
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
            self._managed_pages_credit += max(1, int(job.get("pages") or 1) * int(job.get("copies") or 1))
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
                    if state == "completed":
                        self._managed_pages_credit += max(1, int(pages_val or detected_pages or 1) * max(1, copies))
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
                            booked_pages = max(1, int(updated.get("pages") or 1) * int(updated.get("copies") or 1))
                            self._managed_pages_credit += booked_pages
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
