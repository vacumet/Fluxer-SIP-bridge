# SPDX-License-Identifier: GPL-2.0-or-later
"""Client for the Fluxer gateway: identify, heartbeat, resume and voice commands."""
import asyncio
import json
import logging
import random
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

log = logging.getLogger("gateway")

FATAL_CLOSE = {
    4004: "Fluxer does not accept the bot token",
    4010: "invalid shard",
    4011: "the bot is in too many communities",
    4012: "the instance does not support gateway version 1",
}
IGNORED_EVENTS = [
    "TYPING_START", "PRESENCE_UPDATE", "MESSAGE_UPDATE", "MESSAGE_DELETE",
    "MESSAGE_REACTION_ADD", "MESSAGE_REACTION_REMOVE",
]


class FatalGatewayError(Exception):
    pass


async def discover_endpoints(instance_url: str) -> dict[str, str]:
    """Looks up the public service URLs of a Fluxer instance."""
    url = f"{instance_url}/.well-known/fluxer"
    async with aiohttp.ClientSession(trust_env=True) as http:
        async with http.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            resp.raise_for_status()
            doc = await resp.json(content_type=None)
    try:
        doc["endpoints"]["gateway"]
    except (KeyError, TypeError):
        raise FatalGatewayError(f"{url} has no endpoints.gateway") from None
    return doc["endpoints"]


def _with_params(url: str) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query)) | {"v": "1", "encoding": "json"}
    return urlunsplit(parts._replace(query=urlencode(query), path=parts.path or "/"))


class Gateway:
    def __init__(self, token: str, *, instance_url: str = "", gateway_url: str = "") -> None:
        self._token = token
        self._instance_url = instance_url
        self._url = gateway_url
        self._ws: Any = None
        self._session_id: str | None = None
        self._seq: int | None = None
        self._acked = True
        self._ready = asyncio.Event()
        self.user_id: str | None = None
        self.on_event: Callable[[str, dict], None] = lambda name, data: None
        self.on_message: Callable[[dict], None] = lambda data: None
        self.on_error: Callable[[dict], None] = lambda data: None
        self.on_new_session: Callable[[], None] = lambda: None

    async def run(self) -> None:
        backoff = 1.0
        while True:
            try:
                if not self._url:
                    self._url = (await discover_endpoints(self._instance_url))["gateway"]
                    log.info("Gateway: %s", self._url)
                await self._connection()
            except ConnectionClosed as exc:
                code = exc.rcvd.code if exc.rcvd else None
                if code in FATAL_CLOSE:
                    raise FatalGatewayError(FATAL_CLOSE[code]) from exc
                log.warning("The gateway closed the connection (%s)", exc)
            except (OSError, asyncio.TimeoutError, aiohttp.ClientError, ValueError) as exc:
                log.warning("Cannot reach the gateway: %s", exc or type(exc).__name__)
            except Exception as exc:  # e.g. a failed handshake
                if isinstance(exc, FatalGatewayError):
                    raise
                log.warning("Gateway error: %r", exc)
            if self._ready.is_set():
                backoff = 1.0
            self._ready.clear()
            await asyncio.sleep(backoff + random.random())
            backoff = min(backoff * 2, 30)

    async def _connection(self) -> None:
        async with connect(_with_params(self._url), max_size=None, ping_interval=None) as ws:
            self._ws = ws
            heartbeat: asyncio.Task | None = None
            try:
                hello = json.loads(await asyncio.wait_for(ws.recv(), 20))
                self._acked = True
                heartbeat = asyncio.create_task(
                    self._heartbeat(ws, hello["d"]["heartbeat_interval"] / 1000)
                )
                if self._session_id:
                    await self._send(6, {
                        "token": self._token, "session_id": self._session_id, "seq": self._seq or 0,
                    })
                else:
                    await self._identify()
                async for raw in ws:
                    if await self._handle(json.loads(raw)):
                        await ws.close(4000)
                        return
                await ws.wait_closed()
                if ws.close_code in FATAL_CLOSE:
                    raise FatalGatewayError(FATAL_CLOSE[ws.close_code])
            finally:
                self._ws = None
                if heartbeat:
                    heartbeat.cancel()

    async def _identify(self) -> None:
        self._session_id = self._seq = None
        await self._send(2, {
            "token": self._token,
            "properties": {
                "os": "Linux",
                "browser": "fluxer-sip-bridge",
                "device": "fluxer-sip-bridge",
                # Without this, a bot is let into an encrypted channel but gets no key.
                "e2ee_capable": True,
            },
            "ignored_events": IGNORED_EVENTS,
        })

    async def _handle(self, msg: dict) -> bool:
        """Returns True when the connection should be made again."""
        op, data = msg.get("op"), msg.get("d")
        if op == 0:
            if isinstance(msg.get("s"), int):
                self._seq = msg["s"]
            name = msg.get("t")
            if name == "READY":
                self._session_id = data["session_id"]
                self.user_id = str(data["user"]["id"])
                self._ready.set()
                log.info("Logged in to Fluxer as %s", data["user"].get("username", self.user_id))
                self.on_new_session()
            elif name == "RESUMED":
                self._ready.set()
                log.info("Gateway session resumed")
            elif name == "MESSAGE_CREATE":
                self.on_message(data)
            elif isinstance(data, dict):
                self.on_event(name, data)
        elif op == 1:
            await self._send(1, self._seq)
        elif op == 7:
            return True
        elif op == 9:
            self._ready.clear()
            await asyncio.sleep(1 + random.random())
            await self._identify()
        elif op == 11:
            self._acked = True
        elif op == 12:
            self.on_error(data or {})
        return False

    async def _heartbeat(self, ws: Any, interval: float) -> None:
        await asyncio.sleep(interval * random.random())
        while True:
            if not self._acked:
                log.warning("The gateway does not answer heartbeats, reconnecting")
                await ws.close(4000)
                return
            self._acked = False
            try:
                await self._send(1, self._seq)
            except ConnectionClosed:
                return
            await asyncio.sleep(interval)

    async def close(self) -> None:
        if self._ws:
            await self._ws.close(1000)

    async def _send(self, op: int, data: Any) -> None:
        if self._ws is None:
            raise ConnectionError("no gateway connection")
        await self._ws.send(json.dumps({"op": op, "d": data}))

    async def voice_state(
        self, guild_id: str, channel_id: str | None, connection_id: str | None = None
    ) -> None:
        await asyncio.wait_for(self._ready.wait(), 10)
        data: dict[str, Any] = {
            "guild_id": guild_id, "channel_id": channel_id,
            "self_mute": False, "self_deaf": False, "self_video": False, "self_stream": False,
        }
        if connection_id:
            data["connection_id"] = connection_id
        await self._send(4, data)
