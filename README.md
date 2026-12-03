# Paper Printer Manager — Universal Central Print & Scan Manager for Home Assistant

A complete **Home Assistant Add-on** + **Companion Home Assistant Integration** (plus standalone Docker Compose support) that acts as a central manager, spooler, and scan hub in front of **any network printer** (Brother, HP, Canon, Epson, Xerox, Kyocera, Ricoh, Samsung — IPP Everywhere, AirPrint, Mopria, JetDirect `socket://9100`, SNMP Printer-MIB, and AirScan/eSCL).

## What It Does

1. **Universal Multi-Brand Compatibility + LAN Printer Discovery:**
   - Uses **IPP Everywhere** driverless printing (auto-probing `/ipp/print`, `/ipp/printer`, `/ipp`, `/`) with multi-vendor fallback drivers (`brlaser`, `escpr`, `splix`, Generic PDF/PCL).
   - Auto-detects **Color vs Monochrome**, **Duplex**, printer model, and **all ink/toner/drum/belt/fuser supplies** via IPP + RFC 3805 SNMP Printer-MIB (plus enhanced Brother TLV decoding).
   - Built-in **Scan Network for Printers** tool in the **Devices & Tailscale** tab discovers IPP/AirPrint/Mopria printers on your LAN.
2. **Native Android, iOS, Windows, macOS & Linux Printing (Local Wi-Fi + Tailscale):**
   - Runs a centralized **CUPS** IPP spooler with **Avahi mDNS** broadcasting `_ipp._tcp` and the Mopria/AirPrint subtype `_universal._sub._ipp._tcp` on your host network.
   - **Android's built-in Default Print Service** automatically discovers your managed printer on Wi-Fi — no third-party printer app required.
   - **Remote Native Printing over Tailscale:** Add `<tailscale-ip>/printers/<queue_name>` once in Android's **Default Print Service → Add printer by IP address** (or on Windows/macOS/Linux) and print natively from anywhere over Tailscale.
3. **Frosted Glass Web UI Everywhere (HA Ingress + Direct Tailscale PWA):**
   - Embedded directly in your **Home Assistant sidebar** via Ingress (works via HA Companion App, Nabu Casa, reverse proxy, or Tailscale).
   - Also serves a direct lightweight **PWA** on port `8099` (`http://<tailscale-ip>:8099/`) for instant uploads, queue checks, and scan browsing over Tailscale.
4. **Central Queue Control, History & File Archive:**
   - Every print job (from Android, Tailscale, Windows, macOS, Web UI, or Home Assistant automations) is captured and logged in **SQLite** with title, source device/IP, pages, copies, duplex mode, status, and timestamps.
   - **Pause / Resume Queue** and optional **Hold New Jobs for Approval** mode (incoming jobs pause cleanly until you tap **Approve & Print**).
   - Archives printed documents (with configurable max job count & MB retention limits) for **inline preview**, download, and **1-click Reprint** (with Color/Mono & Duplex controls).
5. **Exposed Scans Storage (Local Folder OR External FTP/FTPS Server) + AirScan (eSCL):**
   - Point Scans either at a local HA folder (`/share/scans`, `/media/scans`) with an optional embedded FTP receiver, **or** directly at an **external FTP/FTPS server IP** where your scans are stored.
   - Browse with cached thumbnails, inline PDF/image viewer, search, sort, rename, delete, multi-file ZIP download, and 1-click **Print Scan**.
   - Trigger **Flatbed** or **Multi-Page ADF** scans remotely via **AirScan / eSCL** (automatically saved to local storage or uploaded straight to your external FTP server).

---

## Project Layout

- `paper_printer_manager/` — Home Assistant Add-on (Dockerfile, `config.yaml`, CUPS + Avahi + FastAPI + PWA UI)
- `custom_components/paper_printer_manager/` — Companion Home Assistant Custom Integration (sensors, binary sensors, switches, buttons, services)
- `docker-compose.yml` — Standalone Docker Compose deployment (for HA Container or non-HAOS servers)
- `repository.yaml` & `hacs.json` — Home Assistant Add-on repository & HACS metadata

---

## Installation

### Option 1: Home Assistant OS / Supervised (Add-on)

1. Open Home Assistant → **Settings → Add-ons → Add-on Store → ⋮ (top right) → Repositories**.
2. Add this repository URL:
   ```text
   https://github.com/nor24o/ha-paper-printer-manager
   ```
3. Refresh the Add-on Store, open **Paper Printer Manager**, and click **Install**.
4. **Configure** in the **Configuration** tab:
   - Set `printer_host` to your Brother DCP-L2550DN IP address (e.g., `192.168.1.50`).
   - **If your scans live on an external FTP server:** set `scans_storage_mode: remote_ftp`, enter `remote_ftp_host` (complete server IP), `remote_ftp_port` (usually `21`), `remote_ftp_username`, `remote_ftp_password`, and `remote_ftp_dir` (e.g., `/scans`).
   - **If you want HA to store scans locally:** leave `scans_storage_mode: local`, choose `scans_dir` (`/share/scans` or `/media/scans`), and optionally adjust the embedded FTP receiver credentials (`ftp_username` / `ftp_password`).
5. Click **Start** and toggle **Show in sidebar** (`Print Manager`).

### Option 2: Standalone Docker Compose (HA Container / Linux Host)

```bash
# Edit PRINTER_HOST in docker-compose.yml first
docker compose up -d --build
```

Open `http://<host-ip>:8099/` (or `http://<tailscale-ip>:8099/`).

### Installing the Companion Home Assistant Integration

1. Copy `custom_components/paper_printer_manager/` into your Home Assistant `config/custom_components/paper_printer_manager/` directory (or add this repository as a custom repo in **HACS**).
2. Restart Home Assistant.
3. Go to **Settings → Devices & Services → Add Integration → Paper Printer Manager**.
4. Enter the manager URL (e.g., `http://localhost:8099` when running as an add-on on the same HA host, or `http://<host-or-tailscale-ip>:8099`).

---

## Connecting Devices (Android Native & Tailscale)

### 1. Android Native Printing on Local Wi-Fi (Auto-Discovered)
1. On Android, go to **Settings → Connected devices → Connection preferences → Printing → Default Print Service** and make sure it is **On**.
2. In any app (Chrome, PDF reader, Gallery, Gmail), tap **Print**.
3. Select **`Brother DCP-L2550DN (Manager)`** — discovered automatically via Avahi mDNS (`_ipp._tcp` + `_universal._sub._ipp._tcp`).

### 2. Android Native Printing Remotely over Tailscale
mDNS does not cross Tailscale tunnels, so add the manager once by Tailscale IP:
1. Ensure **Tailscale** is running on your Home Assistant host (e.g., official Tailscale HA Add-on) and your Android phone.
2. Open the **Android & Tailscale** tab inside the Print Manager Web UI to copy your auto-detected Android path:
   ```text
   <your-ha-tailscale-ip>/printers/brother_dcp_l2550dn
   ```
3. On Android, open **Settings → Connected devices → Connection preferences → Printing → Default Print Service → ⋮ → Add printer → Add printer by IP address**.
4. Paste `<your-ha-tailscale-ip>/printers/brother_dcp_l2550dn` and tap **Add**.
5. You can now hit **Print** natively from any Android app anywhere in the world over Tailscale!

### 3. Brother DCP-L2550DN Physical "Scan to FTP" Button
1. Open your Brother printer's web console (`http://<printer-ip>`).
2. Navigate to **Scan → Scan to FTP → Profile 1**.
3. Configure:
   - **Host Address:** Your Home Assistant LAN IP (shown in the **Android & Tailscale** tab)
   - **Port Number:** `2121` (default `ftp_port`)
   - **Username / Password:** Values from add-on config (default `scanner` / `scanpass`)
   - **Store Directory:** `/`
   - **Passive Mode:** **On**
4. Pressing **Scan → to FTP** on the Brother printer saves directly to `scans_dir` and triggers a Home Assistant event (`paper_printer_manager_scan_received`).

---

## Home Assistant Automation Examples

### Notify your phone when a new scan arrives
```yaml
automation:
  - alias: "Notify on New Brother Scan"
    trigger:
      - platform: event
        event_type: paper_printer_manager_scan_received
    action:
      - service: notify.mobile_app_my_phone
        data:
          title: "New Scan Ready"
          message: "Saved {{ trigger.event.data.primary_file | default(trigger.event.data.rel_path) }}"
          data:
            clickAction: "/paper_printer_manager"
```

### Print a shopping list or note via service call
```yaml
service: paper_printer_manager.print_text
data:
  title: "Weekend Groceries"
  text: |
    - Milk
    - Coffee beans
    - A4 Printer Paper
  copies: 1
```
