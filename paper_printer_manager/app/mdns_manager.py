"""Avahi XML generator, Python zeroconf fallback, and LAN network printer discovery."""

from __future__ import annotations

import asyncio
import logging
import socket
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from .config import AppConfig, detect_network_info

logger = logging.getLogger(__name__)

AVAHI_SERVICES_DIR = Path("/etc/avahi/services")
AVAHI_SERVICE_PATH = AVAHI_SERVICES_DIR / "paper-printer-manager.service"


def avahi_service_path_for_queue(queue_name: str, services_dir: Path = AVAHI_SERVICES_DIR) -> Path:
    safe = "".join(c if c.isalnum() or c in "_-" else "_" for c in queue_name.strip()) or "printer"
    return services_dir / f"ppm_{safe}.service"


def remove_avahi_service_file(queue_name: str, services_dir: Path = AVAHI_SERVICES_DIR) -> None:
    try:
        avahi_service_path_for_queue(queue_name, services_dir).unlink(missing_ok=True)
    except OSError as exc:
        logger.debug("Could not remove Avahi service for %s: %s", queue_name, exc)


def cleanup_legacy_avahi_service(services_dir: Path = AVAHI_SERVICES_DIR) -> None:
    try:
        (services_dir / "paper-printer-manager.service").unlink(missing_ok=True)
    except OSError:
        pass


def _extract_vendor_and_model(make_and_model: str | None) -> tuple[str, str]:
    text = (make_and_model or "").strip()
    if not text:
        return "Generic", "IPP Everywhere Printer"
    parts = text.split(None, 1)
    if len(parts) == 1:
        return parts[0], parts[0]
    return parts[0], parts[1]


def build_mdns_txt_records(
    cfg: AppConfig,
    lan_ip: str | None = None,
    *,
    make_and_model: str | None = None,
    supports_color: bool | None = None,
    supports_duplex: bool | None = None,
) -> dict[str, str]:
    """Return RFC 6763 / Mopria / AirPrint TXT records for any managed IPP printer."""
    host_ip = lan_ip or detect_network_info()["lan_ip"]
    admin_url = (
        f"http://{host_ip}:{cfg.web_port}/"
        if cfg.web_port > 0
        else f"http://{host_ip}:{cfg.cups_port}/printers/{cfg.queue_name}"
    )

    if cfg.printer_color_mode == "color":
        color_flag = True
    elif cfg.printer_color_mode == "mono":
        color_flag = False
    else:
        color_flag = bool(supports_color)

    if cfg.printer_duplex_mode == "duplex":
        duplex_flag = True
    elif cfg.printer_duplex_mode == "simplex":
        duplex_flag = False
    else:
        duplex_flag = True if supports_duplex is None else bool(supports_duplex)

    product_str = (make_and_model or cfg.printer_name or "IPP Everywhere Printer").strip()
    mfg, mdl = _extract_vendor_and_model(make_and_model or cfg.printer_name)
    urf_val = "W8,SRGB24,CP1,RS600,DM1,PQ4" if color_flag else "W8,CP1,RS600,DM1,PQ4"

    return {
        "txtvers": "1",
        "qtotal": "1",
        "priority": "20",
        "rp": f"printers/{cfg.queue_name}",
        "ty": cfg.printer_name,
        "note": cfg.printer_location,
        "product": f"({product_str})",
        "usb_MFG": mfg,
        "usb_MDL": mdl,
        "pdl": "application/octet-stream,application/pdf,application/postscript,image/jpeg,image/png,image/pwg-raster,image/urf",
        "URF": urf_val,
        "Color": "T" if color_flag else "F",
        "Duplex": "T" if duplex_flag else "F",
        "Copies": "T",
        "Collate": "T",
        "Scan": "T" if cfg.escl_enabled else "F",
        "PaperMax": "legal-A4",
        "kind": "document,envelope,photo",
        "UUID": cfg.printer_uuid,
        "adminurl": admin_url,
    }


def render_avahi_service_xml(
    cfg: AppConfig,
    lan_ip: str | None = None,
    *,
    make_and_model: str | None = None,
    supports_color: bool | None = None,
    supports_duplex: bool | None = None,
) -> str:
    """Render an Avahi .service XML file advertising _ipp._tcp and _universal._sub._ipp._tcp."""
    txt = build_mdns_txt_records(
        cfg,
        lan_ip=lan_ip,
        make_and_model=make_and_model,
        supports_color=supports_color,
        supports_duplex=supports_duplex,
    )
    txt_lines = "\n".join(
        f"    <txt-record>{escape(k)}={escape(v)}</txt-record>" for k, v in txt.items()
    )
    service_name = escape(cfg.printer_name)
    return f"""<?xml version="1.0" standalone="no"?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="no">{service_name}</name>
  <service>
    <type>_ipp._tcp</type>
    <subtype>_universal._sub._ipp._tcp</subtype>
    <port>{cfg.cups_port}</port>
{txt_lines}
  </service>
</service-group>
"""


def write_avahi_service_file(
    cfg: AppConfig,
    path: Path | None = None,
    *,
    make_and_model: str | None = None,
    supports_color: bool | None = None,
    supports_duplex: bool | None = None,
) -> Path | None:
    """Write the per-queue Avahi XML service file if the directory exists or can be created."""
    target = path or avahi_service_path_for_queue(cfg.queue_name)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        xml_content = render_avahi_service_xml(
            cfg,
            make_and_model=make_and_model,
            supports_color=supports_color,
            supports_duplex=supports_duplex,
        )
        target.write_text(xml_content, encoding="utf-8")
        logger.info("Wrote Avahi Mopria/AirPrint service XML to %s", target)
        return target
    except OSError as exc:
        logger.warning("Could not write Avahi service file %s: %s", target, exc)
        return None


async def discover_network_printers(
    *,
    timeout: float = 3.0,
    exclude_uuid: str | None = None,
    exclude_uuids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Browse local LAN mDNS (_ipp._tcp, _ipps._tcp, _uscan._tcp) to discover network printers."""
    try:
        from zeroconf import ServiceBrowser, ServiceListener, Zeroconf
    except ImportError:
        return []

    ignored_uuids = {u.lower() for u in (exclude_uuids or set())}
    if exclude_uuid:
        ignored_uuids.add(exclude_uuid.lower())

    def _scan_sync() -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        scanners_by_ip: set[str] = set()

        class _Listener(ServiceListener):
            def add_service(self, zc: Zeroconf, stype: str, name: str) -> None:
                info = zc.get_service_info(stype, name, timeout=1500)
                if not info:
                    return
                ips = info.parsed_addresses()
                ipv4s = [ip for ip in ips if ":" not in ip and not ip.startswith("127.")]
                ip = ipv4s[0] if ipv4s else (ips[0] if ips else "")
                if not ip:
                    return

                if stype == "_uscan._tcp.local.":
                    scanners_by_ip.add(ip)
                    return

                props = {
                    (k.decode("utf-8", errors="ignore") if isinstance(k, bytes) else str(k)).lower(): (
                        v.decode("utf-8", errors="ignore") if isinstance(v, bytes) else str(v)
                    )
                    for k, v in (info.properties or {}).items()
                }
                if props.get("uuid", "").lower() in ignored_uuids:
                    return

                scheme = "ipps" if stype.startswith("_ipps.") else "ipp"
                rp = props.get("rp", "ipp/print").lstrip("/")
                uri = f"{scheme}://{ip}:{info.port}/{rp}"
                key = f"{ip}:{info.port}/{rp}"
                display = name.replace(f".{stype}", "").strip()
                found[key] = {
                    "name": display,
                    "model": props.get("ty") or props.get("product", "").strip("()") or display,
                    "host": ip,
                    "port": info.port,
                    "uri": uri,
                    "resource_path": f"/{rp}",
                    "color": props.get("color", "F").upper() == "T",
                    "duplex": props.get("duplex", "F").upper() == "T",
                    "escl_scanner": props.get("scan", "F").upper() == "T",
                    "note": props.get("note", ""),
                }

            def update_service(self, zc: Zeroconf, stype: str, name: str) -> None:
                self.add_service(zc, stype, name)

            def remove_service(self, zc: Zeroconf, stype: str, name: str) -> None:
                pass

        zc = Zeroconf()
        try:
            listener = _Listener()
            ServiceBrowser(zc, ["_ipp._tcp.local.", "_ipps._tcp.local.", "_uscan._tcp.local."], listener)
            import time

            time.sleep(max(1.0, min(8.0, timeout)))
        finally:
            zc.close()

        printers = list(found.values())
        for p in printers:
            if p["host"] in scanners_by_ip:
                p["escl_scanner"] = True
        printers.sort(key=lambda x: (x["name"].lower(), x["host"]))
        return printers

    try:
        return await asyncio.to_thread(_scan_sync)
    except Exception as exc:
        logger.warning("Network printer mDNS discovery failed: %s", exc)
        return []


class ZeroconfFallbackBroadcaster:
    """Fallback pure-Python mDNS broadcaster when avahi-daemon is unavailable."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self._azc = None
        self._infos: list = []
        self.active = False

    async def start(
        self,
        *,
        make_and_model: str | None = None,
        supports_color: bool | None = None,
        supports_duplex: bool | None = None,
    ) -> None:
        if not self.cfg.enable_mdns or self.cfg.avahi_active:
            return
        try:
            from zeroconf import ServiceInfo
            from zeroconf.asyncio import AsyncZeroconf

            net = detect_network_info()
            lan_ip = net["lan_ip"]
            if lan_ip == "127.0.0.1":
                logger.info("Skipping zeroconf fallback on loopback-only host")
                return

            txt = {
                k.encode("utf-8"): v.encode("utf-8")
                for k, v in build_mdns_txt_records(
                    self.cfg,
                    lan_ip,
                    make_and_model=make_and_model,
                    supports_color=supports_color,
                    supports_duplex=supports_duplex,
                ).items()
            }
            safe_host = net["hostname"].split(".")[0] or "paper-printer"
            server_name = f"{safe_host}.local."
            addr = socket.inet_aton(lan_ip)

            self._azc = AsyncZeroconf()
            primary = ServiceInfo(
                type_="_ipp._tcp.local.",
                name=f"{self.cfg.printer_name}._ipp._tcp.local.",
                addresses=[addr],
                port=self.cfg.cups_port,
                properties=txt,
                server=server_name,
            )
            await self._azc.async_register_service(primary, allow_name_change=True)
            self._infos.append(primary)

            try:
                subtype_info = ServiceInfo(
                    type_="_universal._sub._ipp._tcp.local.",
                    name=f"{self.cfg.printer_name}._universal._sub._ipp._tcp.local.",
                    addresses=[addr],
                    port=self.cfg.cups_port,
                    properties=txt,
                    server=server_name,
                )
                await self._azc.async_register_service(subtype_info, allow_name_change=True)
                self._infos.append(subtype_info)
            except Exception as sub_exc:
                logger.debug("Optional zeroconf subtype registration skipped: %s", sub_exc)

            self.active = True
            logger.info(
                "Python zeroconf fallback advertising '%s' on %s:%s",
                self.cfg.printer_name,
                lan_ip,
                self.cfg.cups_port,
            )
        except Exception as exc:
            logger.warning("Zeroconf fallback could not start: %s", exc)
            self.active = False

    async def stop(self) -> None:
        if self._azc is not None:
            try:
                for info in self._infos:
                    await self._azc.async_unregister_service(info)
                await self._azc.async_close()
            except Exception as exc:
                logger.debug("Error closing zeroconf: %s", exc)
            finally:
                self._azc = None
                self._infos.clear()
                self.active = False
