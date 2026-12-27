"""Alert notifications."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import CoolerControlConfigEntry, CoolerControlCoordinator
from .entity import CoolerControlEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CoolerControlConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the event entity."""
    async_add_entities([AlertEvent(entry.runtime_data)])


class AlertEvent(CoolerControlEntity, EventEntity):
    """Fires when any alert changes state."""

    _attr_translation_key = "alert"
    _attr_event_types = ["triggered", "cleared", "error"]

    def __init__(self, coordinator: CoolerControlCoordinator) -> None:
        """Initialize the event."""
        super().__init__(coordinator, "notification")

    async def async_added_to_hass(self) -> None:
        """Listen for alerts."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_alert_listener(self._handle_alert))

    @callback
    def _handle_alert(self, alert: dict[str, Any]) -> None:
        kind = {"Active": "triggered", "Inactive": "cleared", "Error": "error"}.get(
            alert["state"] if isinstance(alert["state"], str) else ""
        )
        if kind is None:
            return
        self._trigger_event(
            kind,
            {
                "name": alert.get("name"),
                "message": alert.get("message"),
                "silenced": alert.get("silenced", False),
                # An alert from while Home Assistant was away, and when it happened.
                "missed": alert.get("missed", False),
                "time": alert.get("timestamp") or alert.get("received"),
            },
        )
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write availability changes only."""
        self.async_write_ha_state()
