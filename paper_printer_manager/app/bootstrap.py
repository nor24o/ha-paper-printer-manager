"""Container startup bootstrap: configures CUPS Brother DCP-L2550DN queue & Avahi mDNS XML."""

from __future__ import annotations

import asyncio
import logging

from .config import AppConfig
from .cups_manager import CupsPrintManager
from .database import Database
from .mdns_manager import write_avahi_service_file

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)


async def run_bootstrap() -> None:
    cfg = AppConfig.load()
    cfg.ensure_directories()

    if cfg.enable_mdns:
        write_avahi_service_file(cfg)

    db = Database(cfg.db_path)
    await db.connect()
    try:
        mgr = CupsPrintManager(cfg, db)
        await mgr.initialize()
        result = await mgr.ensure_cups_queue()
        logger.info("CUPS queue bootstrap result: %s", result)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(run_bootstrap())
