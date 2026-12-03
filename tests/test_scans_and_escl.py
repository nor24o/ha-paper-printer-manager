"""Tests for ScansManager (path safety, thumbnails, ZIP, rename, watch) and eSCL scanner XML."""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "paper_printer_manager"))

from app.escl_scanner import (
    build_escl_scan_settings_xml,
    parse_escl_capabilities_xml,
    parse_escl_status_xml,
)
from app.scans_manager import ScansManager


def _make_sample_png() -> bytes:
    img = Image.new("RGB", (600, 400), color=(37, 99, 235))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_escl_xml_builders_and_parsers() -> None:
    settings = build_escl_scan_settings_xml(
        source="adf",
        dpi=300,
        color_mode="grayscale",
        document_format="application/pdf",
    )
    assert "<scan:InputSource>Feeder</scan:InputSource>" in settings
    assert "<scan:ColorMode>Grayscale8</scan:ColorMode>" in settings
    assert "<scan:XResolution>300</scan:XResolution>" in settings

    status = parse_escl_status_xml(
        """<?xml version="1.0" encoding="UTF-8"?>
        <scan:ScannerStatus xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
                            xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
          <pwg:State>Idle</pwg:State>
          <scan:AdfState>ScannerAdfLoaded</scan:AdfState>
        </scan:ScannerStatus>"""
    )
    assert status["online"] is True
    assert status["state"] == "Idle"
    assert status["adf_loaded"] is True

    caps = parse_escl_capabilities_xml(
        """<?xml version="1.0" encoding="UTF-8"?>
        <scan:ScannerCapabilities xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
                                  xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
          <pwg:MakeAndModel>Brother DCP-L2550DN</pwg:MakeAndModel>
          <scan:Platen><scan:PlatenInputCaps>
            <scan:SettingProfiles><scan:SettingProfile>
              <scan:ColorModes><scan:ColorMode>RGB24</scan:ColorMode></scan:ColorModes>
              <scan:DocumentFormats><pwg:DocumentFormat>application/pdf</pwg:DocumentFormat></scan:DocumentFormats>
              <scan:SupportedResolutions><scan:DiscreteResolutions>
                <scan:DiscreteResolution><scan:XResolution>300</scan:XResolution></scan:DiscreteResolution>
              </scan:DiscreteResolutions></scan:SupportedResolutions>
            </scan:SettingProfile></scan:SettingProfiles>
          </scan:PlatenInputCaps></scan:Platen>
          <scan:Adf/>
        </scan:ScannerCapabilities>"""
    )
    assert caps["make_and_model"] == "Brother DCP-L2550DN"
    assert "Platen" in caps["sources"]
    assert "Feeder" in caps["sources"]
    assert 300 in caps["resolutions"]


def test_scans_manager_operations_and_path_traversal_guard(tmp_path: Path) -> None:
    scans_dir = tmp_path / "scans"
    thumbs_dir = tmp_path / "thumbs"
    mgr = ScansManager(scans_dir, thumbs_dir)
    mgr.ensure_dirs()

    # Prime baseline
    assert mgr.detect_new_scans() == []

    # Drop a PNG and nested PDF
    png_file = scans_dir / "receipt.png"
    png_file.write_bytes(_make_sample_png())
    sub = scans_dir / "2026"
    sub.mkdir()
    pdf_file = sub / "contract.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF")

    new_items = mgr.detect_new_scans()
    assert len(new_items) == 2

    listed = mgr.list_scans(sort="name")
    assert [i["name"] for i in listed] == ["contract.pdf", "receipt.png"]

    # Thumbnail generation for PNG
    thumb = mgr.get_or_create_thumbnail("receipt.png")
    assert thumb is not None and thumb.exists()

    # Rename keeps extension when omitted
    renamed = mgr.rename_file("receipt.png", "grocery_receipt")
    assert renamed["name"] == "grocery_receipt.png"
    assert (scans_dir / "grocery_receipt.png").exists()

    # ZIP bundle
    zbytes = mgr.build_zip(["grocery_receipt.png", "2026/contract.pdf"])
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        assert sorted(zf.namelist()) == ["2026/contract.pdf", "grocery_receipt.png"]

    # Path traversal must be rejected
    with pytest.raises(PermissionError):
        mgr.resolve_safe_path("../../etc/passwd")

    # Delete
    mgr.delete_file("grocery_receipt.png")
    assert not (scans_dir / "grocery_receipt.png").exists()
