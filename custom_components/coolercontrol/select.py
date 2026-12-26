"""Mode and profile selection."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONTROL_PREFIX, DOMAIN
from .coordinator import CoolerControlConfigEntry, CoolerControlCoordinator
from .entity import CoolerControlDeviceEntity, CoolerControlEntity, async_add_dynamic

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CoolerControlConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the selects."""
    coordinator = entry.runtime_data
    async_add_entities([ModeSelect(coordinator)])
    async_add_dynamic(
        coordinator,
        async_add_entities,
        coordinator.data.controllable_channels,
        lambda key: ProfileSelect(coordinator, *key),
    )


def unique_names(items: dict[str, str]) -> dict[str, str]:
    """Map a distinct name to each UID. CoolerControl allows duplicate names."""
    names = list(items.values())
    return {
        (name if names.count(name) == 1 else f"{name} ({uid[:8]})"): uid
        for uid, name in items.items()
    }


def _find_uid(items: dict[str, str], option: str) -> str:
    # The list may have changed since it was shown.
    if (uid := unique_names(items).get(option)) is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="option_gone",
            translation_placeholders={"option": option},
        )
    return uid


def _name_of(items: dict[str, str], wanted: str | None) -> str | None:
    return next((name for name, uid in unique_names(items).items() if uid == wanted), None)


class ModeSelect(CoolerControlEntity, SelectEntity):
    """The active mode of the computer."""

    _attr_translation_key = "mode"

    def __init__(self, coordinator: CoolerControlCoordinator) -> None:
        """Initialize the select."""
        super().__init__(coordinator, f"{CONTROL_PREFIX}_mode")

    @property
    def options(self) -> list[str]:
        """Return the saved modes."""
        return list(unique_names(self.coordinator.data.modes))

    @property
    def current_option(self) -> str | None:
        """Return the active mode."""
        return _name_of(self.coordinator.data.modes, self.coordinator.data.active_mode)

    async def async_select_option(self, option: str) -> None:
        """Activate a mode."""
        uid = _find_uid(self.coordinator.data.modes, option)
        await self.coordinator.async_write(lambda client: client.activate_mode(uid))


class ProfileSelect(CoolerControlDeviceEntity, SelectEntity):
    """The profile of a fan or pump. Unknown while a manual duty is set."""

    _attr_icon = "mdi:chart-bell-curve"

    def __init__(self, coordinator: CoolerControlCoordinator, uid: str, name: str) -> None:
        """Initialize the select."""
        super().__init__(coordinator, uid, f"{name}_profile", control=True)
        self._name = name
        self._attr_name = f"{coordinator.data.channel_label(uid, name)} profile"

    @property
    def options(self) -> list[str]:
        """Return the profiles."""
        return list(unique_names(self.coordinator.data.profiles))

    @property
    def current_option(self) -> str | None:
        """Return the assigned profile."""
        data = self.coordinator.data
        setting = data.settings.get((self.uid, self._name), {})
        return _name_of(data.profiles, setting.get("profile_uid"))

    async def async_select_option(self, option: str) -> None:
        """Assign a profile."""
        profile = _find_uid(self.coordinator.data.profiles, option)
        await self.coordinator.async_write(
            lambda client: client.set_profile(self.uid, self._name, profile)
        )
