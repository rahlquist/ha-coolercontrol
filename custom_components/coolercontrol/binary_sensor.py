"""Alerts, failing sensors and the connection."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import CoolerControlConfigEntry, CoolerControlCoordinator
from .entity import CoolerControlEntity, async_add_dynamic

PARALLEL_UPDATES = 0

SET_ALERT_SCHEMA = {
    vol.Optional("min"): vol.All(vol.Coerce(float), vol.Range(min=0)),
    vol.Optional("max"): vol.All(vol.Coerce(float), vol.Range(min=0)),
    vol.Optional("enabled"): cv.boolean,
    vol.Optional("shutdown_on_activation"): cv.boolean,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CoolerControlConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the binary sensors."""
    coordinator = entry.runtime_data
    async_add_entities([ConnectionSensor(coordinator), SensorProblem(coordinator)])
    if "safe_mode" in coordinator.data.health.get("details", {}):
        async_add_entities([SafeModeSensor(coordinator)])
    async_add_dynamic(
        coordinator,
        async_add_entities,
        lambda: coordinator.data.alerts,
        lambda uid: AlertSensor(coordinator, uid),
    )
    entity_platform.async_get_current_platform().async_register_entity_service(
        "set_alert", SET_ALERT_SCHEMA, "async_set_alert"
    )


class ConnectionSensor(CoolerControlEntity, BinarySensorEntity):
    """Whether the daemon is connected."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "connection"

    def __init__(self, coordinator: CoolerControlCoordinator) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, "connection")

    @property
    def available(self) -> bool:
        """Always available: being offline is its message."""
        return True

    @property
    def is_on(self) -> bool:
        """Return whether the daemon is connected."""
        return self.coordinator.connected


class SensorProblem(CoolerControlEntity, BinarySensorEntity):
    """Whether any device or sensor has stopped answering."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "sensor_problem"

    def __init__(self, coordinator: CoolerControlCoordinator) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, "sensor_problem")

    @property
    def is_on(self) -> bool:
        """Return whether something is failing."""
        return bool(self.coordinator.data.failsafe or self.coordinator.data.unreachable)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Name what is failing."""
        data = self.coordinator.data

        def device(uid: str) -> str:
            return data.devices.get(uid, {}).get("name", uid)

        return {
            "failed_sensors": sorted(f"{device(uid)}: {name}" for uid, _, name in data.failsafe),
            "unreachable_devices": sorted(device(uid) for uid in data.unreachable),
        }


class SafeModeSensor(CoolerControlEntity, BinarySensorEntity):
    """Whether the daemon ignored its settings because they are invalid (5.2 and later)."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "safe_mode"

    def __init__(self, coordinator: CoolerControlCoordinator) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, "safe_mode")

    @property
    def is_on(self) -> bool:
        """Return whether safe mode is active."""
        return bool(self.coordinator.data.health.get("details", {}).get("safe_mode"))


class AlertSensor(CoolerControlEntity, BinarySensorEntity):
    """One CoolerControl alert."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: CoolerControlCoordinator, uid: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, f"alert_{uid}")
        self._uid = uid
        self._attr_name = f"Alert {coordinator.data.alerts[uid]['name']}"

    @property
    def _alert(self) -> dict[str, Any]:
        return self.coordinator.data.alerts.get(self._uid, {})

    @property
    def available(self) -> bool:
        """Return whether the alert exists."""
        return self.coordinator.connected and bool(self._alert)

    @property
    def is_on(self) -> bool | None:
        """Return whether the alert is active. Unknown when its sensor cannot be read."""
        state = self._alert.get("state")
        if state == "Error":
            return None
        # WarmUp and Cooldown carry a time, as {"Cooldown": "2026-..."}. A cooling-down
        # alert has not cleared yet.
        return state == "Active" or (isinstance(state, dict) and "Cooldown" in state)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the definition."""
        alert = self._alert
        return {
            "min": alert.get("min"),
            "max": alert.get("max"),
            "enabled": alert.get("enabled"),
            "shutdown_on_activation": alert.get("shutdown_on_activation"),
        }

    async def async_set_alert(self, **changes: Any) -> None:
        """Change the thresholds or behaviour."""
        await self.coordinator.async_write(
            self._context, "set_alert", {"alert": self._uid, **changes}
        )
