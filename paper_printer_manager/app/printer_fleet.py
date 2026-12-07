"""Multi-printer fleet orchestrator: manages N CUPS queues, hardware pollers, scanners & mDNS ads."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine

from .config import AppConfig, detect_network_info
from .cups_manager import (
    CUPS_PRINTERS_CONF_PATH,
    CupsPrintManager,
    is_cups_daemon_running,
    patch_cups_printers_conf_uuids,
    persist_cups_state,
    start_cups_daemon,
    stop_cups_daemon,
)
from .database import Database
from .escl_scanner import EsclScannerClient
from .mdns_manager import (
    ZeroconfFallbackBroadcaster,
    cleanup_stale_avahi_services,
    reload_avahi_daemon,
    remove_avahi_service_file,
    write_avahi_service_file,
)

logger = logging.getLogger(__name__)


def slugify_queue_name(name: str, existing: set[str] | None = None) -> str:
    base = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip().lower()).strip("_-")
    if not base:
        base = "printer"
    base = base[:48]
    used = existing or set()
    if base not in used:
        return base
    for idx in range(2, 1000):
        cand = f"{base}_{idx}"
        if cand not in used:
            return cand
    return f"{base}_{len(used) + 1}"


def build_printer_config(base_cfg: AppConfig, record: dict[str, Any]) -> AppConfig:
    """Create a per-printer AppConfig view sharing global paths, ports, and archive settings."""
    return dataclasses.replace(
        base_cfg,
        printer_host=str(record["host"]),
        printer_uri=str(record.get("uri") or ""),
        printer_name=str(record["name"]),
        queue_name=str(record["queue_name"]),
        printer_location=str(record.get("location") or "Home Office"),
        printer_color_mode=str(record.get("color_mode") or "auto"),
        printer_duplex_mode=str(record.get("duplex_mode") or "auto"),
        snmp_enabled=bool(record.get("snmp_enabled", True)),
        snmp_community=str(record.get("snmp_community") or "public"),
        escl_enabled=bool(record.get("escl_enabled", True)),
        escl_scheme=str(record.get("escl_scheme") or "http"),
        escl_port=int(record.get("escl_port") or 80),
        hold_new_jobs_by_default=bool(record.get("hold_new_jobs", False)),
    )


@dataclass
class ManagedPrinter:
    record: dict[str, Any]
    cfg: AppConfig
    cups: CupsPrintManager
    escl: EsclScannerClient
    zeroconf: ZeroconfFallbackBroadcaster
    escl_status: dict[str, Any] = field(default_factory=dict)

    @property
    def id(self) -> int:
        return int(self.record["id"])

    @property
    def name(self) -> str:
        return str(self.record["name"])

    @property
    def queue_name(self) -> str:
        return str(self.record["queue_name"])

    def connection_urls(self, net: dict[str, Any] | None = None) -> dict[str, Any]:
        info = net or detect_network_info()
        lan_ip = info["lan_ip"]
        ts_ip = info["tailscale_ip"]
        q = self.queue_name
        cport = self.cfg.cups_port
        return {
            "lan_ipp_url": f"ipp://{lan_ip}:{cport}/printers/{q}",
            "lan_android_manual_path": f"{lan_ip}/printers/{q}" if cport == 631 else f"{lan_ip}:{cport}/printers/{q}",
            "tailscale_ipp_url": f"ipp://{ts_ip}:{cport}/printers/{q}" if ts_ip else None,
            "tailscale_android_manual_path": (
                (f"{ts_ip}/printers/{q}" if cport == 631 else f"{ts_ip}:{cport}/printers/{q}")
                if ts_ip
                else None
            ),
        }

    def serialize(self, net: dict[str, Any] | None = None, *, stats: dict[str, Any] | None = None) -> dict[str, Any]:
        urls = self.connection_urls(net)
        hw = dict(self.cups.hardware_status)
        if self.escl_status.get("online") and "AirScan" not in hw.get("protocols", []):
            hw["protocols"] = list(hw.get("protocols", [])) + ["AirScan"]
        return {
            **self.record,
            "uuid": self.cups.effective_mdns_uuid,
            "deterministic_uuid": self.cfg.printer_uuid,
            "effective_uri": self.cups.active_cups_uri,
            "status": hw,
            "scanner": self.escl_status,
            "stats": stats or {},
            **urls,
        }


class PrinterFleetManager:
    """Manages 1..N network printers concurrently (CUPS queues, mDNS ads, telemetry, scanners)."""

    def __init__(
        self,
        base_cfg: AppConfig,
        db: Database,
        event_callback: Callable[[str, dict[str, Any]], Coroutine[Any, Any, None]] | None = None,
        *,
        start_mdns: bool = True,
        on_device_scan: Callable[[], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        self.base_cfg = base_cfg
        self.db = db
        self.event_callback = event_callback
        self.start_mdns = start_mdns
        self.on_device_scan = on_device_scan
        self.printers: dict[int, ManagedPrinter] = {}

    async def initialize(self) -> None:
        """Seed initial printer from add-on config if DB is empty, then initialize all printers."""
        rows = await self.db.list_printers()
        if not rows:
            # Preserve legacy runtime pause/hold settings when upgrading from v1.0-v1.2
            legacy_paused = bool(await self.db.get_setting("queue_paused", False))
            legacy_hold = bool(await self.db.get_setting("hold_new_jobs", self.base_cfg.hold_new_jobs_by_default))
            seeded = await self.db.create_printer(
                name=self.base_cfg.printer_name,
                queue_name=self.base_cfg.queue_name,
                host=self.base_cfg.printer_host,
                uri=self.base_cfg.printer_uri,
                location=self.base_cfg.printer_location,
                color_mode=self.base_cfg.printer_color_mode,
                duplex_mode=self.base_cfg.printer_duplex_mode,
                snmp_enabled=self.base_cfg.snmp_enabled,
                snmp_community=self.base_cfg.snmp_community,
                escl_enabled=self.base_cfg.escl_enabled,
                escl_scheme=self.base_cfg.escl_scheme,
                escl_port=self.base_cfg.escl_port,
                queue_paused=legacy_paused,
                hold_new_jobs=legacy_hold,
                is_default=True,
            )
            # Backfill legacy print_jobs rows with the seeded primary printer
            await self.db.conn.execute(
                "UPDATE print_jobs SET printer_id = ?, printer_name = ? WHERE printer_id IS NULL",
                (seeded["id"], seeded["name"]),
            )
            await self.db.conn.commit()
            rows = [seeded]

        for row in rows:
            await self._mount_printer(row, start_zc=self.start_mdns)

        default_p = self.get_default()
        if default_p:
            await default_p.cups.set_cups_default()

        await self.sync_cups_uuids_and_persist(allow_cups_restart=True)
        await self.sync_avahi_services(reload_daemon=self.base_cfg.avahi_active)

    async def _mount_printer(self, record: dict[str, Any], *, start_zc: bool = True) -> ManagedPrinter:
        pcfg = build_printer_config(self.base_cfg, record)
        cups = CupsPrintManager(
            pcfg,
            self.db,
            event_callback=self.event_callback,
            printer_id=record["id"],
            on_device_scan=self.on_device_scan,
        )
        escl = EsclScannerClient(pcfg)
        zc = ZeroconfFallbackBroadcaster(pcfg)
        mp = ManagedPrinter(
            record=record,
            cfg=pcfg,
            cups=cups,
            escl=escl,
            zeroconf=zc,
            escl_status={
                "online": False,
                "enabled": pcfg.escl_enabled,
                "state": "Unknown",
                "adf_state": "Unknown",
                "adf_loaded": False,
            },
        )
        await cups.initialize()

        if pcfg.enable_mdns and not pcfg.avahi_active and start_zc:
            await zc.start(printer_uuid=cups.effective_mdns_uuid)

        self.printers[mp.id] = mp
        return mp

    async def sync_cups_uuids_and_persist(self, *, allow_cups_restart: bool = True) -> dict[str, Any]:
        """Keep CUPS printers.conf UUIDs strictly synced with deterministic printer UUIDs and persisted in /data/cups."""
        if not any(mp.cups.cups_available for mp in self.printers.values()):
            return {"synced": False, "restarted": False, "persisted": False}

        queue_uuids = {mp.queue_name: mp.cfg.printer_uuid for mp in self.printers.values()}
        mismatched = False
        for mp in self.printers.values():
            await mp.cups.refresh_cups_queue_metadata()
            if not mp.cups.uuid_synced:
                mismatched = True

        restarted = False
        if mismatched and allow_cups_restart and CUPS_PRINTERS_CONF_PATH.exists():
            logger.info(
                "Synchronizing CUPS printers.conf UUIDs with deterministic Mopria/AirPrint UUIDs for queues: %s",
                ", ".join(sorted(queue_uuids.keys())),
            )
            await stop_cups_daemon()
            patched = patch_cups_printers_conf_uuids(CUPS_PRINTERS_CONF_PATH, queue_uuids)
            started = await start_cups_daemon()
            restarted = True
            if not started:
                logger.warning("cupsd did not come back promptly after UUID patch")
            else:
                for mp in self.printers.values():
                    mp.cups.cups_available = True
                    await mp.cups.refresh_cups_queue_metadata()
                    # Re-apply expected enable/pause state after restart
                    if not mp.cups.queue_paused:
                        await mp.cups._run_cmd(["cupsaccept", mp.queue_name])
                        await mp.cups._run_cmd(["cupsenable", mp.queue_name])
            if patched:
                logger.info("Patched CUPS printers.conf UUIDs successfully")

        persisted = persist_cups_state(self.base_cfg.cups_persist_dir)
        return {"synced": all(mp.cups.uuid_synced for mp in self.printers.values()), "restarted": restarted, "persisted": persisted}

    async def sync_avahi_services(self, *, reload_daemon: bool = True) -> None:
        """Clean stale .service files, write current per-queue Avahi XMLs with matching UUIDs, and reload Avahi."""
        if not self.base_cfg.enable_mdns:
            return
        active_queues = [mp.queue_name for mp in self.printers.values()]
        cleanup_stale_avahi_services(active_queues)
        for mp in self.all_ordered():
            hw = mp.cups.hardware_status
            write_avahi_service_file(
                mp.cfg,
                make_and_model=hw.get("make_and_model"),
                supports_color=hw.get("supports_color"),
                supports_duplex=hw.get("supports_duplex"),
                printer_uuid=mp.cups.effective_mdns_uuid,
            )
        if reload_daemon and self.base_cfg.avahi_active:
            await reload_avahi_daemon()

    async def ensure_all_queues_healthy(self) -> list[dict[str, Any]]:
        """Auto-heal any accidentally stopped/disabled CUPS queue across the fleet."""
        results: list[dict[str, Any]] = []
        any_recreated = False
        for mp in list(self.printers.values()):
            res = await mp.cups.ensure_queue_healthy()
            if res.get("recreated"):
                any_recreated = True
            results.append({"printer_id": mp.id, "queue_name": mp.queue_name, **res})
        if any_recreated:
            await self.sync_cups_uuids_and_persist(allow_cups_restart=True)
            await self.sync_avahi_services(reload_daemon=self.base_cfg.avahi_active)
        return results

    async def activate_zeroconf_fallback(self) -> None:
        """Start Python zeroconf fallback broadcasters if avahi-daemon cannot run."""
        for mp in list(self.printers.values()):
            hw = mp.cups.hardware_status
            await mp.zeroconf.start(
                make_and_model=hw.get("make_and_model"),
                supports_color=hw.get("supports_color"),
                supports_duplex=hw.get("supports_duplex"),
                printer_uuid=mp.cups.effective_mdns_uuid,
                force=True,
            )

    async def shutdown(self) -> None:
        for mp in list(self.printers.values()):
            await mp.zeroconf.stop()

    def get_default(self) -> ManagedPrinter | None:
        for mp in self.printers.values():
            if mp.record.get("is_default"):
                return mp
        return next(iter(self.printers.values()), None)

    def resolve(self, printer_id: int | None = None) -> ManagedPrinter:
        if printer_id is not None:
            mp = self.printers.get(int(printer_id))
            if mp is None:
                raise KeyError(f"Printer #{printer_id} not found")
            return mp
        default_p = self.get_default()
        if default_p is None:
            raise RuntimeError("No printers are configured")
        return default_p

    def all_ordered(self) -> list[ManagedPrinter]:
        return sorted(self.printers.values(), key=lambda m: (0 if m.record.get("is_default") else 1, m.id))

    def mdns_backend_status(self) -> str:
        if not self.base_cfg.enable_mdns:
            return "disabled"
        if self.base_cfg.avahi_active:
            return "avahi"
        if any(mp.zeroconf.active for mp in self.printers.values()):
            return "zeroconf"
        return "inactive"

    def all_uuids(self) -> set[str]:
        uuids: set[str] = set()
        for mp in self.printers.values():
            uuids.add(mp.cfg.printer_uuid.lower())
            uuids.add(mp.cups.effective_mdns_uuid.lower())
        return uuids

    # ------------------------------------------------------------------
    # Live Fleet CRUD (Add / Update / Remove / Set Default)
    # ------------------------------------------------------------------
    async def add_printer(
        self,
        *,
        name: str,
        host: str,
        queue_name: str = "",
        uri: str = "",
        location: str = "Home Office",
        color_mode: str = "auto",
        duplex_mode: str = "auto",
        snmp_enabled: bool = True,
        snmp_community: str = "public",
        escl_enabled: bool = True,
        escl_scheme: str = "http",
        escl_port: int = 80,
        hold_new_jobs: bool = False,
        is_default: bool = False,
    ) -> ManagedPrinter:
        clean_name = name.strip()
        clean_host = host.strip()
        if not clean_name:
            raise ValueError("Printer name is required")
        if not clean_host:
            raise ValueError("Printer IP / host is required")

        existing_queues = {mp.queue_name for mp in self.printers.values()}
        if queue_name.strip():
            q = re.sub(r"[^a-zA-Z0-9_-]+", "_", queue_name.strip())
            if q in existing_queues:
                raise ValueError(f"Queue name '{q}' is already in use")
        else:
            q = slugify_queue_name(clean_name, existing_queues)

        rec = await self.db.create_printer(
            name=clean_name,
            queue_name=q,
            host=clean_host,
            uri=uri.strip(),
            location=location.strip() or "Home Office",
            color_mode=color_mode if color_mode in ("auto", "mono", "color") else "auto",
            duplex_mode=duplex_mode if duplex_mode in ("auto", "duplex", "simplex") else "auto",
            snmp_enabled=snmp_enabled,
            snmp_community=snmp_community.strip() or "public",
            escl_enabled=escl_enabled,
            escl_scheme=escl_scheme if escl_scheme in ("http", "https") else "http",
            escl_port=int(escl_port),
            hold_new_jobs=hold_new_jobs,
            is_default=is_default,
        )

        # Refresh is_default flags in memory if new printer became default
        if rec["is_default"]:
            for other in self.printers.values():
                other.record["is_default"] = False

        mp = await self._mount_printer(rec, start_zc=self.start_mdns)
        if rec["is_default"]:
            await mp.cups.set_cups_default()
        await self.sync_cups_uuids_and_persist(allow_cups_restart=True)
        await self.sync_avahi_services(reload_daemon=self.base_cfg.avahi_active)

        await self.db.log_activity("system", f"Added printer '{mp.name}' ({mp.record['host']}, queue={mp.queue_name})")
        # Best-effort immediate poll in background/short timeout
        try:
            await asyncio.wait_for(self.refresh_printer(mp.id), timeout=6.0)
        except Exception:
            pass
        return mp

    async def update_printer(self, printer_id: int, **fields: Any) -> ManagedPrinter:
        existing = self.resolve(printer_id)
        old_queue = existing.queue_name

        if "queue_name" in fields and fields["queue_name"]:
            new_q = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(fields["queue_name"]).strip())
            other_queues = {mp.queue_name for pid, mp in self.printers.items() if pid != printer_id}
            if new_q in other_queues:
                raise ValueError(f"Queue name '{new_q}' is already in use")
            fields["queue_name"] = new_q

        updated_rec = await self.db.update_printer(printer_id, **fields)
        if not updated_rec:
            raise KeyError(f"Printer #{printer_id} not found")

        # Tear down old runtime cleanly
        await existing.zeroconf.stop()
        if updated_rec["queue_name"] != old_queue:
            await existing.cups.remove_cups_queue()
            remove_avahi_service_file(old_queue)

        if updated_rec.get("is_default"):
            for pid, other in self.printers.items():
                if pid != printer_id:
                    other.record["is_default"] = False

        mp = await self._mount_printer(updated_rec, start_zc=self.start_mdns)
        if updated_rec.get("is_default"):
            await mp.cups.set_cups_default()
        await self.sync_cups_uuids_and_persist(allow_cups_restart=True)
        await self.sync_avahi_services(reload_daemon=self.base_cfg.avahi_active)
        await self.db.log_activity("system", f"Updated printer '{mp.name}' ({mp.record['host']})")
        return mp

    async def set_default_printer(self, printer_id: int) -> ManagedPrinter:
        mp = self.resolve(printer_id)
        updated = await self.db.update_printer(printer_id, is_default=True)
        for pid, other in self.printers.items():
            other.record["is_default"] = pid == printer_id
        if updated:
            mp.record = updated
        await mp.cups.set_cups_default()
        await self.db.log_activity("system", f"Set default printer to '{mp.name}'")
        return mp

    async def delete_printer(self, printer_id: int) -> dict[str, Any]:
        if len(self.printers) <= 1:
            raise ValueError("Cannot remove the only configured printer — edit it or add another printer first")
        mp = self.resolve(printer_id)
        await mp.zeroconf.stop()
        await mp.cups.remove_cups_queue()
        remove_avahi_service_file(mp.queue_name)
        self.printers.pop(printer_id, None)
        deleted = await self.db.delete_printer(printer_id)

        # Sync updated default flags from DB
        for row in await self.db.list_printers():
            if row["id"] in self.printers:
                self.printers[row["id"]].record["is_default"] = bool(row["is_default"])
        new_default = self.get_default()
        if new_default:
            await new_default.cups.set_cups_default()
        persist_cups_state(self.base_cfg.cups_persist_dir)
        await self.sync_avahi_services(reload_daemon=self.base_cfg.avahi_active)

        await self.db.log_activity("system", f"Removed printer '{mp.name}' (queue={mp.queue_name})")
        return deleted or mp.record

    # ------------------------------------------------------------------
    # Fleet Polling & Job Operations
    # ------------------------------------------------------------------
    async def refresh_printer(self, printer_id: int) -> dict[str, Any]:
        mp = self.resolve(printer_id)
        if mp.cfg.escl_enabled:
            mp.escl_status = await mp.escl.get_status()
        scanner_busy = str(mp.escl_status.get("state", "")).lower() == "processing"
        hw = await mp.cups.poll_hardware(scanner_processing=scanner_busy)
        await mp.cups.sync_cups_jobs()
        return hw

    async def poll_all_hardware(self) -> None:
        async def _poll_one(mp: ManagedPrinter) -> None:
            if mp.cfg.escl_enabled:
                mp.escl_status = await mp.escl.get_status()
            scanner_busy = str(mp.escl_status.get("state", "")).lower() == "processing"
            await mp.cups.poll_hardware(scanner_processing=scanner_busy)

        await asyncio.gather(*(_poll_one(mp) for mp in list(self.printers.values())), return_exceptions=True)

    @property
    def any_wants_fast_poll(self) -> bool:
        return any(mp.cups.wants_fast_poll for mp in self.printers.values())

    async def sync_all_cups_jobs(self) -> int:
        results = await asyncio.gather(
            *(mp.cups.sync_cups_jobs() for mp in list(self.printers.values())),
            return_exceptions=True,
        )
        return sum(r for r in results if isinstance(r, int))

    def resolve_for_job(self, job: dict[str, Any]) -> ManagedPrinter:
        pid = job.get("printer_id")
        if pid is not None and int(pid) in self.printers:
            return self.printers[int(pid)]
        return self.resolve(None)

    async def reprint_job(
        self,
        job_id: int,
        *,
        target_printer_id: int | None = None,
        copies: int | None = None,
        sides: str | None = None,
        media: str | None = None,
        color_mode: str = "auto",
        origin_host: str = "reprint",
    ) -> dict[str, Any]:
        job = await self.db.get_job(job_id)
        if not job:
            raise KeyError(f"Job {job_id} not found")
        target = (
            self.resolve(target_printer_id)
            if target_printer_id is not None
            else self.resolve_for_job(job)
        )
        return await target.cups.reprint_job(
            job_id,
            copies=copies,
            sides=sides,
            media=media,
            color_mode=color_mode,
            origin_host=origin_host,
        )
