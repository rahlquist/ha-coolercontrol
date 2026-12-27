"""Keep one daemon's state current from its event stream."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import random
from typing import Any

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import CALLBACK_TYPE, Context, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    CoolerControlAuthError,
    CoolerControlCertificateError,
    CoolerControlClient,
    CoolerControlError,
)
from .const import (
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    LOGIN_HOURS,
    PROXY_REFUSALS,
    RECONNECT_MAX_SECONDS,
    RECONNECT_MIN_SECONDS,
    SLOW_REFRESH_SECONDS,
    STREAM_SILENCE_SECONDS,
)
from .proxy import ProxyClient, ProxyKeyError, ProxyRefusedError

_LOGGER = logging.getLogger(__name__)

type CoolerControlConfigEntry = ConfigEntry[CoolerControlCoordinator]

STREAMS = ("status", "health", "modes", "alerts", "system")
KIND_TEMP = "Temp"
KIND_CHANNEL = "Channel"


@dataclass(frozen=True)
class Login:
    """One person who may make changes for a while."""

    session: str
    user: str
    expires: datetime
    cancel: CALLBACK_TYPE


@dataclass
class DeviceReading:
    """The latest values of one device."""

    temps: dict[str, float] = field(default_factory=dict)
    channels: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class CoolerControlData:
    """Everything known about one daemon."""

    health: dict[str, Any] = field(default_factory=dict)
    devices: dict[str, dict[str, Any]] = field(default_factory=dict)
    readings: dict[str, DeviceReading] = field(default_factory=dict)
    failsafe: set[tuple[str, str, str]] = field(default_factory=set)
    unreachable: set[str] = field(default_factory=set)
    modes: dict[str, str] = field(default_factory=dict)
    active_mode: str | None = None
    profiles: dict[str, str] = field(default_factory=dict)
    settings: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    alerts: dict[str, dict[str, Any]] = field(default_factory=dict)
    power: dict[str, Any] = field(default_factory=dict)
    control: bool = False
    proxy_version: str | None = None

    def channel_info(self, uid: str, channel: str) -> dict[str, Any]:
        """Return the description of a channel."""
        return self.devices.get(uid, {}).get("info", {}).get("channels", {}).get(channel) or {}

    def channel_label(self, uid: str, channel: str) -> str:
        """Return the name shown for a channel."""
        return self.channel_info(uid, channel).get("label") or channel

    def controllable_channels(self) -> list[tuple[str, str]]:
        """Return the channels whose speed can be set."""
        return [
            (uid, name)
            for uid, device in self.devices.items()
            for name, info in device["info"]["channels"].items()
            if (info.get("speed_options") or {}).get("fixed_enabled")
        ]


def _parse_status(devices: list[dict[str, Any]]) -> dict[str, DeviceReading]:
    readings: dict[str, DeviceReading] = {}
    for device in devices:
        if not (history := device.get("status_history")):
            continue
        latest = history[-1]
        readings[device["uid"]] = DeviceReading(
            temps={temp["name"]: temp["temp"] for temp in latest.get("temps", [])},
            channels={channel["name"]: channel for channel in latest.get("channels", [])},
        )
    return readings


class CoolerControlCoordinator(DataUpdateCoordinator[CoolerControlData]):
    """Hold the event stream open and publish throttled snapshots."""

    config_entry: CoolerControlConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: CoolerControlConfigEntry,
        client: CoolerControlClient | ProxyClient,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {entry.title}", update_interval=None
        )
        self.client = client
        self.platforms: list[Platform] = []
        self.host_device_id = ""
        self.connected = False
        self._interval = float(entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))
        self._pending: dict[str, DeviceReading] | None = None
        self._last_publish = 0.0
        self._refresh_lock = asyncio.Lock()
        self._news: deque[tuple[str, Any]] = deque(maxlen=200)
        self._alert_listeners: list[Callable[[dict[str, Any]], None]] = []
        self.login_hours = LOGIN_HOURS[0]
        self._logins: dict[str, Login] = {}

    @property
    def control_enabled(self) -> bool:
        """Whether changes are possible. Only a proxy can offer that."""
        return isinstance(self.client, ProxyClient) and self.data.control

    # Fetching

    async def _async_update_data(self) -> CoolerControlData:
        """Load everything. Used for the first refresh and by update_entity."""
        try:
            data = await self._fetch_all()
        except ProxyKeyError as err:
            # Ask for a new code, but keep trying: a restarting proxy can look the same.
            self.config_entry.async_start_reauth(self.hass)
            raise UpdateFailed(str(err)) from err
        except (CoolerControlAuthError, CoolerControlCertificateError) as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CoolerControlError as err:
            raise UpdateFailed(str(err)) from err
        self.connected = True
        self._abort_pairing_request()
        self._pending = None
        self._last_publish = self.hass.loop.time()
        return data

    async def _fetch_all(self) -> CoolerControlData:
        data = CoolerControlData()
        await self._fetch_definitions(data)
        # Readings first, then health, so a failing sensor is known before its stand-in
        # value is published.
        data.readings = _parse_status(await self.client.status())
        data.failsafe, data.unreachable = self._parse_health(await self.client.device_health())
        return data

    async def _fetch_definitions(self, data: CoolerControlData) -> None:
        """Load what has no change event of its own."""
        raw = await self.client.definitions()
        data.health = raw["health"]
        data.devices = {device["uid"]: device for device in raw["devices"]}
        data.modes = {mode["uid"]: mode["name"] for mode in raw["modes"]}
        data.active_mode = raw["active_mode"]
        data.profiles = {profile["uid"]: profile["name"] for profile in raw["profiles"]}
        data.alerts = {alert["uid"]: alert for alert in raw["alerts"]}
        data.settings = {
            (uid, setting["channel_name"]): setting
            for uid, settings in raw["settings"].items()
            for setting in settings
        }
        data.power = raw["power"]
        data.control = bool(raw.get("control"))
        data.proxy_version = raw.get("proxy")

    async def async_refresh_definitions(self) -> None:
        """Reload modes, profiles, settings and alerts into the current state."""
        async with self._refresh_lock:
            self._news.clear()
            fresh = CoolerControlData()
            await self._fetch_definitions(fresh)
            health = await self.client.device_health()
            data = self.data
            # Events that came in meanwhile are newer than what was fetched.
            news = list(self._news)
            for name, payload in news:
                if name == "mode":
                    fresh.active_mode = payload.get("uid")
                elif name == "alert" and payload.get("uid") in fresh.alerts:
                    fresh.alerts[payload["uid"]]["state"] = payload["state"]
            health_changed = any(name not in ("mode", "alert") for name, _ in news)
            turned_on = fresh.control and not data.control
            for name in (
                "health",
                "devices",
                "modes",
                "active_mode",
                "profiles",
                "settings",
                "alerts",
                "power",
                "control",
                "proxy_version",
            ):
                setattr(data, name, getattr(fresh, name))
            if turned_on:
                # Changes were turned on at the computer. Load their entities.
                self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
            if health_changed:
                self.async_update_listeners()
            else:
                self._set_health(*self._parse_health(health))

    @staticmethod
    def _parse_health(health: dict[str, Any]) -> tuple[set[tuple[str, str, str]], set[str]]:
        return (
            {
                (item["device_uid"], item["kind"], item["name"])
                for item in health.get("failsafe", [])
            },
            {item["device_uid"] for item in health.get("unreachable", [])},
        )

    @callback
    def _set_health(self, failsafe: set[tuple[str, str, str]], unreachable: set[str]) -> None:
        """Store what is failing, and forget the stand-in values of what recovered.

        The held readings still date from the failure, so a recovered sensor stays
        unavailable until a real reading arrives.
        """
        data = self.data
        for readings in filter(None, (data.readings, self._pending)):
            for uid, kind, name in data.failsafe - failsafe:
                if (reading := readings.get(uid)) is not None:
                    (reading.temps if kind == KIND_TEMP else reading.channels).pop(name, None)
            for uid in data.unreachable - unreachable:
                readings.pop(uid, None)
        data.failsafe = failsafe
        data.unreachable = unreachable
        self.async_update_listeners()

    # Running

    @callback
    def async_start(self) -> None:
        """Start the background work. It ends with the config entry."""
        for task, name in ((self._run_stream(), "stream"), (self._run_slow_refresh(), "refresh")):
            self.config_entry.async_create_background_task(
                self.hass, task, f"{DOMAIN} {name} {self.config_entry.title}"
            )

    async def _run_stream(self) -> None:
        delay = RECONNECT_MIN_SECONDS
        first = True
        refusals = 0
        while True:
            try:
                if not first:
                    fresh = await self._fetch_all()
                    self._set_connected(True)
                    refusals = 0
                    self._abort_pairing_request()
                    self._pending = None
                    self._publish(fresh)
                    _LOGGER.info("Connected to %s again", self.config_entry.title)
                first = False
                async for name, payload in self.client.events(STREAMS, STREAM_SILENCE_SECONDS):
                    delay = RECONNECT_MIN_SECONDS
                    try:
                        self._handle_event(name, payload)
                    except (KeyError, TypeError, AttributeError, IndexError):
                        _LOGGER.exception("Unexpected %s event", name)
                reason = "the daemon closed the stream"
            except ProxyKeyError as err:
                # Unlike CoolerControl, the proxy has no lockout, so trying on is harmless.
                reason = str(err)
                refusals += 1
                if refusals == PROXY_REFUSALS:
                    _LOGGER.warning("%s: %s", self.config_entry.title, err)
                    self.config_entry.async_start_reauth(self.hass)
            except (CoolerControlAuthError, CoolerControlCertificateError) as err:
                _LOGGER.warning("%s refused the connection: %s", self.config_entry.title, err)
                self._set_connected(False)
                # Stop here. Repeating a bad token only trips the daemon's lockout.
                self.config_entry.async_start_reauth(self.hass)
                return
            except CoolerControlError as err:
                reason = str(err)
            except (KeyError, TypeError) as err:
                reason = f"unexpected answer: {err!r}"
            first = False
            if self.connected:
                _LOGGER.info("Lost %s: %s", self.config_entry.title, reason)
            self._set_connected(False)
            await asyncio.sleep(delay + random.uniform(0, 1))
            delay = min(delay * 2, RECONNECT_MAX_SECONDS)

    @callback
    def _abort_pairing_request(self) -> None:
        """Withdraw the request for a new pairing code once the old key works again."""
        if isinstance(self.client, ProxyClient):
            for flow in self.config_entry.async_get_active_flows(self.hass, {SOURCE_REAUTH}):
                self.hass.config_entries.flow.async_abort(flow["flow_id"])

    async def _run_slow_refresh(self) -> None:
        while True:
            await asyncio.sleep(SLOW_REFRESH_SECONDS)
            if self.connected:
                await self._refresh_quietly()

    async def _refresh_quietly(self) -> None:
        try:
            await self.async_refresh_definitions()
        except (CoolerControlAuthError, CoolerControlCertificateError):
            # An open stream outlives a revoked token, so this is where it shows.
            self.config_entry.async_start_reauth(self.hass)
        except (CoolerControlError, KeyError, TypeError) as err:
            _LOGGER.debug("Refresh failed: %r", err)

    @callback
    def _set_connected(self, connected: bool) -> None:
        if self.connected != connected:
            self.connected = connected
            self.async_update_listeners()

    @callback
    def _publish(self, data: CoolerControlData) -> None:
        self._last_publish = self.hass.loop.time()
        self.async_set_updated_data(data)

    @callback
    def _handle_event(self, name: str, payload: Any) -> None:
        data = self.data
        if name in ("mode", "alert", "failsafe", "unreachable", "health") and not (
            name == "alert" and payload.get("missed")
        ):
            self._news.append((name, payload))
        if name == "status":
            self._handle_status(payload.get("devices") or [])
        elif name == "failsafe":
            failsafe = set(data.failsafe)
            for item in payload:
                key = (item["device_uid"], item["kind"], item["name"])
                self._toggle(failsafe, key, item["state"])
            self._set_health(failsafe, data.unreachable)
        elif name == "unreachable":
            unreachable = set(data.unreachable)
            for item in payload:
                self._toggle(unreachable, item["device_uid"], item["state"])
            self._set_health(data.failsafe, unreachable)
        elif name == "health":
            self._set_health(*self._parse_health(payload))
        elif name == "mode":
            data.active_mode = payload.get("uid")
            self.async_update_listeners()
            # A mode changes channel settings, which are only visible by asking.
            self._schedule_refresh()
        elif name == "alert":
            if payload.get("missed"):
                pass  # Old news. The definitions already have the current state.
            elif (alert := data.alerts.get(payload["uid"])) is not None:
                alert["state"] = payload["state"]
            else:
                self._schedule_refresh()
            for listener in list(self._alert_listeners):
                listener(payload)
            self.async_update_listeners()
        elif name == "system" and payload.get("kind") == "power_profile":
            data.power["active"] = payload["value"]
            self.async_update_listeners()

    @staticmethod
    def _toggle(items: set, key: Any, state: str) -> None:
        if state == "Detected":
            items.add(key)
        else:
            items.discard(key)

    @callback
    def _handle_status(self, devices: list[dict[str, Any]]) -> None:
        # The daemon sends an empty list when a subscriber falls behind.
        if not devices:
            return
        # A dead sensor reports stand-in values (100 °C, 0 rpm), and the daemon sends the
        # reading before the event that says so. Each reading therefore waits one tick.
        ready, self._pending = self._pending, _parse_status(devices)
        if ready is None:
            return
        self.data.readings = ready
        if self.hass.loop.time() - self._last_publish >= self._interval:
            self._publish(self.data)

    @callback
    def _schedule_refresh(self) -> None:
        self.config_entry.async_create_background_task(
            self.hass, self._refresh_quietly(), f"{DOMAIN} refresh after event"
        )

    @callback
    def async_add_alert_listener(
        self, listener: Callable[[dict[str, Any]], None]
    ) -> Callable[[], None]:
        """Call a listener for every alert event."""
        self._alert_listeners.append(listener)
        return lambda: self._alert_listeners.remove(listener)

    # Availability

    def temp_available(self, uid: str, name: str) -> bool:
        """Whether a temperature is a real reading."""
        reading = self.data.readings.get(uid)
        return (
            self.device_available(uid)
            and (uid, KIND_TEMP, name) not in self.data.failsafe
            and reading is not None
            and name in reading.temps
        )

    def channel_available(self, uid: str, name: str) -> bool:
        """Whether a channel's values are real readings."""
        reading = self.data.readings.get(uid)
        return (
            self.device_available(uid)
            and (uid, KIND_CHANNEL, name) not in self.data.failsafe
            and reading is not None
            and name in reading.channels
        )

    def device_available(self, uid: str) -> bool:
        """Whether a device answers."""
        return self.connected and uid in self.data.devices and uid not in self.data.unreachable

    # Changing

    async def async_login(self, context: Context | None, code: str) -> None:
        """Log in the person behind an action, with an authenticator code."""
        user_id, user = await self._async_get_person(context)
        session, seconds = await self._async_ask(
            self._proxy.unlock(user, code, self.login_hours), user_id
        )
        self._forget_login(user_id)
        expires = dt_util.utcnow() + timedelta(seconds=seconds)

        @callback
        def expire(_: Any) -> None:
            self._logins.pop(user_id, None)
            self.async_update_listeners()

        self._logins[user_id] = Login(
            session, user, expires, async_call_later(self.hass, seconds, expire)
        )
        self.async_update_listeners()

    async def async_logout(self) -> None:
        """End every login. Forgets them here even when the proxy cannot be told."""
        self.async_forget_logins()
        await self._async_ask(self._proxy.lock(), None)

    @callback
    def async_forget_logins(self) -> None:
        """Drop the sessions, which exist in memory only."""
        for user_id in list(self._logins):
            self._forget_login(user_id)
        self.async_update_listeners()

    def _forget_login(self, user_id: str) -> None:
        if (login := self._logins.pop(user_id, None)) is not None:
            login.cancel()

    @property
    def logins(self) -> list[Login]:
        """Return who is logged in."""
        return list(self._logins.values())

    async def async_write(self, context: Context | None, action: str, args: dict[str, Any]) -> None:
        """Make a change for the person behind an action, then load the result."""
        proxy = self._proxy
        user_id, user = await self._async_get_person(context)
        if (login := self._logins.get(user_id)) is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="login_needed")
        await self._async_ask(proxy.write(user, login.session, action, args), user_id)
        await self._refresh_quietly()

    @property
    def _proxy(self) -> ProxyClient:
        if not isinstance(self.client, ProxyClient):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="proxy_needed")
        return self.client

    async def _async_get_person(self, context: Context | None) -> tuple[str, str]:
        """Return the user behind an action. Automations have none, and are refused."""
        user_id = context.user_id if context else None
        user = await self.hass.auth.async_get_user(user_id) if user_id else None
        if user_id is None or user is None or user.system_generated:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="person_needed")
        return user_id, f"{user.name} [{user_id[:8]}]"

    async def _async_ask(self, request: Awaitable[Any], user_id: str | None) -> Any:
        try:
            return await request
        except ProxyRefusedError as err:
            if err.code == "login" and user_id is not None:
                self._forget_login(user_id)
                self.async_update_listeners()
            raise HomeAssistantError(str(err)) from err
        except CoolerControlError as err:
            raise HomeAssistantError(f"The change was not confirmed: {err}") from err
