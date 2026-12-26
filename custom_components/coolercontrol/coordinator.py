"""Keep one daemon's state current from its event stream."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
import logging
import random
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    CoolerControlAuthError,
    CoolerControlCertificateError,
    CoolerControlClient,
    CoolerControlError,
    CoolerControlForbiddenError,
    CoolerControlNotFoundError,
)
from .const import (
    CONF_ENABLE_CONTROL,
    CONF_MIN_FAN_DUTY,
    CONF_MIN_PUMP_DUTY,
    CONF_PUMP_CHANNELS,
    CONF_UPDATE_INTERVAL,
    DEFAULT_MIN_FAN_DUTY,
    DEFAULT_MIN_PUMP_DUTY,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    RECONNECT_MAX_SECONDS,
    RECONNECT_MIN_SECONDS,
    SLOW_REFRESH_SECONDS,
    STREAM_SILENCE_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

type CoolerControlConfigEntry = ConfigEntry[CoolerControlCoordinator]

STREAMS = ("status", "health", "modes", "alerts", "system")
KIND_TEMP = "Temp"
KIND_CHANNEL = "Channel"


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


def channel_key(uid: str, channel: str) -> str:
    """Return the key that identifies a channel in the options."""
    return f"{uid}/{channel}"


def looks_like_pump(name: str, label: str) -> bool:
    """Guess from its names whether a channel drives a pump."""
    return "pump" in f"{name} {label}".lower()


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
        self, hass: HomeAssistant, entry: CoolerControlConfigEntry, client: CoolerControlClient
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
        self._alert_listeners: list[Callable[[dict[str, Any]], None]] = []

    # Options

    @property
    def control_enabled(self) -> bool:
        """Whether the user allowed changes from Home Assistant."""
        return bool(self.config_entry.options.get(CONF_ENABLE_CONTROL, False))

    def is_pump(self, uid: str, channel: str) -> bool:
        """Whether a channel gets the higher pump minimum."""
        chosen = self.config_entry.options.get(CONF_PUMP_CHANNELS, [])
        return channel_key(uid, channel) in chosen or looks_like_pump(
            channel, self.data.channel_label(uid, channel)
        )

    def duty_limits(self, uid: str, channel: str) -> tuple[int, int]:
        """Return the lowest and highest manual duty allowed."""
        options = self.data.channel_info(uid, channel).get("speed_options") or {}
        entry_options = self.config_entry.options
        floor = (
            entry_options.get(CONF_MIN_PUMP_DUTY, DEFAULT_MIN_PUMP_DUTY)
            if self.is_pump(uid, channel)
            else entry_options.get(CONF_MIN_FAN_DUTY, DEFAULT_MIN_FAN_DUTY)
        )
        highest = int(options.get("max_duty", 100))
        return min(max(int(options.get("min_duty", 0)), int(floor)), highest), highest

    # Fetching

    async def _async_update_data(self) -> CoolerControlData:
        """Load everything. Used for the first refresh and by update_entity."""
        try:
            data = await self._fetch_all()
        except (CoolerControlAuthError, CoolerControlCertificateError) as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CoolerControlError as err:
            raise UpdateFailed(str(err)) from err
        self.connected = True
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
        client = self.client
        data.health = await client.health()
        data.devices = {device["uid"]: device for device in await client.devices()}
        data.modes = {mode["uid"]: mode["name"] for mode in await client.modes()}
        data.active_mode = await client.active_mode()
        data.profiles = {profile["uid"]: profile["name"] for profile in await client.profiles()}
        data.alerts = {alert["uid"]: alert for alert in await client.alerts()}
        settings: dict[tuple[str, str], dict[str, Any]] = {}
        for uid in {uid for uid, _ in data.controllable_channels()}:
            with suppress(CoolerControlNotFoundError):
                for setting in await client.device_settings(uid):
                    settings[(uid, setting["channel_name"])] = setting
        data.settings = settings
        try:
            data.power = await client.power_profiles() or {}
        except CoolerControlNotFoundError:
            data.power = {}

    async def async_refresh_definitions(self) -> None:
        """Reload modes, profiles, settings and alerts into the current state."""
        async with self._refresh_lock:
            fresh = CoolerControlData()
            await self._fetch_definitions(fresh)
            health = await self.client.device_health()
            data = self.data
            for name in (
                "health",
                "devices",
                "modes",
                "active_mode",
                "profiles",
                "settings",
                "alerts",
                "power",
            ):
                setattr(data, name, getattr(fresh, name))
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
        while True:
            try:
                if not first:
                    fresh = await self._fetch_all()
                    self._set_connected(True)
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
            if (alert := data.alerts.get(payload["uid"])) is not None:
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
        # Kept current even between publishes, for the check that guards a shutdown alert.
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

    # Writing

    async def async_write(self, call: Callable[[CoolerControlClient], Any]) -> None:
        """Run a change, then load the result."""
        if not self.control_enabled:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="control_disabled",
                translation_placeholders={"host": self.config_entry.title},
            )
        try:
            await call(self.client)
        except CoolerControlAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(str(err)) from err
        except CoolerControlForbiddenError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="token_read_only",
                translation_placeholders={"host": self.config_entry.title},
            ) from err
        except CoolerControlError as err:
            raise HomeAssistantError(f"CoolerControl refused the change: {err}") from err
        await self._refresh_quietly()

    async def async_update_alert(self, alert_uid: str, changes: dict[str, Any]) -> None:
        """Change an alert, refusing one that would shut the computer down at once."""

        async def change(client: CoolerControlClient) -> None:
            # The daemon replaces the whole alert, so start from its current definition.
            alerts = {alert["uid"]: alert for alert in await client.alerts()}
            if (alert := alerts.get(alert_uid)) is None:
                raise CoolerControlNotFoundError("the alert no longer exists")
            updated = {**alert, **changes}
            if updated.get("enabled", True) and updated.get("shutdown_on_activation"):
                self._check_shutdown_alert(updated, _parse_status(await client.status()))
            updated.pop("state", None)
            updated.pop("source_states", None)
            await client.update_alert(updated)

        await self.async_write(change)

    def _check_shutdown_alert(
        self, alert: dict[str, Any], readings: dict[str, DeviceReading]
    ) -> None:
        """Refuse a shutdown alert that is already out of range, or cannot be checked."""
        sources = alert.get("channel_sources") or [alert["channel_source"]]
        for source in sources:
            value = source_value(source, readings)
            name = source["channel_name"]
            temps = self.data.devices.get(source["device_uid"], {}).get("info", {}).get("temps", {})
            label = temps.get(name, {}).get("label") or self.data.channel_label(
                source["device_uid"], name
            )
            if value is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="shutdown_unreadable",
                    translation_placeholders={"channel": label},
                )
            if not alert["min"] <= value <= alert["max"]:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="shutdown_immediate",
                    translation_placeholders={
                        "channel": label,
                        "value": f"{value:g}",
                        "min": f"{alert['min']:g}",
                        "max": f"{alert['max']:g}",
                    },
                )


def source_value(source: dict[str, Any], readings: dict[str, DeviceReading]) -> float | None:
    """Return the value an alert source is watching."""
    if (reading := readings.get(source["device_uid"])) is None:
        return None
    name = source["channel_name"]
    metric = source["channel_metric"]
    if metric == "Temp":
        return reading.temps.get(name)
    key = {"Duty": "duty", "Load": "duty", "RPM": "rpm", "Freq": "freq"}.get(metric)
    return reading.channels.get(name, {}).get(key) if key else None
