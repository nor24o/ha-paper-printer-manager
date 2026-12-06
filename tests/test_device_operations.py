"""Tests for on-device hardware operation detection (physical Copy, Direct Print, Scan, LCD, no double-counting)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "paper_printer_manager"))

from app.config import AppConfig
from app.cups_manager import infer_device_operation
from app.main import create_app
from app.snmp_client import parse_brother_counters_tlv


def test_brother_counters_tlv_and_operation_inference() -> None:
    raw = (
        b"\x00\x01\x04" + (1540).to_bytes(4, "big")
        + b"\x01\x01\x04" + (1540).to_bytes(4, "big")
        + b"\x06\x01\x04" + (420).to_bytes(4, "big")
    )
    parsed = parse_brother_counters_tlv(raw)
    assert parsed == {"total_pages": 1540, "bw_pages": 1540, "duplex_pages": 420}

    assert infer_device_operation(online=True, state="idle", lcd_display="Copying 01", reasons=[]) == "copying"
    assert infer_device_operation(online=True, state="idle", lcd_display="Scan to FTP", reasons=[]) == "scanning"
    assert infer_device_operation(online=True, state="idle", lcd_display="Ready", reasons=[], scanner_processing=True) == "scanning"
    assert infer_device_operation(online=True, state="stopped", lcd_display="Cover Open", reasons=["cover-open"]) == "attention_required"
    assert infer_device_operation(online=True, state="idle", lcd_display="Deep Sleep", reasons=[]) == "sleep"
    assert infer_device_operation(online=False, state="offline", lcd_display="", reasons=[]) == "offline"


def test_on_device_copy_direct_print_scan_and_no_double_counting(tmp_path: Path) -> None:
    cfg = AppConfig(
        printer_host="192.168.1.50",
        printer_name="Brother DCP-L2550DN (Manager)",
        queue_name="brother_dcp_l2550dn",
        data_dir=tmp_path / "data",
        scans_dir=tmp_path / "scans",
        ftp_enabled=False,
        enable_mdns=False,
        snmp_enabled=True,
        escl_enabled=False,
    )
    app = create_app(cfg, start_background=False)

    with TestClient(app) as client:
        ctx = app.state.ctx
        mp = ctx.fleet.resolve(None)
        mp.cups.cups_available = False
        mp.cups.ipp.print_document_direct = AsyncMock(return_value={"job_id": 99, "job_state": "pending"})

        scan_refresh_called = 0
        orig_on_scan = mp.cups.on_device_scan

        async def _spy_scan() -> None:
            nonlocal scan_refresh_called
            scan_refresh_called += 1
            if orig_on_scan:
                await orig_on_scan()

        mp.cups.on_device_scan = _spy_scan

        snmp_state = {
            "snmp_ok": True,
            "sys_descr": "Brother DCP-L2550DN",
            "device_descr": "Brother DCP-L2550DN",
            "lifetime_pages": 1000,
            "duplex_pages": 200,
            "device_scans_total": 50,
            "lcd_display": "Ready",
            "toner_level": 72.0,
            "drum_level": 88.0,
            "supplies": [],
        }
        ipp_state = {
            "online": True,
            "state": "idle",
            "state_reasons": [],
            "state_message": "",
            "make_and_model": "Brother DCP-L2550DN",
            "accepting_jobs": True,
            "queued_job_count": 0,
            "supports_color": False,
            "supports_duplex": True,
            "markers": [],
            "toner_level": 72,
            "drum_level": 88,
        }

        mp.cups.ipp.get_printer_status = AsyncMock(side_effect=lambda *a, **k: dict(ipp_state))
        mp.cups.ipp.get_jobs = AsyncMock(return_value=[])

        with patch("app.cups_manager.poll_printer_snmp", new=AsyncMock(side_effect=lambda *a, **k: dict(snmp_state))):
            # 1. Baseline poll -> no false jobs
            assert client.post("/api/refresh").status_code == 200
            assert client.get("/api/jobs").json()["total"] == 0

            # 2. Managed print job (2 copies x 1 page = 2 pages) -> hardware jumps 1000 -> 1002 -> NO duplicate!
            r_managed = client.post("/api/print/text", json={"title": "Managed Note", "text": "Hi", "copies": 2})
            assert r_managed.status_code == 200
            snmp_state["lifetime_pages"] = 1002
            assert client.post("/api/refresh").status_code == 200
            assert client.get("/api/jobs").json()["total"] == 1

            # 3. Physical Copy on device keypad (3 pages): LCD shows "Copying" then counter jumps 1002 -> 1005
            snmp_state["lcd_display"] = "Copying 01"
            assert client.post("/api/refresh").status_code == 200
            assert mp.cups.wants_fast_poll is True
            assert client.get("/api/ha/state").json()["current_operation"] == "copying"

            snmp_state["lcd_display"] = "Ready"
            snmp_state["lifetime_pages"] = 1005
            assert client.post("/api/refresh").status_code == 200

            jobs = client.get("/api/jobs").json()["jobs"]
            assert len(jobs) == 2
            assert jobs[0]["source"] == "device_copy"
            assert jobs[0]["pages"] == 3
            assert "On-Device Copy (3 pages)" in jobs[0]["title"]

            # 4. Direct LAN/USB Print bypassing CUPS (2 pages) with IPP peek catching job title
            ipp_state["state"] = "printing"
            ipp_state["queued_job_count"] = 1
            mp.cups.ipp.get_jobs = AsyncMock(
                return_value=[{"job-name": "Direct Invoice.pdf", "job-originating-user-name": "alex"}]
            )
            assert client.post("/api/refresh").status_code == 200

            ipp_state["state"] = "idle"
            ipp_state["queued_job_count"] = 0
            mp.cups.ipp.get_jobs = AsyncMock(return_value=[])
            snmp_state["lifetime_pages"] = 1007
            assert client.post("/api/refresh").status_code == 200

            jobs = client.get("/api/jobs").json()["jobs"]
            assert len(jobs) == 3
            assert jobs[0]["source"] == "device_direct"
            assert jobs[0]["title"] == "Direct Invoice.pdf (Direct)"
            assert jobs[0]["origin_user"] == "alex"
            assert jobs[0]["pages"] == 2

            # 5. On-device physical scan (scan counter 50 -> 52) triggers immediate scans storage refresh!
            snmp_state["device_scans_total"] = 52
            assert client.post("/api/refresh").status_code == 200
            assert scan_refresh_called == 1

            ha_state = client.get("/api/ha/state").json()
            assert ha_state["device_scans_total"] == 52
            assert "On-Device Scan (2 scans)" in ha_state["last_device_operation"]
            assert ha_state["pages_today"] == 7  # 2 managed + 3 copy + 2 direct
