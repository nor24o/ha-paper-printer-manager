"""Exposed Scans folder browser, thumbnail cache, ZIP bundler, and new-file detector."""

from __future__ import annotations

import hashlib
import io
import logging
import mimetypes
import shutil
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
IGNORED_FILES = {".DS_Store", "Thumbs.db", ".gitkeep"}


class ScansManager:
    """Safe, path-traversal-proof file manager for the configured scans folder."""

    def __init__(self, scans_dir: Path, thumbnails_dir: Path) -> None:
        self.scans_dir = scans_dir
        self.thumbnails_dir = thumbnails_dir
        self._known_files: set[str] = set()
        self._initialized = False

    def ensure_dirs(self) -> None:
        self.scans_dir.mkdir(parents=True, exist_ok=True)
        self.thumbnails_dir.mkdir(parents=True, exist_ok=True)

    @property
    def location_label(self) -> str:
        return str(self.scans_dir)

    def storage_info(self) -> dict[str, Any]:
        return {
            "mode": "local",
            "location": str(self.scans_dir),
            "connected": True,
            "error": None,
        }

    def read_file_bytes(self, rel_path: str) -> tuple[bytes, dict[str, Any]]:
        fpath, entry = self.get_file(rel_path)
        return fpath.read_bytes(), entry

    def save_bytes(self, filename: str, content: bytes) -> dict[str, Any]:
        return self.save_uploaded_scan(filename, content)

    def resolve_safe_path(self, rel_path: str) -> Path:
        """Resolve a user-supplied relative path safely inside scans_dir."""
        cleaned = rel_path.strip().lstrip("/\\")
        if not cleaned:
            raise ValueError("Empty file path")
        root = self.scans_dir.resolve()
        candidate = (root / cleaned).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise PermissionError("Path traversal outside scans directory is not allowed") from exc
        return candidate

    def _file_entry(self, path: Path, root: Path) -> dict[str, Any]:
        stat = path.stat()
        rel = path.relative_to(root).as_posix()
        ext = path.suffix.lower()
        mime, _ = mimetypes.guess_type(path.name)
        if not mime:
            mime = "application/pdf" if ext == ".pdf" else "application/octet-stream"
        is_image = ext in IMAGE_EXTS
        is_pdf = ext == ".pdf"
        return {
            "rel_path": rel,
            "name": path.name,
            "folder": path.parent.relative_to(root).as_posix() if path.parent != root else "",
            "size": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
            "mtime": stat.st_mtime,
            "extension": ext,
            "mime_type": mime,
            "is_image": is_image,
            "is_pdf": is_pdf,
            "previewable": is_image or is_pdf or ext in {".txt", ".csv", ".json"},
            "has_thumbnail": is_image or (is_pdf and shutil.which("pdftoppm") is not None),
        }

    def list_scans(
        self,
        *,
        search: str | None = None,
        sort: str = "newest",
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        self.ensure_dirs()
        root = self.scans_dir.resolve()
        items: list[dict[str, Any]] = []
        q = (search or "").strip().lower()

        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if path.name in IGNORED_FILES or path.name.startswith("."):
                continue
            try:
                entry = self._file_entry(path, root)
            except OSError:
                continue
            if q and q not in entry["rel_path"].lower():
                continue
            items.append(entry)

        if sort == "oldest":
            items.sort(key=lambda x: x["mtime"])
        elif sort == "name":
            items.sort(key=lambda x: x["name"].lower())
        elif sort == "size":
            items.sort(key=lambda x: x["size"], reverse=True)
        else:  # newest
            items.sort(key=lambda x: x["mtime"], reverse=True)

        return items

    def get_latest_scan(self) -> dict[str, Any] | None:
        scans = self.list_scans(sort="newest")
        return scans[0] if scans else None

    def detect_new_scans(self) -> list[dict[str, Any]]:
        """Return files that appeared in scans_dir since the previous check."""
        current_items = self.list_scans(sort="newest")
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

    def get_file(self, rel_path: str) -> tuple[Path, dict[str, Any]]:
        fpath = self.resolve_safe_path(rel_path)
        if not fpath.exists() or not fpath.is_file():
            raise FileNotFoundError(f"Scan not found: {rel_path}")
        return fpath, self._file_entry(fpath, self.scans_dir.resolve())

    def delete_file(self, rel_path: str) -> dict[str, Any]:
        fpath, entry = self.get_file(rel_path)
        fpath.unlink()
        self._known_files.discard(entry["rel_path"])
        return entry

    def rename_file(self, rel_path: str, new_name: str) -> dict[str, Any]:
        fpath, _ = self.get_file(rel_path)
        clean_name = Path(new_name.strip()).name
        if not clean_name or clean_name in {".", ".."}:
            raise ValueError("Invalid target filename")
        target = fpath.parent / clean_name
        # Keep original extension if user omitted it
        if not target.suffix and fpath.suffix:
            target = target.with_suffix(fpath.suffix)
        target_resolved = target.resolve()
        target_resolved.relative_to(self.scans_dir.resolve())
        if target_resolved.exists() and target_resolved != fpath:
            raise FileExistsError(f"A scan named '{target_resolved.name}' already exists")
        fpath.rename(target_resolved)
        self._known_files.discard(rel_path)
        new_entry = self._file_entry(target_resolved, self.scans_dir.resolve())
        self._known_files.add(new_entry["rel_path"])
        return new_entry

    def save_uploaded_scan(self, filename: str, content: bytes) -> dict[str, Any]:
        self.ensure_dirs()
        safe_name = Path(filename).name.strip() or "scan.pdf"
        target = self.scans_dir / safe_name
        if target.exists():
            stem, suf = target.stem, target.suffix
            for i in range(1, 1000):
                alt = self.scans_dir / f"{stem}_{i}{suf}"
                if not alt.exists():
                    target = alt
                    break
        target.write_bytes(content)
        entry = self._file_entry(target.resolve(), self.scans_dir.resolve())
        self._known_files.add(entry["rel_path"])
        return entry

    def build_zip(self, rel_paths: list[str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rp in rel_paths:
                fpath, entry = self.get_file(rp)
                zf.write(fpath, arcname=entry["rel_path"])
        return buf.getvalue()

    def get_or_create_thumbnail(self, rel_path: str, size: int = 360) -> Path | None:
        fpath, entry = self.get_file(rel_path)
        self.ensure_dirs()
        stat = fpath.stat()
        key = hashlib.sha256(f"{entry['rel_path']}:{stat.st_mtime_ns}:{stat.st_size}:{size}".encode()).hexdigest()[:24]
        thumb_path = self.thumbnails_dir / f"{key}.jpg"
        if thumb_path.exists():
            return thumb_path

        if entry["is_image"]:
            try:
                img = Image.open(fpath)
                img = ImageOps.exif_transpose(img).convert("RGB")
                img.thumbnail((size, size), Image.Resampling.LANCZOS)
                img.save(thumb_path, format="JPEG", quality=82)
                return thumb_path
            except Exception as exc:
                logger.debug("Image thumbnail generation failed for %s: %s", rel_path, exc)
                return None

        if entry["is_pdf"] and shutil.which("pdftoppm"):
            try:
                prefix = self.thumbnails_dir / f"tmp_{key}"
                proc = subprocess.run(
                    ["pdftoppm", "-jpeg", "-f", "1", "-l", "1", "-scale-to", str(size), str(fpath), str(prefix)],
                    capture_output=True,
                    timeout=10,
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
                logger.debug("PDF thumbnail generation failed for %s: %s", rel_path, exc)
                return None

        return None
