"""Diagnostics download."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST, CONF_TOKEN
from homeassistant.core import HomeAssistant

from .const import CONF_CLIENT_ID, CONF_FINGERPRINT, CONF_KEY
from .coordinator import CoolerControlConfigEntry

SECRETS = {CONF_TOKEN, CONF_HOST, CONF_FINGERPRINT, CONF_CLIENT_ID, CONF_KEY}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: CoolerControlConfigEntry
) -> dict[str, Any]:
    """Return what helps to debug a connection, without secrets."""
    coordinator = entry.runtime_data
    data = coordinator.data
    return {
        "entry": async_redact_data(dict(entry.data), SECRETS),
        "options": dict(entry.options),
        "connected": coordinator.connected,
        "proxy": data.proxy_version,
        "control": data.control,
        "daemon": data.health.get("details"),
        "devices": list(data.devices.values()),
        "readings": {
            uid: {"temps": reading.temps, "channels": reading.channels}
            for uid, reading in data.readings.items()
        },
        "failsafe": sorted(map(list, data.failsafe)),
        "unreachable": sorted(data.unreachable),
        "settings": list(data.settings.values()),
        "alerts": list(data.alerts.values()),
    }
