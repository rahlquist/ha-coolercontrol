"""Constants for the CoolerControl integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "coolercontrol"
MANUFACTURER = "CoolerControl"

DEFAULT_PORT = 11987

CONF_USE_TLS = "use_tls"
CONF_FINGERPRINT = "fingerprint"

CONF_ENABLE_CONTROL = "enable_control"
CONF_UPDATE_INTERVAL = "update_interval"
CONF_MIN_FAN_DUTY = "min_fan_duty"
CONF_MIN_PUMP_DUTY = "min_pump_duty"
CONF_PUMP_CHANNELS = "pump_channels"

DEFAULT_UPDATE_INTERVAL = 10
DEFAULT_MIN_FAN_DUTY = 20
DEFAULT_MIN_PUMP_DUTY = 60

# Settings, profiles and alert definitions have no change event, so they are polled.
SLOW_REFRESH_SECONDS = 60
# The daemon sends a status frame every poll tick (at most 5 s). Silence for this long
# means the host is gone or asleep, even when TCP has not noticed.
STREAM_SILENCE_SECONDS = 20
RECONNECT_MIN_SECONDS = 5
RECONNECT_MAX_SECONDS = 60

READ_PLATFORMS = [Platform.BINARY_SENSOR, Platform.EVENT, Platform.SENSOR]
CONTROL_PLATFORMS = [Platform.BUTTON, Platform.NUMBER, Platform.SELECT, Platform.SWITCH]

# Marks the unique ID of every entity that can change something.
CONTROL_PREFIX = "ctl"
