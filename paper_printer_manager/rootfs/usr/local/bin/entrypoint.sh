#!/usr/bin/env bash
set -euo pipefail

OPTIONS_FILE="/data/options.json"

read_opt() {
    local key="$1"
    local default="$2"
    if [[ -f "${OPTIONS_FILE}" ]]; then
        local val
        val=$(jq -r --arg k "${key}" 'if has($k) and .[$k] != null then (.[$k] | tostring) else "" end' "${OPTIONS_FILE}" 2>/dev/null || true)
        if [[ -n "${val}" ]]; then
            echo "${val}"
            return
        fi
    fi
    echo "${default}"
}

export CUPS_PORT="${CUPS_PORT:-$(read_opt cups_port 631)}"
export ENABLE_MDNS="${ENABLE_MDNS:-$(read_opt enable_mdns true)}"
export SCANS_DIR="${SCANS_DIR:-$(read_opt scans_dir /share/scans)}"
export DATA_DIR="${DATA_DIR:-/data}"

echo "[paper-printer-manager] Starting up..."
echo "[paper-printer-manager] CUPS port: ${CUPS_PORT} | mDNS: ${ENABLE_MDNS} | Scans dir: ${SCANS_DIR}"

mkdir -p "${DATA_DIR}/archive" "${DATA_DIR}/thumbnails" "${DATA_DIR}/cups/ppd" "${SCANS_DIR}" /etc/cups/ppd /run/cups /var/spool/cups /var/log/cups /var/run/avahi-daemon

# Restore persisted CUPS queues, PPDs, and stable UUIDs across add-on updates & restarts
if [[ -s "${DATA_DIR}/cups/printers.conf" ]]; then
    echo "[paper-printer-manager] Restoring persisted CUPS queues and UUIDs from ${DATA_DIR}/cups..."
    cp -a "${DATA_DIR}/cups/printers.conf" /etc/cups/printers.conf
    chmod 600 /etc/cups/printers.conf || true
    if [[ -d "${DATA_DIR}/cups/ppd" ]]; then
        cp -a "${DATA_DIR}/cups/ppd/." /etc/cups/ppd/ 2>/dev/null || true
    fi
fi

# Render CUPS config with configured port
sed "s/__CUPS_PORT__/${CUPS_PORT}/g" /etc/cups/cupsd.conf.template > /etc/cups/cupsd.conf

# Start CUPS daemon
echo "[paper-printer-manager] Starting CUPS daemon on 0.0.0.0:${CUPS_PORT}..."
/usr/sbin/cupsd -c /etc/cups/cupsd.conf

# Wait for CUPS socket/port to become responsive
for i in $(seq 1 25); do
    if lpstat -r >/dev/null 2>&1; then
        echo "[paper-printer-manager] CUPS scheduler is running."
        break
    fi
    sleep 0.4
done

# Bootstrap CUPS queues, sync deterministic UUIDs, and generate LAN-scoped Avahi config & XMLs
python3 -m app.bootstrap || echo "[paper-printer-manager] Warning: bootstrap returned non-zero; manager will retry dynamically."

# Start Avahi daemon for native Android (Mopria) + iOS (AirPrint) LAN discovery
if [[ "${ENABLE_MDNS}" == "true" ]]; then
    rm -f /var/run/avahi-daemon/pid
    AVAHI_LINE=$(grep -E '^(host-name|allow-interfaces|deny-interfaces)=' /etc/avahi/avahi-daemon.conf 2>/dev/null | tr '\n' ' ' || true)
    echo "[paper-printer-manager] Starting avahi-daemon (no-dbus, coexist mode: ${AVAHI_LINE})..."
    if /usr/sbin/avahi-daemon --no-drop-root --no-rlimits --daemonize; then
        echo "[paper-printer-manager] avahi-daemon started cleanly."
        export AVAHI_ACTIVE="true"
    else
        echo "[paper-printer-manager] avahi-daemon could not start; falling back to Python zeroconf broadcaster."
        export AVAHI_ACTIVE="false"
    fi
else
    export AVAHI_ACTIVE="false"
fi

echo "[paper-printer-manager] Launching Paper Printer Manager web & API server..."
exec python3 -m app.main
