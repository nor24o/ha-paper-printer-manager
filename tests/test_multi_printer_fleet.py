"""End-to-end tests for multi-printer fleet management, per-printer queues, cross-printer reprint & filtering."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "paper_printer_manager"))

from app.config import AppConfig
from app.main import create_app


def test_multi_printer_crud_printing_reprint_and_isolation(tmp_path: Path) -> None:
    cfg = AppConfig(
        printer_host="192.168.1.50",
        printer_name="Brother DCP-L2550DN (Manager)",
        queue_name="brother_dcp_l2550dn",
        data_dir=tmp_path / "data",
        scans_dir=tmp_path / "scans",
        ftp_enabled=False,
        enable_mdns=False,
        snmp_enabled=False,
        escl_enabled=False,
    )
    app = create_app(cfg, start_background=False)

    with TestClient(app) as client:
        ctx = app.state.ctx

        # 1. Primary printer seeded automatically
        r_init = client.get("/api/printers")
        assert r_init.status_code == 200
        assert r_init.json()["count"] == 1
        p1 = r_init.json()["printers"][0]
        assert p1["queue_name"] == "brother_dcp_l2550dn"
        assert p1["is_default"] is True

        # 2. Add a second color printer live via API
        r_add = client.post(
            "/api/printers",
            json={
                "name": "HP Color Office",
                "host": "192.168.1.60",
                "location": "Studio",
                "color_mode": "color",
                "duplex_mode": "duplex",
                "snmp_enabled": False,
                "escl_enabled": False,
            },
        )
        assert r_add.status_code == 200
        p2 = r_add.json()["printer"]
        assert p2["queue_name"] == "hp_color_office"
        assert p2["id"] != p1["id"]
        assert p2["uuid"] != p1["uuid"]

        # Mock direct IPP transport on both managed printers
        for mp in ctx.fleet.all_ordered():
            mp.cups.cups_available = False
            mp.cups.ipp.print_document_direct = AsyncMock(return_value={"job_id": 500 + mp.id, "job_state": "pending"})

        # 3. Print text to Printer 1 and Printer 2 separately
        j1 = client.post(
            "/api/print/text",
            json={"title": "Mono Memo", "text": "Hello Brother", "printer_id": p1["id"]},
        ).json()["job"]
        j2 = client.post(
            "/api/print/text",
            json={"title": "Color Flyer", "text": "Hello HP", "printer_id": p2["id"], "color_mode": "color"},
        ).json()["job"]

        assert j1["printer_id"] == p1["id"]
        assert j1["printer_name"] == "Brother DCP-L2550DN (Manager)"
        assert j2["printer_id"] == p2["id"]
        assert j2["printer_name"] == "HP Color Office"

        # Verify filtering by printer_id
        assert client.get(f"/api/jobs?printer_id={p1['id']}").json()["total"] == 1
        assert client.get(f"/api/jobs?printer_id={p2['id']}").json()["total"] == 1
        assert client.get("/api/jobs").json()["total"] == 2

        # 4. Cross-printer reprint: reprint Job 1 onto Printer 2!
        r_rep = client.post(
            f"/api/jobs/{j1['id']}/reprint",
            json={"printer_id": p2["id"], "copies": 2, "color_mode": "color"},
        )
        assert r_rep.status_code == 200
        j3 = r_rep.json()["job"]
        assert j3["printer_id"] == p2["id"]
        assert j3["printer_name"] == "HP Color Office"
        assert j3["copies"] == 2

        # 5. Independent per-printer pause control
        assert client.post(f"/api/queue/pause?printer_id={p2['id']}").json()["queue_paused"] is True
        st_p1 = client.get(f"/api/status?printer_id={p1['id']}").json()
        st_p2 = client.get(f"/api/status?printer_id={p2['id']}").json()
        assert st_p1["printer"]["queue_paused"] is False
        assert st_p2["printer"]["queue_paused"] is True

        # 6. Switch default printer & verify /api/ha/state
        assert client.post(f"/api/printers/{p2['id']}/default").status_code == 200
        ha = client.get("/api/ha/state").json()
        assert ha["printer_id"] == p2["id"]
        assert ha["printers_count"] == 2

        # 7. Edit Printer 2
        r_edit = client.put(f"/api/printers/{p2['id']}", json={"name": "HP Studio Color", "location": "Upstairs"})
        assert r_edit.status_code == 200
        assert r_edit.json()["printer"]["name"] == "HP Studio Color"

        # 8. Delete Printer 2 -> Printer 1 becomes default again, history preserved, last printer protected
        assert client.delete(f"/api/printers/{p2['id']}").status_code == 200
        remaining = client.get("/api/printers").json()["printers"]
        assert len(remaining) == 1
        assert remaining[0]["id"] == p1["id"]
        assert remaining[0]["is_default"] is True
        assert client.get("/api/jobs").json()["total"] == 3

        # Cannot remove the final remaining printer
        assert client.delete(f"/api/printers/{p1['id']}").status_code == 400
