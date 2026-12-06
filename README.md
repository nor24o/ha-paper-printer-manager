# Paper Printer Manager

**Universal Multi-Printer Central Print & Scan Manager for Home Assistant.**

This repository contains **two components** that work together from the same GitHub URL (`https://github.com/nor24o/ha-paper-printer-manager`):
1. **[Part 1: Home Assistant Add-on](#part-1-home-assistant-add-on)** — The central print spooler, Android/AirPrint mDNS hub, Tailscale remote print server, frosted-glass Web UI, print history/archive, and local/remote-FTP scans manager.
2. **[Part 2: Home Assistant Integration (HACS)](#part-2-home-assistant-integration-hacs)** — The companion HACS custom integration that exposes each managed printer as a native Home Assistant device with sensors, switches, buttons, and print/scan services.

Works with **Brother, HP, Canon, Epson, Xerox, Kyocera, Ricoh, Samsung**, and virtually any network printer supporting **IPP Everywhere / AirPrint / Mopria**, **JetDirect (`socket://9100`)**, **SNMP Printer-MIB**, or **AirScan (eSCL)**.

---

## Part 1: Home Assistant Add-on

### What the Add-on Does
- **Multi-Printer Fleet Management:** Manage multiple network printers from one add-on — add, edit, set default, or remove printers live from the Web UI with **no restart required**, or click **`+ Add to Manager`** on any printer found by the built-in **🔎 Scan Network for Printers** mDNS discovery tool.
- **Automatic Printer & Capability Detection:**
  - **IPP `Get-Printer-Attributes`:** Auto-probes `/ipp/print`, `/ipp/printer`, `/ipp`, and `/` on port `631` to detect model, color/mono, duplex, and supplies, then configures driverless **IPP Everywhere** (`lpadmin -m everywhere`) with multi-vendor fallback drivers (`brlaser`, `escpr`, `splix`, Generic PDF/PCL).
  - **SNMP v2c Printer-MIB (RFC 3805) + Brother TLV:** Reads model name, LCD text, lifetime page counter, and up to 6 supply levels (CMYK ink/toner, drum, belt, fuser) across brands — plus Brother's proprietary `brInfoMaintenance` TLV automatically when present.
  - **AirScan / eSCL:** Reads scanner status, Flatbed/ADF capabilities, and ADF paper-loaded state.
- **Native Android & Apple Discovery (No Extra App Needed):** Runs CUPS on `host_network: true` with per-printer **Avahi mDNS** (`_ipp._tcp` + `_universal._sub._ipp._tcp` Mopria/AirPrint subtype, plus Python `zeroconf` fallback). Android's built-in **Default Print Service** and iOS/macOS discover every managed printer automatically on Wi-Fi.
- **Fast Remote Printing via Tailscale & HA Ingress:**
  - Embedded directly in your Home Assistant sidebar (**Print Manager**) via Ingress.
  - Serves a fast frosted-glass **PWA** directly on port `8099` (`http://<tailscale-ip>:8099/`).
  - Print natively from Android, Windows, macOS, or Linux over **Tailscale** via `<tailscale-ip>/printers/<queue_name>`.
- **Queue Control, History, On-Device Tracking & File Archival:** Full SQLite print log (title, printer, source device/IP, pages, copies, duplex, status), **Pause/Resume Queue**, optional **Hold-for-Approval** mode, inline PDF/image preview, and **1-click Reprint** (including cross-printer reprinting). Even operations performed **directly on the physical printer** (keypad **Copy**, **Scan**, test pages, USB or direct LAN prints bypassing CUPS, cover open/paper alerts) are automatically detected via hardware SNMP page/scan counter deltas, LCD text, and physical IPP job peeking — updating Print History, Today's Pages, Activity, and Home Assistant sensors in real time (with 3-second adaptive fast polling while active).
- **Unified Scans Hub (Local Folder OR External FTP/FTPS Server):**
  - **`local` mode:** Exposes `/share/scans` or `/media/scans` + optional embedded FTP receiver (port `2121`) for a printer's physical **Scan → to FTP** button.
  - **`remote_ftp` mode:** Connects directly as an **FTP / FTPS client** to an external server IP (NAS, Windows/Linux server, etc.) to browse, thumbnail, preview, ZIP-download, rename, delete, print, and upload AirScan/eSCL scans.

### Install the Add-on (HA OS / Supervised)

1. In Home Assistant, go to **Settings → Add-ons → Add-on Store → ⋮ (top right) → Repositories**.
2. Add:
   ```text
   https://github.com/nor24o/ha-paper-printer-manager
   ```
3. Click **Add**, close the dialog, refresh (**⋮ → Check for updates**), open **Paper Printer Manager**, and click **Install**.
4. In the **Configuration** tab:
   - Set **`printer_host`** to your first printer's LAN IP (e.g. `192.168.1.50`).
   - **External FTP scans server:** set `scans_storage_mode: remote_ftp`, and fill in `remote_ftp_host` (full server IP), `remote_ftp_port` (`21`), `remote_ftp_username`, `remote_ftp_password`, and `remote_ftp_dir` (e.g. `/scans`).
   - **Local HA scans folder:** leave `scans_storage_mode: local` and set `scans_dir` (`/share/scans` or `/media/scans`).
5. Click **Save**, go to **Info**, enable **Start on boot**, **Watchdog**, and **Show in sidebar**, then click **Start**.
6. To add more printers later, open **Print Manager** in your sidebar and click **`+ Add Printer`** (or **🔎 Scan Network for Printers** in the **Printers & Tailscale** tab).

### Connecting Android & Tailscale
- **Local Wi-Fi (Android auto-discovery):** Enable **Settings → Connected devices → Connection preferences → Printing → Default Print Service**. Every managed printer appears automatically in Android's native Print dialog.
- **Remote over Tailscale (Android native print):** Copy the printer's Android path from the **Printers & Tailscale** tab (`<tailscale-ip>/printers/<queue_name>`), then open **Default Print Service → ⋮ → Add printer → Add printer by IP address** and paste it once.
- **Fast Mobile PWA over Tailscale:** Open `http://<tailscale-ip>:8099/` in Chrome and tap **Add to Home screen**.

### Standalone Docker Compose (Alternative for HA Container / Linux)
```bash
# Edit PRINTER_HOST (and optional REMOTE_FTP_* variables) in docker-compose.yml
docker compose up -d --build
```
Open `http://<host-ip>:8099/` or `http://<tailscale-ip>:8099/`.

---

## Part 2: Home Assistant Integration (HACS)

This repository is also a **HACS Custom Integration** (`custom_components/paper_printer_manager/` + `hacs.json`). It connects to the Paper Printer Manager add-on (or Docker container) and turns **each managed printer into its own native Home Assistant device**.

### Install via HACS (Recommended)

1. Open **HACS** in Home Assistant.
2. Click **⋮ (top right) → Custom repositories**.
3. Paste the repository URL:
   ```text
   https://github.com/nor24o/ha-paper-printer-manager
   ```
   Select Category: **Integration**, then click **Add**.
4. Search for **Paper Printer Manager** in HACS, click **Download**, and **restart Home Assistant**.
5. Go to **Settings → Devices & Services → Add Integration → Paper Printer Manager**.
6. Enter the manager URL (`http://localhost:8099` if the add-on runs on the same Home Assistant host, or `http://<host-or-tailscale-ip>:8099`).
   - If you manage **multiple printers**, the setup wizard will show a dropdown to choose which printer to add — repeat **Add Integration** to add each additional printer as its own Home Assistant device!

### Manual Integration Install (Without HACS)
Copy `custom_components/paper_printer_manager/` into your Home Assistant `config/custom_components/paper_printer_manager/` directory, restart Home Assistant, and add **Paper Printer Manager** under **Settings → Devices & Services**.

### Entities, Switches, Buttons, Services & Events Provided

| Category | Provided by the HACS Integration |
| --- | --- |
| **Sensors (11)** | Printer Status *(live state/operation)*, Last Device Operation *(physical Copy/Scan/Direct Print/Alert)*, Primary Toner/Ink % *(all CMYK/drum supplies in attributes)*, Drum Unit Life %, Lifetime Pages, Active Print Queue, Total Print Jobs, Pages Printed Today, Last Print Job *(source, pages, host, status)*, Scans Count, Latest Scan *(direct view & download URLs)* |
| **Binary Sensors (3)** | Printer Online, Printer Problem *(jam / out of paper / cover open / offline)*, ADF Paper Loaded |
| **Switches (2)** | Pause Print Queue, Hold Jobs for Approval |
| **Buttons (3)** | Scan Flatbed (PDF), Scan ADF Multi-Page (PDF), Refresh Printer Status |
| **Services (6)** | `paper_printer_manager.print_file` (local HA path or URL), `print_text`, `reprint_job`, `trigger_scan`, `cancel_job`, `release_job` |
| **HA Events** | `paper_printer_manager_device_operation`, `paper_printer_manager_scan_received`, `paper_printer_manager_print_submitted`, `paper_printer_manager_print_captured`, `paper_printer_manager_print_completed` |

### Automation Examples

#### Notify your phone when a new scan arrives
```yaml
automation:
  - alias: "Notify on New Scan"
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

#### Print a shopping list or note from Home Assistant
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

---

## Development & Automated Tests

- `paper_printer_manager/` — Home Assistant Add-on (CUPS, Avahi, FastAPI, SQLite, Remote FTP, AirScan/eSCL, Frosted Glass PWA UI)
- `custom_components/paper_printer_manager/` — HACS Home Assistant Custom Integration
- `docker-compose.yml` — Standalone Docker Compose setup
- `tests/` — Automated pytest suite (IPP, SNMP Printer-MIB & Brother TLV, Avahi XML, Scans & eSCL, live `pyftpdlib` remote FTP, multi-printer fleet CRUD & cross-printer reprint, API & manifests)

```bash
python -m venv .venv
.venv/bin/pip install -r paper_printer_manager/requirements.txt pytest pyyaml
.venv/bin/pytest -v tests
```

---

## 🇷🇴 Prezentare în Română

Repository-ul include **două componente** instalabile din același link GitHub (`https://github.com/nor24o/ha-paper-printer-manager`):

### 1. Add-on Home Assistant (Centralizator Printare & Scanare)
- **Multi-imprimantă & detecție automată:** Compatibil cu Brother, HP, Canon, Epson, Xerox, Kyocera, Ricoh, Samsung (IPP Everywhere, SNMP Printer-MIB, AirScan/eSCL). Scanează rețeaua locală și adaugă imprimante noi cu 1 click, fără restart.
- **Detectare nativă pe Android (Wi-Fi) & Tailscale:** Publică fiecare imprimantă prin Avahi mDNS (Mopria/AirPrint) pentru *Default Print Service* pe Wi-Fi, și oferă printare nativă de la distanță prin **Tailscale** + interfață rapidă *glassmorphism* (Ingress + PWA pe `:8099`).
- **Control coadă, istoric & arhivă:** Pauză/reluare, aprobare înainte de printare, istoric complet în SQLite, previzualizare documente și retipărire cu 1 click (inclusiv pe o altă imprimantă).
- **Hub pentru scanări (Local sau server FTP/FTPS extern):** Expune scanările dintr-un folder local (`/share/scans`) sau direct de pe un **server FTP/FTPS extern** (cu miniaturi, previzualizare, ZIP, redenumire, printare directă și scanare AirScan).

### 2. Integrare Home Assistant prin HACS
- Se instalează din **HACS → ⋮ → Custom repositories** (Category: **Integration**) folosind același URL GitHub (sau manual în `config/custom_components/paper_printer_manager/`).
- Permite adăugarea **fiecărei imprimante ca dispozitiv separat în Home Assistant**, oferind **10 senzori** (status, toner/cerneală, cilindru, pagini totale/azi, coadă activă, ultimul document, număr scanări, ultima scanare cu link direct), **3 senzori binari** (online, problemă/blocaj, hârtie în ADF), **2 switch-uri** (pauză coadă, aprobare printări), **3 butoane** (Scan Flatbed, Scan ADF, Refresh) și **6 servicii** (`print_file`, `print_text`, `reprint_job`, `trigger_scan`, `cancel_job`, `release_job`).
