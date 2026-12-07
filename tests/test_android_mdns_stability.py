"""Tests for Android Default Print Service stability: Avahi isolation, CUPS UUID sync, persistence & auto-heal."""

from __future__ import annotations

import asyncio
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "paper_printer_manager"))

from app.config import AppConfig, is_virtual_interface
from app.cups_manager import (
    CupsPrintManager,
    normalize_uuid_bare,
    patch_cups_printers_conf_uuids,
    persist_cups_state,
    restore_cups_state,
)
from app.database import Database
from app.mdns_manager import (
    AVAHI_HOSTNAME,
    cleanup_stale_avahi_services,
    render_avahi_daemon_conf,
    render_avahi_service_xml,
    write_avahi_service_file,
)


def test_virtual_interface_filtering() -> None:
    assert is_virtual_interface("lo") is True
    assert is_virtual_interface("hassio") is True
    assert is_virtual_interface("docker0") is True
    assert is_virtual_interface("veth4a8f12c") is True
    assert is_virtual_interface("br-99a01b2c") is True
    assert is_virtual_interface("tailscale0") is True
    assert is_virtual_interface("wg0") is True
    assert is_virtual_interface("eth0") is False
    assert is_virtual_interface("end0") is False
    assert is_virtual_interface("enp2s0") is False
    assert is_virtual_interface("wlan0") is False


def test_avahi_daemon_conf_uses_unique_hostname_and_lan_whitelist() -> None:
    conf = render_avahi_daemon_conf(["eth0", "wlan0"])
    assert f"host-name={AVAHI_HOSTNAME}" in conf
    assert "allow-interfaces=eth0,wlan0" in conf
    assert "deny-interfaces=" not in conf
    assert "cache-entries-max=0" in conf
    assert "publish-domain=no" in conf
    assert "enable-reflector=no" in conf
    assert "use-ipv6=no" in conf

    fallback = render_avahi_daemon_conf([])
    assert "allow-interfaces=" not in fallback
    assert "deny-interfaces=lo,hassio,docker0,tailscale0" in fallback


def test_avahi_xml_uses_ipv4_protocol_and_idempotent_writes(tmp_path: Path) -> None:
    cfg = AppConfig(
        printer_host="192.168.100.35",
        printer_name="Brother DCP-L2550DN (Manager)",
        queue_name="paper_printer",
        cups_port=631,
        web_port=8099,
    )
    xml_str = render_avahi_service_xml(cfg, lan_ip="192.168.100.18", printer_uuid="urn:uuid:11111111-2222-3333-4444-555555555555")
    root = ET.fromstring(xml_str)
    service = root.find("service")
    assert service is not None
    assert service.attrib.get("protocol") == "ipv4"
    txt = {el.text.split("=", 1)[0]: el.text.split("=", 1)[1] for el in service.findall("txt-record") if el.text}
    assert txt["UUID"] == "11111111-2222-3333-4444-555555555555"

    # Idempotent write + stale service cleanup
    services_dir = tmp_path / "services"
    services_dir.mkdir()
    (services_dir / "paper-printer-manager.service").write_text("legacy", encoding="utf-8")
    (services_dir / "ppm_deleted_queue.service").write_text("orphan", encoding="utf-8")

    target = services_dir / "ppm_paper_printer.service"
    written1 = write_avahi_service_file(cfg, path=target)
    assert written1 == target
    mtime1 = target.stat().st_mtime_ns
    written2 = write_avahi_service_file(cfg, path=target)
    assert written2 == target
    assert target.stat().st_mtime_ns == mtime1

    removed = cleanup_stale_avahi_services(["paper_printer"], services_dir=services_dir)
    assert set(removed) == {"paper-printer-manager.service", "ppm_deleted_queue.service"}
    assert target.exists()


def test_cups_printers_conf_uuid_patching_and_persistence(tmp_path: Path) -> None:
    etc_cups = tmp_path / "etc_cups"
    ppd_dir = etc_cups / "ppd"
    ppd_dir.mkdir(parents=True)
    printers_conf = etc_cups / "printers.conf"
    printers_conf.write_text(
        "# Printer configuration file for CUPS v2.4.2\n"
        "<DefaultPrinter paper_printer>\n"
        "PrinterId 1\n"
        "UUID urn:uuid:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n"
        "Info Brother DCP-L2550DN (Manager)\n"
        "DeviceURI ipp://192.168.100.35:631/ipp/print\n"
        "</DefaultPrinter>\n"
        "<Printer color_office>\n"
        "PrinterId 2\n"
        "Info HP Color\n"
        "DeviceURI ipp://192.168.100.40:631/ipp/print\n"
        "</Printer>\n",
        encoding="utf-8",
    )
    (ppd_dir / "paper_printer.ppd").write_text("*PPD-Adobe: \"4.3\"\n", encoding="utf-8")

    u1 = "12345678-1111-5222-8333-444444444444"
    u2 = "87654321-1111-5222-8333-999999999999"

    # First patch updates paper_printer UUID and inserts missing color_office UUID
    changed = patch_cups_printers_conf_uuids(printers_conf, {"paper_printer": u1, "color_office": u2})
    assert changed is True
    text = printers_conf.read_text(encoding="utf-8")
    assert f"UUID urn:uuid:{u1}" in text
    assert f"UUID urn:uuid:{u2}" in text
    assert "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" not in text

    # Second patch is a no-op (idempotent)
    assert patch_cups_printers_conf_uuids(printers_conf, {"paper_printer": u1, "color_office": u2}) is False
    assert normalize_uuid_bare(f"urn:uuid:{u1.upper()}") == u1

    # Persist to /data/cups and restore into fresh /etc/cups
    persist_dir = tmp_path / "data_cups"
    assert persist_cups_state(persist_dir, etc_cups_dir=etc_cups) is True
    assert (persist_dir / "printers.conf").exists()
    assert (persist_dir / "ppd" / "paper_printer.ppd").exists()

    fresh_etc = tmp_path / "fresh_etc_cups"
    assert restore_cups_state(persist_dir, etc_cups_dir=fresh_etc) is True
    assert (fresh_etc / "printers.conf").read_text(encoding="utf-8") == text
    assert (fresh_etc / "ppd" / "paper_printer.ppd").exists()


def test_cups_queue_auto_heal_recovers_stopped_queue_and_respects_pause(tmp_path: Path) -> None:
    cfg = AppConfig(
        printer_host="192.168.100.35",
        printer_name="Brother DCP-L2550DN (Manager)",
        queue_name="paper_printer",
        data_dir=tmp_path / "data",
        scans_dir=tmp_path / "scans",
    )
    cfg.ensure_directories()

    async def run() -> None:
        db = Database(cfg.db_path)
        await db.connect()
        try:
            mgr = CupsPrintManager(cfg, db)
            mgr.cups_available = True
            mgr._check_cups_running = AsyncMock(return_value=True)
            ran_cmds: list[list[str]] = []

            async def fake_run(cmd: list[str], timeout: float = 15.0):
                ran_cmds.append(cmd)
                return 0, "", ""

            mgr._run_cmd = fake_run  # type: ignore[method-assign]

            # Case 1: Queue accidentally stopped while NOT paused -> auto-heals via cupsaccept + cupsenable
            mgr.queue_paused = False
            mgr.query_cups_queue_attributes = AsyncMock(  # type: ignore[method-assign]
                side_effect=[
                    {
                        "printer-uuid": f"urn:uuid:{cfg.printer_uuid}",
                        "printer-state": 5,  # stopped
                        "printer-is-accepting-jobs": False,
                    },
                    {
                        "printer-uuid": f"urn:uuid:{cfg.printer_uuid}",
                        "printer-state": 3,  # idle
                        "printer-is-accepting-jobs": True,
                    },
                ]
            )
            res = await mgr.ensure_queue_healthy()
            assert res["healed"] is True
            assert res["state"] == "idle"
            assert mgr.uuid_synced is True
            assert ["cupsaccept", "paper_printer"] in ran_cmds
            assert ["cupsenable", "paper_printer"] in ran_cmds

            # Case 2: User intentionally paused queue -> watchdog must NOT re-enable it
            ran_cmds.clear()
            mgr.queue_paused = True
            mgr.query_cups_queue_attributes = AsyncMock(  # type: ignore[method-assign]
                return_value={
                    "printer-uuid": f"urn:uuid:{cfg.printer_uuid}",
                    "printer-state": 5,
                    "printer-is-accepting-jobs": True,
                }
            )
            res2 = await mgr.ensure_queue_healthy()
            assert res2["healed"] is False
            assert ran_cmds == []
        finally:
            await db.close()

    asyncio.run(run())
