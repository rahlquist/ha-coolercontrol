"""Manual fan and pump duty."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import CoolerControlConfigEntry, CoolerControlCoordinator
from .entity import CoolerControlDeviceEntity, async_add_dynamic

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CoolerControlConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the numbers."""
    coordinator = entry.runtime_data
    async_add_dynamic(
        coordinator,
        async_add_entities,
        coordinator.data.controllable_channels,
        lambda key: ManualDuty(coordinator, *key),
    )


class ManualDuty(CoolerControlDeviceEntity, NumberEntity):
    """A fixed duty that replaces the profile until another one is chosen.

    Disabled at first: CoolerControl saves the value, so it stays in force when Home
    Assistant is gone, and the fan no longer reacts to temperature.
    """

    _attr_entity_registry_enabled_default = False
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:fan-speed-1"

    def __init__(self, coordinator: CoolerControlCoordinator, uid: str, name: str) -> None:
        """Initialize the number."""
        super().__init__(coordinator, uid, f"{name}_manual", control=True)
        self._name = name
        self._attr_name = f"{coordinator.data.channel_label(uid, name)} manual duty"

    @property
    def native_min_value(self) -> float:
        """Return the lowest duty allowed."""
        return self.coordinator.duty_limits(self.uid, self._name)[0]

    @property
    def native_max_value(self) -> float:
        """Return the highest duty allowed."""
        return self.coordinator.duty_limits(self.uid, self._name)[1]

    @property
    def native_value(self) -> float | None:
        """Return the fixed duty, if one is set."""
        return self.coordinator.data.settings.get((self.uid, self._name), {}).get("speed_fixed")

    async def async_set_native_value(self, value: float) -> None:
        """Set a fixed duty."""
        await self.coordinator.async_write(
            lambda client: client.set_manual(self.uid, self._name, round(value))
        )
