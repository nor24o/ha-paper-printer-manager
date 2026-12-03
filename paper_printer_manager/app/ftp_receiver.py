"""Embedded lightweight FTP receiver for Brother DCP-L2550DN's physical 'Scan to FTP' button."""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Coroutine

from .config import AppConfig

logger = logging.getLogger(__name__)


class FtpScanReceiver:
    """Runs pyftpdlib in a background thread targeting scans_dir."""

    def __init__(
        self,
        cfg: AppConfig,
        loop: asyncio.AbstractEventLoop,
        on_scan_received: Callable[[str], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.loop = loop
        self.on_scan_received = on_scan_received
        self._server = None
        self._thread: threading.Thread | None = None
        self.running = False
        self.error: str | None = None

    def start(self) -> None:
        if not self.cfg.ftp_enabled:
            return
        try:
            from pyftpdlib.authorizers import DummyAuthorizer
            from pyftpdlib.handlers import FTPHandler
            from pyftpdlib.servers import FTPServer

            # Quiet pyftpdlib's verbose default logger
            logging.getLogger("pyftpdlib").setLevel(logging.WARNING)

            self.cfg.scans_dir.mkdir(parents=True, exist_ok=True)
            scans_root = self.cfg.scans_dir.resolve()
            loop = self.loop
            callback = self.on_scan_received

            class BrotherScanFTPHandler(FTPHandler):
                def on_file_received(self, file_path: str) -> None:
                    try:
                        rel = Path(file_path).resolve().relative_to(scans_root).as_posix()
                    except Exception:
                        rel = Path(file_path).name
                    logger.info("Received scan via FTP from Brother printer: %s", rel)
                    if callback is not None:
                        asyncio.run_coroutine_threadsafe(callback(rel), loop)

            authorizer = DummyAuthorizer()
            authorizer.add_user(
                self.cfg.ftp_username,
                self.cfg.ftp_password,
                str(scans_root),
                perm="elradfmwMT",
            )

            handler = BrotherScanFTPHandler
            handler.authorizer = authorizer
            handler.banner = "Paper Printer Manager FTP Scan Receiver Ready"
            p_start, p_end = self.cfg.passive_port_range()
            handler.passive_ports = range(p_start, p_end + 1)

            self._server = FTPServer(("0.0.0.0", self.cfg.ftp_port), handler)
            self._server.max_cons = 16
            self._server.max_cons_per_ip = 8

            self._thread = threading.Thread(
                target=self._server.serve_forever,
                name="ftp-scan-receiver",
                daemon=True,
            )
            self._thread.start()
            self.running = True
            self.error = None
            logger.info(
                "FTP Scan Receiver listening on 0.0.0.0:%s (user=%s, dir=%s)",
                self.cfg.ftp_port,
                self.cfg.ftp_username,
                scans_root,
            )
        except Exception as exc:
            self.running = False
            self.error = str(exc)
            logger.warning("Could not start FTP Scan Receiver on port %s: %s", self.cfg.ftp_port, exc)

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.close_all()
            except Exception as exc:
                logger.debug("Error closing FTP server: %s", exc)
            finally:
                self._server = None
                self.running = False
