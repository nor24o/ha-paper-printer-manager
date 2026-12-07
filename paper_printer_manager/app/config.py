"""Configuration loader for Home Assistant Add-on and standalone Docker/local runs."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import socket
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")

VIRTUAL_IFACE_PREFIXES = (
    "lo",
    "hassio",
    "docker",
    "veth",
    "br-",
    "virbr",
    "cni",
    "flannel",
    "kube",
    "calico",
    "podman",
    "tailscale",
    "wg",
    "tun",
    "tap",
    "utun",
    "zt",
)


def is_virtual_interface(ifname: str) -> bool:
    """Return True for loopback, Docker/HA bridge, veth, or VPN tunnel interfaces."""
    name = (ifname or "").strip().lower()
    if not name:
        return True
    return any(name == p or name.startswith(p) for p in VIRTUAL_IFACE_PREFIXES)


def detect_lan_interfaces(primary_lan_ip: str | None = None) -> list[str]:
    """Return real physical/LAN Linux interface names that carry non-loopback, non-VPN IPv4 addresses."""
    ifaces: list[str] = []
    primary_iface: str | None = None

    try:
        import fcntl
        import struct

        net_dir = Path("/sys/class/net")
        if net_dir.exists():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                for iface_path in sorted(net_dir.iterdir(), key=lambda p: p.name):
                    ifname = iface_path.name
                    if is_virtual_interface(ifname):
                        continue
                    try:
                        operstate = (iface_path / "operstate").read_text(encoding="utf-8").strip().lower()
                    except OSError:
                        operstate = "unknown"
                    if operstate not in ("up", "unknown"):
                        continue
                    try:
                        res = fcntl.ioctl(
                            sock.fileno(),
                            0x8915,  # SIOCGIFADDR
                            struct.pack("256s", ifname[:15].encode("utf-8")),
                        )
                        ip_str = socket.inet_ntoa(res[20:24])
                        ip_obj = ipaddress.ip_address(ip_str)
                    except (OSError, ValueError):
                        continue
                    if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj in TAILSCALE_CGNAT:
                        continue
                    if primary_lan_ip and ip_str == primary_lan_ip:
                        primary_iface = ifname
                    elif ifname not in ifaces:
                        ifaces.append(ifname)
            finally:
                sock.close()
    except ImportError:
        pass

    if primary_iface:
        ifaces.insert(0, primary_iface)
    return ifaces


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in {"1", "true", "yes", "on"}:
        return True
    if s in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_int(value: Any, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def detect_network_info() -> dict[str, Any]:
    """Detect LAN IP, Tailscale IP (100.64.0.0/10), and local hostname."""
    hostname = socket.gethostname()
    lan_ips: list[str] = []
    tailscale_ips: list[str] = []

    # Primary outbound IP trick (does not transmit any packet)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            primary = sock.getsockname()[0]
            ip_obj = ipaddress.ip_address(primary)
            if ip_obj in TAILSCALE_CGNAT:
                tailscale_ips.append(primary)
            elif not ip_obj.is_loopback:
                lan_ips.append(primary)
    except OSError:
        pass

    # Enumerate local IPv4 addresses via getaddrinfo and /proc/net/fib_trie if on Linux
    candidates: set[str] = set()
    try:
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            candidates.add(info[4][0])
    except OSError:
        pass

    # Inspect Linux interfaces directly if available (captures tailscale0 even without DNS)
    try:
        import fcntl
        import struct

        net_dir = Path("/sys/class/net")
        if net_dir.exists():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                for iface_path in net_dir.iterdir():
                    ifname = iface_path.name
                    if ifname == "lo":
                        continue
                    try:
                        res = fcntl.ioctl(
                            sock.fileno(),
                            0x8915,  # SIOCGIFADDR
                            struct.pack("256s", ifname[:15].encode("utf-8")),
                        )
                        ip_str = socket.inet_ntoa(res[20:24])
                        candidates.add(ip_str)
                    except OSError:
                        continue
            finally:
                sock.close()
    except ImportError:
        pass

    for addr in sorted(candidates):
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip_obj.is_loopback or ip_obj.is_link_local:
            continue
        if ip_obj in TAILSCALE_CGNAT:
            if addr not in tailscale_ips:
                tailscale_ips.append(addr)
        elif ip_obj.is_private:
            if addr not in lan_ips:
                lan_ips.append(addr)

    lan_ip = lan_ips[0] if lan_ips else "127.0.0.1"
    return {
        "hostname": hostname,
        "lan_ip": lan_ip,
        "lan_ips": lan_ips,
        "lan_interfaces": detect_lan_interfaces(lan_ip),
        "tailscale_ip": tailscale_ips[0] if tailscale_ips else None,
        "tailscale_ips": tailscale_ips,
    }


def is_tailscale_ip(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host.strip()) in TAILSCALE_CGNAT
    except ValueError:
        return False


@dataclass
class AppConfig:
    printer_host: str = "192.168.1.50"
    printer_uri: str = ""
    printer_name: str = "Network Printer (Manager)"
    queue_name: str = "paper_printer"
    printer_location: str = "Home Office"
    printer_color_mode: str = "auto"
    printer_duplex_mode: str = "auto"
    web_port: int = 8099
    cups_port: int = 631
    enable_mdns: bool = True
    snmp_enabled: bool = True
    snmp_community: str = "public"
    escl_enabled: bool = True
    escl_scheme: str = "http"
    escl_port: int = 80
    scans_storage_mode: str = "local"
    scans_dir: Path = field(default_factory=lambda: Path("/share/scans"))
    remote_ftp_host: str = ""
    remote_ftp_port: int = 21
    remote_ftp_username: str = ""
    remote_ftp_password: str = ""
    remote_ftp_dir: str = "/"
    remote_ftp_tls: bool = False
    remote_ftp_passive: bool = True
    data_dir: Path = field(default_factory=lambda: Path("/data"))
    ftp_enabled: bool = True
    ftp_port: int = 2121
    ftp_username: str = "scanner"
    ftp_password: str = "scanpass"
    ftp_passive_ports: str = "30000-30020"
    archive_enabled: bool = True
    archive_max_jobs: int = 250
    archive_max_mb: int = 500
    hold_new_jobs_by_default: bool = False
    poll_interval_seconds: int = 15
    api_token: str = ""
    log_level: str = "info"
    supervisor_token: str = ""
    avahi_active: bool = False
    cups_spool_dir: Path = field(default_factory=lambda: Path("/var/spool/cups"))

    @property
    def effective_printer_uri(self) -> str:
        if self.printer_uri.strip():
            return self.printer_uri.strip()
        return f"ipp://{self.printer_host}:631/ipp/print"

    @property
    def brother_ipp_url(self) -> str:
        uri = self.effective_printer_uri
        if uri.startswith("ipp://"):
            return "http://" + uri[len("ipp://") :]
        if uri.startswith("ipps://"):
            return "https://" + uri[len("ipps://") :]
        return f"http://{self.printer_host}:631/ipp/print"

    @property
    def cups_base_url(self) -> str:
        return f"http://127.0.0.1:{self.cups_port}"

    @property
    def cups_queue_url(self) -> str:
        return f"http://127.0.0.1:{self.cups_port}/printers/{self.queue_name}"

    @property
    def escl_base_url(self) -> str:
        return f"{self.escl_scheme}://{self.printer_host}:{self.escl_port}/eSCL"

    @property
    def use_remote_ftp_scans(self) -> bool:
        return self.scans_storage_mode == "remote_ftp"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "paper_printer_manager.db"

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def thumbnails_dir(self) -> Path:
        return self.data_dir / "thumbnails"

    @property
    def cups_persist_dir(self) -> Path:
        return self.data_dir / "cups"

    @property
    def printer_uuid(self) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"ppm.{self.queue_name}.{self.printer_host}"))

    def passive_port_range(self) -> tuple[int, int]:
        raw = (self.ftp_passive_ports or "30000-30020").strip()
        if "-" in raw:
            parts = raw.split("-", 1)
            start = _parse_int(parts[0], 30000)
            end = _parse_int(parts[1], 30020)
            if 1024 <= start <= end <= 65535:
                return start, end
        return 30000, 30020

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.thumbnails_dir.mkdir(parents=True, exist_ok=True)
        self.cups_persist_dir.mkdir(parents=True, exist_ok=True)
        self.scans_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def load(cls, options_path: Path | None = None) -> "AppConfig":
        """Load from HA /data/options.json first, then overlay environment variables."""
        opts: dict[str, Any] = {}
        opt_file = options_path or Path(os.environ.get("OPTIONS_FILE", "/data/options.json"))
        if opt_file.exists():
            try:
                opts = json.loads(opt_file.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("Failed to parse %s: %s", opt_file, exc)

        def get_val(key: str, default: Any) -> Any:
            env_key = key.upper()
            if env_key in os.environ and os.environ[env_key] != "":
                return os.environ[env_key]
            if key in opts and opts[key] is not None:
                return opts[key]
            return default

        data_dir = Path(str(get_val("data_dir", "/data")))
        scans_dir = Path(str(get_val("scans_dir", "/share/scans")))
        spool_dir = Path(str(get_val("cups_spool_dir", "/var/spool/cups")))

        cfg = cls(
            printer_host=str(get_val("printer_host", "192.168.1.50")).strip(),
            printer_uri=str(get_val("printer_uri", "")).strip(),
            printer_name=str(get_val("printer_name", "Network Printer (Manager)")).strip(),
            queue_name=str(get_val("queue_name", "paper_printer")).strip(),
            printer_location=str(get_val("printer_location", "Home Office")).strip(),
            printer_color_mode=str(get_val("printer_color_mode", "auto")).strip().lower() or "auto",
            printer_duplex_mode=str(get_val("printer_duplex_mode", "auto")).strip().lower() or "auto",
            web_port=_parse_int(get_val("web_port", 8099), 8099),
            cups_port=_parse_int(get_val("cups_port", 631), 631),
            enable_mdns=_parse_bool(get_val("enable_mdns", True), True),
            snmp_enabled=_parse_bool(get_val("snmp_enabled", True), True),
            snmp_community=str(get_val("snmp_community", "public")).strip(),
            escl_enabled=_parse_bool(get_val("escl_enabled", True), True),
            escl_scheme=str(get_val("escl_scheme", "http")).strip().lower() or "http",
            escl_port=_parse_int(get_val("escl_port", 80), 80),
            scans_storage_mode=str(get_val("scans_storage_mode", "local")).strip().lower() or "local",
            scans_dir=scans_dir,
            remote_ftp_host=str(get_val("remote_ftp_host", "")).strip(),
            remote_ftp_port=_parse_int(get_val("remote_ftp_port", 21), 21),
            remote_ftp_username=str(get_val("remote_ftp_username", "")).strip(),
            remote_ftp_password=str(get_val("remote_ftp_password", "")),
            remote_ftp_dir=str(get_val("remote_ftp_dir", "/")).strip() or "/",
            remote_ftp_tls=_parse_bool(get_val("remote_ftp_tls", False), False),
            remote_ftp_passive=_parse_bool(get_val("remote_ftp_passive", True), True),
            data_dir=data_dir,
            ftp_enabled=_parse_bool(get_val("ftp_enabled", True), True),
            ftp_port=_parse_int(get_val("ftp_port", 2121), 2121),
            ftp_username=str(get_val("ftp_username", "scanner")).strip(),
            ftp_password=str(get_val("ftp_password", "scanpass")),
            ftp_passive_ports=str(get_val("ftp_passive_ports", "30000-30020")).strip(),
            archive_enabled=_parse_bool(get_val("archive_enabled", True), True),
            archive_max_jobs=_parse_int(get_val("archive_max_jobs", 250), 250),
            archive_max_mb=_parse_int(get_val("archive_max_mb", 500), 500),
            hold_new_jobs_by_default=_parse_bool(get_val("hold_new_jobs_by_default", False), False),
            poll_interval_seconds=max(5, _parse_int(get_val("poll_interval_seconds", 15), 15)),
            api_token=str(get_val("api_token", "")).strip(),
            log_level=str(get_val("log_level", "info")).strip().lower(),
            supervisor_token=os.environ.get("SUPERVISOR_TOKEN", "").strip(),
            avahi_active=_parse_bool(os.environ.get("AVAHI_ACTIVE", False), False),
            cups_spool_dir=spool_dir,
        )
        return cfg


async def query_supervisor_ingress_port(supervisor_token: str) -> int | None:
    """When running as an HA Add-on with host_network + ingress_port: 0, query Supervisor for assigned port."""
    if not supervisor_token:
        return None
    headers = {"Authorization": f"Bearer {supervisor_token}"}
    for base in ("http://supervisor", "http://172.30.32.2"):
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{base}/addons/self/info", headers=headers)
                if resp.status_code == 200:
                    payload = resp.json()
                    port = payload.get("data", {}).get("ingress_port")
                    if isinstance(port, int) and port > 0:
                        return port
        except Exception as exc:
            logger.debug("Supervisor query via %s failed: %s", base, exc)
    logger.warning("Could not query Supervisor ingress_port via supervisor DNS or 172.30.32.2")
    return None
