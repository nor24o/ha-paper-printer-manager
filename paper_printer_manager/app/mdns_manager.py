"""Avahi XML generator & Python zeroconf fallback for native Android (Mopria) + iOS (AirPrint) discovery."""

from __future__ import annotations

import logging
import socket
from pathlib import Path
from xml.sax.saxutils import escape

from .config import AppConfig, detect_network_info

logger = logging.getLogger(__name__)

AVAHI_SERVICE_PATH = Path("/etc/avahi/services/paper-printer-manager.service")


def build_mdns_txt_records(cfg: AppConfig, lan_ip: str | None = None) -> dict[str, str]:
    """Return RFC 6763 / Mopria / AirPrint TXT records for Brother DCP-L2550DN central manager."""
    host_ip = lan_ip or detect_network_info()["lan_ip"]
    admin_url = (
        f"http://{host_ip}:{cfg.web_port}/"
        if cfg.web_port > 0
        else f"http://{host_ip}:{cfg.cups_port}/printers/{cfg.queue_name}"
    )
    return {
        "txtvers": "1",
        "qtotal": "1",
        "priority": "20",
        "rp": f"printers/{cfg.queue_name}",
        "ty": cfg.printer_name,
        "note": cfg.printer_location,
        "product": "(Brother DCP-L2550DN series)",
        "usb_MFG": "Brother",
        "usb_MDL": "DCP-L2550DN series",
        "pdl": "application/octet-stream,application/pdf,application/postscript,image/jpeg,image/png,image/pwg-raster,image/urf",
        "URF": "W8,SRGB24,CP1,RS600,DM1,PQ4",
        "Color": "F",
        "Duplex": "T",
        "Copies": "T",
        "Collate": "T",
        "Scan": "T" if cfg.escl_enabled else "F",
        "PaperMax": "legal-A4",
        "kind": "document,envelope,photo",
        "UUID": cfg.printer_uuid,
        "adminurl": admin_url,
    }


def render_avahi_service_xml(cfg: AppConfig, lan_ip: str | None = None) -> str:
    """Render an Avahi .service XML file advertising _ipp._tcp and _universal._sub._ipp._tcp."""
    txt = build_mdns_txt_records(cfg, lan_ip=lan_ip)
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


def write_avahi_service_file(cfg: AppConfig, path: Path = AVAHI_SERVICE_PATH) -> Path | None:
    """Write the Avahi XML service file if the directory exists or can be created."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        xml_content = render_avahi_service_xml(cfg)
        path.write_text(xml_content, encoding="utf-8")
        logger.info("Wrote Avahi Mopria/AirPrint service XML to %s", path)
        return path
    except OSError as exc:
        logger.warning("Could not write Avahi service file %s: %s", path, exc)
        return None


class ZeroconfFallbackBroadcaster:
    """Fallback pure-Python mDNS broadcaster when avahi-daemon is unavailable."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self._azc = None
        self._infos: list = []
        self.active = False

    async def start(self) -> None:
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

            txt = {k.encode("utf-8"): v.encode("utf-8") for k, v in build_mdns_txt_records(self.cfg, lan_ip).items()}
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

            # Register Mopria / AirPrint universal subtype pointer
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
