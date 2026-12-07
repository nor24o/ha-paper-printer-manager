"""Container startup bootstrap: provisions CUPS queues, syncs UUIDs, and writes Avahi LAN config."""

from __future__ import annotations

import asyncio
import logging

from .config import AppConfig
from .database import Database
from .mdns_manager import write_avahi_daemon_conf
from .printer_fleet import PrinterFleetManager

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)


async def run_bootstrap() -> None:
    cfg = AppConfig.load()
    cfg.ensure_directories()

    if cfg.enable_mdns:
        conf_path, ifaces = write_avahi_daemon_conf()
        logger.info(
            "Prepared Avahi daemon config at %s (LAN interfaces: %s)",
            conf_path,
            ", ".join(ifaces) if ifaces else "default deny-virtual fallback",
        )

    db = Database(cfg.db_path)
    await db.connect()
    try:
        fleet = PrinterFleetManager(cfg, db, start_mdns=False)
        await fleet.initialize()
        for mp in fleet.all_ordered():
            logger.info(
                "CUPS queue '%s' ready (mode=%s, state=%s, uuid=%s, synced=%s)",
                mp.queue_name,
                mp.cups.cups_driver_mode,
                mp.cups.cups_queue_state,
                mp.cups.effective_mdns_uuid,
                mp.cups.uuid_synced,
            )
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(run_bootstrap())
