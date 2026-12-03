# Paper Printer Manager

Universal Central Print & Scan Manager for **any network printer** (Brother, HP, Canon, Epson, Xerox, Kyocera, Ricoh, Samsung — IPP Everywhere, AirPrint, Mopria, JetDirect `socket://9100`, SNMP Printer-MIB, and AirScan/eSCL).

## Key Capabilities

- **Universal Printer Support + LAN Discovery:** Connects driverlessly via **IPP Everywhere** (with auto-probing for `/ipp/print`, `/ipp/printer`, `/ipp`, `/` and multi-vendor fallback drivers including `brlaser`, `escpr`, `splix`, Generic PDF/PCL). Includes a built-in **Scan Network for Printers** tool to discover printers on your LAN.
- **Native Android / iOS / Windows / macOS Discovery:** Broadcasts a driverless Mopria + AirPrint queue (`_ipp._tcp` + `_universal._sub._ipp._tcp`) via Avahi mDNS so Android's built-in **Default Print Service** detects your managed printer automatically on Wi-Fi.
- **Fast Remote Printing over Tailscale & HA Ingress:**
  - Open **Print Manager** in the Home Assistant sidebar from anywhere.
  - Open `http://<tailscale-ip>:8099` directly for a frosted glass mobile PWA interface.
  - Add `<tailscale-ip>/printers/<queue_name>` in Android **Default Print Service → Add printer by IP address** to print natively from anywhere over Tailscale.
- **Queue Control & Complete Print History:** Pause/resume queue, optional *Hold for Approval* mode, full SQLite print log, archived file previews, color/mono selection, and 1-click **Reprint**.
- **Universal Supplies & Hardware Telemetry:** Auto-detects mono & color ink/toner/drum/fuser/belt supplies, LCD status, and lifetime page counters via IPP + RFC 3805 SNMP Printer-MIB (plus enhanced Brother TLV decoding).
- **Local or External Remote FTP Scans + AirScan (eSCL):** Browse, preview, download/ZIP, rename, delete, or reprint scans from either a local HA folder (`/share/scans`) or an external FTP/FTPS server IP, plus trigger remote Flatbed/ADF scans over AirScan/eSCL.

## Configuration

| Option | Default | Description |
| --- | --- | --- |
| `printer_host` | `192.168.1.50` | IP or hostname of your Brother DCP-L2550DN |
| `printer_uri` | `""` | Optional full CUPS URI override (defaults to `ipp://<printer_host>:631/ipp/print`) |
| `printer_name` | `Brother DCP-L2550DN (Manager)` | Friendly name broadcast to Android / AirPrint / OS |
| `queue_name` | `brother_dcp_l2550dn` | CUPS queue identifier used in IPP URLs |
| `web_port` | `8099` | Direct HTTP port for fast Tailscale/LAN Web UI & API (`0` to disable) |
| `cups_port` | `631` | CUPS/IPP port for Android, iOS, Windows, macOS, and Tailscale native printing |
| `enable_mdns` | `true` | Advertise Mopria/AirPrint mDNS service on LAN |
| `scans_storage_mode` | `local` | `local` (uses `scans_dir` + optional embedded FTP receiver) or `remote_ftp` (connects to an external FTP/FTPS server where your scans are stored) |
| `scans_dir` | `/share/scans` | Local directory exposed in `local` mode |
| `remote_ftp_host` | `""` | External FTP server IP/hostname when `scans_storage_mode: remote_ftp` (e.g. `192.168.1.100`) |
| `remote_ftp_port` | `21` | External FTP server port |
| `remote_ftp_username` / `remote_ftp_password` | `""` | Credentials for the external FTP server (leave empty for anonymous) |
| `remote_ftp_dir` | `/` | Remote directory on the external FTP server where scans live (e.g. `/scans`) |
| `remote_ftp_tls` / `remote_ftp_passive` | `false` / `true` | Enable Explicit FTPS (`TLS`) or passive (`PASV`) mode for external FTP |
| `ftp_enabled` | `true` | Run embedded FTP receiver in `local` mode for Brother's physical Scan-to-FTP button |
| `archive_enabled` | `true` | Save a copy of printed documents for preview and 1-click reprint |
| `hold_new_jobs_by_default` | `false` | Hold incoming jobs until manually approved & released |
| `api_token` | `""` | Optional Bearer token for external API calls (HA Ingress is always allowed) |
