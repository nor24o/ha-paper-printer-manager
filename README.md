# Paper Printer Manager

**Universal Multi-Printer Central Print & Scan Manager for Home Assistant** — available as both a **Home Assistant Add-on** (with a frosted-glass Ingress + Tailscale PWA UI) and a **Companion Home Assistant Custom Integration** (HACS-compatible), plus standalone **Docker Compose**.

Works with **Brother, HP, Canon, Epson, Xerox, Kyocera, Ricoh, Samsung**, and virtually any network printer supporting **IPP Everywhere / AirPrint / Mopria**, **JetDirect (`socket://9100`)**, **SNMP Printer-MIB**, or **AirScan (eSCL)**.

---

## Key Features

### 1. Universal Multi-Printer Fleet Management
- **Manage multiple printers from one add-on:** Each printer gets its own CUPS queue, per-queue Avahi Mopria/AirPrint advertisement, Tailscale IPP URL, independent **Pause / Hold-for-Approval** switches, live telemetry, and AirScan/eSCL client.
- **Add / Edit / Remove live (no restart needed):** Manage your fleet directly from the Web UI or click **`+ Add to Manager`** on any printer found by the built-in **🔎 Scan Network for Printers** mDNS discovery tool.
- **Automatic Printer & Capability Detection:**
  - **IPP `Get-Printer-Attributes`:** Auto-probes `/ipp/print`, `/ipp/printer`, `/ipp`, and `/` on port `631` to read exact make/model, color vs. monochrome, duplex support, and supplies, then provisions driverless **IPP Everywhere** (`lpadmin -m everywhere`) with multi-vendor fallback drivers (`brlaser`, `escpr`, `splix`, Generic PDF/PCL).
  - **SNMP v2c Printer-MIB (RFC 3805) + Brother TLV:** Reads `hrDeviceDescr` / `sysDescr`, LCD display text, lifetime page counter, and up to 6 supply rows (CMYK ink/toner, drum, belt, fuser) across brands — plus Brother's proprietary `brInfoMaintenance` TLV automatically when present.
  - **eSCL / AirScan:** Reads `/eSCL/ScannerStatus` and `/eSCL/ScannerCapabilities` (Flatbed & ADF paper-loaded detection).

### 2. Native Android, iOS, Windows, macOS & Linux Printing (LAN + Tailscale)
- **Zero-app Android Wi-Fi Auto-Discovery:** Runs CUPS on `host_network: true` with per-printer **Avahi mDNS** (`_ipp._tcp` + `_universal._sub._ipp._tcp` Mopria/AirPrint subtype, plus Python `zeroconf` fallback). Android's built-in **Default Print Service** detects every managed printer automatically on local Wi-Fi.
- **Native Remote Printing over Tailscale:** Add `<tailscale-ip>/printers/<queue_name>` once in Android **Default Print Service → Add printer by IP address** (or on Windows/macOS/Linux) and print natively from anywhere in the world over Tailscale — every remote job still routes through the central manager.

### 3. Frosted Glassmorphism Web UI (HA Ingress + Fast Direct Tailscale PWA)
- Embedded directly in your **Home Assistant sidebar** (`Print Manager`) via Ingress (works via HA Companion App, Nabu Casa, reverse proxy, or Tailscale).
- Simultaneously serves a fast direct **PWA** on port `8099` (`http://<tailscale-ip>:8099/`) that you can pin to your Android home screen.
- **Dynamic Supplies Strip:** Automatically renders glowing color-matched meters for whichever cartridges/drums each printer reports (e.g., Black + Drum on mono laser; CMYK + Drum on color printers) alongside live protocol chips (`IPP`, `SNMP`, `AirScan`).

### 4. Queue Control, Print History & File Archival
- Every print job (from Android, Tailscale, AirPrint, LAN, Web UI, or Home Assistant) is logged in **SQLite** with title, target printer, source device/IP, pages, copies, duplex mode, status, and timestamps.
- **Pause / Resume Queue** and optional **Hold New Jobs for Approval** mode (holds incoming jobs atomically in CUPS until you tap **Approve & Print**).
- Archives printed documents (with configurable max job count & MB retention limits) for **inline PDF/image preview**, download, and **1-click Reprint** — including **cross-printer reprinting** to any other printer in your fleet.
- Quick **Upload Print** (PDF, JPG, PNG, WebP, BMP, TIFF, TXT — images & text auto-formatted to PDF with Color/Mono & Duplex controls), **Quick Note / Text Print**, and **Print from URL**.

### 5. Unified Scans Hub (Local Folder OR External FTP/FTPS Server)
- **Two Storage Modes:**
  - **`local`**: Exposes a Home Assistant folder (`/share/scans` or `/media/scans`) with an optional embedded **FTP Receiver** (default port `2121`) for your printer's physical **Scan → to FTP** button.
  - **`remote_ftp`**: Connects directly as an **FTP / FTPS client** to an external server IP (NAS, Windows/Linux server, Proxmox, etc.) where your scans are stored (supports `MLSD` + Unix/Windows `LIST` fallback and nested folders).
- **Full Browser & Remote Scanning:** Cached thumbnails, inline PDF/image lightbox preview, search, sort, rename, delete, multi-select **ZIP download**, 1-click **Print Scan** to any managed printer, and remote **Flatbed / Multi-Page ADF** scanning via **AirScan (eSCL)** (automatically saved locally or uploaded straight to your external FTP server).

---

## Companion Home Assistant Custom Integration

This repository includes a full HACS-compatible Home Assistant integration under `custom_components/paper_printer_manager/`. If you manage multiple printers, you can add **each printer as its own Home Assistant device**.

| Category | Entities / Services |
| --- | --- |
| **Sensors (10)** | Printer Status, Primary Toner/Ink % *(all supplies in attributes)*, Drum Unit Life %, Lifetime Pages, Active Print Queue, Total Print Jobs, Pages Printed Today, Last Print Job, Scans Count, Latest Scan *(with view/download URLs)* |
| **Binary Sensors (3)** | Printer Online, Printer Problem *(jam / out of paper / cover open / offline)*, ADF Paper Loaded |
| **Switches (2)** | Pause Print Queue, Hold Jobs for Approval |
| **Buttons (3)** | Scan Flatbed (PDF), Scan ADF Multi-Page (PDF), Refresh Printer Status |
| **Services (6)** | `print_file` (local HA path or URL), `print_text`, `reprint_job`, `trigger_scan`, `cancel_job`, `release_job` |
| **HA Events** | `paper_printer_manager_scan_received`, `paper_printer_manager_print_submitted`, `paper_printer_manager_print_captured`, `paper_printer_manager_print_completed` |

---

## Installation

### 1. Install the Home Assistant Add-on (HA OS / Supervised)

1. In Home Assistant, go to **Settings → Add-ons → Add-on Store → ⋮ (top right) → Repositories**.
2. Add this repository URL:
   ```text
   https://github.com/nor24o/ha-paper-printer-manager
   ```
3. Click **Add**, close the dialog, refresh (**⋮ → Check for updates**), open **Paper Printer Manager**, and click **Install**.
4. In the **Configuration** tab:
   - Set **`printer_host`** to your first printer's LAN IP (e.g., `192.168.1.50`).
   - **If scans are stored on an external FTP server:** set `scans_storage_mode: remote_ftp`, and fill in `remote_ftp_host` (full server IP), `remote_ftp_port` (`21`), `remote_ftp_username`, `remote_ftp_password`, and `remote_ftp_dir` (e.g., `/scans`).
   - **If scans are stored locally on HA:** leave `scans_storage_mode: local` and set `scans_dir` (`/share/scans` or `/media/scans`).
5. Click **Save**, go to **Info**, enable **Start on boot**, **Watchdog**, and **Show in sidebar**, then click **Start**.
6. To add **more printers**, open **Print Manager** in your sidebar and click **`+ Add Printer`** (or use **🔎 Scan Network for Printers** in the **Printers & Tailscale** tab).

### 2. Install the Companion Integration (HACS or Manual)

**Option A — Via HACS (recommended):**
1. Open **HACS → ⋮ → Custom repositories**.
2. Add `https://github.com/nor24o/ha-paper-printer-manager` with category **Integration**.
3. Download **Paper Printer Manager** and restart Home Assistant.
4. Go to **Settings → Devices & Services → Add Integration → Paper Printer Manager**.
5. Enter `http://localhost:8099` (or your host/Tailscale IP on port `8099`). If multiple printers exist, pick which printer to bind to that entry (repeat to add every managed printer as its own Home Assistant device).

**Option B — Manual install:**
Copy `custom_components/paper_printer_manager/` into your Home Assistant `config/custom_components/paper_printer_manager/` directory, restart Home Assistant, and add **Paper Printer Manager** from **Settings → Devices & Services**.

### 3. Standalone Docker Compose (HA Container / Linux Server)

```bash
# Edit PRINTER_HOST (and optional REMOTE_FTP_* settings) in docker-compose.yml
docker compose up -d --build
```

Open `http://<host-ip>:8099/` or `http://<tailscale-ip>:8099/`.

---

## Connecting Android & Tailscale

### Android Native Printing on Local Wi-Fi (Auto-Discovered)
1. Open **Settings → Connected devices → Connection preferences → Printing → Default Print Service** and turn it **On**.
2. From any app (Chrome, PDF viewer, Photos, Gmail), tap **Print** and pick your managed printer — discovered automatically via Avahi mDNS.

### Android Native Printing Remotely over Tailscale
1. Connect your HA host and phone to your Tailnet.
2. Open the **Printers & Tailscale** tab in **Print Manager** and click **Copy Android Path** for any printer (format: `<tailscale-ip>/printers/<queue_name>`).
3. On Android: **Default Print Service → ⋮ → Add printer → Add printer by IP address**, paste the path, and tap **Add**.
4. For instant uploads & scan browsing over Tailscale, open `http://<tailscale-ip>:8099/` in Chrome and tap **Add to Home screen**.

---

## Home Assistant Automation Examples

### Phone Notification When a New Scan Arrives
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

### Print a Shopping List or Note via Service Call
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

## Project Layout & Testing

- `paper_printer_manager/` — Home Assistant Add-on (Dockerfile, `config.yaml`, CUPS + Avahi + FastAPI + Frosted Glass PWA UI)
- `custom_components/paper_printer_manager/` — Companion Home Assistant Custom Integration
- `docker-compose.yml` — Standalone Docker Compose setup
- `tests/` — Automated pytest suite (IPP, SNMP Printer-MIB & Brother TLV, Avahi XML, Scans & eSCL, live `pyftpdlib` remote FTP integration, multi-printer fleet CRUD & cross-printer reprint, API & manifest validation)

```bash
python -m venv .venv
.venv/bin/pip install -r paper_printer_manager/requirements.txt pytest pyyaml
.venv/bin/pytest -v tests
```

---

## 🇷🇴 Prezentare pe scurt (Română)

**Paper Printer Manager** este format din **două componente în același repository**: un **Add-on Home Assistant** (centralizator CUPS + mDNS + FTP + UI *glassmorphism*) și o **Integrare Custom Home Assistant (compatibilă HACS)** care aduce fiecare imprimantă nativ în dashboard și automatizări.

- **Multi-imprimantă & detecție automată:** Scanează rețeaua locală, detectează automat modelul, suportul color/duplex și consumabilele prin **IPP Everywhere** și **SNMP Printer-MIB**, și îți permite să adaugi/gestionezi mai multe imprimante fără restart.
- **Detectare nativă pe Android (Wi-Fi) și printare de la distanță prin Tailscale:** Fiecare imprimantă gestionată apare automat în *Default Print Service* (Android) / *AirPrint* (iOS) pe Wi-Fi, și poate fi adăugată prin IP Tailscale pentru printare nativă de oriunde.
- **Control complet, istoric & arhivă:** Pauză/reluare coadă, aprobare înainte de printare, istoric SQLite, previzualizare PDF/imagini și retipărire cu 1 click (inclusiv pe o altă imprimantă).
- **Hub pentru scanări (Local sau server FTP/FTPS extern):** Expune scanările dintr-un folder local (`/share/scans`) sau direct de pe un **server FTP/FTPS extern** (cu miniaturi, previzualizare, ZIP, redenumire, printare directă și scanare de la distanță prin **AirScan / eSCL**).
- **Integrare Custom Home Assistant (HACS sau manual):** Poți adăuga **fiecare imprimantă ca dispozitiv separat în HA**, obținând **10 senzori** (status, toner/cerneală, cilindru, pagini totale/azi, coadă activă, ultimul document, număr scanări, ultima scanare cu link direct), **3 senzori binari** (online, problemă/blocaj, hârtie în ADF), **2 switch-uri** (pauză coadă, aprobare printări), **3 butoane** (Scan Flatbed, Scan ADF, Refresh) și **6 servicii** (`print_file`, `print_text`, `reprint_job`, `trigger_scan`, `cancel_job`, `release_job`).
