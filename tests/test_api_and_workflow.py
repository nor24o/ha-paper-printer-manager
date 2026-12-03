"""End-to-end FastAPI API, SQLite history, queue hold/approval, archival, and scans tests."""

from __future__ import annotations

import io
import sys
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "paper_printer_manager"))

from app.config import AppConfig
from app.main import create_app


def _sample_png() -> bytes:
    img = Image.new("RGB", (400, 300), color=(220, 38, 38))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def test_full_print_history_hold_reprint_and_scans_api(tmp_path: Path) -> None:
    cfg = AppConfig(
        printer_host="192.168.1.50",
        printer_name="Brother DCP-L2550DN (Test)",
        queue_name="brother_dcp_l2550dn",
        data_dir=tmp_path / "data",
        scans_dir=tmp_path / "scans",
        ftp_enabled=False,
        enable_mdns=False,
        snmp_enabled=False,
        escl_enabled=False,
        archive_enabled=True,
        archive_max_jobs=10,
        archive_max_mb=50,
    )
    app = create_app(cfg, start_background=False)

    with TestClient(app) as client:
        ctx = app.state.ctx
        # Force deterministic direct-IPP mock (no real Brother printer needed in unit test)
        ctx.cups.cups_available = False
        ctx.cups.ipp.print_document_direct = AsyncMock(return_value={"job_id": 77, "job_state": "pending"})

        # 1. Health & UI root
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json()["queue_name"] == "brother_dcp_l2550dn"
        assert client.get("/").status_code == 200
        assert client.get("/manifest.json").status_code == 200

        # 2. Upload & print PNG image -> converted to PDF, archived, logged
        r_print = client.post(
            "/api/print",
            files={"file": ("photo.png", _sample_png(), "image/png")},
            data={"title": "Test Photo", "copies": "2", "sides": "two-sided-long-edge"},
        )
        assert r_print.status_code == 200
        job1 = r_print.json()["job"]
        assert job1["title"] == "Test Photo"
        assert job1["copies"] == 2
        assert job1["sides"] == "two-sided-long-edge"
        assert job1["document_format"] == "application/pdf"
        assert job1["status"] == "completed"
        assert job1["archive_path"] is not None

        # Verify archived file is served as a valid PDF
        r_file = client.get(f"/api/jobs/{job1['id']}/file")
        assert r_file.status_code == 200
        assert r_file.content.startswith(b"%PDF-")

        # 3. Enable Hold-for-Approval mode and print text
        assert client.post("/api/queue/hold-mode", json={"enabled": True}).status_code == 200
        r_text = client.post(
            "/api/print/text",
            json={"title": "Shopping List", "text": "- Milk\n- Paper\n- Coffee", "copies": 1},
        )
        assert r_text.status_code == 200
        job2 = r_text.json()["job"]
        assert job2["status"] == "held"

        # Active queue should report 1 held job
        r_active = client.get("/api/jobs?active_only=true")
        assert r_active.status_code == 200
        assert len(r_active.json()["jobs"]) == 1

        # Approve & Release held job -> dispatches via mocked IPP
        r_rel = client.post(f"/api/jobs/{job2['id']}/release")
        assert r_rel.status_code == 200
        assert r_rel.json()["job"]["status"] == "completed"

        # 4. Reprint job 1 with 3 copies
        r_rep = client.post(f"/api/jobs/{job1['id']}/reprint", json={"copies": 3, "sides": "one-sided"})
        assert r_rep.status_code == 200
        job3 = r_rep.json()["job"]
        assert job3["source"] == "reprint"
        assert job3["copies"] == 3

        # 5. Pause & resume queue
        assert client.post("/api/queue/pause").json()["queue_paused"] is True
        assert client.post("/api/queue/resume").json()["queue_paused"] is False

        # 6. Exposed Scans Folder API (create file -> list -> view -> rename -> print -> delete)
        (cfg.scans_dir / "invoice_001.pdf").write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF")
        r_scans = client.get("/api/scans")
        assert r_scans.status_code == 200
        assert r_scans.json()["count"] == 1
        assert r_scans.json()["scans"][0]["name"] == "invoice_001.pdf"

        r_dl = client.get("/api/scans/file/invoice_001.pdf")
        assert r_dl.status_code == 200
        assert r_dl.content.startswith(b"%PDF-")

        # Print scan directly
        r_scan_print = client.post("/api/scans/print", json={"rel_path": "invoice_001.pdf", "copies": 1, "hold": False})
        assert r_scan_print.status_code == 200
        assert r_scan_print.json()["job"]["source"] == "scan_reprint"

        # Path traversal attempt must fail (403 or 404 from normalized URL)
        r_bad = client.get("/api/scans/file/%2e%2e/%2e%2e/secret.txt")
        assert r_bad.status_code in (403, 404)

        # 7. HA integration unified endpoint (/api/ha/state)
        r_ha = client.get("/api/ha/state")
        assert r_ha.status_code == 200
        ha_data = r_ha.json()
        assert ha_data["total_jobs"] == 4
        assert ha_data["scans_count"] == 1
        assert ha_data["latest_scan"]["name"] == "invoice_001.pdf"
        assert ha_data["last_job"]["source"] == "scan_reprint"

        # 8. Delete scan & delete job
        assert client.delete("/api/scans/file/invoice_001.pdf").status_code == 200
        assert client.get("/api/scans").json()["count"] == 0
        assert client.delete(f"/api/jobs/{job1['id']}").status_code == 200


def test_optional_api_token_and_ingress_bypass(tmp_path: Path) -> None:
    cfg = AppConfig(
        data_dir=tmp_path / "data",
        scans_dir=tmp_path / "scans",
        ftp_enabled=False,
        enable_mdns=False,
        api_token="super-secret-token",
    )
    app = create_app(cfg, start_background=False)
    with TestClient(app) as client:
        # Missing token -> 401
        assert client.get("/api/status").status_code == 401
        # Valid Bearer token -> 200
        assert client.get("/api/status", headers={"Authorization": "Bearer super-secret-token"}).status_code == 200
        # Trusted local Ingress header -> 200 (TestClient client host is testclient, so test X-API-Token too)
        assert client.get("/api/status", headers={"X-API-Token": "super-secret-token"}).status_code == 200


def test_cups_spool_archiver_gzip_and_archive_pruning(tmp_path: Path) -> None:
    import asyncio
    import gzip
    from app.cups_manager import CupsPrintManager
    from app.database import Database

    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    pdf_doc = b"%PDF-1.4\n1 0 obj<< /Type /Page >>endobj\n%%EOF"
    (spool_dir / "d00042-001").write_bytes(gzip.compress(pdf_doc))

    cfg = AppConfig(
        data_dir=tmp_path / "data",
        scans_dir=tmp_path / "scans",
        cups_spool_dir=spool_dir,
        archive_enabled=True,
        archive_max_jobs=1,
        archive_max_mb=50,
    )
    cfg.ensure_directories()

    async def run() -> None:
        db = Database(cfg.db_path)
        await db.connect()
        try:
            mgr = CupsPrintManager(cfg, db)
            rel, size, mime, pages = mgr._archive_cups_spool_file(42, "Android Doc")
            assert rel is not None and rel.endswith(".pdf")
            assert size == len(pdf_doc)
            assert mime == "application/pdf"
            assert pages == 1
            assert (cfg.archive_dir / rel).read_bytes() == pdf_doc

            # Create two archived jobs and verify pruning keeps newest 1
            f1 = cfg.archive_dir / "old.pdf"
            f2 = cfg.archive_dir / "new.pdf"
            f1.write_bytes(pdf_doc)
            f2.write_bytes(pdf_doc)
            j1 = await db.create_job(title="Old", source="android_ipp", archive_path="old.pdf")
            j2 = await db.create_job(title="New", source="tailscale_ipp", archive_path="new.pdf")
            removed = await db.prune_archives(cfg.archive_dir, max_jobs=1, max_mb=50)
            assert removed == 1
            assert not f1.exists()
            assert f2.exists()
            assert (await db.get_job(j1["id"]))["archive_path"] is None
            assert (await db.get_job(j2["id"]))["archive_path"] == "new.pdf"
        finally:
            await db.close()

    asyncio.run(run())
