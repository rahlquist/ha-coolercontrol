"""CoolerControl: PC cooling and temperature monitoring from Linux hosts."""

from __future__ import annotations

from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntry

from .api import CoolerControlClient
from .const import (
    CONF_CLIENT_ID,
    CONF_CONNECTION,
    CONF_FINGERPRINT,
    CONF_KEY,
    CONF_USE_TLS,
    CONNECTION_DIRECT,
    CONTROL_PLATFORMS,
    CONTROL_PREFIX,
    DOMAIN,
    READ_PLATFORMS,
)
from .coordinator import CoolerControlConfigEntry, CoolerControlCoordinator
from .entity import device_identifier, host_device_info
from .proxy import ProxyClient


async def async_setup_entry(hass: HomeAssistant, entry: CoolerControlConfigEntry) -> bool:
    """Connect to one daemon."""
    client: CoolerControlClient | ProxyClient
    direct = entry.data.get(CONF_CONNECTION, CONNECTION_DIRECT) == CONNECTION_DIRECT
    if direct:
        client = CoolerControlClient(
            async_get_clientsession(hass),
            entry.data[CONF_HOST],
            entry.data[CONF_PORT],
            entry.data[CONF_TOKEN],
            use_tls=entry.data[CONF_USE_TLS],
            fingerprint=entry.data.get(CONF_FINGERPRINT),
        )
    else:
        client = ProxyClient(
            entry.data[CONF_HOST],
            entry.data[CONF_PORT],
            entry.data[CONF_CLIENT_ID],
            entry.data[CONF_KEY],
        )
    _update_issue(hass, entry, direct)
    coordinator = CoolerControlCoordinator(hass, entry, client)
    try:
        await coordinator.async_config_entry_first_refresh()
    except BaseException:
        await client.close()
        raise
    entry.async_on_unload(client.close)
    entry.async_on_unload(coordinator.async_forget_logins)
    entry.runtime_data = coordinator
    _remove_obsolete_entities(hass, coordinator, direct)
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
def _update_issue(hass: HomeAssistant, entry: CoolerControlConfigEntry, direct: bool) -> None:
    """Recommend the proxy while a computer is connected directly."""
    issue_id = f"direct_connection_{entry.entry_id}"
    if not direct:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        learn_more_url="https://github.com/rahlquist/ha-coolercontrol#readme",
        translation_key="direct_connection",
        translation_placeholders={"host": entry.title},
    )


async def async_remove_entry(hass: HomeAssistant, entry: CoolerControlConfigEntry) -> None:
    """Clean up after a computer is removed."""
    ir.async_delete_issue(hass, DOMAIN, f"direct_connection_{entry.entry_id}")


@callback
def _remove_obsolete_entities(
    hass: HomeAssistant, coordinator: CoolerControlCoordinator, direct: bool
) -> None:
    """Drop the controls of version 1, those of direct connections, and deleted alerts."""
    entry = coordinator.config_entry
    registry = er.async_get(hass)
    prefix = f"{entry.entry_id}_"
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        key = entity.unique_id.removeprefix(prefix)
        is_control = key.startswith(f"{CONTROL_PREFIX}_")
        kind, _, uid = key.removeprefix(f"{CONTROL_PREFIX}_").partition("alert_")
        is_old_alert = not kind and uid not in coordinator.data.alerts
        if (
            entity.domain in (Platform.BUTTON, Platform.NUMBER)
            or (is_control and direct)
            or is_old_alert
        ):
            registry.async_remove(entity.entity_id)
