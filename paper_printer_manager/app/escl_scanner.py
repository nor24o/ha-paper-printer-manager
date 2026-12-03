"""Brother DCP-L2550DN eSCL (AirScan) network scanning client."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
from PIL import Image

from .config import AppConfig

logger = logging.getLogger(__name__)

# Standard eSCL A4 dimensions in 1/300th inch units (210mm x 297mm -> 2480 x 3508)
REGION_SIZES = {
    "a4": (2480, 3508),
    "letter": (2550, 3300),
    "legal": (2550, 4200),
    "a5": (1748, 2480),
}

COLOR_MODES = {
    "color": "RGB24",
    "rgb24": "RGB24",
    "grayscale": "Grayscale8",
    "grayscale8": "Grayscale8",
    "bw": "BlackAndWhite1",
    "mono": "BlackAndWhite1",
    "blackandwhite1": "BlackAndWhite1",
}

INPUT_SOURCES = {
    "platen": "Platen",
    "flatbed": "Platen",
    "glass": "Platen",
    "feeder": "Feeder",
    "adf": "Feeder",
}


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _find_text(root: ET.Element, local_name: str) -> str | None:
    for elem in root.iter():
        if _strip_ns(elem.tag) == local_name and elem.text:
            return elem.text.strip()
    return None


def _find_all_texts(root: ET.Element, local_name: str) -> list[str]:
    vals: list[str] = []
    for elem in root.iter():
        if _strip_ns(elem.tag) == local_name and elem.text:
            txt = elem.text.strip()
            if txt and txt not in vals:
                vals.append(txt)
    return vals


def build_escl_scan_settings_xml(
    *,
    source: str = "Platen",
    dpi: int = 300,
    color_mode: str = "RGB24",
    document_format: str = "application/pdf",
    paper_size: str = "a4",
) -> str:
    """Build standard Mopria / AirScan eSCL ScanSettings XML payload."""
    norm_src = INPUT_SOURCES.get(source.strip().lower(), "Platen")
    norm_color = COLOR_MODES.get(color_mode.strip().lower(), "RGB24")
    norm_dpi = dpi if dpi in (100, 150, 200, 300, 600) else 300
    w, h = REGION_SIZES.get(paper_size.strip().lower(), REGION_SIZES["a4"])
    doc_fmt = "image/jpeg" if "jpeg" in document_format.lower() or "jpg" in document_format.lower() else "application/pdf"

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<scan:ScanSettings xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
                   xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
  <pwg:Version>2.63</pwg:Version>
  <pwg:ScanRegions>
    <pwg:ScanRegion>
      <pwg:ContentRegionUnits>escl:ThreeHundredthsOfInches</pwg:ContentRegionUnits>
      <pwg:XOffset>0</pwg:XOffset>
      <pwg:YOffset>0</pwg:YOffset>
      <pwg:Width>{w}</pwg:Width>
      <pwg:Height>{h}</pwg:Height>
    </pwg:ScanRegion>
  </pwg:ScanRegions>
  <scan:InputSource>{norm_src}</scan:InputSource>
  <scan:ColorMode>{norm_color}</scan:ColorMode>
  <scan:XResolution>{norm_dpi}</scan:XResolution>
  <scan:YResolution>{norm_dpi}</scan:YResolution>
  <pwg:DocumentFormat>{doc_fmt}</pwg:DocumentFormat>
</scan:ScanSettings>
"""


def parse_escl_status_xml(xml_text: str) -> dict[str, Any]:
    root = ET.fromstring(xml_text)
    state = _find_text(root, "State") or "Unknown"
    adf_state = _find_text(root, "AdfState") or "Unknown"
    return {
        "online": True,
        "state": state,
        "adf_state": adf_state,
        "adf_loaded": "loaded" in adf_state.lower(),
    }


def parse_escl_capabilities_xml(xml_text: str) -> dict[str, Any]:
    root = ET.fromstring(xml_text)
    has_platen = any(_strip_ns(e.tag) == "Platen" for e in root.iter())
    has_adf = any(_strip_ns(e.tag) == "Adf" for e in root.iter())
    resolutions = sorted({int(x) for x in _find_all_texts(root, "XResolution") if x.isdigit()})
    formats = _find_all_texts(root, "DocumentFormat")
    color_modes = _find_all_texts(root, "ColorMode")
    return {
        "make_and_model": _find_text(root, "MakeAndModel") or "Network Scanner",
        "sources": [s for s, present in (("Platen", has_platen), ("Feeder", has_adf)) if present]
        or ["Platen", "Feeder"],
        "resolutions": resolutions or [150, 200, 300, 600],
        "formats": formats or ["application/pdf", "image/jpeg"],
        "color_modes": color_modes or ["RGB24", "Grayscale8", "BlackAndWhite1"],
    }


class EsclScannerClient:
    """Async AirScan/eSCL client for triggering scans on any Mopria/AirScan network multifunction printer."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg

    async def get_status(self) -> dict[str, Any]:
        if not self.cfg.escl_enabled:
            return {"online": False, "enabled": False, "state": "Disabled", "adf_state": "Unknown", "adf_loaded": False}
        url = f"{self.cfg.escl_base_url}/ScannerStatus"
        try:
            async with httpx.AsyncClient(timeout=5.0, verify=False) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                data = parse_escl_status_xml(resp.text)
                data["enabled"] = True
                return data
        except Exception as exc:
            logger.debug("eSCL status query failed (%s): %s", url, exc)
            return {
                "online": False,
                "enabled": True,
                "state": "Offline",
                "adf_state": "Unknown",
                "adf_loaded": False,
                "error": str(exc),
            }

    async def get_capabilities(self) -> dict[str, Any]:
        default_caps = {
            "make_and_model": "Network Scanner",
            "sources": ["Platen", "Feeder"],
            "resolutions": [150, 200, 300, 600],
            "formats": ["application/pdf", "image/jpeg"],
            "color_modes": ["RGB24", "Grayscale8", "BlackAndWhite1"],
        }
        if not self.cfg.escl_enabled:
            return default_caps
        url = f"{self.cfg.escl_base_url}/ScannerCapabilities"
        try:
            async with httpx.AsyncClient(timeout=6.0, verify=False) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                return parse_escl_capabilities_xml(resp.text)
        except Exception as exc:
            logger.debug("eSCL capabilities fallback (%s): %s", url, exc)
            return default_caps

    async def scan_to_directory(
        self,
        output_dir: Path,
        *,
        source: str = "Platen",
        dpi: int = 300,
        color_mode: str = "RGB24",
        document_format: str = "application/pdf",
        paper_size: str = "a4",
        prefix: str = "scan",
    ) -> dict[str, Any]:
        """Trigger a scan via eSCL and save the resulting document(s) into output_dir."""
        if not self.cfg.escl_enabled:
            raise RuntimeError("eSCL scanning is disabled in configuration")

        norm_src = INPUT_SOURCES.get(source.strip().lower(), "Platen")
        want_pdf = "pdf" in document_format.lower()
        safe_prefix = re.sub(r"[^a-zA-Z0-9_-]+", "_", (prefix or "scan").strip())[:40] or "scan"
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        settings_xml = build_escl_scan_settings_xml(
            source=norm_src,
            dpi=dpi,
            color_mode=color_mode,
            document_format=document_format,
            paper_size=paper_size,
        )

        jobs_url = f"{self.cfg.escl_base_url}/ScanJobs"
        saved_files: list[Path] = []
        raw_pages: list[tuple[bytes, str]] = []

        async with httpx.AsyncClient(timeout=120.0, verify=False) as client:
            create_resp = await client.post(
                jobs_url,
                content=settings_xml.encode("utf-8"),
                headers={"Content-Type": "text/xml; charset=utf-8"},
            )
            if create_resp.status_code not in (200, 201):
                raise RuntimeError(
                    f"Scanner rejected scan job (HTTP {create_resp.status_code}): {create_resp.text[:200]}"
                )

            location = create_resp.headers.get("Location")
            if not location:
                raise RuntimeError("Scanner did not return a ScanJob Location header")

            job_url = urljoin(f"{self.cfg.escl_base_url}/", location).rstrip("/")
            next_doc_url = f"{job_url}/NextDocument"

            try:
                max_pages = 50 if norm_src == "Feeder" else 1
                for _ in range(max_pages):
                    doc_resp = await client.get(next_doc_url)
                    if doc_resp.status_code == 404:
                        break
                    if doc_resp.status_code == 503:
                        # Retry briefly if scanner is warming up
                        doc_resp = await client.get(next_doc_url)
                    if doc_resp.status_code != 200:
                        if raw_pages:
                            break
                        raise RuntimeError(f"Failed fetching scanned document (HTTP {doc_resp.status_code})")
                    ctype = doc_resp.headers.get("Content-Type", document_format).split(";")[0].strip().lower()
                    raw_pages.append((doc_resp.content, ctype))
                    if norm_src == "Platen":
                        break
            finally:
                try:
                    await client.delete(job_url)
                except Exception:
                    pass

        if not raw_pages:
            raise RuntimeError(
                "Scanner returned no pages (check that paper is loaded in the ADF/flatbed)."
            )

        output_dir.mkdir(parents=True, exist_ok=True)

        # If multiple JPEG pages came from ADF while user requested PDF, combine cleanly into 1 PDF
        if want_pdf and len(raw_pages) > 1 and all("jpeg" in ct or "png" in ct for _, ct in raw_pages):
            images = [Image.open(io.BytesIO(data)).convert("RGB") for data, _ in raw_pages]
            target = self._unique_path(output_dir, f"{safe_prefix}_{timestamp}.pdf")
            images[0].save(target, format="PDF", save_all=True, append_images=images[1:], resolution=float(dpi))
            saved_files.append(target)
        elif len(raw_pages) == 1:
            data, ctype = raw_pages[0]
            ext = ".pdf" if (data.startswith(b"%PDF-") or "pdf" in ctype) else ".jpg"
            target = self._unique_path(output_dir, f"{safe_prefix}_{timestamp}{ext}")
            target.write_bytes(data)
            saved_files.append(target)
        else:
            for idx, (data, ctype) in enumerate(raw_pages, start=1):
                ext = ".pdf" if (data.startswith(b"%PDF-") or "pdf" in ctype) else ".jpg"
                target = self._unique_path(output_dir, f"{safe_prefix}_{timestamp}_p{idx:02d}{ext}")
                target.write_bytes(data)
                saved_files.append(target)

        return {
            "files": [f.relative_to(output_dir).as_posix() for f in saved_files],
            "primary_file": saved_files[0].relative_to(output_dir).as_posix(),
            "pages": len(raw_pages),
            "source": norm_src,
            "dpi": dpi,
        }

    async def scan_to_storage(
        self,
        storage: Any,
        *,
        source: str = "Platen",
        dpi: int = 300,
        color_mode: str = "RGB24",
        document_format: str = "application/pdf",
        paper_size: str = "a4",
        prefix: str = "scan",
    ) -> dict[str, Any]:
        """Trigger an eSCL scan and save directly into any scans backend (local folder or remote FTP)."""
        if hasattr(storage, "scans_dir") and storage.storage_info().get("mode") == "local":
            return await self.scan_to_directory(
                storage.scans_dir,
                source=source,
                dpi=dpi,
                color_mode=color_mode,
                document_format=document_format,
                paper_size=paper_size,
                prefix=prefix,
            )

        import tempfile

        with tempfile.TemporaryDirectory(prefix="ppm_escl_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            local_res = await self.scan_to_directory(
                tmp_path,
                source=source,
                dpi=dpi,
                color_mode=color_mode,
                document_format=document_format,
                paper_size=paper_size,
                prefix=prefix,
            )
            uploaded_paths: list[str] = []
            for rel in local_res["files"]:
                fpath = tmp_path / rel
                entry = await asyncio.to_thread(storage.save_bytes, fpath.name, fpath.read_bytes())
                uploaded_paths.append(entry["rel_path"])

        return {
            "files": uploaded_paths,
            "primary_file": uploaded_paths[0],
            "pages": local_res["pages"],
            "source": local_res["source"],
            "dpi": local_res["dpi"],
        }

    @staticmethod
    def _unique_path(directory: Path, filename: str) -> Path:
        candidate = directory / filename
        if not candidate.exists():
            return candidate
        stem = candidate.stem
        suffix = candidate.suffix
        for i in range(1, 1000):
            alt = directory / f"{stem}_{i}{suffix}"
            if not alt.exists():
                return alt
        return candidate
