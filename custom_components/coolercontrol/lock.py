"""The login that allows changes."""

from __future__ import annotations

import re
from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONTROL_PREFIX, DOMAIN
from .coordinator import CoolerControlConfigEntry, CoolerControlCoordinator
from .entity import CoolerControlEntity

PARALLEL_UPDATES = 0

CODE = r"^\d{6}$"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CoolerControlConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the lock."""
    async_add_entities([ChangeLock(entry.runtime_data)])


class ChangeLock(CoolerControlEntity, LockEntity):
    """Unlock with an authenticator code to make changes for a while.

    The login belongs to the person who enters the code. Home Assistant asks for the code
    by itself, because the entity names its format.
    """

    _attr_translation_key = "changes"

    def __init__(self, coordinator: CoolerControlCoordinator) -> None:
        """Initialize the lock."""
        super().__init__(coordinator, f"{CONTROL_PREFIX}_lock")

    @property
    def is_locked(self) -> bool:
        """Return whether nobody is logged in."""
        return not self.coordinator.logins

    @property
    def code_format(self) -> str | None:
        """Ask for a code to log in, but not to log out."""
        return CODE if self.is_locked else None

    @property
    def changed_by(self) -> str | None:
        """Name who is logged in."""
        return ", ".join(login.user for login in self.coordinator.logins) or None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Tell when the last login ends."""
        ends = [login.expires for login in self.coordinator.logins]
        return {"expires": max(ends).isoformat() if ends else None}

    async def async_unlock(self, **kwargs: Any) -> None:
        """Log in."""
        context = self._context
        code = str(kwargs.get("code", ""))
        if not re.fullmatch(CODE, code):
            # Not worth one of the few attempts the proxy allows.
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="code_format")
        await self.coordinator.async_login(context, code)

    async def async_lock(self, **kwargs: Any) -> None:
        """End every login. Anyone may do this, automations too."""
        await self.coordinator.async_logout()
