"""Binary sensors for Paper Printer Manager."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PaperPrinterCoordinator


@dataclass(frozen=True, kw_only=True)
class PaperPrinterBinaryDescription(BinarySensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], bool]


BINARY_SENSORS: tuple[PaperPrinterBinaryDescription, ...] = (
    PaperPrinterBinaryDescription(
        key="printer_online",
        name="Printer Online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        value_fn=lambda d: bool(d.get("online")),
    ),
    PaperPrinterBinaryDescription(
        key="printer_problem",
        name="Printer Problem",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d: bool(d.get("problem")),
    ),
    PaperPrinterBinaryDescription(
        key="adf_loaded",
        name="ADF Paper Loaded",
        icon="mdi:file-document-multiple",
        value_fn=lambda d: bool(d.get("adf_loaded")),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: PaperPrinterCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([PaperPrinterBinarySensor(coord, desc) for desc in BINARY_SENSORS])


class PaperPrinterBinarySensor(CoordinatorEntity[PaperPrinterCoordinator], BinarySensorEntity):
    entity_description: PaperPrinterBinaryDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: PaperPrinterCoordinator,
        description: PaperPrinterBinaryDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.entry_id}_{description.key}"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool | None:
        if not self.coordinator.data:
            return None
        return self.entity_description.value_fn(self.coordinator.data)
