#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Secure proxy between CoolerControl and Home Assistant.

CoolerControl stays on localhost. Home Assistant talks only to this program, over TLS 1.3
keyed with a shared secret. It needs Python 3.13 and nothing else.

Two services run from this file, as two different users:

  front   Faces the network. Holds a read-only CoolerControl token and the shared keys.
  writer  Has no network port. Holds the write token and the authenticator secret, and
          decides about every change. The front can only ask it, over a Unix socket.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
from collections import deque
from collections.abc import Callable, Iterable
import contextlib
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import tomllib
from typing import Any
from urllib.parse import quote, urlsplit

VERSION = "2.0.1"
PROTOCOL = 1

CONFIG_FILE = Path(os.environ.get("CC_PROXY_CONFIG", "/etc/cc-proxy/config.toml"))
FRONT_STATE = Path(os.environ.get("CC_PROXY_STATE", "/var/lib/cc-proxy"))
WRITER_STATE = Path(os.environ.get("CC_PROXY_WRITER_STATE", "/var/lib/cc-proxy-writer"))
SOCKET = Path(os.environ.get("CC_PROXY_SOCKET", "/run/cc-proxy-writer/writer.sock"))

DEFAULT_PORT = 11990
SESSION_HOURS = (1, 2, 5, 10)

READING_LIFETIME = 10.0  # A reading nobody fetched is deleted after this long.
PAIRING_LIFETIME = 600.0
BEAT_SECONDS = 3.0
BEAT_MAX_AGE = 10.0  # A change that quotes an older heartbeat was delayed: refuse it.
CLIENT_SILENCE = 30.0
DAEMON_SILENCE = 20.0
DEFINITIONS_SECONDS = 30.0
HANDSHAKE_TIMEOUT = 5.0
MAX_PENDING = 8
MAX_CONNECTIONS = 16
MAX_REQUEST = 16 * 1024
MAX_ALERTS = 50
ALERT_LIFETIME = 24 * 3600.0

EVENTS = {"status", "health", "failsafe", "unreachable", "mode", "alert", "system"}
ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def boottime() -> float:
    """Seconds since boot, including sleep. Unlike the clock, nobody can set it back."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def clean(value: Any, limit: int = 80) -> str:
    """Make a value safe for a one-line log entry."""
    return "".join(c if c.isprintable() else "?" for c in str(value))[:limit]


def log(message: str) -> None:
    """Write to the journal."""
    print(message, file=sys.stderr, flush=True)


def notify_ready() -> None:
    """Tell systemd that this service works, so that a failed start is noticed."""
    if address := os.environ.get("NOTIFY_SOCKET"):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect("\0" + address[1:] if address[0] == "@" else address)
            sock.sendall(b"READY=1")


def write_private(path: Path, text: str) -> None:
    """Replace a file at once, readable only by its owner."""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def credential(name: str) -> str:
    """Read a secret that systemd handed to this service alone."""
    return (Path(os.environ["CREDENTIALS_DIRECTORY"]) / name).read_text().strip()


class Config:
    """The settings an administrator can change."""

    def __init__(self, raw: dict[str, Any]) -> None:
        """Check every value."""
        self.listen = str(ipaddress.ip_address(raw["listen"]))
        self.port = int(raw.get("port", DEFAULT_PORT))
        self.daemon = str(raw.get("daemon", "http://127.0.0.1:11987"))
        parts = urlsplit(self.daemon)
        if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "::1"):
            raise ValueError("daemon must be an http address on 127.0.0.1 or ::1")
        self.daemon_host = parts.hostname
        self.daemon_port = parts.port or 11987
        self.max_session_hours = int(raw.get("max_session_hours", 10))
        if self.max_session_hours not in SESSION_HOURS:
            raise ValueError("max_session_hours must be 1, 2, 5 or 10")
        self.allow_shutdown_alerts = raw.get("allow_shutdown_alerts", False)
        if not isinstance(self.allow_shutdown_alerts, bool):
            raise ValueError("allow_shutdown_alerts must be true or false")

    @classmethod
    def load(cls) -> Config:
        """Read the configuration file."""
        return cls(tomllib.loads(CONFIG_FILE.read_text()))


# --- CoolerControl -----------------------------------------------------------------------


class DaemonError(Exception):
    """CoolerControl could not be reached, or refused."""

    def __init__(self, message: str, status: int = 0) -> None:
        """Keep the HTTP status, or 0 when there was no answer."""
        super().__init__(message)
        self.status = status


class Daemon:
    """Blocking access to the CoolerControl API on this computer."""

    def __init__(self, config: Config, token: str) -> None:
        """Remember where and as whom."""
        self._config = config
        self._headers = {"Authorization": f"Bearer {token}"}

    def _connect(self, timeout: float) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(
            self._config.daemon_host, self._config.daemon_port, timeout=timeout
        )

    def request(self, method: str, *parts: str, body: Any = None) -> Any:
        """Send one request and return the parsed answer."""
        path = "/" + "/".join(quote(str(part), safe="") for part in parts)
        connection = self._connect(10)
        try:
            headers = dict(self._headers)
            data = None
            if body is not None:
                data = json.dumps(body)
                headers["Content-Type"] = "application/json"
            connection.request(method, path, data, headers)
            response = connection.getresponse()
            text = response.read()
        except (OSError, http.client.HTTPException) as err:
            raise DaemonError(f"CoolerControl does not answer: {type(err).__name__}") from err
        finally:
            connection.close()
        if response.status >= 300:
            message = f"HTTP {response.status}"
            with contextlib.suppress(ValueError, AttributeError):
                message = json.loads(text).get("error") or message
            raise DaemonError(clean(message, 200), response.status)
        try:
            return json.loads(text) if text else None
        except ValueError as err:
            raise DaemonError("CoolerControl gave an unreadable answer") from err

    def get(self, *parts: str) -> Any:
        """Read something."""
        return self.request("GET", *parts)

    def can_write(self) -> bool:
        """Test the token's rights with a mode that does not exist, so nothing changes."""
        try:
            self.request("POST", "modes-active", "00000000-0000-4000-8000-000000000000")
        except DaemonError as err:
            if err.status == 403:
                return False
            if err.status == 404:
                return True
            raise
        return True

    def definitions(self) -> dict[str, Any]:
        """Read everything that is not a live value."""
        devices = self.get("devices")["devices"]
        settings = {}
        for device in devices:
            channels = device["info"].get("channels", {}).values()
            if any((item.get("speed_options") or {}).get("fixed_enabled") for item in channels):
                settings[device["uid"]] = self.get("devices", device["uid"], "settings")["settings"]
        try:
            power = self.get("power-profiles")
        except DaemonError as err:
            if err.status != 404:
                raise
            power = {}
        return {
            "health": self.get("health"),
            "devices": devices,
            "modes": self.get("modes")["modes"],
            "active_mode": self.get("modes-active").get("current_mode_uid"),
            "profiles": self.get("profiles")["profiles"],
            "alerts": self.get("alerts")["alerts"],
            "settings": settings,
            "power": power or {},
        }

    def stream(self, on_open: Callable[[], Any], on_event: Callable[[str, Any], Any]) -> None:
        """Follow the event stream until it ends."""
        connection = self._connect(DAEMON_SILENCE)
        try:
            connection.request(
                "GET", "/sse?events=status,health,modes,alerts,system", headers=self._headers
            )
            response = connection.getresponse()
            if response.status != 200:
                raise DaemonError(f"HTTP {response.status}", response.status)
            on_open()
            name, data = "", []
            while line := response.readline(8 * 1024 * 1024):
                text = line.decode("utf-8", "replace").rstrip("\r\n")
                field, _, value = text.partition(":")
                value = value.removeprefix(" ")
                if field == "event":
                    name = value
                elif field == "data":
                    data.append(value)
                elif not text:
                    if name in EVENTS and data:
                        with contextlib.suppress(ValueError):
                            on_event(name, json.loads("\n".join(data)))
                    name, data = "", []
        except (OSError, http.client.HTTPException) as err:
            raise DaemonError(f"CoolerControl does not answer: {type(err).__name__}") from err
        finally:
            connection.close()
        raise DaemonError("CoolerControl closed the stream")


# --- Shared keys -------------------------------------------------------------------------


class KeyStore:
    """One small file for each paired Home Assistant and each open pairing.

    The key files are the authority: deleting one revokes it.
    """

    def __init__(self, root: Path) -> None:
        """Use this folder."""
        self.clients = root / "clients"
        self.pairings = root / "pairings"

    @staticmethod
    def _read(path: Path) -> dict[str, Any] | None:
        try:
            record = json.loads(path.read_text())
            record["key"] = bytes.fromhex(record["key"])
            return record if len(record["key"]) == 32 else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _all(self, folder: Path) -> list[dict[str, Any]]:
        return [record for path in folder.glob("*.json") if (record := self._read(path))]

    def client_list(self) -> list[dict[str, Any]]:
        """Return the paired clients."""
        return self._all(self.clients)

    def pairing_list(self) -> list[dict[str, Any]]:
        """Return the pairings that can still be used."""
        return [
            item for item in self._all(self.pairings) if 0 <= item["expires"] - time.time() <= 900
        ]

    def addresses(self) -> set[str]:
        """Return every address that may connect."""
        return {item["ip"] for item in self.client_list() + self.pairing_list()}

    def find(self, identity: str, address: str) -> dict[str, Any] | None:
        """Return the key an identity may use from this address."""
        kind, _, uid = identity.partition(":")
        if not ID.fullmatch(uid):
            return None
        records = {"client": self.client_list, "pair": self.pairing_list}.get(kind, list)()
        for record in records:
            if record["id"] == uid and record["ip"] == address:
                return {**record, "kind": kind}
        return None

    def client_exists(self, uid: str) -> bool:
        """Whether a key has not been revoked."""
        return (self.clients / f"{uid}.json").exists()

    def add(self, folder: Path, name: str, address: str, **extra: Any) -> dict[str, Any]:
        """Create a key."""
        record = {
            "id": secrets.token_hex(8),
            "key": secrets.token_hex(32),
            "name": name,
            "ip": address,
            "created": int(time.time()),
            **extra,
        }
        write_private(folder / f"{record['id']}.json", json.dumps(record))
        return record

    def redeem(self, pairing: dict[str, Any]) -> dict[str, Any] | None:
        """Swap a pairing for a permanent key. Works once."""
        try:
            (self.pairings / f"{pairing['id']}.json").unlink()
        except FileNotFoundError:
            return None
        return self.add(self.clients, pairing["name"], pairing["ip"])


# --- Front: the network side -------------------------------------------------------------


class Connection:
    """One authenticated Home Assistant."""

    def __init__(self, front: Front, reader: asyncio.StreamReader, writer: Any) -> None:
        """Wrap the encrypted stream."""
        self.front = front
        self.reader = reader
        self.writer = writer
        self.record: dict[str, Any] = {}
        self.streaming = False
        self._wake = asyncio.Event()
        self._reading: tuple[float, Any] | None = None
        self._queue: deque[dict[str, Any]] = deque()
        self._beats: deque[tuple[int, float]] = deque(maxlen=8)
        self._heard = time.monotonic()
        self._budget = 30.0
        self._budget_time = time.monotonic()

    @property
    def label(self) -> str:
        """Return a name for the log."""
        return f"{clean(self.record.get('name'))} ({self.record.get('id')})"

    def send(self, message: dict[str, Any]) -> None:
        """Queue a message. A client that does not keep up is dropped."""
        if len(self._queue) >= 256:
            self.close()
            return
        self._queue.append(message)
        self._wake.set()

    def send_reading(self, taken: float, reading: Any) -> None:
        """Replace the unsent reading. Only the latest one is ever kept."""
        self._reading = (taken, reading)
        self._wake.set()

    def close(self) -> None:
        """Drop the connection now."""
        self.writer.transport.abort()

    async def _run_sender(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self._queue or self._reading:
                if self._queue:
                    message = self._queue.popleft()
                elif self._reading:
                    taken, reading = self._reading
                    self._reading = None
                    age = time.monotonic() - taken
                    if age > READING_LIFETIME:
                        continue
                    message = {
                        "t": "event",
                        "name": "status",
                        "data": reading,
                        "age": round(age, 1),
                    }
                self.writer.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
                async with asyncio.timeout(10):
                    await self.writer.drain()

    async def _run_beat(self) -> None:
        number = secrets.randbelow(1 << 30)
        while True:
            if time.monotonic() - self._heard > CLIENT_SILENCE or not self.front.keys.client_exists(
                self.record["id"]
            ):
                return
            number += 1
            self._beats.append((number, time.monotonic()))
            self.send({"t": "beat", "n": number})
            await asyncio.sleep(BEAT_SECONDS)

    def _is_fresh(self, beat: Any) -> bool:
        return any(
            number == beat and time.monotonic() - sent <= BEAT_MAX_AGE
            for number, sent in self._beats
        )

    def _take_budget(self) -> bool:
        now = time.monotonic()
        self._budget = min(30.0, self._budget + (now - self._budget_time) * 10)
        self._budget_time = now
        self._budget -= 1
        return self._budget >= 0

    async def _run_receiver(self) -> None:
        while line := await self.reader.readline():
            if not self._take_budget():
                log(f"DROPPED {self.label}: too many requests")
                return
            self._heard = time.monotonic()
            message = json.loads(line)
            operation, number = message.get("op"), message.get("id")
            if operation == "pong":
                continue
            if operation == "ack":
                self.front.acknowledge(self.record["id"], message.get("alerts"))
                continue
            try:
                answer = await self._handle(operation, message)
            except DaemonError as err:
                answer = {"error": "daemon", "message": str(err)}
            self.send({"t": "answer", "id": number, **answer})

    async def _handle(self, operation: Any, message: dict[str, Any]) -> dict[str, Any]:
        front = self.front
        if operation == "definitions":
            return {"ok": await front.get_definitions()}
        if operation == "device_health":
            return {"ok": await front.get_device_health()}
        if operation == "status":
            return {"ok": await front.next_reading()}
        if operation == "stream":
            if not self.streaming:
                self.streaming = True
                front.replay_alerts(self)
            return {"ok": True}
        if operation in ("unlock", "lock", "write"):
            if operation == "write" and not self._is_fresh(message.get("beat")):
                log(f"REFUSED {self.label}: a change arrived too late")
                return {"error": "late", "message": "The change arrived too late. Try again."}
            fields = ("user", "code", "hours", "session", "action", "args")
            request = {key: message[key] for key in fields if key in message}
            request.update(op=operation, client=self.record["id"])
            answer = await front.ask_writer(request)
            if operation == "write" and "ok" in answer:
                with contextlib.suppress(DaemonError):
                    await front.refresh_definitions()
            return answer
        return {"error": "unknown", "message": "Unknown request"}

    async def run(self) -> None:
        """Serve until any part ends."""
        tasks = [
            asyncio.create_task(part)
            for part in (self._run_sender(), self._run_beat(), self._run_receiver())
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            for result in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(result, Exception) and not isinstance(result, OSError):
                    log(f"DROPPED {self.label}: {type(result).__name__}")


class Front:
    """Collects from CoolerControl and serves Home Assistant."""

    def __init__(self, config: Config, token: str) -> None:
        """Prepare. Nothing connects yet."""
        self.config = config
        self.daemon = Daemon(config, token)
        self.keys = KeyStore(FRONT_STATE)
        self.connections: dict[str, Connection] = {}
        self._pending = 0
        self._total = 0
        self._daemon_up = False
        self._definitions: dict[str, Any] | None = None
        self._refreshing = asyncio.Lock()
        self._news: deque[tuple[str, Any]] = deque(maxlen=200)
        self._reading: tuple[float, Any] | None = None
        self._reading_event = asyncio.Event()
        self._alerts: dict[str, deque[dict[str, Any]]] = {}
        self._refused: dict[str, float] = {}
        self._tasks: set[asyncio.Task] = set()

    # CoolerControl side

    async def refresh_definitions(self) -> dict[str, Any]:
        """Read the definitions again."""
        async with self._refreshing:
            self._news.clear()
            definitions = await asyncio.to_thread(self.daemon.definitions)
            # Events that came in meanwhile are newer than some of what was read.
            for name, data in self._news:
                self._apply_news(definitions, name, data)
            self._definitions = definitions
            return definitions

    @staticmethod
    def _apply_news(definitions: dict[str, Any], name: str, data: Any) -> None:
        if name == "mode":
            definitions["active_mode"] = data.get("uid")
        for alert in definitions["alerts"]:
            if name == "alert" and alert["uid"] == data.get("uid"):
                alert["state"] = data.get("state")

    async def get_definitions(self) -> dict[str, Any]:
        """Return the collected definitions, and whether changes can be made."""
        self._require_daemon()
        definitions = self._definitions or await self.refresh_definitions()
        return {**definitions, "control": self.has_writer(), "proxy": VERSION}

    @staticmethod
    def has_writer() -> bool:
        """Whether the writer service is running."""
        return SOCKET.exists()

    async def get_device_health(self) -> Any:
        """Return which sensors are failing."""
        self._require_daemon()
        return await asyncio.to_thread(self.daemon.get, "devices", "health")

    def _require_daemon(self) -> None:
        if not self._daemon_up:
            raise DaemonError("CoolerControl does not answer on this computer")

    async def next_reading(self) -> Any:
        """Hand over the waiting reading, or the next one."""
        self._require_daemon()
        if (reading := self._take_reading()) is None:
            self._reading_event.clear()
            try:
                async with asyncio.timeout(8):
                    await self._reading_event.wait()
            except TimeoutError:
                raise DaemonError("CoolerControl sent no reading") from None
            reading = self._take_reading()
        if reading is None:
            raise DaemonError("CoolerControl sent no reading")
        return reading

    def _take_reading(self) -> Any:
        held, self._reading = self._reading, None
        if held is None or time.monotonic() - held[0] > READING_LIFETIME:
            return None
        return held[1]

    def _set_daemon(self, up: bool, reason: str = "") -> None:
        if up == self._daemon_up:
            return
        self._daemon_up = up
        log("Connected to CoolerControl" if up else f"Lost CoolerControl: {reason}")
        if not up:
            self._definitions = None
            self._reading = None
            for connection in self.connections.values():
                connection.send({"t": "event", "name": "daemon_down", "data": reason})
                # Home Assistant starts over: definitions, a reading, then the stream.
                connection.streaming = False

    def _on_event(self, name: str, data: Any) -> None:
        if name == "status":
            if not data.get("devices"):
                return
            now = time.monotonic()
            streaming = [item for item in self.connections.values() if item.streaming]
            for connection in streaming:
                connection.send_reading(now, data)
            # Held only when nobody has taken it, and overwritten by the next one.
            self._reading = None if streaming else (now, data)
            self._reading_event.set()
            return
        if name in ("alert", "mode"):
            self._news.append((name, data))
            if self._definitions:
                self._apply_news(self._definitions, name, data)
        if name == "alert":
            self._store_alert(data)
            return
        if name == "mode":
            self._spawn(self._refresh_quietly())
        for connection in self.connections.values():
            if connection.streaming:
                connection.send({"t": "event", "name": name, "data": data})

    def _store_alert(self, data: Any) -> None:
        alert = {"n": secrets.token_hex(6), "time": int(time.time()), "alert": data}
        for record in self.keys.client_list():
            uid = record["id"]
            self._alerts.setdefault(uid, deque(maxlen=MAX_ALERTS)).append(alert)
            connection = self.connections.get(uid)
            if connection and connection.streaming:
                connection.send({"t": "event", "name": "alert", "missed": False, **alert})

    def replay_alerts(self, connection: Connection) -> None:
        """Send the alerts Home Assistant has not confirmed."""
        for alert in self._alerts.get(connection.record["id"], ()):
            if 0 <= time.time() - alert["time"] <= ALERT_LIFETIME:
                connection.send({"t": "event", "name": "alert", "missed": True, **alert})

    def acknowledge(self, uid: str, numbers: Any) -> None:
        """Delete alerts that arrived."""
        if isinstance(numbers, list) and uid in self._alerts:
            kept = [alert for alert in self._alerts[uid] if alert["n"] not in numbers]
            self._alerts[uid] = deque(kept, maxlen=MAX_ALERTS)

    async def _refresh_quietly(self) -> None:
        with contextlib.suppress(DaemonError, KeyError, TypeError):
            await self.refresh_definitions()

    async def _run_definitions(self) -> None:
        while True:
            await asyncio.sleep(DEFINITIONS_SECONDS)
            if self._daemon_up:
                await self._refresh_quietly()

    def _run_stream_thread(self, loop: asyncio.AbstractEventLoop) -> None:
        """Follow CoolerControl forever. http.client blocks, so this has its own thread."""
        delay = 1.0
        while True:
            started = time.monotonic()
            try:
                self.daemon.stream(
                    lambda: loop.call_soon_threadsafe(self._set_daemon, True),
                    lambda name, data: loop.call_soon_threadsafe(self._on_event, name, data),
                )
            except DaemonError as err:
                reason = str(err)
                if err.status in (401, 403):
                    reason = "it refused the read-only token"
            except RuntimeError:
                return  # The loop has closed.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._set_daemon, False, reason)
            delay = 1.0 if time.monotonic() - started > 60 else min(delay * 2, 30.0)
            time.sleep(delay)

    # Writer side

    async def ask_writer(self, request: dict[str, Any]) -> dict[str, Any]:
        """Pass a request to the writer service."""
        try:
            async with asyncio.timeout(25):
                reader, writer = await asyncio.open_unix_connection(SOCKET, limit=1 << 20)
                try:
                    writer.write(json.dumps(request).encode() + b"\n")
                    await writer.drain()
                    return json.loads(await reader.readline())
                finally:
                    writer.close()
        except TimeoutError:
            message = "No answer in time. Check in CoolerControl whether the change was made."
            return {"error": "timeout", "message": message}
        except (OSError, ValueError):
            message = "Changes are turned off on this computer."
            return {"error": "no_writer", "message": message}

    # Home Assistant side

    def _spawn(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _log_refusal(self, address: str, reason: str) -> None:
        now = time.monotonic()
        if now - self._refused.get(address, -60.0) < 60:
            return
        if len(self._refused) > 1000:
            self._refused.clear()
        self._refused[address] = now
        log(f"REFUSED {address}: {reason}")

    async def _accept(self, sock: socket.socket, address: str) -> None:
        loop = asyncio.get_running_loop()
        found: dict[str, Any] = {}

        def find_key(identity: str | None) -> bytes:
            found.clear()
            if record := self.keys.find(identity or "", address):
                found.update(record)
                return record["key"]
            return b""

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.set_psk_server_callback(find_key)
        reader = asyncio.StreamReader(limit=MAX_REQUEST)
        protocol = asyncio.StreamReaderProtocol(reader)
        self._pending += 1
        self._total += 1
        try:
            try:
                transport, _ = await loop.connect_accepted_socket(
                    lambda: protocol,
                    sock,
                    ssl=context,
                    ssl_handshake_timeout=HANDSHAKE_TIMEOUT,
                )
            except (OSError, TimeoutError):
                self._log_refusal(address, "wrong key, or not Home Assistant")
                sock.close()
                return
            finally:
                self._pending -= 1
            if not found:  # A finished handshake without a key must not happen.
                transport.abort()
                return
            transport.set_write_buffer_limits(high=1 << 20)
            connection = Connection(
                self, reader, asyncio.StreamWriter(transport, protocol, reader, loop)
            )
            connection.record = dict(found)
            try:
                if found["kind"] == "pair":
                    await self._pair(connection)
                else:
                    await self._serve(connection)
            except (OSError, ValueError, TimeoutError) as err:
                log(f"DROPPED {connection.label}: {type(err).__name__}")
            finally:
                transport.abort()
        finally:
            self._total -= 1

    async def _pair(self, connection: Connection) -> None:
        async with asyncio.timeout(10):
            if json.loads(await connection.reader.readline()).get("op") != "pair":
                return
            if (record := self.keys.redeem(connection.record)) is None:
                return
            answer = {"t": "paired", "client": record["id"], "key": record["key"]}
            connection.writer.write(json.dumps(answer).encode() + b"\n")
            await connection.writer.drain()
            connection.writer.write_eof() if connection.writer.can_write_eof() else None
            # Let the answer leave before the connection is dropped.
            await connection.reader.read(1)
        log(f"PAIRED {clean(record['name'])} ({record['id']}) at {record['ip']}")

    async def _serve(self, connection: Connection) -> None:
        uid = connection.record["id"]
        if old := self.connections.get(uid):
            log(f"REPLACED {connection.label}: a second connection used the same key")
            old.close()
        self.connections[uid] = connection
        log(f"CONNECTED {connection.label} from {connection.record['ip']}")
        try:
            await connection.run()
        finally:
            if self.connections.get(uid) is connection:
                del self.connections[uid]
            log(f"DISCONNECTED {connection.label}")

    async def _run_listener(self, server: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                sock, peer = await loop.sock_accept(server)
            except OSError:
                await asyncio.sleep(0.2)
                continue
            address = str(peer[0])
            # Unknown addresses go before any encryption work is done for them.
            if address not in self.keys.addresses():
                self._log_refusal(address, "unknown address")
                sock.close()
            elif self._pending >= MAX_PENDING or self._total >= MAX_CONNECTIONS:
                self._log_refusal(address, "too many connections")
                sock.close()
            else:
                self._spawn(self._accept(sock, address))

    async def run(self) -> None:
        """Run until stopped."""
        loop = asyncio.get_running_loop()
        family = socket.AF_INET6 if ":" in self.config.listen else socket.AF_INET
        server = socket.create_server((self.config.listen, self.config.port), family=family)
        server.setblocking(False)
        log(f"Listening on {self.config.listen} port {self.config.port}")
        threading.Thread(target=self._run_stream_thread, args=(loop,), daemon=True).start()
        stop = asyncio.Event()
        for number in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(number, stop.set)
        self._spawn(self._run_listener(server))
        self._spawn(self._run_definitions())
        notify_ready()
        await stop.wait()


# --- Writer: decides about every change --------------------------------------------------


class Refused(Exception):
    """A change that will not be made."""

    def __init__(self, code: str, message: str) -> None:
        """Keep a code for programs and a sentence for people."""
        super().__init__(message)
        self.code = code


def totp(secret: bytes, counter: int) -> str:
    """Return the RFC 6238 code for one 30-second step."""
    digest = hmac.digest(secret, struct.pack(">Q", counter), "sha1")
    offset = digest[-1] & 15
    return f"{(int.from_bytes(digest[offset : offset + 4]) & 0x7FFFFFFF) % 1_000_000:06d}"


class Login:
    """Authenticator codes and the time-limited sessions they open."""

    MAX_FAILURES = 5
    LOCKOUT = 900.0

    def __init__(self, secret: bytes, max_hours: int, state: Path) -> None:
        """Load the last used code and any lockout, so a restart resets neither."""
        self._secret = secret
        self._max_hours = max_hours
        self._file = state / "login.json"
        self._state = {"used": 0, "failures": 0, "locked_until": 0.0}
        with contextlib.suppress(OSError, ValueError):
            self._state.update(json.loads(self._file.read_text()))
        self._sessions: dict[str, tuple[str, str, float]] = {}

    def _save(self) -> None:
        write_private(self._file, json.dumps(self._state))

    def unlock(self, client: str, user: str, code: Any, hours: Any) -> dict[str, Any]:
        """Check a code and open a session."""
        now = time.time()
        if (wait := self._state["locked_until"] - now) > 0:
            # Bounded, in case the clock was wrong when the lockout was saved.
            if wait <= self.LOCKOUT:
                minutes = math.ceil(wait / 60)
                raise Refused("locked_out", f"Too many wrong codes. Wait {minutes} min.")
            self._state["locked_until"] = 0.0
        if hours not in SESSION_HOURS or isinstance(hours, bool):
            raise Refused("hours", "The login time must be 1, 2, 5 or 10 hours.")
        if hours > self._max_hours:
            raise Refused("hours", f"This computer allows at most {self._max_hours} h.")
        step = int(now // 30)
        matched = None
        for counter in (step - 1, step, step + 1):
            if hmac.compare_digest(totp(self._secret, counter).encode(), str(code).encode()):
                matched = counter
        if matched is None or matched <= self._state["used"]:
            self._state["failures"] += 1
            if self._state["failures"] >= self.MAX_FAILURES:
                self._state.update(failures=0, locked_until=now + self.LOCKOUT)
            self._save()
            if matched is not None:
                raise Refused("code_used", "This code was already used. Wait for the next one.")
            raise Refused("code", "Wrong code.")
        self._state.update(used=matched, failures=0)
        self._save()
        self._drop(lambda item: item[:2] == (client, user))
        if len(self._sessions) >= 20:
            raise Refused("sessions", "Too many people are logged in.")
        token = secrets.token_urlsafe(32)
        self._sessions[self._hash(token)] = (client, user, boottime() + hours * 3600)
        return {"session": token, "seconds": hours * 3600}

    @staticmethod
    def _hash(token: Any) -> str:
        return hashlib.sha256(str(token).encode()).hexdigest()

    def _drop(self, match: Callable[[tuple[str, str, float]], bool]) -> None:
        now = boottime()
        self._sessions = {
            key: item for key, item in self._sessions.items() if item[2] > now and not match(item)
        }

    def check(self, client: str, user: str, token: Any) -> None:
        """Refuse unless this user on this client has an open session."""
        self._drop(lambda _: False)
        if self._sessions.get(self._hash(token), ("", "", 0))[:2] != (client, user):
            raise Refused("login", "Log in with an authenticator code first.")

    def lock(self, client: str) -> None:
        """End every session of a client."""
        self._drop(lambda item: item[0] == client)


class Changes:
    """The only changes that exist. Anything not listed here cannot be asked for."""

    def __init__(self, config: Config, daemon: Daemon) -> None:
        """Use the write token."""
        self._config = config
        self._daemon = daemon

    def apply(self, action: Any, args: Any) -> str:
        """Check and make one change. Returns a description for the audit log."""
        known = {
            "activate_mode": self._activate_mode,
            "set_profile": self._set_profile,
            "set_alert": self._set_alert,
        }
        if not isinstance(action, str) or action not in known or not isinstance(args, dict):
            raise Refused("unknown", "This change is not possible from Home Assistant.")
        return known[action](args)

    @staticmethod
    def _pick(items: Iterable[dict[str, Any]], uid: Any, what: str) -> dict[str, Any]:
        for item in items:
            if isinstance(uid, str) and item["uid"] == uid:
                return item
        raise Refused("gone", f"This {what} does not exist in CoolerControl.")

    def _activate_mode(self, args: dict[str, Any]) -> str:
        mode = self._pick(self._daemon.get("modes")["modes"], args.get("mode"), "mode")
        self._daemon.request("POST", "modes-active", mode["uid"])
        return f"mode {clean(mode['name'])}"

    def _set_profile(self, args: dict[str, Any]) -> str:
        profile = self._pick(
            self._daemon.get("profiles")["profiles"], args.get("profile"), "profile"
        )
        device = self._pick(self._daemon.get("devices")["devices"], args.get("device"), "device")
        channel = args.get("channel")
        channel = channel if isinstance(channel, str) else ""
        info = device["info"]["channels"].get(channel)
        if not ((info or {}).get("speed_options") or {}).get("fixed_enabled"):
            raise Refused("gone", "This fan or pump cannot be controlled.")
        body = {"profile_uid": profile["uid"]}
        self._daemon.request(
            "PUT", "devices", device["uid"], "settings", channel, "profile", body=body
        )
        return f"profile {clean(profile['name'])} on {clean(device['name'])} / {clean(channel)}"

    def _set_alert(self, args: dict[str, Any]) -> str:
        checks = {"min": float, "max": float, "enabled": bool, "shutdown_on_activation": bool}
        changes: dict[str, Any] = {}
        for name, value in args.items():
            if name == "alert":
                continue
            if name not in checks:
                raise Refused("value", "Unknown alert setting.")
            if checks[name] is float:
                number = isinstance(value, int | float) and not isinstance(value, bool)
                if not number or not math.isfinite(value) or not 0 <= value <= 1_000_000:
                    raise Refused("value", f"{name} must be a number from 0 to 1000000.")
            elif not isinstance(value, bool):
                raise Refused("value", f"{name} must be true or false.")
            changes[name] = value
        if not changes:
            raise Refused("value", "Nothing to change.")
        alert = self._pick(self._daemon.get("alerts")["alerts"], args.get("alert"), "alert")
        updated = {**alert, **changes}
        if updated["min"] > updated["max"]:
            raise Refused("value", "The minimum is above the maximum.")
        # Covers turning such an alert off, too: it is this computer's heat protection.
        if alert.get("shutdown_on_activation") or updated.get("shutdown_on_activation"):
            if not self._config.allow_shutdown_alerts:
                message = "Alerts that shut the computer down can only be changed on it."
                raise Refused("shutdown_alerts", message)
            if updated["enabled"] and updated["shutdown_on_activation"]:
                self._refuse_immediate_shutdown(updated)
        updated.pop("state", None)
        updated.pop("source_states", None)
        self._daemon.request("PUT", "alerts", body=updated)
        listed = ", ".join(f"{name}={value}" for name, value in changes.items())
        return f"alert {clean(alert['name'])}: {listed}"

    def _refuse_immediate_shutdown(self, alert: dict[str, Any]) -> None:
        """An alert already out of range would shut down now, and after every start."""
        readings = {
            device["uid"]: device["status_history"][-1]
            for device in self._daemon.get("status")["devices"]
            if device.get("status_history")
        }
        failing = self._daemon.get("devices", "health")
        failed = {(item["device_uid"], item["name"]) for item in failing.get("failsafe", [])}
        for source in alert.get("channel_sources") or [alert["channel_source"]]:
            uid, name = source["device_uid"], source["channel_name"]
            metric = source["channel_metric"]
            reading = readings.get(uid, {})
            if metric == "Temp":
                values = {item["name"]: item["temp"] for item in reading.get("temps", [])}
                value = values.get(name)
            else:
                key = {"Duty": "duty", "Load": "duty", "RPM": "rpm", "Freq": "freq"}.get(metric)
                channels = {item["name"]: item for item in reading.get("channels", [])}
                value = channels.get(name, {}).get(key)
            if value is None or (uid, name) in failed:
                message = f"{clean(name)} cannot be read, so this alert cannot be checked."
                raise Refused("shutdown_unreadable", message)
            if not alert["min"] <= value <= alert["max"]:
                message = (
                    f"{clean(name)} is at {value:g}, so this alert would shut the computer "
                    "down at once, and again after every start."
                )
                raise Refused("shutdown_immediate", message)


class Writer:
    """Answers the front, one request at a time."""

    def __init__(self, login: Login, changes: Changes, front_uid: int) -> None:
        """Only this user may ask."""
        self._login = login
        self._changes = changes
        self._front_uid = front_uid

    def answer(self, request: dict[str, Any]) -> dict[str, Any]:
        """Decide about one request, and write the audit log."""
        operation = request.get("op")
        client = str(request.get("client"))
        user = str(request.get("user", ""))
        who = f"user={clean(user)!r} client={clean(client)}"
        try:
            if operation == "unlock":
                if not user:
                    raise Refused("user", "Only a person can log in.")
                result = self._login.unlock(client, user, request.get("code"), request.get("hours"))
                log(f"AUDIT login {who} hours={request['hours']}")
                return {"ok": result}
            if operation == "lock":
                self._login.lock(client)
                log(f"AUDIT logout {who}")
                return {"ok": True}
            if operation == "write":
                self._login.check(client, user, request.get("session"))
                done = self._changes.apply(request.get("action"), request.get("args"))
                log(f"AUDIT changed {who} {done}")
                return {"ok": True}
            raise Refused("unknown", "Unknown request")
        except Refused as err:
            what = clean(request.get("action") or operation)
            log(f"AUDIT refused {who} {what}: {err}")
            return {"error": err.code, "message": str(err)}
        except DaemonError as err:
            log(f"AUDIT failed {who} {clean(request.get('action'))}: {err}")
            return {"error": "daemon", "message": f"CoolerControl refused the change: {err}"}

    def serve_one(self, sock: socket.socket) -> None:
        """Read one request from the front and answer it."""
        sock.settimeout(5)
        credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        if struct.unpack("3i", credentials)[1] != self._front_uid:
            log("AUDIT refused: an unknown local program used the writer socket")
            return
        with sock.makefile("rb") as file:
            line = file.readline(MAX_REQUEST + 1)
        if len(line) > MAX_REQUEST:
            return
        request = json.loads(line)
        if not isinstance(request, dict):
            return
        try:
            answer = self.answer(request)
        except Exception as err:  # One bad request must not stop the service.
            log(f"AUDIT error {type(err).__name__}")
            answer = {"error": "internal", "message": "The proxy could not handle this change."}
        sock.sendall(json.dumps(answer).encode() + b"\n")

    def run(self) -> None:
        """Serve forever."""
        SOCKET.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(SOCKET))
            SOCKET.chmod(0o660)
            server.listen(8)
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            log("Ready for changes")
            notify_ready()
            try:
                while True:
                    sock, _ = server.accept()
                    with sock, contextlib.suppress(OSError, ValueError):
                        self.serve_one(sock)
            finally:
                SOCKET.unlink(missing_ok=True)


# --- Commands ----------------------------------------------------------------------------

ETC = CONFIG_FILE.parent
READ_TOKEN, WRITE_TOKEN, TOTP_SECRET = (
    ETC / name for name in ("read.token", "write.token", "totp.secret")
)
DROP_IN = Path("/etc/systemd/system/cc-proxy.service.d/allowed-addresses.conf")
FRONT_USER, WRITER_USER = "cc-proxy", "cc-proxy-writer"


def systemctl(*args: str) -> bool:
    """Run systemctl and say whether it worked."""
    return subprocess.run(["systemctl", *args], check=False).returncode == 0


def allow_addresses(keys: KeyStore) -> None:
    """Let the kernel drop everyone else, then restart so that it applies."""
    lines = ["# Written by ccproxyctl. Changes are overwritten.", "[Service]"]
    lines += ["IPAddressDeny=any", "IPAddressAllow=localhost"]
    lines += [f"IPAddressAllow={address}" for address in sorted(keys.addresses())]
    DROP_IN.parent.mkdir(parents=True, exist_ok=True)
    DROP_IN.write_text("\n".join(lines) + "\n")
    systemctl("daemon-reload")
    if not systemctl("restart", "cc-proxy.service"):
        sys.exit("The proxy did not start. See: journalctl -u cc-proxy -n 30")


def make_pairing_code(config: Config, record: dict[str, Any]) -> str:
    """Pack a pairing for pasting."""
    payload = {"v": 1, "h": config.listen, "p": config.port, "i": record["id"], "k": record["key"]}
    packed = json.dumps(payload, separators=(",", ":")).encode()
    return "ccpair_" + base64.urlsafe_b64encode(packed).decode().rstrip("=")


def command_pair(args: argparse.Namespace) -> None:
    """Create a pairing code."""
    config, keys = Config.load(), KeyStore(FRONT_STATE)
    address = str(ipaddress.ip_address(args.ip))
    for folder in (FRONT_STATE, keys.clients, keys.pairings):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.chown(folder, FRONT_USER, FRONT_USER)
    for path in keys.pairings.glob("*.json"):
        path.unlink()
    record = keys.add(
        keys.pairings, args.name, address, expires=int(time.time() + PAIRING_LIFETIME)
    )
    path = keys.pairings / f"{record['id']}.json"
    shutil.chown(path, FRONT_USER, FRONT_USER)
    allow_addresses(keys)
    print(f"\nPairing code for {address}. It works once, within 10 minutes:\n")
    print(make_pairing_code(config, record))
    print("\nIn Home Assistant: Settings > Devices & services > Add integration > CoolerControl")


def command_clients(_: argparse.Namespace) -> None:
    """List the paired clients."""
    records = KeyStore(FRONT_STATE).client_list()
    for item in records:
        created = time.strftime("%Y-%m-%d %H:%M", time.localtime(item["created"]))
        print(f"{item['id']}  {item['ip']:<15}  {created}  {clean(item['name'])}")
    if not records:
        print("Nothing is paired.")


def command_revoke(args: argparse.Namespace) -> None:
    """Delete a key."""
    keys = KeyStore(FRONT_STATE)
    if not ID.fullmatch(args.id) or not keys.client_exists(args.id):
        sys.exit("No such client. List them with: ccproxyctl clients")
    (keys.clients / f"{args.id}.json").unlink()
    allow_addresses(keys)
    if systemctl("is-active", "--quiet", "cc-proxy-writer.service"):
        systemctl("restart", "cc-proxy-writer.service")
    print("Revoked. That Home Assistant is disconnected.")


def ask_token(config: Config, write: bool) -> str:
    """Ask for a token and check that it has the rights it should have, and no more."""
    import getpass

    kind = "a token WITH Write Access" if write else "a token WITHOUT Write Access"
    while True:
        token = getpass.getpass(f"Paste {kind} (not shown): ").strip()
        if not token.isascii() or not token.isprintable() or not token:
            print("That is not a token.")
            continue
        try:
            can_write = Daemon(config, token).can_write()
        except DaemonError as err:
            print(f"CoolerControl did not accept it: {err}")
            if err.status == 0:
                sys.exit(1)
            continue
        if can_write == write:
            return token
        print("That token can write, and this one must not." if can_write else "It is read-only.")


def save_secret(path: Path, value: str) -> None:
    """Store a secret for root only."""
    write_private(path, value + "\n")


def command_setup(args: argparse.Namespace) -> None:
    """Connect the proxy to CoolerControl."""
    config = Config.load()
    print("In CoolerControl, open Access Tokens and create a token for this proxy.")
    save_secret(READ_TOKEN, ask_token(config, write=False))
    systemctl("daemon-reload")
    systemctl("enable", "cc-proxy.service")
    args.name = "Home Assistant"
    command_pair(args)
    print("\nHome Assistant can only read. To allow changes: sudo ccproxyctl enable-changes")


def command_enable_changes(_: argparse.Namespace) -> None:
    """Set up the write token and the authenticator."""
    config = Config.load()
    token = ask_token(config, write=True)
    secret = secrets.token_bytes(20)
    text = base64.b32encode(secret).decode()
    host = quote(socket.gethostname())
    uri = f"otpauth://totp/CoolerControl:{host}?secret={text}&issuer=CoolerControl"
    print("\nAdd this to your authenticator app. It is not shown again.\n")
    if shutil.which("qrencode"):
        subprocess.run(["qrencode", "-t", "ANSIUTF8"], input=uri.encode(), check=False)
    else:
        print("(Install qrencode to get a QR code here.)")
    print(f"Key: {' '.join(text[i : i + 4] for i in range(0, len(text), 4))}")
    print("Type: time-based, 6 digits, 30 seconds\n")
    for _attempt in range(5):
        step = int(time.time() // 30)
        code = input("Enter the code it shows now: ").strip()
        if any(hmac.compare_digest(totp(secret, step + i), code) for i in (-1, 0, 1)):
            break
        print("That does not match. Check that both clocks are right.")
    else:
        sys.exit("Nothing was changed.")
    save_secret(WRITE_TOKEN, token)
    save_secret(TOTP_SECRET, text)
    systemctl("enable", "cc-proxy-writer.service")
    if not systemctl("restart", "cc-proxy-writer.service"):
        sys.exit("The writer did not start. See: journalctl -u cc-proxy-writer -n 30")
    print("\nChanges are on. Reload the integration in Home Assistant to see the controls.")


def command_disable_changes(_: argparse.Namespace) -> None:
    """Go back to read-only."""
    systemctl("disable", "--now", "cc-proxy-writer.service")
    WRITE_TOKEN.unlink(missing_ok=True)
    TOTP_SECRET.unlink(missing_ok=True)
    print("Changes are off. Delete the write token in CoolerControl, too.")


def command_check(_: argparse.Namespace) -> None:
    """Look for common security mistakes."""
    config = Config.load()
    problems = 0

    def is_active(unit: str) -> bool:
        return systemctl("is-active", "--quiet", unit)

    def report(good: bool, fine: str, bad: str) -> None:
        nonlocal problems
        problems += not good
        print(f"[ok]   {fine}" if good else f"[FIX]  {bad}")

    report(is_active("cc-proxy.service"), "The proxy is running", "cc-proxy.service is not running")
    if WRITE_TOKEN.exists():
        report(
            is_active("cc-proxy-writer.service"),
            "Changes are on, with an authenticator code",
            "cc-proxy-writer.service is not running",
        )
    try:
        with socket.create_connection((config.listen, config.daemon_port), timeout=2):
            exposed = True
    except OSError:
        exposed = False
    report(
        not exposed,
        "CoolerControl listens on localhost only",
        f"CoolerControl itself is reachable at {config.listen}:{config.daemon_port}. "
        "Remove ipv4_address and ipv6_address from /etc/coolercontrol/config.toml",
    )
    try:
        read_only = not Daemon(config, READ_TOKEN.read_text().strip()).can_write()
        report(read_only, "The network side has a read-only token", "read.token can write")
    except (OSError, DaemonError) as err:
        report(False, "", f"The read-only token does not work: {err}")
    paths = [path for path in (READ_TOKEN, WRITE_TOKEN, TOTP_SECRET) if path.exists()]
    private = all(not path.stat().st_mode & 0o077 and path.stat().st_uid == 0 for path in paths)
    report(private, "Only root can read the secrets", f"Files in {ETC} are open to other users")
    keys = KeyStore(FRONT_STATE)
    allowed = DROP_IN.read_text() if DROP_IN.exists() else ""
    report(
        all(f"IPAddressAllow={item['ip']}\n" in allowed for item in keys.client_list())
        and "IPAddressDeny=any" in allowed,
        "Only the addresses of paired Home Assistants are allowed",
        f"{DROP_IN} is missing or outdated",
    )
    # The kernel counts traffic with the same mechanism that filters it. No count, no filter.
    shown = subprocess.run(
        ["systemctl", "show", "cc-proxy.service", "--value", "-p", "IPIngressBytes"],
        check=False,
        capture_output=True,
        text=True,
    ).stdout.strip()
    report(
        shown.isdigit() and int(shown) < 2**64 - 1,
        "The kernel drops traffic from other addresses",
        "This system does not apply the kernel address filter. The proxy still refuses other "
        "addresses itself, but add a firewall rule for its port",
    )
    sys.exit(1 if problems else 0)


def command_wait_address(args: argparse.Namespace) -> None:
    """Wait until this computer has the configured address, so the service can bind it.

    A boot can hand the address out after the service starts. Binding it then fails, so systemd
    would restart us a few times until it appears. Waiting here keeps that out of the journal.
    """
    address = Config.load().listen
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    deadline = time.monotonic() + args.timeout
    while True:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            try:
                probe.bind((address, 0))
            except OSError:
                pass
            else:
                return
        if time.monotonic() >= deadline:
            sys.exit(f"This computer does not have the address {address} yet.")
        time.sleep(1)


def run_front(_: argparse.Namespace) -> None:
    """Run the network side."""
    for folder in ("clients", "pairings"):
        (FRONT_STATE / folder).mkdir(mode=0o700, parents=True, exist_ok=True)
    asyncio.run(Front(Config.load(), credential("read_token")).run())


def run_writer(_: argparse.Namespace) -> None:
    """Run the writer."""
    import pwd

    config = Config.load()
    login = Login(base64.b32decode(credential("totp")), config.max_session_hours, WRITER_STATE)
    front_uid = pwd.getpwnam(os.environ.get("CC_PROXY_FRONT_USER", FRONT_USER)).pw_uid
    Writer(login, Changes(config, Daemon(config, credential("write_token"))), front_uid).run()


def main() -> None:
    """Parse the command line."""
    parser = argparse.ArgumentParser(prog="ccproxyctl", description="CoolerControl proxy")
    parser.add_argument("--version", action="version", version=VERSION)
    commands = parser.add_subparsers(required=True)

    def add(name: str, function: Callable, text: str) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=text)
        command.set_defaults(run=function)
        return command

    add("setup", command_setup, "first setup").add_argument(
        "--ip", required=True, help="address of Home Assistant"
    )
    pair = add("pair", command_pair, "make a pairing code for a Home Assistant")
    pair.add_argument("--ip", required=True, help="address of Home Assistant")
    pair.add_argument("--name", default="Home Assistant")
    add("clients", command_clients, "list paired Home Assistants")
    add("revoke", command_revoke, "disconnect one for good").add_argument("id")
    add("enable-changes", command_enable_changes, "allow changes with an authenticator code")
    add("disable-changes", command_disable_changes, "go back to read-only")
    add("check", command_check, "look for security mistakes")
    wait = add("wait-for-address", command_wait_address, "wait for the configured address (systemd)")
    wait.add_argument("--timeout", type=float, default=60.0, help="seconds to wait")
    add("front", run_front, "run the network service (used by systemd)")
    add("writer", run_writer, "run the writer service (used by systemd)")
    args = parser.parse_args()
    if args.run not in (run_front, run_writer, command_wait_address) and os.geteuid() != 0:
        sys.exit("Run this with sudo.")
    try:
        args.run(args)
    except (KeyError, ValueError, OSError, binascii.Error) as err:
        sys.exit(f"{type(err).__name__}: {err}")


if __name__ == "__main__":
    main()
