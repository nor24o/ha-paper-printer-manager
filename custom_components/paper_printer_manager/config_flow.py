"""Config flow and options flow for Paper Printer Manager."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_API_TOKEN,
    CONF_BASE_URL,
    CONF_PRINTER_ID,
    CONF_SCAN_INTERVAL,
    DEFAULT_BASE_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import PaperPrinterApiClient


class PaperPrinterConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle UI setup of Paper Printer Manager (supports 1 or multiple managed printers)."""

    VERSION = 1

    def __init__(self) -> None:
        self._base_url: str = DEFAULT_BASE_URL
        self._api_token: str = ""
        self._scan_interval: int = DEFAULT_SCAN_INTERVAL
        self._printers: list[dict[str, Any]] = []

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}

        if user_input is not None:
            self._base_url = user_input[CONF_BASE_URL].strip().rstrip("/")
            self._api_token = (user_input.get(CONF_API_TOKEN) or "").strip()
            self._scan_interval = int(user_input.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))

            client = PaperPrinterApiClient(async_get_clientsession(self.hass), self._base_url, self._api_token)
            try:
                health = await client.async_get_health()
                self._printers = await client.async_get_printers()
            except Exception:
                errors["base"] = "cannot_connect"
            else:
                if len(self._printers) > 1:
                    return await self.async_step_select_printer()

                first = self._printers[0] if self._printers else None
                pid = first["id"] if first else None
                qname = first["queue_name"] if first else health.get("queue_name", "default")
                title = first["name"] if first else (health.get("printer_name") or "Paper Printer Manager")
                await self.async_set_unique_id(f"{self._base_url}_{qname}")
                self._abort_if_unique_id_configured()
                data: dict[str, Any] = {
                    CONF_BASE_URL: self._base_url,
                    CONF_API_TOKEN: self._api_token,
                    CONF_SCAN_INTERVAL: self._scan_interval,
                }
                if pid is not None:
                    data[CONF_PRINTER_ID] = pid
                return self.async_create_entry(title=title, data=data)

        schema = vol.Schema(
            {
                vol.Required(CONF_BASE_URL, default=DEFAULT_BASE_URL): str,
                vol.Optional(CONF_API_TOKEN, default=""): str,
                vol.Optional(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): vol.All(
                    int, vol.Range(min=5, max=300)
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_select_printer(self, user_input: dict[str, Any] | None = None):
        choices = {
            str(p["id"]): f"{p['name']} ({p['host']})" for p in self._printers
        }
        if user_input is not None:
            pid = int(user_input[CONF_PRINTER_ID])
            chosen = next((p for p in self._printers if int(p["id"]) == pid), self._printers[0])
            await self.async_set_unique_id(f"{self._base_url}_{chosen['queue_name']}")
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=chosen["name"],
                data={
                    CONF_BASE_URL: self._base_url,
                    CONF_API_TOKEN: self._api_token,
                    CONF_SCAN_INTERVAL: self._scan_interval,
                    CONF_PRINTER_ID: pid,
                },
            )

        schema = vol.Schema({vol.Required(CONF_PRINTER_ID): vol.In(choices)})
        return self.async_show_form(step_id="select_printer", data_schema=schema)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        return PaperPrinterOptionsFlow(config_entry)


class PaperPrinterOptionsFlow(config_entries.OptionsFlow):
    """Allow updating polling interval and token from HA UI."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current_interval = self._entry.options.get(
            CONF_SCAN_INTERVAL,
            self._entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        current_token = self._entry.options.get(
            CONF_API_TOKEN,
            self._entry.data.get(CONF_API_TOKEN, ""),
        )
        schema = vol.Schema(
            {
                vol.Optional(CONF_API_TOKEN, default=current_token): str,
                vol.Optional(CONF_SCAN_INTERVAL, default=current_interval): vol.All(
                    int, vol.Range(min=5, max=300)
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
