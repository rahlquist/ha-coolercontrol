"""Setup, sign-in and options."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol
from yarl import URL

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util.ssl import get_default_no_verify_context

from .api import (
    CoolerControlAuthError,
    CoolerControlCertificateError,
    CoolerControlClient,
    CoolerControlConnectionError,
    CoolerControlError,
    CoolerControlTlsRequiredError,
    fetch_fingerprint,
)
from .const import (
    CONF_ENABLE_CONTROL,
    CONF_FINGERPRINT,
    CONF_MIN_FAN_DUTY,
    CONF_MIN_PUMP_DUTY,
    CONF_PUMP_CHANNELS,
    CONF_UPDATE_INTERVAL,
    CONF_USE_TLS,
    DEFAULT_MIN_FAN_DUTY,
    DEFAULT_MIN_PUMP_DUTY,
    DEFAULT_PORT,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
)
from .coordinator import (
    CoolerControlConfigEntry,
    CoolerControlCoordinator,
    channel_key,
    looks_like_pump,
)

_LOGGER = logging.getLogger(__name__)

TOKEN_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _connection_schema(defaults: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, vol.UNDEFINED)): str,
            vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): cv.port,
            vol.Required(CONF_TOKEN): TOKEN_SELECTOR,
            vol.Required(CONF_USE_TLS, default=defaults.get(CONF_USE_TLS, True)): BooleanSelector(),
        }
    )


def _clean_host(value: str) -> str:
    """Accept a bare host, or an address copied from the browser."""
    value = value.strip()
    if "://" in value:
        return URL(value).host or ""
    return value.strip("/[]")


class CoolerControlConfigFlow(ConfigFlow, domain=DOMAIN):
    """Connect to a daemon."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._data: dict[str, Any] = {}
        self._offered_fingerprint = ""

    @staticmethod
    @callback
    def async_get_options_flow(entry: CoolerControlConfigEntry) -> CoolerControlOptionsFlow:
        """Return the options flow."""
        return CoolerControlOptionsFlow()

    async def _connect(self, errors: dict[str, str]) -> ConfigFlowResult | None:
        """Test the collected data. Returns the next step, or None with errors filled in."""
        client = CoolerControlClient(
            async_get_clientsession(self.hass),
            self._data[CONF_HOST],
            self._data[CONF_PORT],
            self._data[CONF_TOKEN],
            use_tls=self._data[CONF_USE_TLS],
            fingerprint=self._data.get(CONF_FINGERPRINT),
        )
        try:
            # /health is also answered over plain HTTP, so ask for something else first.
            await client.active_mode()
            health = await client.health()
            title = health["system"]["name"]
        except CoolerControlCertificateError:
            # The handshake failed, so the token has not been sent.
            try:
                self._offered_fingerprint = await fetch_fingerprint(
                    self._data[CONF_HOST], self._data[CONF_PORT], get_default_no_verify_context()
                )
            except CoolerControlConnectionError:
                errors["base"] = "cannot_connect"
                return None
            return await self.async_step_certificate()
        except CoolerControlAuthError:
            errors["base"] = "invalid_auth"
        except CoolerControlTlsRequiredError:
            errors["base"] = "tls_required"
        except CoolerControlConnectionError:
            errors["base"] = "cannot_connect"
        except (CoolerControlError, KeyError, TypeError):
            _LOGGER.exception("Unexpected answer from the host")
            errors["base"] = "unknown"
        else:
            return self._finish(title)
        return None

    def _finish(self, title: str) -> ConfigFlowResult:
        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(self._get_reauth_entry(), data=self._data)
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(), data=self._data
            )
        return self.async_create_entry(title=title, data=self._data)

    async def async_step_certificate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user confirm a certificate no authority vouches for."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._data[CONF_FINGERPRINT] = self._offered_fingerprint
            if (result := await self._connect(errors)) is not None:
                return result
            if errors["base"] == "invalid_auth":
                step = {
                    SOURCE_USER: self._show_user,
                    SOURCE_REAUTH: self._show_reauth,
                    SOURCE_RECONFIGURE: self._show_reconfigure,
                }[self.source or SOURCE_USER]
                return step(errors)
        return self.async_show_form(
            step_id="certificate",
            data_schema=vol.Schema({}),
            description_placeholders={
                "host": self._data[CONF_HOST],
                "fingerprint": self._offered_fingerprint,
                "command": "openssl x509 -in /etc/coolercontrol/coolercontrol.crt "
                "-noout -fingerprint -sha256",
            },
            errors=errors,
        )

    def _take_address(self, user_input: dict[str, Any], previous: Mapping[str, Any]) -> None:
        """Store new connection data. A pin only survives for the address it was made for."""
        self._data = {**user_input, CONF_HOST: _clean_host(user_input[CONF_HOST])}
        same = all(self._data[key] == previous.get(key) for key in (CONF_HOST, CONF_PORT))
        if same and self._data[CONF_USE_TLS] and (pin := previous.get(CONF_FINGERPRINT)):
            self._data[CONF_FINGERPRINT] = pin

    # Setup

    def _show_user(self, errors: dict[str, str]) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="user", data_schema=_connection_schema(self._data), errors=errors
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the address and token."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._take_address(user_input, self._data)
            self._async_abort_entries_match(
                {key: self._data[key] for key in (CONF_HOST, CONF_PORT)}
            )
            if (result := await self._connect(errors)) is not None:
                return result
        return self._show_user(errors)

    # Changing the address

    def _show_reconfigure(self, errors: dict[str, str]) -> ConfigFlowResult:
        defaults = self._data or self._get_reconfigure_entry().data
        return self.async_show_form(
            step_id="reconfigure", data_schema=_connection_schema(defaults), errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address or token of a host."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._take_address(user_input, self._data or self._get_reconfigure_entry().data)
            if (result := await self._connect(errors)) is not None:
                return result
        return self._show_reconfigure(errors)

    # A refused token or a changed certificate

    def _show_reauth(self, errors: dict[str, str]) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): TOKEN_SELECTOR}),
            description_placeholders={"host": self._get_reauth_entry().title},
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start after the daemon refused the connection."""
        self._data = dict(entry_data)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a token, then check the certificate again."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._data[CONF_TOKEN] = user_input[CONF_TOKEN]
            if (result := await self._connect(errors)) is not None:
                return result
        return self._show_reauth(errors)


class CoolerControlOptionsFlow(OptionsFlowWithReload):
    """Control and update settings."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the options."""
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_connected")
        coordinator: CoolerControlCoordinator = self.config_entry.runtime_data
        errors: dict[str, str] = {}
        if user_input is not None:
            for key in (CONF_UPDATE_INTERVAL, CONF_MIN_FAN_DUTY, CONF_MIN_PUMP_DUTY):
                user_input[key] = int(user_input[key])
            if user_input[CONF_ENABLE_CONTROL]:
                try:
                    if not await coordinator.client.has_write_access():
                        errors[CONF_ENABLE_CONTROL] = "token_read_only"
                except CoolerControlError:
                    errors["base"] = "cannot_connect"
            if not errors:
                return self.async_create_entry(data=user_input)

        data = coordinator.data
        current = {**self.config_entry.options, **(user_input or {})}
        channels = data.controllable_channels()
        options = [
            SelectOptionDict(
                value=channel_key(uid, name),
                label=f"{data.devices[uid]['name']}: {data.channel_label(uid, name)}",
            )
            for uid, name in channels
        ]
        known = {option["value"] for option in options}
        guessed = [
            channel_key(uid, name)
            for uid, name in channels
            if looks_like_pump(name, data.channel_label(uid, name))
        ]
        # Hardware that is away right now must not lose its pump protection.
        pumps = current.get(CONF_PUMP_CHANNELS, guessed)
        options += [SelectOptionDict(value=key, label=key) for key in pumps if key not in known]

        def percent() -> NumberSelector:
            return NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=1, unit_of_measurement="%", mode=NumberSelectorMode.SLIDER
                )
            )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ENABLE_CONTROL, default=current.get(CONF_ENABLE_CONTROL, False)
                ): BooleanSelector(),
                vol.Required(CONF_PUMP_CHANNELS, default=pumps): SelectSelector(
                    SelectSelectorConfig(
                        options=options, multiple=True, mode=SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Required(
                    CONF_MIN_PUMP_DUTY,
                    default=current.get(CONF_MIN_PUMP_DUTY, DEFAULT_MIN_PUMP_DUTY),
                ): percent(),
                vol.Required(
                    CONF_MIN_FAN_DUTY,
                    default=current.get(CONF_MIN_FAN_DUTY, DEFAULT_MIN_FAN_DUTY),
                ): percent(),
                vol.Required(
                    CONF_UPDATE_INTERVAL,
                    default=current.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=300,
                        step=1,
                        unit_of_measurement="s",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
