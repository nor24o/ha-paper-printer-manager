"""Paper Printer Manager Home Assistant integration entry point & services."""

from __future__ import annotations

import logging
from pathlib import Path

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .const import (
    CONF_API_TOKEN,
    CONF_BASE_URL,
    CONF_PRINTER_ID,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PLATFORMS,
    SERVICE_CANCEL_JOB,
    SERVICE_PRINT_FILE,
    SERVICE_PRINT_TEXT,
    SERVICE_RELEASE_JOB,
    SERVICE_REPRINT_JOB,
    SERVICE_TRIGGER_SCAN,
)
from .coordinator import PaperPrinterCoordinator

logger = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Paper Printer Manager from a UI config entry."""
    hass.data.setdefault(DOMAIN, {})

    base_url = entry.data[CONF_BASE_URL]
    api_token = entry.options.get(CONF_API_TOKEN, entry.data.get(CONF_API_TOKEN, ""))
    scan_interval = int(
        entry.options.get(CONF_SCAN_INTERVAL, entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
    )
    printer_id = entry.data.get(CONF_PRINTER_ID)

    coordinator = PaperPrinterCoordinator(
        hass,
        entry_id=entry.entry_id,
        base_url=base_url,
        api_token=api_token,
        scan_interval=scan_interval,
        printer_id=int(printer_id) if printer_id is not None else None,
    )
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    _async_register_services(hass)
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if not hass.data[DOMAIN]:
            for svc in (
                SERVICE_PRINT_FILE,
                SERVICE_PRINT_TEXT,
                SERVICE_REPRINT_JOB,
                SERVICE_TRIGGER_SCAN,
                SERVICE_CANCEL_JOB,
                SERVICE_RELEASE_JOB,
            ):
                hass.services.async_remove(DOMAIN, svc)
    return unload_ok


def _get_coordinator(hass: HomeAssistant, entry_id: str | None = None) -> PaperPrinterCoordinator:
    entries: dict[str, PaperPrinterCoordinator] = hass.data.get(DOMAIN, {})
    if not entries:
        raise HomeAssistantError("Paper Printer Manager integration is not configured")
    if entry_id and entry_id in entries:
        return entries[entry_id]
    return next(iter(entries.values()))


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_PRINT_FILE):
        return

    async def handle_print_file(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        path_or_url: str = call.data["path_or_url"].strip()
        copies = int(call.data.get("copies", 1))
        sides = call.data.get("sides", "one-sided")
        media = call.data.get("media", "iso_a4_210x297mm")
        title = call.data.get("title", "")
        hold = call.data.get("hold")

        if path_or_url.startswith(("http://", "https://")):
            await coord.api.async_post(
                "/api/print/url",
                {
                    "url": path_or_url,
                    "title": title or None,
                    "copies": copies,
                    "sides": sides,
                    "media": media,
                    "hold": hold,
                    "source": "home_assistant",
                },
            )
        else:
            fpath = Path(path_or_url)
            if not fpath.is_file():
                raise HomeAssistantError(f"File not found on Home Assistant host: {path_or_url}")
            file_bytes = await hass.async_add_executor_job(fpath.read_bytes)
            await coord.api.async_upload_print(
                filename=fpath.name,
                file_bytes=file_bytes,
                title=title or fpath.stem,
                copies=copies,
                sides=sides,
                media=media,
                hold=hold,
            )
        await coord.async_request_refresh()

    async def handle_print_text(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        await coord.api.async_post(
            "/api/print/text",
            {
                "text": call.data["text"],
                "title": call.data.get("title", "Home Assistant Note"),
                "copies": int(call.data.get("copies", 1)),
                "sides": call.data.get("sides", "one-sided"),
                "media": call.data.get("media", "iso_a4_210x297mm"),
                "hold": call.data.get("hold"),
                "source": "home_assistant",
            },
        )
        await coord.async_request_refresh()

    async def handle_reprint_job(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        job_id = int(call.data["job_id"])
        payload = {}
        for k in ("copies", "sides", "media"):
            if k in call.data and call.data[k] is not None:
                payload[k] = call.data[k]
        await coord.api.async_post(f"/api/jobs/{job_id}/reprint", payload)
        await coord.async_request_refresh()

    async def handle_trigger_scan(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        await coord.api.async_post(
            "/api/scans/trigger",
            {
                "source": call.data.get("source", "Platen"),
                "dpi": int(call.data.get("dpi", 300)),
                "color_mode": call.data.get("color_mode", "RGB24"),
                "document_format": call.data.get("document_format", "application/pdf"),
                "prefix": call.data.get("prefix", "scan"),
            },
            timeout=120,
        )
        await coord.async_request_refresh()

    async def handle_cancel_job(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        await coord.api.async_post(f"/api/jobs/{int(call.data['job_id'])}/cancel")
        await coord.async_request_refresh()

    async def handle_release_job(call: ServiceCall) -> None:
        coord = _get_coordinator(hass, call.data.get("entry_id"))
        await coord.api.async_post(f"/api/jobs/{int(call.data['job_id'])}/release")
        await coord.async_request_refresh()

    hass.services.async_register(
        DOMAIN,
        SERVICE_PRINT_FILE,
        handle_print_file,
        schema=vol.Schema(
            {
                vol.Required("path_or_url"): cv.string,
                vol.Optional("title", default=""): cv.string,
                vol.Optional("copies", default=1): vol.All(int, vol.Range(min=1, max=99)),
                vol.Optional("sides", default="one-sided"): cv.string,
                vol.Optional("media", default="iso_a4_210x297mm"): cv.string,
                vol.Optional("hold"): cv.boolean,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_PRINT_TEXT,
        handle_print_text,
        schema=vol.Schema(
            {
                vol.Required("text"): cv.string,
                vol.Optional("title", default="Home Assistant Note"): cv.string,
                vol.Optional("copies", default=1): vol.All(int, vol.Range(min=1, max=99)),
                vol.Optional("sides", default="one-sided"): cv.string,
                vol.Optional("media", default="iso_a4_210x297mm"): cv.string,
                vol.Optional("hold"): cv.boolean,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_REPRINT_JOB,
        handle_reprint_job,
        schema=vol.Schema(
            {
                vol.Required("job_id"): vol.Coerce(int),
                vol.Optional("copies"): vol.All(int, vol.Range(min=1, max=99)),
                vol.Optional("sides"): cv.string,
                vol.Optional("media"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_TRIGGER_SCAN,
        handle_trigger_scan,
        schema=vol.Schema(
            {
                vol.Optional("source", default="Platen"): cv.string,
                vol.Optional("dpi", default=300): vol.All(int, vol.In([150, 200, 300, 600])),
                vol.Optional("color_mode", default="RGB24"): cv.string,
                vol.Optional("document_format", default="application/pdf"): cv.string,
                vol.Optional("prefix", default="scan"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_CANCEL_JOB,
        handle_cancel_job,
        schema=vol.Schema({vol.Required("job_id"): vol.Coerce(int), vol.Optional("entry_id"): cv.string}),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_RELEASE_JOB,
        handle_release_job,
        schema=vol.Schema({vol.Required("job_id"): vol.Coerce(int), vol.Optional("entry_id"): cv.string}),
    )
