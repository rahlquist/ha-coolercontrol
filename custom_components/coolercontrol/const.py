"""Constants for the CoolerControl integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "coolercontrol"
MANUFACTURER = "CoolerControl"

DEFAULT_PORT = 11987

CONF_USE_TLS = "use_tls"
CONF_FINGERPRINT = "fingerprint"

CONF_UPDATE_INTERVAL = "update_interval"

# Entries made before version 2.0 have no connection type: they are direct.
CONF_CONNECTION = "connection"
CONNECTION_DIRECT = "direct"
CONNECTION_PROXY = "proxy"
CONF_CLIENT_ID = "client_id"
CONF_KEY = "key"
CONF_PAIRING_CODE = "pairing_code"
CONF_COMPUTER = "computer"

DEFAULT_UPDATE_INTERVAL = 10

LOGIN_HOURS = (1, 2, 5, 10)

# Settings, profiles and alert definitions have no change event, so they are polled.
SLOW_REFRESH_SECONDS = 60
# The daemon sends a status frame every poll tick (at most 5 s). Silence for this long
# means the host is gone or asleep, even when TCP has not noticed.
STREAM_SILENCE_SECONDS = 20
RECONNECT_MIN_SECONDS = 5
RECONNECT_MAX_SECONDS = 60
# Ask for a new pairing code after this many refusals in a row.
PROXY_REFUSALS = 3

READ_PLATFORMS = [Platform.BINARY_SENSOR, Platform.EVENT, Platform.SENSOR]
CONTROL_PLATFORMS = [Platform.LOCK, Platform.SELECT, Platform.SWITCH]

# Marks the unique ID of every entity that can change something.
CONTROL_PREFIX = "ctl"
