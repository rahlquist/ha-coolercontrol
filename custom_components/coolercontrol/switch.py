"""Turn alerts on and off."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONTROL_PREFIX
from .coordinator import CoolerControlConfigEntry, CoolerControlCoordinator
from .entity import CoolerControlEntity, async_add_dynamic

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CoolerControlConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the switches."""
    coordinator = entry.runtime_data
    async_add_dynamic(
        coordinator,
        async_add_entities,
        lambda: coordinator.data.alerts,
        lambda uid: AlertSwitch(coordinator, uid),
    )


class AlertSwitch(CoolerControlEntity, SwitchEntity):
    """Whether CoolerControl evaluates an alert."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:bell-cog"

    def __init__(self, coordinator: CoolerControlCoordinator, uid: str) -> None:
        """Initialize the switch."""
        super().__init__(coordinator, f"{CONTROL_PREFIX}_alert_{uid}")
        self._uid = uid
        self._attr_name = f"Alert {coordinator.data.alerts[uid]['name']} enabled"

    @property
    def available(self) -> bool:
        """Return whether the alert exists."""
        return self.coordinator.connected and self._uid in self.coordinator.data.alerts

    @property
    def is_on(self) -> bool:
        """Return whether the alert is enabled."""
        return bool(self.coordinator.data.alerts.get(self._uid, {}).get("enabled"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the alert."""
        await self._set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the alert. This also cancels a shutdown it has started."""
        await self._set_enabled(False)

    async def _set_enabled(self, enabled: bool) -> None:
        await self.coordinator.async_write(
            self._context, "set_alert", {"alert": self._uid, "enabled": enabled}
        )
