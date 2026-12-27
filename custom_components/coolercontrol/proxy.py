"""Client for the CoolerControl proxy (see the proxy folder of the repository).

One TLS 1.3 connection stays open. The shared key both encrypts it and proves who is at
each end, so there are no certificates. Messages are lines of JSON.
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
import json
import ssl
import time
from typing import Any

from .api import CoolerControlAuthError, CoolerControlConnectionError, CoolerControlError

CONNECT_TIMEOUT = 10
REQUEST_TIMEOUT = 30
MAX_MESSAGE = 8 * 1024 * 1024
MAX_WAITING_EVENTS = 1000


class ProxyRefusedError(CoolerControlError):
    """The proxy understood a request and said no."""

    def __init__(self, code: str, message: str) -> None:
        """Keep the reason code."""
        super().__init__(message)
        self.code = code


class ProxyKeyError(CoolerControlAuthError):
    """The proxy hung up before the connection was secure."""


@dataclass(frozen=True)
class PairingCode:
    """The content of a pairing code."""

    host: str
    port: int
    identity: str
    key: str

    @classmethod
    def parse(cls, text: str) -> PairingCode:
        """Read a code. Raises ValueError when it is not one."""
        packed = "".join(text.split())
        if not packed.startswith("ccpair_"):
            raise ValueError("not a pairing code")
        packed = packed.removeprefix("ccpair_")
        try:
            data = json.loads(base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4)))
            code = cls(str(data["h"]), int(data["p"]), str(data["i"]), str(data["k"]))
            if data["v"] != 1 or len(bytes.fromhex(code.key)) != 32:
                raise ValueError("unsupported pairing code")
        except (KeyError, TypeError) as err:
            raise ValueError("damaged pairing code") from err
        return code


async def _open(
    host: str, port: int, identity: str, key: str
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.check_hostname = False
    # Certificates stay required while no authority is trusted. A server that shows one
    # instead of proving that it has the key is therefore always refused.
    context.verify_mode = ssl.CERT_REQUIRED
    secret = bytes.fromhex(key)
    context.set_psk_client_callback(lambda hint: (identity, secret))
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            return await asyncio.open_connection(host, port, ssl=context, limit=MAX_MESSAGE)
    except (ssl.SSLError, ConnectionResetError) as err:
        # Something is listening, but it hangs up on this key or this address. The proxy
        # does not say which. A computer that is off gives other errors.
        raise ProxyKeyError("the proxy does not accept this key from this address") from err
    except (OSError, TimeoutError) as err:
        raise CoolerControlConnectionError(str(err) or type(err).__name__) from err


async def redeem(code: PairingCode) -> tuple[str, str]:
    """Swap a pairing code for a client ID and a permanent key. Works once."""
    reader, writer = await _open(code.host, code.port, f"pair:{code.identity}", code.key)
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            writer.write(b'{"op":"pair"}\n')
            await writer.drain()
            answer = json.loads(await reader.readline())
        return str(answer["client"]), str(answer["key"])
    except (OSError, TimeoutError, ValueError, KeyError, TypeError) as err:
        raise CoolerControlConnectionError("pairing was interrupted") from err
    finally:
        writer.transport.abort()


class ProxyClient:
    """Talk to one proxy with a permanent key."""

    def __init__(self, host: str, port: int, client_id: str, key: str) -> None:
        """Prepare. The first request connects."""
        self._address = (host, port, f"client:{client_id}", key)
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._connecting = asyncio.Lock()
        self._answers: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._number = 0
        self._beat: int | None = None
        self._events: deque[tuple[str, Any]] = deque()
        self._event_waiting = asyncio.Event()
        self._last_message = 0.0
        self._seen_alerts: deque[str] = deque(maxlen=200)

    # Connection

    async def _connect(self) -> None:
        async with self._connecting:
            if self._writer is not None:
                return
            reader, writer = await _open(*self._address)
            self._events.clear()
            self._beat = None
            self._last_message = time.monotonic()
            self._writer = writer
            self._reader_task = asyncio.create_task(
                self._run_reader(reader, writer), name="coolercontrol proxy reader"
            )

    async def _run_reader(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                self._last_message = time.monotonic()
                self._handle(json.loads(line))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        finally:
            writer.transport.abort()
            if self._writer is writer:
                self._writer = None
                for future in self._answers.values():
                    if not future.done():
                        future.set_exception(
                            CoolerControlConnectionError("the connection to the proxy was lost")
                        )
                self._answers.clear()
                self._event_waiting.set()

    def _handle(self, message: dict[str, Any]) -> None:
        kind = message["t"]
        if kind == "beat":
            self._beat = message["n"]
            self._send({"op": "pong"})
        elif kind == "answer":
            future = self._answers.pop(message["id"], None)
            if future is not None and not future.done():
                future.set_result(message)
        elif kind == "event":
            name, data = message["name"], message.get("data")
            if name == "alert":
                self._send({"op": "ack", "alerts": [message["n"]]})
                if message["n"] in self._seen_alerts:
                    return
                self._seen_alerts.append(message["n"])
                data = {
                    **message["alert"],
                    "missed": bool(message.get("missed")),
                    "received": message["time"],
                }
            if len(self._events) < MAX_WAITING_EVENTS:
                self._events.append((name, data))
            self._event_waiting.set()

    def _send(self, message: dict[str, Any]) -> None:
        if self._writer is None:
            raise CoolerControlConnectionError("not connected to the proxy")
        self._writer.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")

    async def close(self) -> None:
        """Disconnect."""
        if (writer := self._writer) is not None:
            writer.transport.abort()
        if (task := self._reader_task) is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _ask(self, operation: str, **fields: Any) -> Any:
        await self._connect()
        self._number += 1
        number = self._number
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._answers[number] = future
        try:
            self._send({"op": operation, "id": number, **fields})
            async with asyncio.timeout(REQUEST_TIMEOUT):
                answer = await future
        except TimeoutError as err:
            raise CoolerControlConnectionError("the proxy did not answer in time") from err
        finally:
            self._answers.pop(number, None)
        if "error" not in answer:
            return answer["ok"]
        if answer["error"] == "daemon" and operation not in ("write", "unlock", "lock"):
            raise CoolerControlConnectionError(answer["message"])
        raise ProxyRefusedError(answer["error"], answer["message"])

    # Reading. The same calls as the direct client.

    async def definitions(self) -> dict[str, Any]:
        """Return everything that is not a live value."""
        return await self._ask("definitions")

    async def status(self) -> list[dict[str, Any]]:
        """Return the waiting reading. The proxy deletes it."""
        return (await self._ask("status"))["devices"]

    async def device_health(self) -> dict[str, Any]:
        """Return which devices and sensors are failing."""
        return await self._ask("device_health")

    async def events(
        self, streams: Iterable[str], silence: float
    ) -> AsyncIterator[tuple[str, Any]]:
        """Yield (event name, payload) until the connection ends or goes silent."""
        await self._ask("stream")
        while True:
            while self._events:
                name, data = self._events.popleft()
                if name == "daemon_down":
                    await self.close()
                    raise CoolerControlConnectionError(str(data))
                yield name, data
            if self._writer is None:
                raise CoolerControlConnectionError("the connection to the proxy was lost")
            self._event_waiting.clear()
            try:
                async with asyncio.timeout(silence):
                    await self._event_waiting.wait()
            except TimeoutError:
                await self.close()
                raise CoolerControlConnectionError("the proxy went silent") from None

    # Changing

    async def unlock(self, user: str, code: str, hours: int) -> tuple[str, int]:
        """Log a person in. Returns the session and its length in seconds."""
        answer = await self._ask("unlock", user=user, code=code, hours=hours)
        return answer["session"], int(answer["seconds"])

    async def lock(self) -> None:
        """End every login from this Home Assistant."""
        await self._ask("lock")

    async def write(self, user: str, session: str, action: str, args: dict[str, Any]) -> None:
        """Make one change, now or not at all.

        The heartbeat number lets the proxy refuse a change that was stuck on the way.
        """
        await self._connect()
        if self._beat is None:
            raise ProxyRefusedError("late", "The connection is still starting. Try again.")
        await self._ask(
            "write", user=user, session=session, action=action, args=args, beat=self._beat
        )
