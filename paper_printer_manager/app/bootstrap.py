"""Container startup bootstrap: provisions all CUPS queues & per-printer Avahi mDNS XMLs."""

from __future__ import annotations

import asyncio
import logging

from .config import AppConfig
from .database import Database
from .mdns_manager import cleanup_legacy_avahi_service, write_avahi_service_file
from .printer_fleet import PrinterFleetManager

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)


async def run_bootstrap() -> None:
    cfg = AppConfig.load()
    cfg.ensure_directories()

    db = Database(cfg.db_path)
    await db.connect()
    try:
        fleet = PrinterFleetManager(cfg, db, start_mdns=False)
        await fleet.initialize()
        if cfg.enable_mdns:
            cleanup_legacy_avahi_service()
            for mp in fleet.all_ordered():
                write_avahi_service_file(mp.cfg)
        for mp in fleet.all_ordered():
            res = await mp.cups.ensure_cups_queue()
            logger.info("CUPS queue '%s' bootstrap result: %s", mp.queue_name, res)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(run_bootstrap())
