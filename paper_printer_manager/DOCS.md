# Paper Printer Manager (Brother DCP-L2550DN)

Central Print & Scan Manager for the **Brother DCP-L2550DN** series.

## Key Capabilities

- **Native Android / iOS / Windows / macOS Discovery:** Broadcasts a driverless Mopria + AirPrint queue (`_ipp._tcp` + `_universal._sub._ipp._tcp`) via Avahi mDNS so Android's built-in **Default Print Service** detects `Brother DCP-L2550DN (Manager)` automatically on Wi-Fi.
- **Fast Remote Printing over Tailscale & HA Ingress:**
  - Open **Print Manager** in the Home Assistant sidebar from anywhere (Companion App, Nabu Casa, Cloudflare, Tailscale).
  - Open `http://<tailscale-ip>:8099` directly for an ultra-fast mobile PWA interface.
  - Add `<tailscale-ip>/printers/brother_dcp_l2550dn` in Android **Default Print Service -> Add printer by IP address** to print natively from anywhere over Tailscale.
- **Queue Control & Complete Print History:** Pause/resume queue, optional *Hold for Approval* mode, full SQLite print log (title, source device/IP, pages, copies, duplex, status), archived file previews, and 1-click **Reprint**.
- **Brother DCP-L2550DN Hardware Telemetry:** Live status, LCD message, toner %, drum life %, and lifetime page counter via IPP + SNMP.
- **Exposed Scans Folder + Remote Scan + Physical Scan Button:**
  - Browse, preview (PDF & images), download, rename, delete, or reprint files from `scans_dir` (default `/share/scans`).
  - Trigger flatbed or multi-page ADF scans over the network via **AirScan / eSCL**.
  - Built-in lightweight **FTP Receiver** (default port `2121`) so pressing the physical **Scan -> to FTP** button on the Brother DCP-L2550DN deposits scans straight into your scans folder.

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
