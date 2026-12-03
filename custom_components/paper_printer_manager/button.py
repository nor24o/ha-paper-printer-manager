"""Action buttons for triggering Flatbed/ADF scans and refreshing printer telemetry."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PaperPrinterCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: PaperPrinterCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            ScanFlatbedButton(coord),
            ScanAdfButton(coord),
            RefreshPrinterButton(coord),
        ]
    )


class ScanFlatbedButton(CoordinatorEntity[PaperPrinterCoordinator], ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Scan Flatbed (PDF)"
    _attr_icon = "mdi:scanner"

    def __init__(self, coordinator: PaperPrinterCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_scan_flatbed"
        self._attr_device_info = coordinator.device_info

    async def async_press(self) -> None:
        payload = {"source": "Platen", "dpi": 300, "color_mode": "RGB24", "document_format": "application/pdf"}
        if self.coordinator.printer_id is not None:
            payload["printer_id"] = self.coordinator.printer_id
        await self.coordinator.api.async_post("/api/scans/trigger", payload, timeout=120)
        await self.coordinator.async_request_refresh()


class ScanAdfButton(CoordinatorEntity[PaperPrinterCoordinator], ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Scan ADF Multi-Page (PDF)"
    _attr_icon = "mdi:file-document-multiple-outline"

    def __init__(self, coordinator: PaperPrinterCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_scan_adf"
        self._attr_device_info = coordinator.device_info

    async def async_press(self) -> None:
        payload = {"source": "Feeder", "dpi": 300, "color_mode": "RGB24", "document_format": "application/pdf"}
        if self.coordinator.printer_id is not None:
            payload["printer_id"] = self.coordinator.printer_id
        await self.coordinator.api.async_post("/api/scans/trigger", payload, timeout=120)
        await self.coordinator.async_request_refresh()


class RefreshPrinterButton(CoordinatorEntity[PaperPrinterCoordinator], ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Refresh Printer Status"
    _attr_icon = "mdi:refresh"

    def __init__(self, coordinator: PaperPrinterCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_refresh_status"
        self._attr_device_info = coordinator.device_info

    async def async_press(self) -> None:
        qs = f"?printer_id={self.coordinator.printer_id}" if self.coordinator.printer_id is not None else ""
        await self.coordinator.api.async_post(f"/api/refresh{qs}")
        await self.coordinator.async_request_refresh()
