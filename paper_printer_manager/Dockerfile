FROM docker.io/library/python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    cups \
    cups-client \
    cups-filters \
    cups-bsd \
    avahi-daemon \
    avahi-utils \
    printer-driver-brlaser \
    printer-driver-escpr \
    printer-driver-splix \
    poppler-utils \
    ghostscript \
    jq \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /etc/avahi/services/*

WORKDIR /opt/paper_printer_manager

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY rootfs/ /
COPY app/ ./app/

RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh \
    && chmod +x /usr/local/bin/entrypoint.sh \
    && mkdir -p /data/archive /data/thumbnails /var/spool/cups /var/run/cups /var/log/cups /var/run/avahi-daemon

EXPOSE 8099 631 2121

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
