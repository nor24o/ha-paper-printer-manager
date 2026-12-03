"""Remote FTP / FTPS scans storage backend for scans stored on an external server."""

from __future__ import annotations

import ftplib
import hashlib
import io
import logging
import mimetypes
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from PIL import Image, ImageOps

from .scans_manager import IGNORED_FILES, IMAGE_EXTS

logger = logging.getLogger(__name__)

# Unix `ls -l` line: -rw-r--r-- 1 user group 12345 Dec  3 22:00 scan_001.pdf
_UNIX_LIST_RE = re.compile(
    r"^(?P<type>[dl-])[\w-]{9}\s+\d+\s+\S+\s+\S+\s+(?P<size>\d+)\s+"
    r"(?P<month>[A-Z][a-z]{2})\s+(?P<day>\d{1,2})\s+(?P<year_or_time>\d{2}:\d{2}|\d{4})\s+(?P<name>.+)$"
)
# Windows/IIS DOS listing: 12-03-26  10:22PM  <DIR>  folder  OR  12-03-26  10:22PM  45123  scan.pdf
_DOS_LIST_RE = re.compile(
    r"^(?P<date>\d{2}-\d{2}-\d{2,4})\s+(?P<time>\d{2}:\d{2}[AP]M)\s+"
    r"(?P<size_or_dir><DIR>|\d+)\s+(?P<name>.+)$",
    re.IGNORECASE,
)


def _parse_mlsd_modify(modify_str: str | None) -> float:
    if not modify_str:
        return time.time()
    cleaned = modify_str.split(".", 1)[0]
    try:
        dt = datetime.strptime(cleaned, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return time.time()


def _parse_list_line(line: str) -> tuple[str, bool, int, float] | None:
    """Parse a single line from FTP LIST (Unix or Windows/IIS) -> (name, is_dir, size, mtime)."""
    text = line.strip()
    if not text or text.startswith("total "):
        return None

    m = _UNIX_LIST_RE.match(text)
    if m:
        ftype = m.group("type")
        name = m.group("name").strip()
        if ftype == "l" and " -> " in name:
            name = name.split(" -> ", 1)[0].strip()
        is_dir = ftype == "d"
        size = int(m.group("size"))
        yt = m.group("year_or_time")
        now = datetime.now(timezone.utc)
        try:
            if ":" in yt:
                dt = datetime.strptime(f"{now.year} {m.group('month')} {m.group('day')} {yt}", "%Y %b %d %H:%M")
                dt = dt.replace(tzinfo=timezone.utc)
                if dt > now:
                    dt = dt.replace(year=now.year - 1)
            else:
                dt = datetime.strptime(f"{yt} {m.group('month')} {m.group('day')}", "%Y %b %d").replace(
                    tzinfo=timezone.utc
                )
            mtime = dt.timestamp()
        except ValueError:
            mtime = time.time()
        return name, is_dir, size, mtime

    m_dos = _DOS_LIST_RE.match(text)
    if m_dos:
        name = m_dos.group("name").strip()
        sz = m_dos.group("size_or_dir")
        is_dir = sz.upper() == "<DIR>"
        size = 0 if is_dir else int(sz)
        date_str = m_dos.group("date")
        fmt = "%m-%d-%Y %I:%M%p" if len(date_str) == 10 else "%m-%d-%y %I:%M%p"
        try:
            dt = datetime.strptime(f"{date_str} {m_dos.group('time').upper()}", fmt).replace(tzinfo=timezone.utc)
            mtime = dt.timestamp()
        except ValueError:
            mtime = time.time()
        return name, is_dir, size, mtime

    return None


def _normalize_remote_root(remote_dir: str) -> str:
    cleaned = (remote_dir or "/").strip().replace("\\", "/")
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    parts = [p for p in cleaned.split("/") if p and p not in {".", ".."}]
    return "/" + "/".join(parts)


class RemoteFtpScansManager:
    """Exposes scans stored on an external FTP / FTPS server with the same interface as ScansManager."""

    def __init__(
        self,
        *,
        host: str,
        port: int = 21,
        username: str = "",
        password: str = "",
        remote_dir: str = "/",
        use_tls: bool = False,
        passive: bool = True,
        thumbnails_dir: Path,
        timeout: float = 12.0,
        cache_ttl: float = 4.0,
    ) -> None:
        self.host = host.strip()
        self.port = int(port)
        self.username = username.strip()
        self.password = password
        self.remote_root = _normalize_remote_root(remote_dir)
        self.use_tls = bool(use_tls)
        self.passive = bool(passive)
        self.thumbnails_dir = thumbnails_dir
        self.timeout = timeout
        self.cache_ttl = cache_ttl

        self._lock = threading.Lock()
        self._cache_items: list[dict[str, Any]] = []
        self._cache_ts: float = 0.0
        self._known_files: set[str] = set()
        self._initialized = False
        self.connected = False
        self.last_error: str | None = None

    def ensure_dirs(self) -> None:
        self.thumbnails_dir.mkdir(parents=True, exist_ok=True)

    @property
    def location_label(self) -> str:
        scheme = "ftps" if self.use_tls else "ftp"
        host_part = self.host or "<not-configured>"
        return f"{scheme}://{host_part}:{self.port}{self.remote_root}"

    def storage_info(self) -> dict[str, Any]:
        return {
            "mode": "remote_ftp",
            "location": self.location_label,
            "host": self.host,
            "port": self.port,
            "dir": self.remote_root,
            "username": self.username or "anonymous",
            "tls": self.use_tls,
            "passive": self.passive,
            "connected": self.connected,
            "error": self.last_error,
        }

    def invalidate_cache(self) -> None:
        self._cache_ts = 0.0

    def _validate_rel_path(self, rel_path: str) -> PurePosixPath:
        if "\x00" in rel_path or "\r" in rel_path or "\n" in rel_path:
            raise PermissionError("Control characters are not allowed in scan paths")
        cleaned = rel_path.strip().replace("\\", "/").lstrip("/")
        if not cleaned:
            raise ValueError("Empty scan path")
        parts = [p for p in cleaned.split("/") if p]
        if not parts or any(p in {".", ".."} for p in parts):
            raise PermissionError("Path traversal outside remote FTP scans directory is not allowed")
        return PurePosixPath(*parts)

    def _to_remote_path(self, rel: PurePosixPath) -> str:
        if self.remote_root == "/":
            return "/" + rel.as_posix()
        return f"{self.remote_root.rstrip('/')}/{rel.as_posix()}"

    @contextmanager
    def _connect(self) -> Iterator[ftplib.FTP]:
        if not self.host:
            self.connected = False
            self.last_error = "Remote FTP host is not configured (set remote_ftp_host in add-on config)"
            raise RuntimeError(self.last_error)

        ftp: ftplib.FTP = ftplib.FTP_TLS(timeout=self.timeout) if self.use_tls else ftplib.FTP(timeout=self.timeout)
        try:
            ftp.connect(self.host, self.port, timeout=self.timeout)
            user = self.username or "anonymous"
            passwd = self.password if self.username else "anonymous@paper-printer-manager"
            ftp.login(user=user, passwd=passwd)
            if self.use_tls and isinstance(ftp, ftplib.FTP_TLS):
                ftp.prot_p()
            ftp.set_pasv(self.passive)
            self.connected = True
            self.last_error = None
            yield ftp
        except Exception as exc:
            self.connected = False
            self.last_error = str(exc)
            raise
        finally:
            try:
                ftp.quit()
            except Exception:
                try:
                    ftp.close()
                except Exception:
                    pass

    def _make_entry(self, rel_posix: str, size: int, mtime: float) -> dict[str, Any]:
        p = PurePosixPath(rel_posix)
        ext = p.suffix.lower()
        mime, _ = mimetypes.guess_type(p.name)
        if not mime:
            mime = "application/pdf" if ext == ".pdf" else "application/octet-stream"
        is_image = ext in IMAGE_EXTS
        is_pdf = ext == ".pdf"
        folder = "" if str(p.parent) == "." else p.parent.as_posix()
        return {
            "rel_path": rel_posix,
            "name": p.name,
            "folder": folder,
            "size": int(size),
            "modified_at": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(timespec="seconds"),
            "mtime": float(mtime),
            "extension": ext,
            "mime_type": mime,
            "is_image": is_image,
            "is_pdf": is_pdf,
            "previewable": is_image or is_pdf or ext in {".txt", ".csv", ".json"},
            "has_thumbnail": is_image or (is_pdf and shutil.which("pdftoppm") is not None),
        }

    def _walk_dir(
        self,
        ftp: ftplib.FTP,
        remote_dir: str,
        rel_prefix: str,
        results: list[dict[str, Any]],
        depth: int = 0,
        max_depth: int = 4,
    ) -> None:
        if depth > max_depth:
            return

        entries: list[tuple[str, bool, int, float]] = []
        used_mlsd = False
        try:
            for name, facts in ftp.mlsd(remote_dir):
                if name in {".", ".."} or name.startswith(".") or name in IGNORED_FILES:
                    continue
                ftype = str(facts.get("type", "")).lower()
                if ftype in {"cdir", "pdir"}:
                    continue
                is_dir = ftype == "dir"
                size = int(facts.get("size") or 0) if not is_dir else 0
                mtime = _parse_mlsd_modify(facts.get("modify"))
                entries.append((name, is_dir, size, mtime))
            used_mlsd = True
        except Exception:
            used_mlsd = False

        if not used_mlsd:
            lines: list[str] = []
            ftp.retrlines(f"LIST {remote_dir}", lines.append)
            for line in lines:
                parsed = _parse_list_line(line)
                if not parsed:
                    continue
                name, is_dir, size, mtime = parsed
                if name in {".", ".."} or name.startswith(".") or name in IGNORED_FILES:
                    continue
                entries.append((name, is_dir, size, mtime))

        for name, is_dir, size, mtime in entries:
            child_rel = f"{rel_prefix}/{name}" if rel_prefix else name
            child_remote = f"{remote_dir.rstrip('/')}/{name}" if remote_dir != "/" else f"/{name}"
            if is_dir:
                try:
                    self._walk_dir(ftp, child_remote, child_rel, results, depth=depth + 1, max_depth=max_depth)
                except Exception as exc:
                    logger.debug("Skipping remote FTP subdir %s: %s", child_remote, exc)
            else:
                results.append(self._make_entry(child_rel, size, mtime))

    def _fetch_all_items(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._cache_ts > 0 and (now - self._cache_ts) < self.cache_ttl:
                return list(self._cache_items)

            items: list[dict[str, Any]] = []
            try:
                with self._connect() as ftp:
                    # Verify remote_root exists (create/cwd check)
                    ftp.cwd(self.remote_root)
                    self._walk_dir(ftp, self.remote_root, "", items)
                self._cache_items = items
                self._cache_ts = time.monotonic()
                return list(items)
            except Exception as exc:
                logger.warning("Remote FTP list failed (%s): %s", self.location_label, exc)
                # Return last cached items if available so UI stays responsive while surfacing last_error
                return list(self._cache_items)

    def list_scans(
        self,
        *,
        search: str | None = None,
        sort: str = "newest",
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        items = self._fetch_all_items(force_refresh=force_refresh)
        q = (search or "").strip().lower()
        if q:
            items = [i for i in items if q in i["rel_path"].lower()]

        if sort == "oldest":
            items.sort(key=lambda x: x["mtime"])
        elif sort == "name":
            items.sort(key=lambda x: x["name"].lower())
        elif sort == "size":
            items.sort(key=lambda x: x["size"], reverse=True)
        else:
            items.sort(key=lambda x: x["mtime"], reverse=True)
        return items

    def get_latest_scan(self) -> dict[str, Any] | None:
        scans = self.list_scans(sort="newest")
        return scans[0] if scans else None

    def detect_new_scans(self) -> list[dict[str, Any]]:
        if not self.host:
            return []
        current_items = self.list_scans(sort="newest", force_refresh=True)
        if not self.connected:
            return []
        current_paths = {item["rel_path"] for item in current_items}
        if not self._initialized:
            self._known_files = current_paths
            self._initialized = True
            return []
        added = current_paths - self._known_files
        self._known_files = current_paths
        if not added:
            return []
        return [item for item in current_items if item["rel_path"] in added]

    def read_file_bytes(self, rel_path: str) -> tuple[bytes, dict[str, Any]]:
        rel = self._validate_rel_path(rel_path)
        remote_full = self._to_remote_path(rel)
        buf = io.BytesIO()
        try:
            with self._connect() as ftp:
                ftp.retrbinary(f"RETR {remote_full}", buf.write)
        except ftplib.error_perm as exc:
            if "550" in str(exc):
                raise FileNotFoundError(f"Remote scan not found: {rel_path}") from exc
            raise

        data = buf.getvalue()
        cached = next((i for i in self._cache_items if i["rel_path"] == rel.as_posix()), None)
        entry = cached or self._make_entry(rel.as_posix(), len(data), time.time())
        return data, entry

    def save_bytes(self, filename: str, content: bytes) -> dict[str, Any]:
        safe_name = PurePosixPath(filename.replace("\\", "/")).name.strip() or "scan.pdf"
        if safe_name in {".", ".."} or "\r" in safe_name or "\n" in safe_name:
            raise ValueError("Invalid filename")

        existing_names = {item["name"] for item in self.list_scans(force_refresh=True) if not item["folder"]}
        target_name = safe_name
        if target_name in existing_names:
            p = PurePosixPath(safe_name)
            for i in range(1, 1000):
                alt = f"{p.stem}_{i}{p.suffix}"
                if alt not in existing_names:
                    target_name = alt
                    break

        rel = self._validate_rel_path(target_name)
        remote_full = self._to_remote_path(rel)
        with self._connect() as ftp:
            ftp.cwd(self.remote_root)
            ftp.storbinary(f"STOR {remote_full}", io.BytesIO(content))

        self.invalidate_cache()
        entry = self._make_entry(rel.as_posix(), len(content), time.time())
        self._known_files.add(entry["rel_path"])
        return entry

    def rename_file(self, rel_path: str, new_name: str) -> dict[str, Any]:
        rel = self._validate_rel_path(rel_path)
        clean_name = PurePosixPath(new_name.strip().replace("\\", "/")).name
        if not clean_name or clean_name in {".", ".."} or "\r" in clean_name or "\n" in clean_name:
            raise ValueError("Invalid target filename")
        target_p = PurePosixPath(clean_name)
        if not target_p.suffix and rel.suffix:
            target_p = PurePosixPath(f"{clean_name}{rel.suffix}")

        new_rel = (rel.parent / target_p) if str(rel.parent) != "." else target_p
        old_remote = self._to_remote_path(rel)
        new_remote = self._to_remote_path(new_rel)

        try:
            with self._connect() as ftp:
                ftp.rename(old_remote, new_remote)
        except ftplib.error_perm as exc:
            if "550" in str(exc):
                raise FileNotFoundError(f"Remote scan not found: {rel_path}") from exc
            raise

        self.invalidate_cache()
        self._known_files.discard(rel.as_posix())
        self._known_files.add(new_rel.as_posix())
        items = self._fetch_all_items(force_refresh=True)
        found = next((i for i in items if i["rel_path"] == new_rel.as_posix()), None)
        return found or self._make_entry(new_rel.as_posix(), 0, time.time())

    def delete_file(self, rel_path: str) -> dict[str, Any]:
        rel = self._validate_rel_path(rel_path)
        remote_full = self._to_remote_path(rel)
        cached = next((i for i in self._cache_items if i["rel_path"] == rel.as_posix()), None)
        try:
            with self._connect() as ftp:
                ftp.delete(remote_full)
        except ftplib.error_perm as exc:
            if "550" in str(exc):
                raise FileNotFoundError(f"Remote scan not found: {rel_path}") from exc
            raise

        self.invalidate_cache()
        self._known_files.discard(rel.as_posix())
        return cached or self._make_entry(rel.as_posix(), 0, time.time())

    def build_zip(self, rel_paths: list[str]) -> bytes:
        validated = [self._validate_rel_path(rp) for rp in rel_paths]
        buf = io.BytesIO()
        with self._connect() as ftp, zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel in validated:
                remote_full = self._to_remote_path(rel)
                file_buf = io.BytesIO()
                try:
                    ftp.retrbinary(f"RETR {remote_full}", file_buf.write)
                except ftplib.error_perm as exc:
                    if "550" in str(exc):
                        raise FileNotFoundError(f"Remote scan not found: {rel.as_posix()}") from exc
                    raise
                zf.writestr(rel.as_posix(), file_buf.getvalue())
        return buf.getvalue()

    def get_or_create_thumbnail(self, rel_path: str, size: int = 360) -> Path | None:
        rel = self._validate_rel_path(rel_path)
        self.ensure_dirs()
        items = self._fetch_all_items()
        entry = next((i for i in items if i["rel_path"] == rel.as_posix()), None)
        if entry is None:
            # Verify via direct fetch if cache was cold
            raw_bytes, entry = self.read_file_bytes(rel_path)
        else:
            raw_bytes = None

        if entry["size"] > 25 * 1024 * 1024:
            return None

        key = hashlib.sha256(
            f"ftp:{self.host}:{self.port}:{self.remote_root}:{entry['rel_path']}:{entry['mtime']}:{entry['size']}:{size}".encode()
        ).hexdigest()[:24]
        thumb_path = self.thumbnails_dir / f"{key}.jpg"
        if thumb_path.exists():
            return thumb_path

        if not entry["is_image"] and not (entry["is_pdf"] and shutil.which("pdftoppm")):
            return None

        if raw_bytes is None:
            raw_bytes, _ = self.read_file_bytes(rel_path)

        if entry["is_image"]:
            try:
                img = Image.open(io.BytesIO(raw_bytes))
                img = ImageOps.exif_transpose(img).convert("RGB")
                img.thumbnail((size, size), Image.Resampling.LANCZOS)
                img.save(thumb_path, format="JPEG", quality=82)
                return thumb_path
            except Exception as exc:
                logger.debug("Remote image thumbnail failed for %s: %s", rel_path, exc)
                return None

        if entry["is_pdf"] and shutil.which("pdftoppm"):
            try:
                with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp_pdf:
                    tmp_pdf.write(raw_bytes)
                    tmp_pdf.flush()
                    prefix = self.thumbnails_dir / f"tmp_{key}"
                    proc = subprocess.run(
                        ["pdftoppm", "-jpeg", "-f", "1", "-l", "1", "-scale-to", str(size), tmp_pdf.name, str(prefix)],
                        capture_output=True,
                        timeout=12,
                        check=False,
                    )
                    if proc.returncode == 0:
                        generated = sorted(self.thumbnails_dir.glob(f"tmp_{key}*.jpg"))
                        if generated:
                            generated[0].replace(thumb_path)
                            for extra in generated[1:]:
                                extra.unlink(missing_ok=True)
                            return thumb_path
            except Exception as exc:
                logger.debug("Remote PDF thumbnail failed for %s: %s", rel_path, exc)
                return None

        return None
