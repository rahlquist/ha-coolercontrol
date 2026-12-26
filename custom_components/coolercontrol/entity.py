"""Base entities."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONTROL_PREFIX, DOMAIN, MANUFACTURER
from .coordinator import CoolerControlCoordinator


def device_identifier(coordinator: CoolerControlCoordinator, uid: str) -> tuple[str, str]:
    """Identify a device.

    CoolerControl derives a UID from hardware names, so two similar computers can share
    one. The config entry keeps them apart.
    """
    return (DOMAIN, f"{coordinator.config_entry.entry_id}_{uid}")


def host_device_info(coordinator: CoolerControlCoordinator) -> DeviceInfo:
    """Describe the computer, which is the parent of its devices."""
    entry = coordinator.config_entry
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer=MANUFACTURER,
        model="CoolerControl daemon",
        sw_version=coordinator.data.health.get("details", {}).get("version"),
    )


class CoolerControlEntity(CoordinatorEntity[CoolerControlCoordinator]):
    """An entity that belongs to the computer itself."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: CoolerControlCoordinator, key: str) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = host_device_info(coordinator)

    @property
    def available(self) -> bool:
        """Return whether the daemon is connected."""
        return self.coordinator.connected


class CoolerControlDeviceEntity(CoolerControlEntity):
    """An entity that belongs to one CoolerControl device."""

    def __init__(
        self, coordinator: CoolerControlCoordinator, uid: str, key: str, *, control: bool = False
    ) -> None:
        """Initialize the entity."""
        prefix = f"{CONTROL_PREFIX}_" if control else ""
        super().__init__(coordinator, f"{prefix}{uid}_{key}")
        self.uid = uid
        device = coordinator.data.devices[uid]
        entry = coordinator.config_entry
        self._attr_device_info = DeviceInfo(
            identifiers={device_identifier(coordinator, uid)},
            name=f"{entry.title} {device['name']}",
            model=device["info"].get("model") or device["name"],
        )
        # Home Assistant 2026.8 replaced via_device, and drops it in 2027.8.
        if "via_device_id" in DeviceInfo.__optional_keys__:
            self._attr_device_info["via_device_id"] = coordinator.host_device_id
        else:
            self._attr_device_info["via_device"] = (DOMAIN, entry.entry_id)

    @property
    def available(self) -> bool:
        """Return whether the device answers."""
        return self.coordinator.device_available(self.uid)


@callback
def async_add_dynamic[KeyT](
    coordinator: CoolerControlCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
    current: Callable[[], Iterable[KeyT]],
    create: Callable[[KeyT], Entity],
) -> None:
    """Add entities now, and again whenever something new appears."""
    known: set[KeyT] = set()

    @callback
    def check() -> None:
        # Something that goes away stays known: its entity turns unavailable and recovers.
        if new := [item for item in current() if item not in known]:
            known.update(new)
            async_add_entities(create(item) for item in new)

    check()
    coordinator.config_entry.async_on_unload(coordinator.async_add_listener(check))
