"""Switches for Pause Print Queue and Hold-for-Approval mode."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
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
            QueuePausedSwitch(coord),
            HoldNewJobsSwitch(coord),
        ]
    )


class QueuePausedSwitch(CoordinatorEntity[PaperPrinterCoordinator], SwitchEntity):
    _attr_has_entity_name = True
    _attr_name = "Pause Print Queue"
    _attr_icon = "mdi:pause-circle"

    def __init__(self, coordinator: PaperPrinterCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_queue_paused"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool:
        return bool((self.coordinator.data or {}).get("queue_paused"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.api.async_post("/api/queue/pause")
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.api.async_post("/api/queue/resume")
        await self.coordinator.async_request_refresh()


class HoldNewJobsSwitch(CoordinatorEntity[PaperPrinterCoordinator], SwitchEntity):
    _attr_has_entity_name = True
    _attr_name = "Hold Jobs for Approval"
    _attr_icon = "mdi:hand-back-right"

    def __init__(self, coordinator: PaperPrinterCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_hold_new_jobs"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool:
        return bool((self.coordinator.data or {}).get("hold_new_jobs"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.api.async_post("/api/queue/hold-mode", {"enabled": True})
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.api.async_post("/api/queue/hold-mode", {"enabled": False})
        await self.coordinator.async_request_refresh()
