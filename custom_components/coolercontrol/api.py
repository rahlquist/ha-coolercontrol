"""Small async client for the CoolerControl daemon API (5.1 and 5.2)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
import hashlib
import json
import ssl
from typing import Any
import uuid

import aiohttp
from yarl import URL

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)
MAX_EVENT_BYTES = 8 * 1024 * 1024


class CoolerControlError(Exception):
    """The daemon rejected a request."""


class CoolerControlConnectionError(CoolerControlError):
    """The daemon could not be reached."""


class CoolerControlAuthError(CoolerControlError):
    """The token is missing, wrong, expired or revoked."""


class CoolerControlForbiddenError(CoolerControlError):
    """The token is valid but has no write access."""


class CoolerControlNotFoundError(CoolerControlError):
    """The requested item does not exist."""


class CoolerControlCertificateError(CoolerControlError):
    """The certificate is untrusted, or is not the pinned one."""


class CoolerControlTlsRequiredError(CoolerControlError):
    """The daemon only accepts HTTPS from this address."""


def describe(err: Exception) -> str:
    """Return a short reason for a failed connection."""
    return str(getattr(err, "os_error", None) or err) or type(err).__name__


def normalize_fingerprint(value: str) -> str:
    """Return a SHA-256 fingerprint in the format CoolerControl displays."""
    digits = value.replace(":", "").replace(" ", "").lower()
    if len(digits) != 64 or any(char not in "0123456789abcdef" for char in digits):
        raise ValueError("not a SHA-256 fingerprint")
    return ":".join(digits[i : i + 2] for i in range(0, 64, 2))


async def fetch_fingerprint(host: str, port: int, context: ssl.SSLContext) -> str:
    """Read the certificate fingerprint a host presents. Sends no credentials."""
    try:
        async with asyncio.timeout(10):
            _, writer = await asyncio.open_connection(host, port, ssl=context)
    except (OSError, TimeoutError) as err:
        raise CoolerControlConnectionError(str(err) or "timed out") from err
    try:
        der = writer.get_extra_info("ssl_object").getpeercert(True)
    finally:
        writer.close()
    if not der:
        raise CoolerControlConnectionError("the host presented no certificate")
    return normalize_fingerprint(hashlib.sha256(der).hexdigest())


class CoolerControlClient:
    """Talk to one daemon with an access token."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        token: str,
        *,
        use_tls: bool = True,
        fingerprint: str | None = None,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._base = URL.build(scheme="https" if use_tls else "http", host=host, port=port)
        self._headers = {"Authorization": f"Bearer {token}"}
        self._ssl: aiohttp.Fingerprint | bool = True
        if use_tls and fingerprint:
            raw = bytes.fromhex(normalize_fingerprint(fingerprint).replace(":", ""))
            self._ssl = aiohttp.Fingerprint(raw)

    def _url(self, parts: Iterable[str]) -> URL:
        # joinpath percent-encodes each part, so a channel name can hold any character.
        return self._base.joinpath(*(str(part) for part in parts))

    async def _raise_for_status(self, resp: aiohttp.ClientResponse) -> None:
        if resp.status < 300:
            return
        if resp.status < 400:
            # Redirects are never followed: the token must not travel to another address.
            raise CoolerControlTlsRequiredError("the daemon redirected to HTTPS")
        message = f"HTTP {resp.status}"
        try:
            body = json.loads(await resp.text())
            if isinstance(body, dict) and body.get("error"):
                message = str(body["error"])
        except (ValueError, aiohttp.ClientError):
            pass
        if resp.status == 401:
            raise CoolerControlAuthError(message)
        if resp.status == 403:
            raise CoolerControlForbiddenError(message)
        if resp.status == 404:
            raise CoolerControlNotFoundError(message)
        if resp.status in (429, 502, 503, 504):
            raise CoolerControlConnectionError(message)
        raise CoolerControlError(message)

    async def _request(self, method: str, *parts: str, body: Any = None) -> Any:
        try:
            async with self._session.request(
                method,
                self._url(parts),
                headers=self._headers,
                json=body,
                ssl=self._ssl,
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                await self._raise_for_status(resp)
                text = await resp.text()
        except (aiohttp.ServerFingerprintMismatch, aiohttp.ClientConnectorCertificateError) as err:
            raise CoolerControlCertificateError("its certificate is not trusted") from err
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            raise CoolerControlConnectionError(describe(err)) from err
        if not text:
            return None
        try:
            return json.loads(text)
        except ValueError as err:
            raise CoolerControlConnectionError("the answer was not JSON") from err

    # Reading

    async def health(self) -> dict[str, Any]:
        """Return daemon version, host name and log counters."""
        return await self._request("GET", "health")

    async def devices(self) -> list[dict[str, Any]]:
        """Return every device with its channels and temps."""
        return (await self._request("GET", "devices"))["devices"]

    async def status(self) -> list[dict[str, Any]]:
        """Return the latest reading of every device."""
        return (await self._request("GET", "status"))["devices"]

    async def device_health(self) -> dict[str, Any]:
        """Return which devices and sensors are failing."""
        return await self._request("GET", "devices", "health")

    async def modes(self) -> list[dict[str, Any]]:
        """Return the saved modes."""
        return (await self._request("GET", "modes"))["modes"]

    async def active_mode(self) -> str | None:
        """Return the UID of the active mode."""
        return (await self._request("GET", "modes-active")).get("current_mode_uid")

    async def profiles(self) -> list[dict[str, Any]]:
        """Return the fan profiles."""
        return (await self._request("GET", "profiles"))["profiles"]

    async def alerts(self) -> list[dict[str, Any]]:
        """Return the alert definitions with their state."""
        return (await self._request("GET", "alerts"))["alerts"]

    async def device_settings(self, device_uid: str) -> list[dict[str, Any]]:
        """Return what each channel of a device is set to."""
        return (await self._request("GET", "devices", device_uid, "settings"))["settings"]

    async def power_profiles(self) -> dict[str, Any]:
        """Return the system power profile state."""
        return await self._request("GET", "power-profiles")

    async def has_write_access(self) -> bool:
        """Test the token's rights without changing anything.

        Activating a mode that does not exist is refused either way: with 403 for a
        read-only token, and with 404 for one that may write.
        """
        try:
            await self._request("POST", "modes-active", str(uuid.uuid4()))
        except CoolerControlForbiddenError:
            return False
        except CoolerControlNotFoundError:
            return True
        return True

    # Writing

    async def activate_mode(self, mode_uid: str) -> None:
        """Apply a saved mode."""
        await self._request("POST", "modes-active", mode_uid)

    async def set_manual(self, device_uid: str, channel: str, duty: int) -> None:
        """Set a fixed duty."""
        await self._request(
            "PUT", "devices", device_uid, "settings", channel, "manual", body={"speed_fixed": duty}
        )

    async def set_profile(self, device_uid: str, channel: str, profile_uid: str) -> None:
        """Assign a profile."""
        await self._request(
            "PUT",
            "devices",
            device_uid,
            "settings",
            channel,
            "profile",
            body={"profile_uid": profile_uid},
        )

    async def reset_channel(self, device_uid: str, channel: str) -> None:
        """Hand a channel back to its default control."""
        await self._request("PUT", "devices", device_uid, "settings", channel, "reset")

    async def set_lighting(self, device_uid: str, channel: str, body: dict[str, Any]) -> None:
        """Set a lighting mode."""
        await self._request(
            "PUT", "devices", device_uid, "settings", channel, "lighting", body=body
        )

    async def update_alert(self, alert: dict[str, Any]) -> None:
        """Replace an alert definition."""
        await self._request("PUT", "alerts", body=alert)

    # Streaming

    async def events(
        self, streams: Iterable[str], silence: float
    ) -> AsyncIterator[tuple[str, Any]]:
        """Yield (event name, payload) until the stream ends or goes silent."""
        url = self._url(["sse"]).with_query(events=",".join(streams))
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=silence)
        try:
            async with self._session.get(
                url,
                headers={**self._headers, "Accept": "text/event-stream"},
                ssl=self._ssl,
                allow_redirects=False,
                timeout=timeout,
            ) as resp:
                await self._raise_for_status(resp)
                buffer = b""
                async for chunk in resp.content.iter_any():
                    buffer += chunk
                    while b"\n\n" in buffer:
                        frame, buffer = buffer.split(b"\n\n", 1)
                        if (event := parse_frame(frame)) is not None:
                            yield event
                    if len(buffer) > MAX_EVENT_BYTES:
                        raise CoolerControlConnectionError("an event was too large")
        except (aiohttp.ServerFingerprintMismatch, aiohttp.ClientConnectorCertificateError) as err:
            raise CoolerControlCertificateError("its certificate is not trusted") from err
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            raise CoolerControlConnectionError(describe(err)) from err


def parse_frame(frame: bytes) -> tuple[str, Any] | None:
    """Parse one server-sent event. Comments and unreadable frames give None."""
    name = "message"
    data: list[str] = []
    for line in frame.decode("utf-8", "replace").splitlines():
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            name = value
        elif field == "data":
            data.append(value)
    if not data:
        return None
    try:
        return name, json.loads("\n".join(data))
    except ValueError:
        return None
