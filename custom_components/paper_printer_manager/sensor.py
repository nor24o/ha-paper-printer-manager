"""Sensors for Paper Printer Manager (Brother DCP-L2550DN)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote

from homeassistant.components.sensor import SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PaperPrinterCoordinator


@dataclass(frozen=True, kw_only=True)
class PaperPrinterSensorDescription(SensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], Any]
    attrs_fn: Callable[[dict[str, Any], PaperPrinterCoordinator], dict[str, Any]] | None = None


def _latest_job_attrs(data: dict[str, Any], coord: PaperPrinterCoordinator) -> dict[str, Any]:
    job = data.get("last_job") or {}
    if not job:
        return {}
    return {
        "job_id": job.get("id"),
        "source": job.get("source"),
        "status": job.get("status"),
        "copies": job.get("copies"),
        "sides": job.get("sides"),
        "pages": job.get("pages"),
        "origin_host": job.get("origin_host"),
        "created_at": job.get("created_at"),
    }


def _latest_scan_attrs(data: dict[str, Any], coord: PaperPrinterCoordinator) -> dict[str, Any]:
    scan = data.get("latest_scan") or {}
    if not scan:
        return {}
    rel = scan.get("rel_path", "")
    enc = "/".join(quote(seg) for seg in rel.split("/")) if rel else ""
    return {
        "rel_path": rel,
        "size": scan.get("size"),
        "modified_at": scan.get("modified_at"),
        "mime_type": scan.get("mime_type"),
        "download_url": f"{coord.api.base_url}/api/scans/file/{enc}?download=1" if enc else None,
        "view_url": f"{coord.api.base_url}/api/scans/file/{enc}" if enc else None,
    }


SENSORS: tuple[PaperPrinterSensorDescription, ...] = (
    PaperPrinterSensorDescription(
        key="printer_status",
        name="Printer Status",
        icon="mdi:printer",
        value_fn=lambda d: (
            d.get("current_operation")
            if d.get("current_operation") in ("copying", "scanning", "attention_required", "warming_up")
            else d.get("state", "unknown")
        ),
        attrs_fn=lambda d, _: {
            "current_operation": d.get("current_operation", "unknown"),
            "last_device_operation": d.get("last_device_operation", ""),
            "state_reasons": d.get("state_reasons", []),
            "state_message": d.get("state_message", ""),
            "lcd_display": d.get("lcd_display", ""),
            "duplex_pages": d.get("duplex_pages"),
            "device_scans_total": d.get("device_scans_total"),
            "lan_ipp_url": d.get("lan_ipp_url"),
            "tailscale_ipp_url": d.get("tailscale_ipp_url"),
            "tailscale_web_url": d.get("tailscale_web_url"),
        },
    ),
    PaperPrinterSensorDescription(
        key="last_device_operation",
        name="Last Device Operation",
        icon="mdi:printer-eye",
        value_fn=lambda d: d.get("last_device_operation") or "Idle",
        attrs_fn=lambda d, _: {
            "current_operation": d.get("current_operation", "unknown"),
            "lcd_display": d.get("lcd_display", ""),
            "device_scans_total": d.get("device_scans_total"),
        },
    ),
    PaperPrinterSensorDescription(
        key="toner_level",
        name="Primary Toner / Ink Level",
        icon="mdi:water",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.get("toner_level"),
        attrs_fn=lambda d, _: {
            "supplies": d.get("supplies", []),
            "supports_color": d.get("supports_color", False),
            "supports_duplex": d.get("supports_duplex", True),
        },
    ),
    PaperPrinterSensorDescription(
        key="drum_level",
        name="Drum Unit Life",
        icon="mdi:cylinder",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.get("drum_level"),
        attrs_fn=lambda d, _: {"drum_remaining_pages": d.get("drum_remaining_pages")},
    ),
    PaperPrinterSensorDescription(
        key="lifetime_pages",
        name="Lifetime Pages",
        icon="mdi:counter",
        native_unit_of_measurement="pages",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: d.get("lifetime_pages"),
    ),
    PaperPrinterSensorDescription(
        key="active_jobs",
        name="Active Print Queue",
        icon="mdi:tray-full",
        native_unit_of_measurement="jobs",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.get("active_jobs", 0),
        attrs_fn=lambda d, _: {"held_jobs": d.get("held_jobs", 0)},
    ),
    PaperPrinterSensorDescription(
        key="total_jobs",
        name="Total Print Jobs",
        icon="mdi:file-document-multiple",
        native_unit_of_measurement="jobs",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: d.get("total_jobs", 0),
        attrs_fn=lambda d, _: {"completed_jobs": d.get("completed_jobs", 0)},
    ),
    PaperPrinterSensorDescription(
        key="pages_today",
        name="Pages Printed Today",
        icon="mdi:file-document-outline",
        native_unit_of_measurement="pages",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: d.get("pages_today", 0),
        attrs_fn=lambda d, _: {"pages_last_7_days": d.get("pages_last_7_days", 0)},
    ),
    PaperPrinterSensorDescription(
        key="last_print_job",
        name="Last Print Job",
        icon="mdi:history",
        value_fn=lambda d: (d.get("last_job") or {}).get("title") or "None",
        attrs_fn=_latest_job_attrs,
    ),
    PaperPrinterSensorDescription(
        key="scans_count",
        name="Scans Count",
        icon="mdi:scanner",
        native_unit_of_measurement="files",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.get("scans_count", 0),
    ),
    PaperPrinterSensorDescription(
        key="latest_scan",
        name="Latest Scan",
        icon="mdi:file-pdf-box",
        value_fn=lambda d: (d.get("latest_scan") or {}).get("name") or "None",
        attrs_fn=_latest_scan_attrs,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: PaperPrinterCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([PaperPrinterSensor(coord, desc) for desc in SENSORS])


class PaperPrinterSensor(CoordinatorEntity[PaperPrinterCoordinator], SensorEntity):
    """Sensor entity backed by PaperPrinterCoordinator."""

    entity_description: PaperPrinterSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: PaperPrinterCoordinator,
        description: PaperPrinterSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.entry_id}_{description.key}"
        self._attr_device_info = coordinator.device_info

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self.coordinator.data or not self.entity_description.attrs_fn:
            return None
        return self.entity_description.attrs_fn(self.coordinator.data, self.coordinator)
