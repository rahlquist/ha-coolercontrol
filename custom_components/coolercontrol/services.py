"""Actions that are not tied to an entity."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr

from .const import DOMAIN
from .coordinator import CoolerControlCoordinator
from .entity import device_identifier

COLOR = vol.All(vol.ExactSequence((cv.byte, cv.byte, cv.byte)), list)

SET_LIGHTING_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required("channel"): cv.string,
        vol.Required("mode"): cv.string,
        vol.Optional("colors", default=list): [COLOR],
        vol.Optional("speed"): cv.string,
        vol.Optional("backward"): cv.boolean,
    }
)


def _fail(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
    )


def _find_device(hass: HomeAssistant, device_id: str) -> tuple[CoolerControlCoordinator, str]:
    device = dr.async_get(hass).async_get(device_id)
    for entry in hass.config_entries.async_entries(DOMAIN):
        if device is None or entry.state is not ConfigEntryState.LOADED:
            continue
        coordinator: CoolerControlCoordinator = entry.runtime_data
        for uid in coordinator.data.devices:
            if device_identifier(coordinator, uid) in device.identifiers:
                return coordinator, uid
    raise _fail("device_not_found")


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions."""

    async def set_lighting(call: ServiceCall) -> None:
        coordinator, uid = _find_device(hass, call.data[ATTR_DEVICE_ID])
        channels = coordinator.data.devices[uid]["info"]["channels"]
        lit = {name: info for name, info in channels.items() if info.get("lighting_modes")}
        channel = next(
            (
                name
                for name, info in lit.items()
                if call.data["channel"] in (name, info.get("label"))
            ),
            None,
        )
        if channel is None:
            raise _fail("no_such_channel", options=", ".join(lit) or "-")
        modes = {mode["name"]: mode for mode in lit[channel]["lighting_modes"]}
        if (mode := modes.get(call.data["mode"])) is None:
            raise _fail("no_such_lighting_mode", options=", ".join(modes))
        colors = call.data["colors"]
        if not mode["min_colors"] <= len(colors) <= mode["max_colors"]:
            raise _fail("color_count", min=str(mode["min_colors"]), max=str(mode["max_colors"]))
        body: dict[str, Any] = {"mode": mode["name"], "colors": colors}
        body.update({key: call.data[key] for key in ("speed", "backward") if key in call.data})
        await coordinator.async_write(lambda client: client.set_lighting(uid, channel, body))

    hass.services.async_register(DOMAIN, "set_lighting", set_lighting, SET_LIGHTING_SCHEMA)
