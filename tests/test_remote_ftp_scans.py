"""Live pyftpdlib integration tests for RemoteFtpScansManager and FastAPI remote_ftp mode."""

from __future__ import annotations

import io
import sys
import threading
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pyftpdlib.authorizers import DummyAuthorizer
from pyftpdlib.handlers import FTPHandler
from pyftpdlib.servers import FTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "paper_printer_manager"))

from app.config import AppConfig
from app.main import create_app
from app.remote_ftp_scans import RemoteFtpScansManager, _parse_list_line


def _make_png() -> bytes:
    img = Image.new("RGB", (320, 200), color=(16, 185, 129))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


@pytest.fixture()
def live_ftp_server(tmp_path: Path):
    ftp_root = tmp_path / "ftp_server_root"
    scans_sub = ftp_root / "scans"
    nested = scans_sub / "2026"
    nested.mkdir(parents=True)

    (scans_sub / "photo_scan.png").write_bytes(_make_png())
    (nested / "tax_return.pdf").write_bytes(b"%PDF-1.4\n1 0 obj<< /Type /Page >>endobj\n%%EOF")

    authorizer = DummyAuthorizer()
    authorizer.add_user("nasuser", "naspass", str(ftp_root), perm="elradfmwMT")

    class QuietFTPHandler(FTPHandler):
        pass

    QuietFTPHandler.authorizer = authorizer
    server = FTPServer(("127.0.0.1", 0), QuietFTPHandler)
    port = server.socket.getsockname()[1]

    thread = threading.Thread(target=server.serve_forever, kwargs={"timeout": 0.2}, daemon=True)
    thread.start()
    try:
        yield {
            "host": "127.0.0.1",
            "port": port,
            "username": "nasuser",
            "password": "naspass",
            "dir": "/scans",
            "scans_fs": scans_sub,
        }
    finally:
        server.close_all()
        thread.join(timeout=3.0)


def test_ftp_list_line_parsers() -> None:
    unix = _parse_list_line("-rw-r--r-- 1 scanner users 45123 Dec  3 22:15 scan_001.pdf")
    assert unix is not None
    assert unix[0] == "scan_001.pdf" and unix[1] is False and unix[2] == 45123

    unix_dir = _parse_list_line("drwxr-xr-x 2 scanner users 4096 Dec  3 22:15 2026")
    assert unix_dir is not None and unix_dir[0] == "2026" and unix_dir[1] is True

    dos_file = _parse_list_line("12-03-26  10:22PM  98765  invoice.pdf")
    assert dos_file is not None and dos_file[0] == "invoice.pdf" and dos_file[1] is False and dos_file[2] == 98765

    dos_dir = _parse_list_line("12-03-26  10:22PM  <DIR>  Archive")
    assert dos_dir is not None and dos_dir[0] == "Archive" and dos_dir[1] is True


def test_remote_ftp_scans_end_to_end_via_fastapi(tmp_path: Path, live_ftp_server: dict) -> None:
    cfg = AppConfig(
        printer_host="192.168.1.50",
        data_dir=tmp_path / "data",
        scans_dir=tmp_path / "unused_local_scans",
        scans_storage_mode="remote_ftp",
        remote_ftp_host=live_ftp_server["host"],
        remote_ftp_port=live_ftp_server["port"],
        remote_ftp_username=live_ftp_server["username"],
        remote_ftp_password=live_ftp_server["password"],
        remote_ftp_dir=live_ftp_server["dir"],
        remote_ftp_tls=False,
        remote_ftp_passive=True,
        ftp_enabled=True,  # Should NOT start local FTP receiver when in remote_ftp mode
        enable_mdns=False,
        snmp_enabled=False,
        escl_enabled=False,
    )
    app = create_app(cfg, start_background=False)

    with TestClient(app) as client:
        ctx = app.state.ctx
        assert isinstance(ctx.scans, RemoteFtpScansManager)
        ctx.cups.cups_available = False
        ctx.cups.ipp.print_document_direct = AsyncMock(return_value={"job_id": 88, "job_state": "pending"})

        # 1. List scans stored on external FTP server (including nested subdir!)
        r_list = client.get("/api/scans?sort=name&refresh=true")
        assert r_list.status_code == 200
        body = r_list.json()
        assert body["count"] == 2
        assert body["storage"]["mode"] == "remote_ftp"
        assert body["storage"]["connected"] is True
        assert sorted(s["rel_path"] for s in body["scans"]) == ["2026/tax_return.pdf", "photo_scan.png"]

        # 2. Download / view PDF from external FTP server
        r_pdf = client.get("/api/scans/file/2026/tax_return.pdf")
        assert r_pdf.status_code == 200
        assert r_pdf.content.startswith(b"%PDF-")

        # 3. Thumbnail cached from remote FTP PNG
        r_thumb = client.get("/api/scans/thumb/photo_scan.png")
        assert r_thumb.status_code == 200
        assert r_thumb.headers["content-type"] == "image/jpeg"

        # 4. Print a scan pulled from the remote FTP server
        r_print = client.post("/api/scans/print", json={"rel_path": "2026/tax_return.pdf", "copies": 2})
        assert r_print.status_code == 200
        assert r_print.json()["job"]["source"] == "scan_reprint"
        assert r_print.json()["job"]["copies"] == 2

        # 5. Save a new scan directly onto the external FTP server (same path eSCL uses)
        saved = ctx.scans.save_bytes("airscan_new.pdf", b"%PDF-1.4\n%%EOF")
        assert saved["rel_path"] == "airscan_new.pdf"
        assert (live_ftp_server["scans_fs"] / "airscan_new.pdf").exists()

        # 6. Rename scan on external FTP server
        r_ren = client.post("/api/scans/rename", json={"rel_path": "airscan_new.pdf", "new_name": "renamed_doc"})
        assert r_ren.status_code == 200
        assert r_ren.json()["scan"]["rel_path"] == "renamed_doc.pdf"
        assert (live_ftp_server["scans_fs"] / "renamed_doc.pdf").exists()

        # 7. ZIP bundle from external FTP server
        r_zip = client.post("/api/scans/zip", json={"rel_paths": ["photo_scan.png", "2026/tax_return.pdf"]})
        assert r_zip.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
            assert sorted(zf.namelist()) == ["2026/tax_return.pdf", "photo_scan.png"]

        # 8. Delete scan on external FTP server
        r_del = client.delete("/api/scans/file/renamed_doc.pdf")
        assert r_del.status_code == 200
        assert not (live_ftp_server["scans_fs"] / "renamed_doc.pdf").exists()

        # 9. Path traversal & CRLF injection rejected
        with pytest.raises(PermissionError):
            ctx.scans._validate_rel_path("../outside.txt")
        with pytest.raises(PermissionError):
            ctx.scans._validate_rel_path("ok.pdf\r\nDELE evil.pdf")

        # 10. Status endpoint exposes external FTP details cleanly
        r_status = client.get("/api/status")
        assert r_status.status_code == 200
        st = r_status.json()
        assert st["connection"]["ftp"]["mode"] == "remote_ftp"
        assert st["connection"]["ftp"]["host"] == "127.0.0.1"
        assert st["connection"]["ftp"]["scans_dir"] == "/scans"
