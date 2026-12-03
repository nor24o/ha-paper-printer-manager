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
    CONF_SCAN_INTERVAL,
    DEFAULT_BASE_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import PaperPrinterApiClient


class PaperPrinterConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle UI setup of Paper Printer Manager."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}

        if user_input is not None:
            base_url = user_input[CONF_BASE_URL].strip().rstrip("/")
            api_token = (user_input.get(CONF_API_TOKEN) or "").strip()
            scan_interval = int(user_input.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))

            client = PaperPrinterApiClient(async_get_clientsession(self.hass), base_url, api_token)
            try:
                health = await client.async_get_health()
                await client.async_get_ha_state()
            except Exception:
                errors["base"] = "cannot_connect"
            else:
                unique = f"{base_url}_{health.get('queue_name', 'default')}"
                await self.async_set_unique_id(unique)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=health.get("printer_name") or "Paper Printer Manager",
                    data={
                        CONF_BASE_URL: base_url,
                        CONF_API_TOKEN: api_token,
                        CONF_SCAN_INTERVAL: scan_interval,
                    },
                )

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
