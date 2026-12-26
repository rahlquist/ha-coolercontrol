"""Readings."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import CoolerControlConfigEntry, CoolerControlCoordinator, CoolerControlData
from .entity import CoolerControlDeviceEntity, CoolerControlEntity, async_add_dynamic

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class MetricDescription(SensorEntityDescription):
    """One kind of channel value."""

    suffix: str


METRICS: dict[str, MetricDescription] = {
    "rpm": MetricDescription(
        key="rpm",
        suffix="speed",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:fan",
        suggested_display_precision=0,
    ),
    "duty": MetricDescription(
        key="duty",
        suffix="duty",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:gauge",
        suggested_display_precision=0,
    ),
    "freq": MetricDescription(
        key="freq",
        suffix="frequency",
        native_unit_of_measurement=UnitOfFrequency.MEGAHERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
    "watts": MetricDescription(
        key="watts",
        suffix="power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
}


@dataclass(frozen=True, kw_only=True)
class HostDescription(SensorEntityDescription):
    """A value about the daemon."""

    value: Callable[[CoolerControlData], Any]
    exists: Callable[[CoolerControlData], bool] = lambda data: True


HOST_SENSORS = (
    HostDescription(
        key="active_mode",
        translation_key="active_mode",
        value=lambda data: data.modes.get(data.active_mode or ""),
    ),
    HostDescription(
        key="power_profile",
        translation_key="power_profile",
        value=lambda data: data.power.get("active"),
        exists=lambda data: bool(data.power.get("available")),
    ),
    HostDescription(
        key="log_errors",
        translation_key="log_errors",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda data: data.health.get("details", {}).get("errors"),
    ),
    HostDescription(
        key="log_warnings",
        translation_key="log_warnings",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda data: data.health.get("details", {}).get("warnings"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CoolerControlConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    coordinator = entry.runtime_data

    def temps() -> list[tuple[str, str]]:
        data = coordinator.data
        return [
            (uid, name)
            for uid, reading in data.readings.items()
            if uid in data.devices
            for name in reading.temps
        ]

    def metrics() -> list[tuple[str, str, str]]:
        data = coordinator.data
        return [
            (uid, name, metric)
            for uid, reading in data.readings.items()
            if uid in data.devices
            for name, values in reading.channels.items()
            for metric in METRICS
            if values.get(metric) is not None
        ]

    async_add_dynamic(
        coordinator, async_add_entities, temps, lambda key: TempSensor(coordinator, *key)
    )
    async_add_dynamic(
        coordinator, async_add_entities, metrics, lambda key: ChannelSensor(coordinator, *key)
    )
    async_add_dynamic(
        coordinator,
        async_add_entities,
        coordinator.data.controllable_channels,
        lambda key: ChannelControlSensor(coordinator, *key),
    )
    async_add_dynamic(
        coordinator,
        async_add_entities,
        lambda: [item for item in HOST_SENSORS if item.exists(coordinator.data)],
        lambda description: HostSensor(coordinator, description),
    )


class TempSensor(CoolerControlDeviceEntity, SensorEntity):
    """A temperature."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: CoolerControlCoordinator, uid: str, name: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, uid, f"temp_{name}")
        self._name = name
        info = coordinator.data.devices[uid]["info"]["temps"].get(name) or {}
        self._attr_name = info.get("label") or name

    @property
    def available(self) -> bool:
        """Return whether this is a real reading."""
        return self.coordinator.temp_available(self.uid, self._name)

    @property
    def native_value(self) -> float | None:
        """Return the temperature."""
        if (reading := self.coordinator.data.readings.get(self.uid)) is None:
            return None
        value = reading.temps.get(self._name)
        return None if value is None else round(value, 1)


class ChannelSensor(CoolerControlDeviceEntity, SensorEntity):
    """The speed, duty, load, frequency or power of a channel."""

    entity_description: MetricDescription

    def __init__(
        self, coordinator: CoolerControlCoordinator, uid: str, name: str, metric: str
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, uid, f"channel_{name}_{metric}")
        self.entity_description = METRICS[metric]
        self._name = name
        label = coordinator.data.channel_label(uid, name)
        is_speed_channel = coordinator.data.channel_info(uid, name).get("speed_options") is not None
        values = coordinator.data.readings[uid].channels[name]
        # A load or a clock is a channel with one value, whose label already says what it is.
        alone = sum(values.get(key) is not None for key in METRICS) == 1
        self._attr_name = (
            label if alone and not is_speed_channel else f"{label} {METRICS[metric].suffix}"
        )

    @property
    def available(self) -> bool:
        """Return whether this is a real reading."""
        return self.coordinator.channel_available(self.uid, self._name)

    @property
    def native_value(self) -> float | None:
        """Return the value."""
        if (reading := self.coordinator.data.readings.get(self.uid)) is None:
            return None
        value = reading.channels.get(self._name, {}).get(self.entity_description.key)
        return round(value, 1) if isinstance(value, float) else value


class ChannelControlSensor(CoolerControlDeviceEntity, SensorEntity):
    """What a fan or pump is set to: a profile, a fixed duty or its default."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:tune-variant"

    def __init__(self, coordinator: CoolerControlCoordinator, uid: str, name: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, uid, f"channel_{name}_control")
        self._name = name
        self._attr_name = f"{coordinator.data.channel_label(uid, name)} control"

    @property
    def native_value(self) -> str:
        """Return the assignment."""
        data = self.coordinator.data
        setting = data.settings.get((self.uid, self._name), {})
        if (duty := setting.get("speed_fixed")) is not None:
            return f"Manual {duty}%"
        if (profile := setting.get("profile_uid")) is not None:
            return data.profiles.get(profile, "Unknown profile")
        return "Default"


class HostSensor(CoolerControlEntity, SensorEntity):
    """A value about the daemon."""

    entity_description: HostDescription

    def __init__(self, coordinator: CoolerControlCoordinator, description: HostDescription) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        """Return the value."""
        return self.entity_description.value(self.coordinator.data)
