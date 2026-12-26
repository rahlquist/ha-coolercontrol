"""CoolerControl: PC cooling and temperature monitoring from Linux hosts."""

from __future__ import annotations

from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.typing import ConfigType

from .api import CoolerControlClient
from .const import (
    CONF_FINGERPRINT,
    CONF_USE_TLS,
    CONTROL_PLATFORMS,
    CONTROL_PREFIX,
    DOMAIN,
    READ_PLATFORMS,
)
from .coordinator import CoolerControlConfigEntry, CoolerControlCoordinator
from .entity import device_identifier, host_device_info
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: CoolerControlConfigEntry) -> bool:
    """Connect to one daemon."""
    client = CoolerControlClient(
        async_get_clientsession(hass),
        entry.data[CONF_HOST],
        entry.data[CONF_PORT],
        entry.data[CONF_TOKEN],
        use_tls=entry.data[CONF_USE_TLS],
        fingerprint=entry.data.get(CONF_FINGERPRINT),
    )
    coordinator = CoolerControlCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    _remove_obsolete_entities(hass, coordinator)
    # The platforms load in any order, and the devices refer to this one.
    host_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **host_device_info(coordinator)
    )
    coordinator.host_device_id = host_device.id

    await hass.config_entries.async_forward_entry_setups(entry, _platforms(coordinator))
    coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: CoolerControlConfigEntry) -> bool:
    """Disconnect from a daemon."""
    return await hass.config_entries.async_unload_platforms(entry, entry.runtime_data.platforms)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: CoolerControlConfigEntry, device: DeviceEntry
) -> bool:
    """Let the user delete hardware that CoolerControl no longer reports."""
    coordinator = entry.runtime_data
    present = {(DOMAIN, entry.entry_id)} | {
        device_identifier(coordinator, uid) for uid in coordinator.data.devices
    }
    return not device.identifiers & present


def _platforms(coordinator: CoolerControlCoordinator) -> list:
    """Return the platforms to load, and remember them for unloading.

    The options may already have changed when the entry unloads.
    """
    coordinator.platforms = READ_PLATFORMS + (
        CONTROL_PLATFORMS if coordinator.control_enabled else []
    )
    return coordinator.platforms


@callback
def _remove_obsolete_entities(hass: HomeAssistant, coordinator: CoolerControlCoordinator) -> None:
    """Drop control entities after control is turned off, and entities of deleted alerts."""
    entry = coordinator.config_entry
    registry = er.async_get(hass)
    prefix = f"{entry.entry_id}_"
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        key = entity.unique_id.removeprefix(prefix)
        is_control = key.startswith(f"{CONTROL_PREFIX}_")
        alert_uid = key.removeprefix(f"{CONTROL_PREFIX}_").partition("alert_")[2]
        is_alert = key.removeprefix(f"{CONTROL_PREFIX}_").startswith("alert_")
        if (is_control and not coordinator.control_enabled) or (
            is_alert and alert_uid not in coordinator.data.alerts
        ):
            registry.async_remove(entity.entity_id)
