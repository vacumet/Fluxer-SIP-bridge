# SPDX-License-Identifier: GPL-2.0-or-later
"""Writes messages in the text chat of the voice channel."""
import asyncio
import logging
import uuid

import aiohttp

from .gateway import FatalGatewayError, discover_endpoints

log = logging.getLogger("chat")

ATTEMPTS = 4


class Chat:
    def __init__(self, token: str, channel_id: str, *, instance_url: str = "", api_url: str = "") -> None:
        self._token = token
        self._channel = channel_id
        self._instance_url = instance_url
        self._api_url = api_url
        self._http: aiohttp.ClientSession | None = None
        self._last: asyncio.Task | None = None

    def post(self, text: str) -> None:
        """Queues a message. Calls never wait for the chat, and errors are only logged."""
        self._last = asyncio.create_task(self._post_after(self._last, text))

    async def _post_after(self, previous: asyncio.Task | None, text: str) -> None:
        if previous:
            await asyncio.wait({previous})  # keeps the messages in order
        try:
            await self._send(text)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, FatalGatewayError) as exc:
            log.warning("Could not write in the chat: %s", exc or type(exc).__name__)

    async def _send(self, text: str) -> None:
        if not self._api_url:
            if not self._instance_url:
                raise ValueError("FLUXER_URL or FLUXER_API_URL is needed")
            endpoints = await discover_endpoints(self._instance_url)
            self._api_url = (endpoints.get("api_public") or endpoints["api"]).rstrip("/")
        if not self._http:
            self._http = aiohttp.ClientSession(
                trust_env=True, timeout=aiohttp.ClientTimeout(total=10),
                headers={"Authorization": f"Bot {self._token}"},
            )
        url = f"{self._api_url}/v1/channels/{self._channel}/messages"
        # The nonce stops a retry from showing the message twice.
        body = {"content": text, "nonce": uuid.uuid4().hex, "allowed_mentions": {"parse": []}}
        for attempt in range(1, ATTEMPTS + 1):
            delay = float(attempt)
            try:
                async with self._http.post(url, json=body) as resp:
                    if resp.status < 300:
                        return
                    error = f"{resp.status} {(await resp.text())[:200]}"
                    if resp.status == 429:
                        delay = min(float(resp.headers.get("Retry-After", 1)), 30)
                    elif resp.status < 500:
                        raise ValueError(error)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                error = str(exc) or type(exc).__name__
            if attempt < ATTEMPTS:
                await asyncio.sleep(delay)
        raise ValueError(error)

    async def close(self) -> None:
        if self._last:
            await asyncio.wait({self._last}, timeout=3)
            self._last.cancel()
        if self._http:
            await self._http.close()
