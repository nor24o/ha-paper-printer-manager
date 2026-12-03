"""FastAPI server, REST API, SPA static host, background loops, and dual Ingress/Tailscale runner."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .config import AppConfig, detect_network_info, is_tailscale_ip, query_supervisor_ingress_port
from .cups_manager import CupsPrintManager, text_to_pdf
from .database import Database
from .escl_scanner import EsclScannerClient
from .ftp_receiver import FtpScanReceiver
from .ha_notifier import HomeAssistantNotifier
from .mdns_manager import ZeroconfFallbackBroadcaster, discover_network_printers
from .remote_ftp_scans import RemoteFtpScansManager
from .scans_manager import ScansManager

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


# ----------------------------------------------------------------------
# Request schemas
# ----------------------------------------------------------------------
class HoldModeRequest(BaseModel):
    enabled: bool


class TextPrintRequest(BaseModel):
    text: str = Field(..., min_length=1)
    title: str = "Quick Note"
    copies: int = Field(default=1, ge=1, le=99)
    sides: str = "one-sided"
    media: str = "iso_a4_210x297mm"
    color_mode: str = "auto"
    hold: bool | None = None
    source: str = "web_ui"


class UrlPrintRequest(BaseModel):
    url: str = Field(..., min_length=8)
    title: str | None = None
    copies: int = Field(default=1, ge=1, le=99)
    sides: str = "one-sided"
    media: str = "iso_a4_210x297mm"
    color_mode: str = "auto"
    hold: bool | None = None
    source: str = "web_ui"


class ReprintRequest(BaseModel):
    copies: int | None = Field(default=None, ge=1, le=99)
    sides: str | None = None
    media: str | None = None
    color_mode: str = "auto"


class TriggerScanRequest(BaseModel):
    source: str = "Platen"
    dpi: int = 300
    color_mode: str = "RGB24"
    document_format: str = "application/pdf"
    paper_size: str = "a4"
    prefix: str = "scan"


class RenameScanRequest(BaseModel):
    rel_path: str
    new_name: str


class ZipScansRequest(BaseModel):
    rel_paths: list[str] = Field(..., min_length=1)


class PrintScanRequest(BaseModel):
    rel_path: str
    copies: int = Field(default=1, ge=1, le=99)
    sides: str = "one-sided"
    media: str = "iso_a4_210x297mm"
    color_mode: str = "auto"
    hold: bool | None = None


# ----------------------------------------------------------------------
# Application state container
# ----------------------------------------------------------------------
class ManagerContext:
    def __init__(self, cfg: AppConfig, *, start_background: bool = True) -> None:
        self.cfg = cfg
        self.start_background = start_background
        self.db = Database(cfg.db_path)
        self.ha = HomeAssistantNotifier(cfg.supervisor_token)
        self.cups = CupsPrintManager(cfg, self.db, event_callback=self.on_event)
        self.escl = EsclScannerClient(cfg)
        if cfg.use_remote_ftp_scans:
            self.scans: ScansManager | RemoteFtpScansManager = RemoteFtpScansManager(
                host=cfg.remote_ftp_host,
                port=cfg.remote_ftp_port,
                username=cfg.remote_ftp_username,
                password=cfg.remote_ftp_password,
                remote_dir=cfg.remote_ftp_dir,
                use_tls=cfg.remote_ftp_tls,
                passive=cfg.remote_ftp_passive,
                thumbnails_dir=cfg.thumbnails_dir,
            )
        else:
            self.scans = ScansManager(cfg.scans_dir, cfg.thumbnails_dir)
        self.zeroconf = ZeroconfFallbackBroadcaster(cfg)
        self.ftp: FtpScanReceiver | None = None
        self.escl_status: dict[str, Any] = {
            "online": False,
            "enabled": cfg.escl_enabled,
            "state": "Unknown",
            "adf_state": "Unknown",
            "adf_loaded": False,
        }
        self._tasks: list[asyncio.Task[Any]] = []
        self._stop_event = asyncio.Event()

    async def on_event(self, event_name: str, payload: dict[str, Any]) -> None:
        await self.ha.fire_event(event_name, payload)

    async def on_ftp_scan_received(self, rel_path: str) -> None:
        await self.db.log_activity("scan", f"Received scan via FTP: {rel_path}", {"rel_path": rel_path})
        await self.ha.fire_event("scan_received", {"rel_path": rel_path, "via": "ftp"})

    async def startup(self) -> None:
        self.cfg.ensure_directories()
        await self.db.connect()
        await self.cups.initialize()
        # Prime scan detector baseline
        try:
            await asyncio.to_thread(self.scans.detect_new_scans)
        except Exception as exc:
            logger.warning("Initial scans index check failed: %s", exc)

        if self.start_background:
            loop = asyncio.get_running_loop()
            if self.cfg.ftp_enabled and not self.cfg.use_remote_ftp_scans:
                self.ftp = FtpScanReceiver(self.cfg, loop, on_scan_received=self.on_ftp_scan_received)
                self.ftp.start()
            await self.zeroconf.start()

            self._tasks.append(asyncio.create_task(self._cups_sync_loop(), name="cups-sync"))
            self._tasks.append(asyncio.create_task(self._hardware_poll_loop(), name="hardware-poll"))
            self._tasks.append(asyncio.create_task(self._scans_watch_loop(), name="scans-watch"))

    async def shutdown(self) -> None:
        self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self.ftp:
            self.ftp.stop()
        await self.zeroconf.stop()
        await self.db.close()

    async def refresh_all(self) -> dict[str, Any]:
        hw = await self.cups.poll_hardware()
        await self.cups.sync_cups_jobs()
        if self.cfg.escl_enabled:
            self.escl_status = await self.escl.get_status()
        return hw

    async def _cups_sync_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.cups.sync_cups_jobs()
            except Exception as exc:
                logger.debug("CUPS sync loop error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=2.5)
            except asyncio.TimeoutError:
                pass

    async def _hardware_poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.cups.poll_hardware()
                if self.cfg.escl_enabled:
                    self.escl_status = await self.escl.get_status()
            except Exception as exc:
                logger.debug("Hardware poll error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.cfg.poll_interval_seconds)
            except asyncio.TimeoutError:
                pass

    async def _scans_watch_loop(self) -> None:
        interval = max(12.0, float(self.cfg.poll_interval_seconds)) if self.cfg.use_remote_ftp_scans else 5.0
        while not self._stop_event.is_set():
            try:
                new_items = await asyncio.to_thread(self.scans.detect_new_scans)
                for item in new_items:
                    await self.db.log_activity(
                        "scan",
                        f"New scan detected: {item['rel_path']}",
                        {"rel_path": item["rel_path"], "size": item["size"]},
                    )
                    await self.ha.fire_event("scan_received", item)
            except Exception as exc:
                logger.debug("Scans watch error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    def build_connection_info(self) -> dict[str, Any]:
        net = detect_network_info()
        lan_ip = net["lan_ip"]
        ts_ip = net["tailscale_ip"]
        q = self.cfg.queue_name
        cport = self.cfg.cups_port
        wport = self.cfg.web_port

        return {
            "hostname": net["hostname"],
            "lan_ip": lan_ip,
            "tailscale_ip": ts_ip,
            "printer_host": self.cfg.printer_host,
            "printer_uri": self.cups.active_cups_uri,
            "printer_name": self.cfg.printer_name,
            "queue_name": q,
            "web_port": wport,
            "cups_port": cport,
            "lan_web_url": f"http://{lan_ip}:{wport}/" if wport > 0 else None,
            "tailscale_web_url": f"http://{ts_ip}:{wport}/" if (ts_ip and wport > 0) else None,
            "lan_ipp_url": f"ipp://{lan_ip}:{cport}/printers/{q}",
            "lan_android_manual_path": f"{lan_ip}/printers/{q}" if cport == 631 else f"{lan_ip}:{cport}/printers/{q}",
            "tailscale_ipp_url": f"ipp://{ts_ip}:{cport}/printers/{q}" if ts_ip else None,
            "tailscale_android_manual_path": (
                (f"{ts_ip}/printers/{q}" if cport == 631 else f"{ts_ip}:{cport}/printers/{q}")
                if ts_ip
                else None
            ),
            "mdns_enabled": self.cfg.enable_mdns,
            "mdns_backend": (
                "avahi"
                if self.cfg.avahi_active
                else ("zeroconf" if self.zeroconf.active else "inactive")
            ),
            "ftp": (
                {
                    "mode": "remote_ftp",
                    "enabled": True,
                    "running": bool(self.scans.storage_info().get("connected")),
                    "port": self.cfg.remote_ftp_port,
                    "host": self.cfg.remote_ftp_host,
                    "username": self.cfg.remote_ftp_username or "anonymous",
                    "scans_dir": self.cfg.remote_ftp_dir,
                    "tls": self.cfg.remote_ftp_tls,
                    "passive": self.cfg.remote_ftp_passive,
                    "error": self.scans.storage_info().get("error"),
                }
                if self.cfg.use_remote_ftp_scans
                else {
                    "mode": "local_receiver",
                    "enabled": self.cfg.ftp_enabled,
                    "running": bool(self.ftp and self.ftp.running),
                    "port": self.cfg.ftp_port,
                    "host": lan_ip,
                    "username": self.cfg.ftp_username,
                    "scans_dir": str(self.cfg.scans_dir),
                    "error": self.ftp.error if self.ftp else None,
                }
            ),
        }


# ----------------------------------------------------------------------
# FastAPI factory
# ----------------------------------------------------------------------
def create_app(cfg: AppConfig | None = None, *, start_background: bool = True) -> FastAPI:
    config = cfg or AppConfig.load()
    ctx = ManagerContext(config, start_background=start_background)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.ctx = ctx
        await ctx.startup()
        try:
            yield
        finally:
            await ctx.shutdown()

    app = FastAPI(
        title="Paper Printer Manager",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.ctx = ctx

    async def verify_access(request: Request) -> None:
        token = ctx.cfg.api_token
        if not token:
            return
        # Always trust Home Assistant Ingress proxy requests
        client_host = request.client.host if request.client else ""
        if request.headers.get("X-Ingress-Path") and client_host in {"172.30.32.2", "127.0.0.1", "::1"}:
            return
        auth_header = request.headers.get("Authorization", "")
        query_token = request.query_params.get("token", "")
        header_token = request.headers.get("X-API-Token", "")
        if auth_header == f"Bearer {token}" or header_token == token or query_token == token:
            return
        raise HTTPException(status_code=401, detail="Invalid or missing API token")

    def client_origin_host(request: Request) -> str:
        fwd = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return fwd or (request.client.host if request.client else "unknown")

    def detect_request_source(request: Request, explicit_source: str | None) -> str:
        if explicit_source and explicit_source not in {"web_ui", ""}:
            return explicit_source
        host = client_origin_host(request)
        if request.headers.get("X-Ingress-Path"):
            return "ha_ingress"
        if is_tailscale_ip(host):
            return "tailscale_web"
        return explicit_source or "web_ui"

    # Static assets
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def serve_index() -> HTMLResponse:
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            return HTMLResponse("<h1>Paper Printer Manager</h1><p>UI assets missing.</p>")
        return HTMLResponse(index_file.read_text(encoding="utf-8"))

    @app.get("/manifest.json")
    async def serve_manifest() -> FileResponse:
        return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")

    # ------------------------------------------------------------------
    # Health & Status
    # ------------------------------------------------------------------
    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "printer_name": ctx.cfg.printer_name,
            "queue_name": ctx.cfg.queue_name,
        }

    @app.get("/api/status", dependencies=[Depends(verify_access)])
    async def get_status() -> dict[str, Any]:
        stats = await ctx.db.get_stats(ctx.cfg.archive_dir)
        scans = await asyncio.to_thread(ctx.scans.list_scans, sort="newest")
        storage = ctx.scans.storage_info()
        return {
            "version": __version__,
            "printer": ctx.cups.hardware_status,
            "scanner": ctx.escl_status,
            "stats": stats,
            "scans_summary": {
                "count": len(scans),
                "latest": scans[0] if scans else None,
                "scans_dir": ctx.scans.location_label,
                "storage": storage,
            },
            "connection": ctx.build_connection_info(),
            "archive": {
                "enabled": ctx.cfg.archive_enabled,
                "max_jobs": ctx.cfg.archive_max_jobs,
                "max_mb": ctx.cfg.archive_max_mb,
            },
        }

    @app.get("/api/ha/state", dependencies=[Depends(verify_access)])
    async def get_ha_state() -> dict[str, Any]:
        """Compact state payload consumed by the companion Home Assistant custom integration."""
        stats = await ctx.db.get_stats(ctx.cfg.archive_dir)
        latest_job = await ctx.db.get_latest_job()
        scans = await asyncio.to_thread(ctx.scans.list_scans, sort="newest")
        latest_scan = scans[0] if scans else None
        hw = ctx.cups.hardware_status
        conn = ctx.build_connection_info()

        return {
            "version": __version__,
            "printer_name": ctx.cfg.printer_name,
            "printer_host": ctx.cfg.printer_host,
            "queue_name": ctx.cfg.queue_name,
            "online": bool(hw.get("online")),
            "problem": bool(hw.get("problem")),
            "state": hw.get("state", "unknown"),
            "state_reasons": hw.get("state_reasons", []),
            "state_message": hw.get("state_message", ""),
            "lcd_display": hw.get("lcd_display", ""),
            "make_and_model": hw.get("make_and_model", "Network Printer"),
            "toner_level": hw.get("toner_level"),
            "drum_level": hw.get("drum_level"),
            "drum_remaining_pages": hw.get("drum_remaining_pages"),
            "supplies": hw.get("supplies", []),
            "supports_color": bool(hw.get("supports_color")),
            "supports_duplex": bool(hw.get("supports_duplex", True)),
            "lifetime_pages": hw.get("lifetime_pages"),
            "queue_paused": ctx.cups.queue_paused,
            "hold_new_jobs": ctx.cups.hold_new_jobs,
            "active_jobs": stats["active_jobs"],
            "held_jobs": stats["held_jobs"],
            "total_jobs": stats["total_jobs"],
            "completed_jobs": stats["completed_jobs"],
            "pages_today": stats["pages_today"],
            "pages_last_7_days": stats["pages_last_7_days"],
            "last_job": latest_job,
            "scans_count": len(scans),
            "latest_scan": latest_scan,
            "scanner_online": bool(ctx.escl_status.get("online")),
            "scanner_state": ctx.escl_status.get("state", "Unknown"),
            "adf_loaded": bool(ctx.escl_status.get("adf_loaded")),
            "lan_ipp_url": conn["lan_ipp_url"],
            "tailscale_ipp_url": conn["tailscale_ipp_url"],
            "tailscale_web_url": conn["tailscale_web_url"],
        }

    @app.post("/api/refresh", dependencies=[Depends(verify_access)])
    async def refresh_now() -> dict[str, Any]:
        hw = await ctx.refresh_all()
        return {"ok": True, "printer": hw, "scanner": ctx.escl_status}

    @app.post("/api/cups/resync", dependencies=[Depends(verify_access)])
    async def resync_cups() -> dict[str, Any]:
        res = await ctx.cups.ensure_cups_queue(force_reconfigure=True)
        await ctx.db.log_activity("system", f"CUPS queue resync: {res.get('message')}")
        return res

    @app.get("/api/discover", dependencies=[Depends(verify_access)])
    async def discover_printers(timeout: float = Query(default=3.0, ge=1.0, le=8.0)) -> dict[str, Any]:
        """Discover IPP/AirPrint/Mopria printers on the local network via mDNS."""
        printers = await discover_network_printers(timeout=timeout, exclude_uuid=ctx.cfg.printer_uuid)
        return {"printers": printers, "count": len(printers)}

    # ------------------------------------------------------------------
    # Queue Controls
    # ------------------------------------------------------------------
    @app.post("/api/queue/pause", dependencies=[Depends(verify_access)])
    async def pause_queue() -> dict[str, Any]:
        return await ctx.cups.set_queue_paused(True)

    @app.post("/api/queue/resume", dependencies=[Depends(verify_access)])
    async def resume_queue() -> dict[str, Any]:
        return await ctx.cups.set_queue_paused(False)

    @app.post("/api/queue/hold-mode", dependencies=[Depends(verify_access)])
    async def set_hold_mode(body: HoldModeRequest) -> dict[str, Any]:
        return await ctx.cups.set_hold_new_jobs(body.enabled)

    # ------------------------------------------------------------------
    # Print Jobs & Print Submission
    # ------------------------------------------------------------------
    @app.get("/api/jobs", dependencies=[Depends(verify_access)])
    async def list_jobs(
        status: str | None = Query(default=None),
        active_only: bool = Query(default=False),
        source: str | None = Query(default=None),
        search: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        jobs, total = await ctx.db.list_jobs(
            status=status,
            active_only=active_only,
            source=source,
            search=search,
            limit=limit,
            offset=offset,
        )
        for j in jobs:
            j["has_archive"] = bool(j.get("archive_path") and (ctx.cfg.archive_dir / j["archive_path"]).exists())
        return {"jobs": jobs, "total": total, "limit": limit, "offset": offset}

    @app.get("/api/jobs/{job_id}", dependencies=[Depends(verify_access)])
    async def get_job(job_id: int) -> dict[str, Any]:
        job = await ctx.db.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Print job not found")
        job["has_archive"] = bool(job.get("archive_path") and (ctx.cfg.archive_dir / job["archive_path"]).exists())
        return job

    @app.post("/api/print", dependencies=[Depends(verify_access)])
    async def print_upload(
        request: Request,
        file: UploadFile = File(...),
        title: str = Form(default=""),
        copies: int = Form(default=1),
        sides: str = Form(default="one-sided"),
        media: str = Form(default="iso_a4_210x297mm"),
        color_mode: str = Form(default="auto"),
        page_ranges: str = Form(default=""),
        orientation: str = Form(default="auto"),
        fit_to_page: bool = Form(default=True),
        hold: bool | None = Form(default=None),
        source: str = Form(default="web_ui"),
    ) -> dict[str, Any]:
        raw = await file.read()
        if not raw:
            raise HTTPException(status_code=400, detail="Uploaded file is empty")
        if len(raw) > 100 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="File exceeds 100 MB limit")

        filename = file.filename or "document.pdf"
        job_title = title.strip() or Path(filename).stem or filename
        try:
            job = await ctx.cups.submit_print_job(
                raw,
                title=job_title,
                filename=filename,
                source=detect_request_source(request, source),
                origin_user="manager",
                origin_host=client_origin_host(request),
                copies=copies,
                sides=sides,
                media=media,
                color_mode=color_mode,
                page_ranges=page_ranges or None,
                orientation=orientation,
                fit_to_page=fit_to_page,
                hold=hold,
            )
            job["has_archive"] = bool(job.get("archive_path"))
            return {"ok": True, "job": job}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/print/text", dependencies=[Depends(verify_access)])
    async def print_text(request: Request, body: TextPrintRequest) -> dict[str, Any]:
        pdf_bytes, _ = text_to_pdf(body.text, title=body.title, media=body.media)
        try:
            job = await ctx.cups.submit_print_job(
                pdf_bytes,
                title=body.title,
                filename=f"{body.title[:60]}.pdf",
                source=detect_request_source(request, body.source),
                origin_user="manager",
                origin_host=client_origin_host(request),
                copies=body.copies,
                sides=body.sides,
                media=body.media,
                color_mode=body.color_mode,
                hold=body.hold,
            )
            job["has_archive"] = bool(job.get("archive_path"))
            return {"ok": True, "job": job}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/print/url", dependencies=[Depends(verify_access)])
    async def print_url(request: Request, body: UrlPrintRequest) -> dict[str, Any]:
        if not body.url.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="Only http:// and https:// URLs are supported")
        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                resp = await client.get(body.url)
                resp.raise_for_status()
                raw = resp.content
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed fetching URL: {exc}") from exc

        if not raw:
            raise HTTPException(status_code=400, detail="Remote URL returned empty content")
        fname = Path(body.url.split("?")[0]).name or "remote_document.pdf"
        job_title = (body.title or "").strip() or Path(fname).stem or "Remote Document"
        try:
            job = await ctx.cups.submit_print_job(
                raw,
                title=job_title,
                filename=fname,
                source=detect_request_source(request, body.source),
                origin_user="manager",
                origin_host=client_origin_host(request),
                copies=body.copies,
                sides=body.sides,
                media=body.media,
                color_mode=body.color_mode,
                hold=body.hold,
            )
            return {"ok": True, "job": job}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(verify_access)])
    async def cancel_job(job_id: int) -> dict[str, Any]:
        try:
            return {"ok": True, "job": await ctx.cups.cancel_job(job_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/jobs/{job_id}/hold", dependencies=[Depends(verify_access)])
    async def hold_job(job_id: int) -> dict[str, Any]:
        try:
            return {"ok": True, "job": await ctx.cups.hold_job(job_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/jobs/{job_id}/release", dependencies=[Depends(verify_access)])
    async def release_job(job_id: int) -> dict[str, Any]:
        try:
            return {"ok": True, "job": await ctx.cups.release_job(job_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/jobs/{job_id}/reprint", dependencies=[Depends(verify_access)])
    async def reprint_job(request: Request, job_id: int, body: ReprintRequest | None = None) -> dict[str, Any]:
        opts = body or ReprintRequest()
        try:
            new_job = await ctx.cups.reprint_job(
                job_id,
                copies=opts.copies,
                sides=opts.sides,
                media=opts.media,
                color_mode=opts.color_mode,
                origin_host=client_origin_host(request),
            )
            return {"ok": True, "job": new_job}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.delete("/api/jobs/{job_id}", dependencies=[Depends(verify_access)])
    async def delete_job(job_id: int) -> dict[str, Any]:
        deleted = await ctx.db.delete_job(job_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Print job not found")
        if deleted.get("archive_path"):
            (ctx.cfg.archive_dir / deleted["archive_path"]).unlink(missing_ok=True)
        return {"ok": True, "deleted_id": job_id}

    @app.get("/api/jobs/{job_id}/file", dependencies=[Depends(verify_access)])
    async def get_job_archive_file(job_id: int, download: bool = Query(default=False)) -> FileResponse:
        job = await ctx.db.get_job(job_id)
        if not job or not job.get("archive_path"):
            raise HTTPException(status_code=404, detail="No archived file for this job")
        fpath = ctx.cfg.archive_dir / job["archive_path"]
        if not fpath.exists():
            raise HTTPException(status_code=404, detail="Archived file missing on disk")
        dl_name = job.get("original_filename") or fpath.name
        disposition = "attachment" if download else "inline"
        return FileResponse(
            fpath,
            media_type=job.get("document_format") or "application/octet-stream",
            headers={"Content-Disposition": f'{disposition}; filename="{dl_name}"'},
        )

    # ------------------------------------------------------------------
    # Scans Folder Exposure (Local or Remote FTP) & Remote AirScan/eSCL
    # ------------------------------------------------------------------
    @app.get("/api/scans", dependencies=[Depends(verify_access)])
    async def list_scans(
        search: str | None = Query(default=None),
        sort: str = Query(default="newest"),
        refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        items = await asyncio.to_thread(ctx.scans.list_scans, search=search, sort=sort, force_refresh=refresh)
        return {
            "scans": items,
            "count": len(items),
            "scans_dir": ctx.scans.location_label,
            "storage": ctx.scans.storage_info(),
            "scanner": ctx.escl_status,
        }

    @app.get("/api/scans/latest", dependencies=[Depends(verify_access)])
    async def latest_scan() -> dict[str, Any]:
        latest = await asyncio.to_thread(ctx.scans.get_latest_scan)
        return {"latest": latest}

    @app.get("/api/scans/status", dependencies=[Depends(verify_access)])
    async def scanner_status() -> dict[str, Any]:
        ctx.escl_status = await ctx.escl.get_status()
        caps = await ctx.escl.get_capabilities()
        return {"status": ctx.escl_status, "capabilities": caps, "storage": ctx.scans.storage_info()}

    @app.post("/api/scans/trigger", dependencies=[Depends(verify_access)])
    async def trigger_scan(body: TriggerScanRequest) -> dict[str, Any]:
        try:
            result = await ctx.escl.scan_to_storage(
                ctx.scans,
                source=body.source,
                dpi=body.dpi,
                color_mode=body.color_mode,
                document_format=body.document_format,
                paper_size=body.paper_size,
                prefix=body.prefix,
            )
            # Update watcher baseline so it doesn't double-fire
            await asyncio.to_thread(ctx.scans.detect_new_scans)
            await ctx.db.log_activity(
                "scan",
                f"Scanned {result['pages']} page(s) from {result['source']} -> {result['primary_file']}",
                result,
            )
            await ctx.ha.fire_event("scan_received", {**result, "via": "escl"})
            return {"ok": True, "scan": result}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/scans/file/{rel_path:path}", dependencies=[Depends(verify_access)])
    async def get_scan_file(rel_path: str, download: bool = Query(default=False)) -> Response:
        disposition = "attachment" if download else "inline"
        try:
            if isinstance(ctx.scans, ScansManager):
                fpath, entry = ctx.scans.get_file(rel_path)
                return FileResponse(
                    fpath,
                    media_type=entry["mime_type"],
                    headers={"Content-Disposition": f'{disposition}; filename="{entry["name"]}"'},
                )
            data, entry = await asyncio.to_thread(ctx.scans.read_file_bytes, rel_path)
            return Response(
                content=data,
                media_type=entry["mime_type"],
                headers={"Content-Disposition": f'{disposition}; filename="{entry["name"]}"'},
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/scans/thumb/{rel_path:path}", dependencies=[Depends(verify_access)])
    async def get_scan_thumbnail(rel_path: str) -> FileResponse:
        try:
            thumb = await asyncio.to_thread(ctx.scans.get_or_create_thumbnail, rel_path)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if not thumb:
            raise HTTPException(status_code=404, detail="Thumbnail unavailable")
        return FileResponse(thumb, media_type="image/jpeg")

    @app.post("/api/scans/rename", dependencies=[Depends(verify_access)])
    async def rename_scan(body: RenameScanRequest) -> dict[str, Any]:
        try:
            entry = await asyncio.to_thread(ctx.scans.rename_file, body.rel_path, body.new_name)
            await ctx.db.log_activity("scan", f"Renamed scan '{body.rel_path}' -> '{entry['rel_path']}'")
            return {"ok": True, "scan": entry}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, FileExistsError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.delete("/api/scans/file/{rel_path:path}", dependencies=[Depends(verify_access)])
    async def delete_scan(rel_path: str) -> dict[str, Any]:
        try:
            deleted = await asyncio.to_thread(ctx.scans.delete_file, rel_path)
            await ctx.db.log_activity("scan", f"Deleted scan '{deleted['rel_path']}'")
            return {"ok": True, "deleted": deleted}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/scans/zip", dependencies=[Depends(verify_access)])
    async def zip_scans(body: ZipScansRequest) -> Response:
        try:
            zip_bytes = await asyncio.to_thread(ctx.scans.build_zip, body.rel_paths)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="scans_bundle.zip"'},
        )

    @app.post("/api/scans/print", dependencies=[Depends(verify_access)])
    async def print_scan(request: Request, body: PrintScanRequest) -> dict[str, Any]:
        try:
            raw_bytes, entry = await asyncio.to_thread(ctx.scans.read_file_bytes, body.rel_path)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        try:
            job = await ctx.cups.submit_print_job(
                raw_bytes,
                title=f"Scan: {entry['name']}",
                filename=entry["name"],
                source="scan_reprint",
                origin_user="manager",
                origin_host=client_origin_host(request),
                copies=body.copies,
                sides=body.sides,
                media=body.media,
                color_mode=body.color_mode,
                hold=body.hold,
            )
            return {"ok": True, "job": job}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/activity", dependencies=[Depends(verify_access)])
    async def list_activity(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
        return {"activity": await ctx.db.get_activity(limit=limit)}

    return app


async def _serve_dual(cfg: AppConfig) -> None:
    """Run FastAPI simultaneously on HA Supervisor dynamic ingress_port AND direct Tailscale/LAN web_port."""
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    app = create_app(cfg, start_background=True)

    ingress_port = await query_supervisor_ingress_port(cfg.supervisor_token)
    ports: list[int] = []
    if cfg.web_port > 0:
        ports.append(cfg.web_port)
    if ingress_port and ingress_port not in ports:
        ports.append(ingress_port)
    if not ports:
        ports = [8099]

    if len(ports) == 1:
        logger.info("Starting Paper Printer Manager on 0.0.0.0:%s", ports[0])
        server = uvicorn.Server(
            uvicorn.Config(app, host="0.0.0.0", port=ports[0], log_level=cfg.log_level, proxy_headers=True)
        )
        await server.serve()
        return

    # Dual-listener mode: run FastAPI lifespan ONCE on the primary server, disable lifespan on secondary
    logger.info(
        "Starting Paper Printer Manager on direct port %s (LAN/Tailscale) AND HA Ingress port %s",
        ports[0],
        ports[1],
    )
    primary = uvicorn.Server(
        uvicorn.Config(app, host="0.0.0.0", port=ports[0], log_level=cfg.log_level, proxy_headers=True)
    )
    secondary = uvicorn.Server(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=ports[1],
            log_level=cfg.log_level,
            proxy_headers=True,
            lifespan="off",
        )
    )
    await asyncio.gather(primary.serve(), secondary.serve())


if __name__ == "__main__":
    asyncio.run(_serve_dual(AppConfig.load()))
