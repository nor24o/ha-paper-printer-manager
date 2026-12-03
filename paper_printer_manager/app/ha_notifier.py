"""Optional Home Assistant Core event emitter via Supervisor API."""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class HomeAssistantNotifier:
    """Fires native Home Assistant events when running inside HA OS / Supervised."""

    def __init__(self, supervisor_token: str) -> None:
        self.supervisor_token = supervisor_token.strip()

    @property
    def enabled(self) -> bool:
        return bool(self.supervisor_token)

    async def fire_event(self, event_suffix: str, data: dict[str, Any]) -> None:
        if not self.enabled:
            return
        event_type = f"paper_printer_manager_{event_suffix}"
        headers = {"Authorization": f"Bearer {self.supervisor_token}"}
        for base in ("http://supervisor", "http://172.30.32.2"):
            try:
                async with httpx.AsyncClient(timeout=4.0) as client:
                    resp = await client.post(
                        f"{base}/core/api/events/{event_type}",
                        json=data,
                        headers=headers,
                    )
                    if resp.status_code < 400:
                        return
                    logger.debug("HA event %s via %s returned HTTP %s", event_type, base, resp.status_code)
            except Exception as exc:
                logger.debug("Could not emit HA event %s via %s: %s", event_type, base, exc)
