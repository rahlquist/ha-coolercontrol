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
    CONF_CLIENT_ID,
    CONF_COMPUTER,
    CONF_CONNECTION,
    CONF_FINGERPRINT,
    CONF_KEY,
    CONF_PAIRING_CODE,
    CONF_UPDATE_INTERVAL,
    CONF_USE_TLS,
    CONNECTION_DIRECT,
    CONNECTION_PROXY,
    DEFAULT_PORT,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
)
from .coordinator import CoolerControlConfigEntry
from .proxy import PairingCode, ProxyClient, redeem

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

    # Through the proxy

    async def _pair(self, text: str, errors: dict[str, str]) -> ConfigFlowResult | None:
        """Use a pairing code. Returns the next step, or None with errors filled in."""
        try:
            code = PairingCode.parse(text)
        except ValueError:
            errors[CONF_PAIRING_CODE] = "invalid_code"
            return None
        if self.source == SOURCE_USER:
            # Before the code is used up.
            self._async_abort_entries_match({CONF_HOST: code.host, CONF_PORT: code.port})
        client: ProxyClient | None = None
        try:
            client_id, key = await redeem(code)
            client = ProxyClient(code.host, code.port, client_id, key)
            title = (await client.definitions())["health"]["system"]["name"]
        except CoolerControlAuthError:
            errors["base"] = "code_refused"
        except CoolerControlConnectionError:
            errors["base"] = "proxy_unreachable" if client is None else "no_coolercontrol"
        except (CoolerControlError, KeyError, TypeError):
            _LOGGER.exception("Unexpected answer from the proxy")
            errors["base"] = "unknown"
        else:
            self._data = {
                CONF_CONNECTION: CONNECTION_PROXY,
                CONF_HOST: code.host,
                CONF_PORT: code.port,
                CONF_CLIENT_ID: client_id,
                CONF_KEY: key,
            }
            return self._finish(title)
        finally:
            if client is not None:
                await client.close()
        return None

    async def async_step_pair(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for a pairing code."""
        errors: dict[str, str] = {}
        if user_input is not None and (
            result := await self._pair(user_input[CONF_PAIRING_CODE], errors)
        ):
            return result
        return self.async_show_form(
            step_id="pair",
            data_schema=vol.Schema({vol.Required(CONF_PAIRING_CODE): TOKEN_SELECTOR}),
            description_placeholders={"command": "sudo ccproxyctl pair --ip HOME_ASSISTANT_IP"},
            errors=errors,
        )

    # Directly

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
        self._data[CONF_COMPUTER] = title
        if self.source != SOURCE_USER:
            entry = (
                self._get_reauth_entry()
                if self.source == SOURCE_REAUTH
                else self._get_reconfigure_entry()
            )
            expected = entry.data.get(CONF_COMPUTER)
            if expected is None and entry.state is ConfigEntryState.LOADED:
                expected = entry.runtime_data.data.health["system"]["name"]
            if expected not in (None, title):
                # One computer's history must not continue with another's readings.
                return self.async_abort(
                    reason="wrong_computer",
                    description_placeholders={"found": title, "expected": expected},
                )
            return self.async_update_reload_and_abort(entry, data=self._data)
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
        self._data = {
            **user_input,
            CONF_CONNECTION: CONNECTION_DIRECT,
            CONF_HOST: _clean_host(user_input[CONF_HOST]),
        }
        same = all(self._data[key] == previous.get(key) for key in (CONF_HOST, CONF_PORT))
        if same and self._data[CONF_USE_TLS] and (pin := previous.get(CONF_FINGERPRINT)):
            self._data[CONF_FINGERPRINT] = pin

    # Setup

    def _show_user(self, errors: dict[str, str]) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="direct", data_schema=_connection_schema(self._data), errors=errors
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose how to connect."""
        return self.async_show_menu(step_id="user", menu_options=["pair", "direct"])

    async def async_step_direct(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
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
            step_id="reconfigure_direct", data_schema=_connection_schema(defaults), errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose how to connect from now on. The entities and their history stay."""
        if self._get_reconfigure_entry().data.get(CONF_CONNECTION) == CONNECTION_PROXY:
            # Never offer to weaken a connection that is already protected.
            return await self.async_step_pair()
        return self.async_show_menu(
            step_id="reconfigure", menu_options=["pair", "reconfigure_direct"]
        )

    async def async_step_reconfigure_direct(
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
        if entry_data.get(CONF_CONNECTION) == CONNECTION_PROXY:
            return await self.async_step_pair()
        self._data = dict(entry_data)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a token, then check the certificate again."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._data[CONF_CONNECTION] = CONNECTION_DIRECT
            self._data[CONF_TOKEN] = user_input[CONF_TOKEN]
            if (result := await self._connect(errors)) is not None:
                return result
        return self._show_reauth(errors)


class CoolerControlOptionsFlow(OptionsFlowWithReload):
    """The update interval."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the options."""
        if user_input is not None:
            return self.async_create_entry(
                data={CONF_UPDATE_INTERVAL: int(user_input[CONF_UPDATE_INTERVAL])}
            )
        interval = self.config_entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        schema = vol.Schema(
            {
                vol.Required(CONF_UPDATE_INTERVAL, default=interval): NumberSelector(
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
        return self.async_show_form(step_id="init", data_schema=schema)
