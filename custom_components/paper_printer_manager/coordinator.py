"""DataUpdateCoordinator and HTTP API client for Paper Printer Manager."""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN

logger = logging.getLogger(__name__)


class PaperPrinterApiClient:
    """Async client talking to the Paper Printer Manager Add-on / Docker API."""

    def __init__(self, session: aiohttp.ClientSession, base_url: str, api_token: str = "") -> None:
        self.session = session
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token.strip()

    def _headers(self) -> dict[str, str]:
        if self.api_token:
            return {"Authorization": f"Bearer {self.api_token}"}
        return {}

    async def async_get_health(self) -> dict[str, Any]:
        async with self.session.get(
            f"{self.base_url}/api/health",
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            resp.raise_for_status()
            return await resp.json()

    async def async_get_ha_state(self, printer_id: int | None = None) -> dict[str, Any]:
        params = {"printer_id": str(printer_id)} if printer_id is not None else None
        async with self.session.get(
            f"{self.base_url}/api/ha/state",
            params=params,
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            resp.raise_for_status()
            return await resp.json()

    async def async_get_printers(self) -> list[dict[str, Any]]:
        async with self.session.get(
            f"{self.base_url}/api/printers",
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            resp.raise_for_status()
            payload = await resp.json()
            return payload.get("printers", [])

    async def async_post(self, path: str, json_data: dict[str, Any] | None = None, timeout: int = 30) -> dict[str, Any]:
        async with self.session.post(
            f"{self.base_url}{path}",
            json=json_data,
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            resp.raise_for_status()
            return await resp.json()

    async def async_upload_print(
        self,
        *,
        filename: str,
        file_bytes: bytes,
        title: str = "",
        printer_id: int | None = None,
        copies: int = 1,
        sides: str = "one-sided",
        media: str = "iso_a4_210x297mm",
        hold: bool | None = None,
    ) -> dict[str, Any]:
        form = aiohttp.FormData()
        form.add_field("file", file_bytes, filename=filename)
        form.add_field("title", title or Path(filename).stem)
        form.add_field("copies", str(copies))
        form.add_field("sides", sides)
        form.add_field("media", media)
        form.add_field("source", "home_assistant")
        if printer_id is not None:
            form.add_field("printer_id", str(printer_id))
        if hold is not None:
            form.add_field("hold", "true" if hold else "false")

        async with self.session.post(
            f"{self.base_url}/api/print",
            data=form,
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            resp.raise_for_status()
            return await resp.json()


class PaperPrinterCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator polling /api/ha/state from the Paper Printer Manager service."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        entry_id: str,
        base_url: str,
        api_token: str,
        scan_interval: int,
        printer_id: int | None = None,
    ) -> None:
        self.entry_id = entry_id
        self.printer_id = printer_id
        self.api = PaperPrinterApiClient(async_get_clientsession(hass), base_url, api_token)
        super().__init__(
            hass,
            logger,
            name=f"{DOMAIN}_{entry_id}",
            update_interval=timedelta(seconds=max(5, scan_interval)),
        )

    @property
    def device_info(self) -> DeviceInfo:
        data = self.data or {}
        model = data.get("make_and_model") or "Network Printer"
        vendor = model.split()[0] if model else "Generic"
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry_id)},
            name=data.get("printer_name") or "Paper Printer Manager",
            manufacturer=vendor,
            model=model,
            sw_version=data.get("version"),
            configuration_url=self.api.base_url,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            return await self.api.async_get_ha_state(printer_id=self.printer_id)
        except Exception as exc:
            raise UpdateFailed(f"Error communicating with Paper Printer Manager at {self.api.base_url}: {exc}") from exc
