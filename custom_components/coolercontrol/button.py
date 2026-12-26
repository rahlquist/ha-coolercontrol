"""Reset fans and pumps."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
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
    """Set up the buttons."""
    coordinator = entry.runtime_data
    async_add_dynamic(
        coordinator,
        async_add_entities,
        coordinator.data.controllable_channels,
        lambda key: ResetButton(coordinator, *key),
    )


class ResetButton(CoolerControlDeviceEntity, ButtonEntity):
    """Hand a channel back to its firmware or driver default."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:restore"

    def __init__(self, coordinator: CoolerControlCoordinator, uid: str, name: str) -> None:
        """Initialize the button."""
        super().__init__(coordinator, uid, f"{name}_reset", control=True)
        self._name = name
        self._attr_name = f"{coordinator.data.channel_label(uid, name)} reset to default"

    async def async_press(self) -> None:
        """Reset the channel."""
        await self.coordinator.async_write(
            lambda client: client.reset_channel(self.uid, self._name)
        )
