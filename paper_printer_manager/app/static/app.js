(() => {
  "use strict";

  // Compute Ingress-safe base path (works under /, /api/hassio_ingress/<token>/, Tailscale, LAN)
  const BASE_PATH = (() => {
    let p = window.location.pathname || "/";
    if (p.endsWith("/index.html")) p = p.slice(0, -"index.html".length);
    if (!p.endsWith("/")) p += "/";
    return p;
  })();

  const apiUrl = (path) => `${BASE_PATH}${path.replace(/^\/+/, "")}`;

  const state = {
    status: null,
    printers: [],
    selectedPrinterId: (() => {
      const saved = localStorage.getItem("ppm_selected_printer_id");
      return saved ? parseInt(saved, 10) || null : null;
    })(),
    jobs: [],
    scans: [],
    discoveredPrinters: [],
    selectedScans: new Set(),
    activeTab: "print",
  };

  const $ = (id) => document.getElementById(id);

  // ------------------------------------------------------------------
  // Helpers
  // ------------------------------------------------------------------
  function showToast(msg, type = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${type === "err" ? "toast-err" : "toast-ok"}`;
    el.textContent = msg;
    $("toastContainer").appendChild(el);
    setTimeout(() => el.remove(), 3800);
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtBytes(bytes) {
    if (bytes == null) return "—";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    try {
      const d = new Date(iso);
      return d.toLocaleString(undefined, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      });
    } catch {
      return iso;
    }
  }

  const SOURCE_LABELS = {
    android_ipp: "Android IPP",
    tailscale_ipp: "Tailscale IPP",
    tailscale_web: "Tailscale Web",
    lan_ipp: "LAN IPP",
    airprint: "AirPrint",
    ha_ingress: "HA Ingress",
    home_assistant: "HA Service",
    web_ui: "Web UI",
    device_copy: "Device Copy",
    device_direct: "Device Direct",
    reprint: "Reprint",
    scan_reprint: "Scan Print",
    local_cups: "CUPS",
  };

  async function apiFetch(path, options = {}) {
    const resp = await fetch(apiUrl(path), options);
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const err = await resp.json();
        detail = err.detail || detail;
      } catch {
        // ignore
      }
      throw new Error(detail);
    }
    const ct = resp.headers.get("content-type") || "";
    if (ct.includes("application/json")) return resp.json();
    return resp;
  }

  function selectedPrinterQuery() {
    return state.selectedPrinterId ? `printer_id=${state.selectedPrinterId}` : "";
  }

  function selectPrinter(printerId) {
    state.selectedPrinterId = printerId ? parseInt(printerId, 10) : null;
    if (state.selectedPrinterId) {
      localStorage.setItem("ppm_selected_printer_id", String(state.selectedPrinterId));
    } else {
      localStorage.removeItem("ppm_selected_printer_id");
    }
    loadStatus();
  }

  // ------------------------------------------------------------------
  // Status, Multi-Printer Switcher & Fleet Rendering
  // ------------------------------------------------------------------
  async function loadStatus() {
    try {
      const qs = selectedPrinterQuery();
      let data;
      try {
        data = await apiFetch(`api/status${qs ? `?${qs}` : ""}`);
      } catch (err) {
        // If stored printer ID was deleted, fall back to default
        if (state.selectedPrinterId) {
          state.selectedPrinterId = null;
          localStorage.removeItem("ppm_selected_printer_id");
          data = await apiFetch("api/status");
        } else {
          throw err;
        }
      }
      state.status = data;
      state.printers = data.printers || [];
      state.selectedPrinterId = data.selected_printer_id ?? state.selectedPrinterId;
      renderStatus(data);
    } catch (err) {
      console.error("loadStatus failed:", err);
    }
  }

  function syncPrinterDropdown(selectEl, printers, selectedVal, includeAll = false) {
    if (!selectEl) return;
    const prev = selectEl.value;
    let html = includeAll ? `<option value="all">All Printers (${printers.length})</option>` : "";
    html += printers
      .map((pr) => {
        const star = pr.is_default ? " ★" : "";
        const dot = pr.status?.online ? "🟢" : "🔴";
        return `<option value="${pr.id}">${dot} ${escapeHtml(pr.name)}${star}</option>`;
      })
      .join("");
    selectEl.innerHTML = html;

    const validValues = new Set(Array.from(selectEl.options).map((o) => o.value));
    if (selectedVal != null && validValues.has(String(selectedVal))) {
      selectEl.value = String(selectedVal);
    } else if (prev && validValues.has(prev)) {
      selectEl.value = prev;
    } else if (state.selectedPrinterId && validValues.has(String(state.selectedPrinterId))) {
      selectEl.value = String(state.selectedPrinterId);
    }
  }

  function renderPrinterSwitcher(printers, activeId) {
    const wrap = $("printerPills");
    if (!printers.length) {
      wrap.innerHTML = `<span class="muted-text">No printers configured</span>`;
      return;
    }
    wrap.innerHTML = printers
      .map((pr) => {
        const st = pr.status || {};
        let dotClass = "offline";
        if (st.online) {
          if (st.state === "printing") dotClass = "printing";
          else if (st.queue_paused || st.state === "paused") dotClass = "paused";
          else dotClass = "online";
        }
        const active = pr.id === activeId ? "active" : "";
        const star = pr.is_default ? " ★" : "";
        return `
          <button class="printer-pill ${active}" data-select-printer="${pr.id}" title="${escapeHtml(pr.host)} • ${escapeHtml(st.make_and_model || "")}">
            <span class="pill-dot ${dotClass}"></span>
            <span>${escapeHtml(pr.name)}${star}</span>
          </button>`;
      })
      .join("");
  }

  function renderFleetCards(printers, activeId) {
    const grid = $("fleetGrid");
    if (!grid) return;
    if (!printers.length) {
      grid.innerHTML = `<div class="empty-state">No printers added yet. Click "+ Add Printer Manually" or scan your network below.</div>`;
      return;
    }
    grid.innerHTML = printers
      .map((pr) => {
        const st = pr.status || {};
        const onlineSt = st.online ? (st.state || "idle") : "offline";
        const protos = (st.protocols || []).map((t) => `<span class="proto-chip">${escapeHtml(t)}</span>`).join("");
        const caps = `${st.supports_color ? "Color" : "Mono"}${st.supports_duplex ? " • Duplex" : ""}`;
        const tsOrLan = pr.tailscale_android_manual_path || pr.lan_android_manual_path || "—";
        const selectedCls = pr.id === activeId ? "selected" : "";
        const defaultTag = pr.is_default ? `<span class="source-chip source-ha_ingress">★ Default</span>` : "";

        return `
          <div class="fleet-card ${selectedCls}">
            <div class="row-actions" style="justify-content:space-between;">
              <div class="job-title">${escapeHtml(pr.name)}</div>
              <span class="status-pill status-${escapeHtml(onlineSt)}">${escapeHtml(onlineSt)}</span>
            </div>
            <div class="job-meta">
              ${defaultTag}
              <span class="cap-chip">${escapeHtml(st.make_and_model || "Detecting…")}</span>
              <span class="cap-chip">${escapeHtml(caps)}</span>
              ${protos}
            </div>
            <div class="muted-text" style="font-size:0.8rem;">
              Host: <code>${escapeHtml(pr.host)}</code> • Queue: <code>${escapeHtml(pr.queue_name)}</code>
            </div>
            <div class="copy-field">
              <code style="font-size:0.76rem;">${escapeHtml(tsOrLan)}</code>
              <button class="btn btn-ghost btn-xs" data-copy-raw="${escapeHtml(tsOrLan)}">Copy Android Path</button>
            </div>
            <div class="row-actions" style="margin-top:4px;">
              <button class="btn btn-secondary btn-xs" data-fleet-action="select" data-id="${pr.id}">View</button>
              ${!pr.is_default ? `<button class="btn btn-ghost btn-xs" data-fleet-action="default" data-id="${pr.id}">★ Default</button>` : ""}
              <button class="btn btn-ghost btn-xs" data-fleet-action="edit" data-id="${pr.id}">✏️ Edit</button>
              <button class="btn btn-ghost btn-xs" data-fleet-action="resync" data-id="${pr.id}" title="Re-sync CUPS IPP Everywhere">🔄</button>
              ${printers.length > 1 ? `<button class="btn btn-danger btn-xs" data-fleet-action="delete" data-id="${pr.id}" title="Remove printer">🗑</button>` : ""}
            </div>
          </div>`;
      })
      .join("");
  }

  function renderStatus(data) {
    const p = data.printer || {};
    const s = data.stats || {};
    const g = data.global_stats || s;
    const conn = data.connection || {};
    const scanner = data.scanner || {};
    const scansSum = data.scans_summary || {};
    const printers = data.printers || [];

    renderPrinterSwitcher(printers, data.selected_printer_id);
    renderFleetCards(printers, data.selected_printer_id);

    syncPrinterDropdown($("printPrinterSelect"), printers, data.selected_printer_id, false);
    syncPrinterDropdown($("scanPrinterSelect"), printers, data.selected_printer_id, false);
    syncPrinterDropdown($("reprintPrinterSelect"), printers, data.selected_printer_id, false);
    syncPrinterDropdown($("historyPrinterFilter"), printers, $("historyPrinterFilter").value || "all", true);

    const displayName = conn.printer_name || "Paper Printer Manager";
    $("headerPrinterName").textContent = displayName;
    document.title = `${displayName} — Print Manager`;

    const submitBtn = $("btnSubmitPrint");
    if (submitBtn && !submitBtn.disabled) {
      const targetName =
        printers.find((x) => String(x.id) === $("printPrinterSelect")?.value)?.name || displayName;
      submitBtn.textContent = `🖨️ Send to ${targetName}`;
    }

    const badge = $("printerStatusBadge");
    const op = p.current_operation;
    const activeOp = op && ["copying", "scanning", "attention_required", "warming_up"].includes(op) ? op : null;
    const st = p.online ? (activeOp || p.state || "idle") : "offline";
    badge.className = `status-pill status-${st}`;
    badge.textContent = p.online ? st.replace(/_/g, " ") : "offline";

    const modelChip = $("printerModelChip");
    if (p.make_and_model && p.make_and_model !== displayName) {
      modelChip.textContent = p.make_and_model;
      modelChip.classList.remove("hidden");
    } else {
      modelChip.classList.add("hidden");
    }

    const capsChip = $("printerCapsChip");
    const caps = [];
    caps.push(p.supports_color ? "Color" : "Mono");
    if (p.supports_duplex) caps.push("Duplex");
    capsChip.textContent = caps.join(" • ");
    capsChip.classList.remove("hidden");

    const activeProtos = [...(p.protocols || [])];
    if (scanner.online && !activeProtos.includes("AirScan")) activeProtos.push("AirScan");
    $("printerProtocolsWrap").innerHTML = activeProtos
      .map((pr) => `<span class="proto-chip">${escapeHtml(pr)}</span>`)
      .join("");

    const lcd = p.lcd_display || p.state_message || (p.state_reasons || []).join(", ");
    $("printerLcdText").textContent = lcd ? `• ${lcd}` : "";

    // Queue toggles (for selected printer)
    const pauseBtn = $("btnTogglePause");
    if (p.queue_paused) {
      pauseBtn.textContent = "▶ Resume Queue";
      pauseBtn.classList.add("btn-active-warn");
    } else {
      pauseBtn.textContent = "⏸ Pause Queue";
      pauseBtn.classList.remove("btn-active-warn");
    }

    const holdBtn = $("btnToggleHold");
    if (p.hold_new_jobs) {
      holdBtn.textContent = "✋ Hold New Jobs: ON";
      holdBtn.classList.add("btn-active-warn");
    } else {
      holdBtn.textContent = "✋ Hold New Jobs: Off";
      holdBtn.classList.remove("btn-active-warn");
    }

    // Dynamic Universal Supplies + Core Telemetry Cards
    const supplyCards = [];
    const supplies = Array.isArray(p.supplies) ? p.supplies.filter((m) => m.level != null) : [];
    if (supplies.length) {
      supplies.slice(0, 6).forEach((sup) => {
        const pct = Math.max(0, Math.min(100, Math.round(sup.level)));
        const isLow = pct <= 15;
        const barColor = sup.color || "#38bdf8";
        const barStyle = isLow
          ? `width:${Math.max(3, pct)}%`
          : `width:${Math.max(3, pct)}%;background:${barColor};box-shadow:0 0 12px ${barColor}88`;
        supplyCards.push(`
          <div class="metric-card">
            <div class="metric-label" title="${escapeHtml(sup.name)}">${escapeHtml(sup.name)}</div>
            <div class="metric-value">${pct}%</div>
            <div class="progress-track"><div class="progress-bar ${isLow ? "bar-low" : ""}" style="${barStyle}"></div></div>
          </div>
        `);
      });
    } else {
      const toner = p.toner_level;
      const tPct = toner != null ? Math.max(0, Math.min(100, Math.round(toner))) : null;
      supplyCards.push(`
        <div class="metric-card">
          <div class="metric-label">Primary Toner / Ink</div>
          <div class="metric-value">${tPct != null ? `${tPct}%` : "—"}</div>
          <div class="progress-track"><div class="progress-bar ${tPct != null && tPct <= 15 ? "bar-low" : ""}" style="width:${tPct != null ? Math.max(3, tPct) : 0}%"></div></div>
        </div>
      `);
      if (p.drum_level != null) {
        const dPct = Math.max(0, Math.min(100, Math.round(p.drum_level)));
        supplyCards.push(`
          <div class="metric-card">
            <div class="metric-label">Drum Unit Life</div>
            <div class="metric-value">${dPct}%</div>
            <div class="progress-track"><div class="progress-bar ${dPct <= 15 ? "bar-low" : ""}" style="width:${Math.max(3, dPct)}%;background:#10b981;box-shadow:0 0 12px #10b98188"></div></div>
          </div>
        `);
      }
    }

    const storage = scansSum.storage || { mode: "local", connected: true };
    const scansSub =
      storage.mode === "remote_ftp"
        ? storage.connected
          ? "Remote FTP Connected"
          : "Remote FTP Error"
        : `Scanner: ${scanner.online ? scanner.state : "Offline"}`;

    supplyCards.push(`
      <div class="metric-card">
        <div class="metric-label">Active Queue</div>
        <div class="metric-value">${s.active_jobs ?? 0}</div>
        <div class="metric-sub">${s.held_jobs ?? 0} held • Fleet: ${g.active_jobs ?? 0}</div>
      </div>
      <div class="metric-card">
        <div class="metric-label">Pages Printed</div>
        <div class="metric-value">${s.pages_today ?? 0}</div>
        <div class="metric-sub">Today • Lifetime: ${p.lifetime_pages != null ? p.lifetime_pages.toLocaleString() : "—"}</div>
      </div>
      <div class="metric-card">
        <div class="metric-label">Scans Storage</div>
        <div class="metric-value">${scansSum.count ?? 0}</div>
        <div class="metric-sub">${escapeHtml(scansSub)}</div>
      </div>
    `);
    $("metricsGrid").innerHTML = supplyCards.join("");

    const qBadge = $("tabQueueBadge");
    if ((g.active_jobs ?? 0) > 0) {
      qBadge.textContent = g.active_jobs;
      qBadge.classList.remove("hidden");
    } else {
      qBadge.classList.add("hidden");
    }
    $("tabScansBadge").textContent = scansSum.count ?? 0;

    // ADF badge
    const adfBadge = $("adfBadge");
    if (scanner.online) {
      adfBadge.textContent = scanner.adf_loaded ? "ADF: Paper Loaded" : `Scanner: ${scanner.state}`;
      adfBadge.className = `status-pill ${scanner.adf_loaded ? "status-printing" : "status-idle"}`;
    } else {
      adfBadge.textContent = "Scanner: Offline";
      adfBadge.className = "status-pill status-offline";
    }

    // Scans dir label & storage badge
    $("scansDirPath").textContent = scansSum.scans_dir || "/share/scans";
    const storageBadge = $("scansStorageBadge");
    if (storage.mode === "remote_ftp") {
      storageBadge.textContent = storage.connected
        ? "Remote FTP: Connected"
        : `Remote FTP: ${storage.error ? "Error" : "Offline"}`;
      storageBadge.className = `status-pill ${storage.connected ? "status-idle" : "status-offline"}`;
      storageBadge.title = storage.error || storage.location || "";
    } else {
      storageBadge.textContent = "Local Folder";
      storageBadge.className = "status-pill status-idle";
      storageBadge.title = scansSum.scans_dir || "";
    }

    // Connect panel (for currently selected printer)
    $("connMdnsStatus").textContent = conn.mdns_enabled
      ? `Active (${conn.mdns_backend} • ${printers.length} printer${printers.length === 1 ? "" : "s"})`
      : "Disabled";
    $("connPrinterName").textContent = displayName;
    $("connPrinterNameInline").textContent = displayName;
    $("connDetectedModel").textContent = p.make_and_model || "Not detected yet";
    $("connLanIpp").textContent = conn.lan_ipp_url || "—";
    $("connLanWeb").textContent = conn.lan_web_url || "Disabled";

    if (conn.tailscale_ip) {
      $("connTailscaleIp").textContent = conn.tailscale_ip;
      $("connTailscaleAndroid").textContent = conn.tailscale_android_manual_path || "—";
      $("connTailscaleWeb").textContent = conn.tailscale_web_url || "—";
      $("connTailscaleIpp").textContent = conn.tailscale_ipp_url || "—";
    } else {
      $("connTailscaleIp").textContent = "Not detected on host (replace <tailscale-ip> with your HA Tailscale IP)";
      const q = conn.queue_name || "paper_printer";
      const cp = conn.cups_port || 631;
      const wp = conn.web_port || 8099;
      $("connTailscaleAndroid").textContent =
        cp === 631 ? `<tailscale-ip>/printers/${q}` : `<tailscale-ip>:${cp}/printers/${q}`;
      $("connTailscaleWeb").textContent = `http://<tailscale-ip>:${wp}/`;
      $("connTailscaleIpp").textContent = `ipp://<tailscale-ip>:${cp}/printers/${q}`;
    }

    const ftp = conn.ftp || {};
    if (ftp.mode === "remote_ftp") {
      $("connFtpStatus").textContent = ftp.running
        ? "External FTP Server (Connected)"
        : `External FTP Server (${ftp.error || "Not Connected"})`;
      $("connFtpHost").textContent = ftp.host || "<set remote_ftp_host in add-on config>";
      $("connFtpPortUser").textContent = `Port ${ftp.port || 21} • User: ${ftp.username || "anonymous"}${ftp.tls ? " • FTPS" : ""}`;
      $("connFtpDir").textContent = ftp.scans_dir || "/";
    } else {
      $("connFtpStatus").textContent = ftp.running
        ? "Embedded Receiver Listening"
        : ftp.enabled
        ? `Error: ${ftp.error || "stopped"}`
        : "Disabled";
      $("connFtpHost").textContent = ftp.host || conn.lan_ip || "—";
      $("connFtpPortUser").textContent = `Port ${ftp.port || 2121} • User: ${ftp.username || "scanner"}`;
      $("connFtpDir").textContent = "/";
    }
    $("connTargetUri").textContent = conn.printer_uri || "—";
    $("connCupsMode").textContent = p.cups_available ? `Running (${p.cups_driver_mode})` : "Direct IPP Fallback";
  }

  // ------------------------------------------------------------------
  // Queue & History
  // ------------------------------------------------------------------
  async function loadJobs() {
    const printerFilter = $("historyPrinterFilter").value;
    const status = $("historyStatusFilter").value;
    const source = $("historySourceFilter").value;
    const search = $("historySearch").value.trim();

    const params = new URLSearchParams({ limit: "150" });
    if (printerFilter && printerFilter !== "all") params.set("printer_id", printerFilter);
    if (status && status !== "all") params.set("status", status);
    if (source && source !== "all") params.set("source", source);
    if (search) params.set("search", search);

    const activeParams = new URLSearchParams({ active_only: "true", limit: "50" });
    if (printerFilter && printerFilter !== "all") activeParams.set("printer_id", printerFilter);

    try {
      const [allData, activeData] = await Promise.all([
        apiFetch(`api/jobs?${params.toString()}`),
        apiFetch(`api/jobs?${activeParams.toString()}`),
      ]);
      state.jobs = allData.jobs || [];
      renderActiveQueue(activeData.jobs || []);
      renderHistory(state.jobs, allData.total || 0);
    } catch (err) {
      console.error("loadJobs failed:", err);
    }
  }

  function renderJobCard(job, isQueueCard = false) {
    const srcLabel = SOURCE_LABELS[job.source] || job.source;
    const printerBadge = job.printer_name
      ? `<span class="printer-chip">🖨️ ${escapeHtml(job.printer_name)}</span>`
      : "";
    const duplexTxt = job.sides && job.sides !== "one-sided" ? `• ${job.sides.replace("two-sided-", "Duplex ")}` : "";
    const pagesTxt = job.pages ? `• ${job.pages} pg` : "";
    const sizeTxt = job.file_size ? `• ${fmtBytes(job.file_size)}` : "";
    const hostTxt = job.origin_host ? `• ${escapeHtml(job.origin_host)}` : "";
    const msgTxt = job.status_message
      ? `<div class="muted-text" style="font-size:0.76rem;margin-top:3px;">${escapeHtml(job.status_message)}</div>`
      : "";

    let actions = "";
    if (job.status === "held") {
      actions += `<button class="btn btn-success btn-xs" data-job-action="release" data-id="${job.id}">▶ Approve &amp; Print</button>`;
    } else if (job.status === "pending") {
      actions += `<button class="btn btn-secondary btn-xs" data-job-action="hold" data-id="${job.id}">⏸ Hold</button>`;
    }
    if (["pending", "held", "printing"].includes(job.status)) {
      actions += `<button class="btn btn-danger btn-xs" data-job-action="cancel" data-id="${job.id}">✕ Cancel</button>`;
    }
    if (job.has_archive) {
      const fmt = (job.document_format || "").toLowerCase();
      if (fmt.includes("pdf") || fmt.includes("image/jpeg") || fmt.includes("image/png") || fmt.includes("text/")) {
        actions += `<button class="btn btn-secondary btn-xs" data-job-action="preview" data-id="${job.id}">👁 View</button>`;
      }
      actions += `<a class="btn btn-ghost btn-xs" href="${apiUrl(`api/jobs/${job.id}/file?download=1`)}" download>⬇</a>`;
      if (!isQueueCard) {
        actions += `<button class="btn btn-primary btn-xs" data-job-action="reprint" data-id="${job.id}">🖨️ Reprint</button>`;
      }
    }
    if (!isQueueCard) {
      actions += `<button class="btn btn-ghost btn-xs" data-job-action="delete" data-id="${job.id}" title="Delete from history">🗑</button>`;
    }

    return `
      <div class="job-item">
        <div class="job-main">
          <div class="job-title">#${job.id} — ${escapeHtml(job.title)}</div>
          <div class="job-meta">
            <span class="status-pill status-${escapeHtml(job.status)}">${escapeHtml(job.status)}</span>
            ${printerBadge}
            <span class="source-chip source-${escapeHtml(job.source)}">${escapeHtml(srcLabel)}</span>
            <span>${job.copies}× ${duplexTxt} ${pagesTxt} ${sizeTxt} ${hostTxt}</span>
            <span>• ${fmtTime(job.created_at)}</span>
          </div>
          ${msgTxt}
        </div>
        <div class="row-actions">${actions}</div>
      </div>
    `;
  }

  function renderActiveQueue(activeJobs) {
    const card = $("activeQueueCard");
    if (!activeJobs.length) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    $("activeQueueList").innerHTML = activeJobs.map((j) => renderJobCard(j, true)).join("");
  }

  function renderHistory(jobs, total) {
    $("historySummary").textContent = `Showing ${jobs.length} of ${total} recorded print jobs`;
    const list = $("historyList");
    if (!jobs.length) {
      list.innerHTML = `<div class="empty-state">No print jobs match your filter yet. Upload a file or print from Android!</div>`;
      return;
    }
    list.innerHTML = jobs.map((j) => renderJobCard(j, false)).join("");
  }

  // ------------------------------------------------------------------
  // Scans Browser & Remote Scan
  // ------------------------------------------------------------------
  async function loadScans(forceRefresh = false) {
    const search = $("scansSearch").value.trim();
    const sort = $("scansSort").value;
    const params = new URLSearchParams({ sort });
    if (search) params.set("search", search);
    if (forceRefresh) params.set("refresh", "true");
    if (state.selectedPrinterId) params.set("printer_id", String(state.selectedPrinterId));
    try {
      const data = await apiFetch(`api/scans?${params.toString()}`);
      state.scans = data.scans || [];
      if (data.storage) {
        $("scansDirPath").textContent = data.scans_dir || "/share/scans";
        const badge = $("scansStorageBadge");
        if (data.storage.mode === "remote_ftp") {
          badge.textContent = data.storage.connected ? "Remote FTP: Connected" : "Remote FTP: Error";
          badge.className = `status-pill ${data.storage.connected ? "status-idle" : "status-offline"}`;
          badge.title = data.storage.error || "";
        }
      }
      renderScans(state.scans, data.storage);
    } catch (err) {
      console.error("loadScans failed:", err);
    }
  }

  function encodePathSegments(relPath) {
    return relPath.split("/").map(encodeURIComponent).join("/");
  }

  function renderScans(scans, storage = null) {
    const grid = $("scansGrid");
    if (!scans.length) {
      const errBanner =
        storage?.mode === "remote_ftp" && storage?.error
          ? `<div style="margin-top:8px;color:#fca5a5;">FTP Error: ${escapeHtml(storage.error)}</div>`
          : "";
      grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">No scans found in the configured scans storage yet. Trigger a scan above or press Scan → FTP on your printer.${errBanner}</div>`;
      updateZipButton();
      return;
    }

    grid.innerHTML = scans
      .map((s) => {
        const enc = encodePathSegments(s.rel_path);
        const checked = state.selectedScans.has(s.rel_path) ? "checked" : "";
        const thumbHtml = s.has_thumbnail
          ? `<img src="${apiUrl(`api/scans/thumb/${enc}`)}" alt="${escapeHtml(s.name)}" loading="lazy" onerror="this.outerHTML='<div class=scan-thumb-placeholder>📄</div>'" />`
          : `<div class="scan-thumb-placeholder">${s.is_pdf ? "📕" : "📄"}</div>`;

        return `
          <div class="scan-card">
            <div class="scan-thumb" data-scan-action="preview" data-path="${escapeHtml(s.rel_path)}">
              <input type="checkbox" class="scan-check" data-scan-select="${escapeHtml(s.rel_path)}" ${checked} />
              ${thumbHtml}
            </div>
            <div class="scan-body">
              <div class="scan-name" title="${escapeHtml(s.rel_path)}">${escapeHtml(s.name)}</div>
              <div class="scan-meta">${fmtBytes(s.size)} • ${fmtTime(s.modified_at)}</div>
              <div class="scan-actions">
                <button class="btn btn-secondary btn-xs" data-scan-action="preview" data-path="${escapeHtml(s.rel_path)}">👁 View</button>
                <a class="btn btn-ghost btn-xs" href="${apiUrl(`api/scans/file/${enc}?download=1`)}" download>⬇</a>
                <button class="btn btn-primary btn-xs" data-scan-action="print" data-path="${escapeHtml(s.rel_path)}">🖨️</button>
                <button class="btn btn-ghost btn-xs" data-scan-action="rename" data-path="${escapeHtml(s.rel_path)}" title="Rename">✏️</button>
                <button class="btn btn-danger btn-xs" data-scan-action="delete" data-path="${escapeHtml(s.rel_path)}" title="Delete">🗑</button>
              </div>
            </div>
          </div>
        `;
      })
      .join("");
    updateZipButton();
  }

  function updateZipButton() {
    const count = state.selectedScans.size;
    $("zipCount").textContent = count;
    $("btnDownloadZip").classList.toggle("hidden", count === 0);
  }

  // ------------------------------------------------------------------
  // Activity Log
  // ------------------------------------------------------------------
  async function loadActivity() {
    try {
      const data = await apiFetch("api/activity?limit=80");
      const items = data.activity || [];
      if (!items.length) {
        $("activityList").innerHTML = `<div class="empty-state">No activity logged yet.</div>`;
        return;
      }
      $("activityList").innerHTML = items
        .map(
          (a) => `
          <div class="activity-row">
            <div><span class="source-chip">${escapeHtml(a.category)}</span> ${escapeHtml(a.message)}</div>
            <span class="muted-text" style="white-space:nowrap;">${fmtTime(a.created_at)}</span>
          </div>`
        )
        .join("");
    } catch (err) {
      console.error("loadActivity failed:", err);
    }
  }

  // ------------------------------------------------------------------
  // Modals (Preview, Reprint, Add/Edit Printer)
  // ------------------------------------------------------------------
  function openPreview(title, url, downloadUrl, mimeType) {
    $("previewTitle").textContent = title;
    $("previewDownloadLink").href = downloadUrl;
    const body = $("previewBody");
    const m = (mimeType || "").toLowerCase();
    if (m.startsWith("image/")) {
      body.innerHTML = `<img src="${url}" alt="${escapeHtml(title)}" />`;
    } else {
      body.innerHTML = `<iframe src="${url}" title="${escapeHtml(title)}"></iframe>`;
    }
    $("previewModal").classList.remove("hidden");
  }

  function openReprintModal(type, idOrPath, title, defaults = {}) {
    $("reprintTargetType").value = type;
    $("reprintTargetId").value = idOrPath;
    $("reprintModalTitle").textContent = `Print: ${title}`;
    $("reprintCopies").value = defaults.copies || 1;
    $("reprintSides").value = defaults.sides || "one-sided";
    $("reprintMedia").value = defaults.media || "iso_a4_210x297mm";
    $("reprintColorMode").value = "auto";
    if (defaults.printer_id) {
      $("reprintPrinterSelect").value = String(defaults.printer_id);
    } else if (state.selectedPrinterId) {
      $("reprintPrinterSelect").value = String(state.selectedPrinterId);
    }
    $("reprintModal").classList.remove("hidden");
  }

  function openPrinterModal(prefill = null, isEdit = false) {
    $("printerModalTitle").textContent = isEdit ? `Edit Printer: ${prefill.name}` : "Add Network Printer";
    $("pfId").value = isEdit && prefill?.id ? String(prefill.id) : "";
    $("pfName").value = prefill?.name || "";
    $("pfHost").value = prefill?.host || "";
    $("pfQueue").value = prefill?.queue_name || "";
    $("pfLocation").value = prefill?.location || "Home Office";
    $("pfUri").value = prefill?.uri || "";
    $("pfColor").value = prefill?.color_mode || (prefill?.color === true ? "color" : prefill?.color === false ? "mono" : "auto");
    $("pfDuplex").value = prefill?.duplex_mode || (prefill?.duplex === true ? "duplex" : "auto");
    $("pfSnmpComm").value = prefill?.snmp_community || "public";
    $("pfEsclPort").value = prefill?.escl_port || 80;
    $("pfSnmpEnabled").checked = prefill?.snmp_enabled ?? true;
    $("pfEsclEnabled").checked = prefill?.escl_enabled ?? (prefill?.escl_scanner ?? true);
    $("pfHold").checked = Boolean(prefill?.hold_new_jobs);
    $("pfDefault").checked = Boolean(prefill?.is_default);
    $("printerModal").classList.remove("hidden");
  }

  function closeModal(id) {
    $(id).classList.add("hidden");
    if (id === "previewModal") $("previewBody").innerHTML = "";
  }

  // ------------------------------------------------------------------
  // Event Bindings
  // ------------------------------------------------------------------
  function bindEvents() {
    // Tabs
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.tab;
        state.activeTab = tab;
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
        document.querySelectorAll(".tab-content").forEach((c) => c.classList.toggle("active", c.id === `tab-${tab}`));
        if (tab === "history") loadJobs();
        if (tab === "scans") loadScans();
        if (tab === "activity") loadActivity();
      });
    });

    // Modal close buttons
    document.querySelectorAll("[data-close-modal]").forEach((el) => {
      el.addEventListener("click", () => closeModal(el.dataset.closeModal));
    });

    // Printer switcher pills
    $("printerPills").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-select-printer]");
      if (!btn) return;
      selectPrinter(btn.dataset.selectPrinter);
    });

    $("btnQuickAddPrinter").addEventListener("click", () => openPrinterModal(null, false));
    $("btnAddPrinterModal").addEventListener("click", () => openPrinterModal(null, false));

    $("printPrinterSelect").addEventListener("change", () => {
      const pr = state.printers.find((x) => String(x.id) === $("printPrinterSelect").value);
      if (pr && !$("btnSubmitPrint").disabled) {
        $("btnSubmitPrint").textContent = `🖨️ Send to ${pr.name}`;
      }
    });

    // Managed Printers Fleet actions
    $("fleetGrid").addEventListener("click", async (e) => {
      const copyBtn = e.target.closest("[data-copy-raw]");
      if (copyBtn) {
        try {
          await navigator.clipboard.writeText(copyBtn.dataset.copyRaw);
          showToast("Copied Android path!");
        } catch {
          showToast("Copy failed", "err");
        }
        return;
      }

      const btn = e.target.closest("[data-fleet-action]");
      if (!btn) return;
      const action = btn.dataset.fleetAction;
      const pid = parseInt(btn.dataset.id, 10);
      const pr = state.printers.find((x) => x.id === pid);

      try {
        if (action === "select") {
          selectPrinter(pid);
          showToast(`Selected ${pr?.name || "printer"}`);
          return;
        }
        if (action === "edit" && pr) {
          openPrinterModal(pr, true);
          return;
        }
        if (action === "default") {
          await apiFetch(`api/printers/${pid}/default`, { method: "POST" });
          showToast(`${pr?.name || "Printer"} set as default`);
          await loadStatus();
          return;
        }
        if (action === "resync") {
          const res = await apiFetch(`api/printers/${pid}/resync`, { method: "POST" });
          showToast(res.message || "CUPS queue resynced");
          await loadStatus();
          return;
        }
        if (action === "delete") {
          if (!confirm(`Remove '${pr?.name}' from managed printers? (Print history will be preserved.)`)) return;
          await apiFetch(`api/printers/${pid}`, { method: "DELETE" });
          if (state.selectedPrinterId === pid) state.selectedPrinterId = null;
          showToast(`Removed ${pr?.name}`);
          await loadStatus();
        }
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Add / Edit Printer form submit
    $("printerForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const editId = $("pfId").value.trim();
      const payload = {
        name: $("pfName").value.trim(),
        host: $("pfHost").value.trim(),
        queue_name: $("pfQueue").value.trim(),
        location: $("pfLocation").value.trim() || "Home Office",
        uri: $("pfUri").value.trim(),
        color_mode: $("pfColor").value,
        duplex_mode: $("pfDuplex").value,
        snmp_enabled: $("pfSnmpEnabled").checked,
        snmp_community: $("pfSnmpComm").value.trim() || "public",
        escl_enabled: $("pfEsclEnabled").checked,
        escl_port: parseInt($("pfEsclPort").value, 10) || 80,
        hold_new_jobs: $("pfHold").checked,
        is_default: $("pfDefault").checked,
      };
      const btn = $("btnSavePrinter");
      btn.disabled = true;
      btn.textContent = "Saving…";
      try {
        let res;
        if (editId) {
          if (!payload.queue_name) delete payload.queue_name;
          res = await apiFetch(`api/printers/${editId}`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          showToast(`Updated ${res.printer.name}`);
        } else {
          res = await apiFetch("api/printers", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          state.selectedPrinterId = res.printer.id;
          showToast(`Added ${res.printer.name} (CUPS + mDNS live!)`);
        }
        closeModal("printerModal");
        await loadStatus();
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = "💾 Save Printer";
      }
    });

    // Copy buttons
    document.querySelectorAll("[data-copy]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const text = $(btn.dataset.copy).textContent;
        try {
          await navigator.clipboard.writeText(text);
          showToast("Copied to clipboard!");
        } catch {
          showToast("Copy failed — please select manually", "err");
        }
      });
    });

    // Header actions
    $("btnRefreshAll").addEventListener("click", async () => {
      try {
        await apiFetch("api/refresh", { method: "POST" });
        await Promise.all([loadStatus(), loadJobs(), loadScans()]);
        showToast("All printers refreshed");
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $("btnTogglePause").addEventListener("click", async () => {
      const currentlyPaused = !!state.status?.printer?.queue_paused;
      const qs = selectedPrinterQuery();
      try {
        await apiFetch(`${currentlyPaused ? "api/queue/resume" : "api/queue/pause"}${qs ? `?${qs}` : ""}`, {
          method: "POST",
        });
        await loadStatus();
        showToast(currentlyPaused ? "Print queue resumed" : "Print queue paused");
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $("btnToggleHold").addEventListener("click", async () => {
      const currentlyHeld = !!state.status?.printer?.hold_new_jobs;
      try {
        await apiFetch("api/queue/hold-mode", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: !currentlyHeld, printer_id: state.selectedPrinterId }),
        });
        await loadStatus();
        showToast(!currentlyHeld ? "Incoming jobs will hold for approval" : "Incoming jobs will print automatically");
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $("btnResyncCups").addEventListener("click", async () => {
      const qs = selectedPrinterQuery();
      try {
        const res = await apiFetch(`api/cups/resync${qs ? `?${qs}` : ""}`, { method: "POST" });
        await loadStatus();
        showToast(res.message || "CUPS queue synchronized");
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Dropzone & file input
    const dropzone = $("dropzone");
    const fileInput = $("fileInput");
    const updateFileLabel = (file) => {
      if (file) {
        $("dropzoneTitle").textContent = file.name;
        $("dropzoneSub").textContent = `${fmtBytes(file.size)} • Ready to print`;
      } else {
        $("dropzoneTitle").textContent = "Tap to choose a file or drag & drop here";
        $("dropzoneSub").textContent = "Up to 100 MB • Archived automatically for 1-click reprint";
      }
    };
    fileInput.addEventListener("change", () => updateFileLabel(fileInput.files[0]));
    ["dragenter", "dragover"].forEach((ev) =>
      dropzone.addEventListener(ev, (e) => {
        e.preventDefault();
        dropzone.classList.add("dragover");
      })
    );
    ["dragleave", "drop"].forEach((ev) =>
      dropzone.addEventListener(ev, (e) => {
        e.preventDefault();
        dropzone.classList.remove("dragover");
      })
    );
    dropzone.addEventListener("drop", (e) => {
      if (e.dataTransfer?.files?.length) {
        fileInput.files = e.dataTransfer.files;
        updateFileLabel(e.dataTransfer.files[0]);
      }
    });

    // Upload Print form
    $("printUploadForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const file = fileInput.files[0];
      if (!file) {
        showToast("Please select a file first", "err");
        return;
      }
      const btn = $("btnSubmitPrint");
      btn.disabled = true;
      btn.textContent = "Sending to printer…";
      try {
        const fd = new FormData();
        fd.append("file", file);
        const pid = $("printPrinterSelect").value;
        if (pid) fd.append("printer_id", pid);
        fd.append("title", $("printTitle").value.trim());
        fd.append("copies", $("printCopies").value);
        fd.append("color_mode", $("printColorMode").value);
        fd.append("sides", $("printSides").value);
        fd.append("media", $("printMedia").value);
        fd.append("page_ranges", $("printPageRanges").value.trim());
        fd.append("orientation", $("printOrientation").value);
        fd.append("fit_to_page", $("printFitToPage").checked ? "true" : "false");
        if ($("printHoldJob").checked) fd.append("hold", "true");

        const res = await apiFetch("api/print", { method: "POST", body: fd });
        showToast(`Queued job #${res.job.id} on ${res.job.printer_name || "printer"}`);
        fileInput.value = "";
        $("printTitle").value = "";
        updateFileLabel(null);
        await Promise.all([loadStatus(), loadJobs()]);
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
        const pr = state.printers.find((x) => String(x.id) === $("printPrinterSelect").value);
        btn.textContent = `🖨️ Send to ${pr?.name || "Printer"}`;
      }
    });

    // Quick Text Print
    $("printTextForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const text = $("textBody").value.trim();
      if (!text) return showToast("Enter some text to print", "err");
      const pid = parseInt($("printPrinterSelect").value, 10) || state.selectedPrinterId;
      try {
        const res = await apiFetch("api/print/text", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            title: $("textTitle").value.trim() || "Quick Note",
            text,
            printer_id: pid,
            copies: parseInt($("textCopies").value, 10) || 1,
          }),
        });
        showToast(`Queued text print #${res.job.id}`);
        $("textBody").value = "";
        await Promise.all([loadStatus(), loadJobs()]);
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Print from URL
    $("printUrlForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const url = $("urlInput").value.trim();
      if (!url) return;
      const pid = parseInt($("printPrinterSelect").value, 10) || state.selectedPrinterId;
      try {
        const res = await apiFetch("api/print/url", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url, title: $("urlTitle").value.trim() || null, printer_id: pid }),
        });
        showToast(`Queued URL print #${res.job.id}`);
        $("urlInput").value = "";
        $("urlTitle").value = "";
        await Promise.all([loadStatus(), loadJobs()]);
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // History filters
    $("historyPrinterFilter").addEventListener("change", loadJobs);
    $("historySearch").addEventListener("input", loadJobs);
    $("historyStatusFilter").addEventListener("change", loadJobs);
    $("historySourceFilter").addEventListener("change", loadJobs);

    // Delegated job actions
    ["activeQueueList", "historyList"].forEach((listId) => {
      $(listId).addEventListener("click", async (e) => {
        const btn = e.target.closest("[data-job-action]");
        if (!btn) return;
        const action = btn.dataset.jobAction;
        const id = parseInt(btn.dataset.id, 10);
        const job = state.jobs.find((j) => j.id === id);

        try {
          if (action === "preview") {
            openPreview(
              job?.title || `Job #${id}`,
              apiUrl(`api/jobs/${id}/file`),
              apiUrl(`api/jobs/${id}/file?download=1`),
              job?.document_format || "application/pdf"
            );
            return;
          }
          if (action === "reprint") {
            openReprintModal("job", String(id), job?.title || `Job #${id}`, job || {});
            return;
          }
          if (action === "delete") {
            if (!confirm(`Delete print history entry #${id}?`)) return;
            await apiFetch(`api/jobs/${id}`, { method: "DELETE" });
            showToast(`Deleted job #${id}`);
          } else {
            await apiFetch(`api/jobs/${id}/${action}`, { method: "POST" });
            showToast(`Job #${id}: ${action} completed`);
          }
          await Promise.all([loadStatus(), loadJobs()]);
        } catch (err) {
          showToast(err.message, "err");
        }
      });
    });

    // Reprint modal submit
    $("reprintForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const type = $("reprintTargetType").value;
      const target = $("reprintTargetId").value;
      const targetPrinterId = parseInt($("reprintPrinterSelect").value, 10) || state.selectedPrinterId;
      const payload = {
        printer_id: targetPrinterId,
        copies: parseInt($("reprintCopies").value, 10) || 1,
        color_mode: $("reprintColorMode").value,
        sides: $("reprintSides").value,
        media: $("reprintMedia").value,
      };
      try {
        if (type === "job") {
          const res = await apiFetch(`api/jobs/${target}/reprint`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          showToast(`Reprint queued (#${res.job.id} on ${res.job.printer_name || "printer"})`);
        } else {
          const res = await apiFetch("api/scans/print", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ rel_path: target, ...payload }),
          });
          showToast(`Scan sent to ${res.job.printer_name || "printer"} (#${res.job.id})`);
        }
        closeModal("reprintModal");
        await Promise.all([loadStatus(), loadJobs()]);
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Trigger remote AirScan / eSCL scan
    $("triggerScanForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = $("btnTriggerScan");
      btn.disabled = true;
      btn.textContent = "Scanning…";
      const pid = parseInt($("scanPrinterSelect").value, 10) || state.selectedPrinterId;
      try {
        const res = await apiFetch("api/scans/trigger", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            printer_id: pid,
            source: $("scanSource").value,
            color_mode: $("scanColor").value,
            dpi: parseInt($("scanDpi").value, 10),
            document_format: $("scanFormat").value,
            prefix: $("scanPrefix").value.trim() || "scan",
          }),
        });
        showToast(`Scan saved: ${res.scan.primary_file} (${res.scan.pages} pg)`);
        await Promise.all([loadStatus(), loadScans(true)]);
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = "📷 Scan Now";
      }
    });

    // Scans filters & multi-select
    $("scansSearch").addEventListener("input", () => loadScans(false));
    $("scansSort").addEventListener("change", () => loadScans(false));
    $("btnRefreshScans").addEventListener("click", async () => {
      await loadScans(true);
      await loadStatus();
      showToast("Scans list refreshed");
    });

    $("scansGrid").addEventListener("change", (e) => {
      const cb = e.target.closest("[data-scan-select]");
      if (!cb) return;
      const rp = cb.dataset.scanSelect;
      if (cb.checked) state.selectedScans.add(rp);
      else state.selectedScans.delete(rp);
      updateZipButton();
    });

    $("scansGrid").addEventListener("click", async (e) => {
      if (e.target.closest("[data-scan-select]")) return;
      const btn = e.target.closest("[data-scan-action]");
      if (!btn) return;
      const action = btn.dataset.scanAction;
      const rp = btn.dataset.path;
      const item = state.scans.find((s) => s.rel_path === rp);
      const enc = encodePathSegments(rp);

      try {
        if (action === "preview") {
          openPreview(
            item?.name || rp,
            apiUrl(`api/scans/file/${enc}`),
            apiUrl(`api/scans/file/${enc}?download=1`),
            item?.mime_type || "application/pdf"
          );
          return;
        }
        if (action === "print") {
          openReprintModal("scan", rp, item?.name || rp, { copies: 1, sides: "one-sided" });
          return;
        }
        if (action === "rename") {
          const nextName = prompt("Enter new filename:", item?.name || rp);
          if (!nextName || nextName.trim() === item?.name) return;
          await apiFetch("api/scans/rename", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ rel_path: rp, new_name: nextName.trim() }),
          });
          showToast("Scan renamed");
          await loadScans(true);
          return;
        }
        if (action === "delete") {
          if (!confirm(`Permanently delete '${item?.name || rp}'?`)) return;
          await apiFetch(`api/scans/file/${enc}`, { method: "DELETE" });
          state.selectedScans.delete(rp);
          showToast("Scan deleted");
          await Promise.all([loadStatus(), loadScans(true)]);
        }
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $("btnDownloadZip").addEventListener("click", async () => {
      const paths = Array.from(state.selectedScans);
      if (!paths.length) return;
      try {
        const resp = await apiFetch("api/scans/zip", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ rel_paths: paths }),
        });
        const blob = await resp.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = "scans_bundle.zip";
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // LAN Printer Discovery + 1-click Add to Manager
    $("btnDiscoverPrinters").addEventListener("click", async () => {
      const btn = $("btnDiscoverPrinters");
      const listEl = $("discoveredPrintersList");
      btn.disabled = true;
      btn.textContent = "Scanning LAN…";
      listEl.innerHTML = `<div class="muted-text">Listening for IPP / AirPrint / Mopria printers on your local network (3s)…</div>`;
      try {
        const res = await apiFetch("api/discover?timeout=3");
        const printers = res.printers || [];
        state.discoveredPrinters = printers;
        if (!printers.length) {
          listEl.innerHTML = `<div class="empty-state">No other IPP/AirPrint printers responded to mDNS right now. Click "+ Add Printer Manually" above to add any printer by IP address.</div>`;
        } else {
          listEl.innerHTML = printers
            .map(
              (pr, idx) => `
              <div class="discovered-item">
                <div>
                  <div class="job-title">${escapeHtml(pr.name)}</div>
                  <div class="job-meta">
                    <span>${escapeHtml(pr.model)}</span>
                    <span class="cap-chip">${pr.color ? "Color" : "Mono"}</span>
                    ${pr.duplex ? `<span class="cap-chip">Duplex</span>` : ""}
                    ${pr.escl_scanner ? `<span class="cap-chip">AirScan</span>` : ""}
                  </div>
                  <div style="margin-top:6px;"><code>${escapeHtml(pr.uri)}</code></div>
                </div>
                <div class="row-actions">
                  <button class="btn btn-primary btn-xs" data-discover-add="${idx}">+ Add to Manager</button>
                  <button class="btn btn-ghost btn-xs" data-copy-raw="${escapeHtml(pr.host)}">Copy IP</button>
                </div>
              </div>`
            )
            .join("");
        }
      } catch (err) {
        listEl.innerHTML = `<div class="empty-state">Discovery error: ${escapeHtml(err.message)}</div>`;
      } finally {
        btn.disabled = false;
        btn.textContent = "🔎 Scan Network for Printers";
      }
    });

    $("discoveredPrintersList").addEventListener("click", async (e) => {
      const addBtn = e.target.closest("[data-discover-add]");
      if (addBtn) {
        const pr = state.discoveredPrinters[parseInt(addBtn.dataset.discoverAdd, 10)];
        if (pr) {
          openPrinterModal(
            {
              name: `${pr.name} (Manager)`,
              host: pr.host,
              uri: pr.uri,
              location: pr.note || "Home Office",
              color: pr.color,
              duplex: pr.duplex,
              escl_scanner: pr.escl_scanner,
            },
            false
          );
        }
        return;
      }
      const copyBtn = e.target.closest("[data-copy-raw]");
      if (!copyBtn) return;
      try {
        await navigator.clipboard.writeText(copyBtn.dataset.copyRaw);
        showToast(`Copied: ${copyBtn.dataset.copyRaw}`);
      } catch {
        showToast("Copy failed", "err");
      }
    });

    $("btnReloadActivity").addEventListener("click", loadActivity);
  }

  // ------------------------------------------------------------------
  // Init & Periodic Refresh
  // ------------------------------------------------------------------
  async function init() {
    bindEvents();
    await Promise.all([loadStatus(), loadJobs(), loadScans()]);
    setInterval(() => {
      loadStatus();
      if (state.activeTab === "history") loadJobs();
      if (state.activeTab === "scans") loadScans(false);
    }, 6000);
  }

  init();
})();
