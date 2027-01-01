# SPDX-License-Identifier: GPL-2.0-or-later
"""Faxes between the fax modem and the chat. The modem has one line, so one fax at a time."""
import asyncio
import logging
import tempfile
import time

import aiohttp

from .chat import Chat
from .config import Config
from .fax_image import FaxImageError, decode_page, encode_page
from .fax_modem import FaxError, FaxModem, ModemError, ReceivedFax
from .numbers import printable

log = logging.getLogger("fax")

MAX_QUEUE = 10
MAX_PAGES = 10
MAX_FILE = 25 * 1024 * 1024
FILES_PER_MESSAGE = 10


class FaxService:
    def __init__(self, cfg: Config, chat: Chat) -> None:
        self._cfg = cfg
        self._chat = chat
        self._jobs: asyncio.Queue[tuple[str, list[dict]]] = asyncio.Queue(MAX_QUEUE)

    def _post(self, text: str, files: list[tuple[str, bytes]] | None = None) -> None:
        self._chat.post(text, files or [], self._cfg.fax_channel_id)

    def send(self, number: str, attachments: list[dict]) -> None:
        if len(attachments) > MAX_PAGES:
            self._post(f"A fax can have at most {MAX_PAGES} pages.")
            return
        try:
            self._jobs.put_nowait((number, attachments))
        except asyncio.QueueFull:
            self._post("Too many faxes are waiting. Try again later.")
            return
        pages = f"{len(attachments)} page{'s' if len(attachments) > 1 else ''}"
        self._post(f"Sending fax to: {printable(number)} ({pages})")

    async def run(self) -> None:
        """Keeps the modem running for as long as the bridge runs."""
        backoff = 5
        while True:
            started = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="fax-") as home:
                modem = self._make_modem(home)
                try:
                    await modem.start()
                    log.info("Fax modem started")
                    await self._serve(modem)
                except ModemError as exc:
                    log.error("Fax modem: %s", exc)
                finally:
                    await modem.stop()
            backoff = 5 if time.monotonic() - started > 120 else min(backoff * 2, 300)
            await asyncio.sleep(backoff)

    def _make_modem(self, home: str) -> FaxModem:
        cfg = self._cfg
        # The fax line always uses UDP or TCP, so a TLS port for the voice line does not apply.
        port = 5060 if cfg.sip_transport == "tls" else cfg.sip_server_port
        return FaxModem(
            program=cfg.fax_modem, server=f"{cfg.sip_server}:{port}", user=cfg.fax_sip_user,
            password=cfg.fax_sip_password, sip_port=cfg.fax_sip_port,
            allowed_peers=cfg.sip_allowed_peers, t38=cfg.fax_t38, local_id=cfg.fax_id, home=home,
        )

    async def _serve(self, modem: FaxModem) -> None:
        line = asyncio.create_task(modem.line())
        job = asyncio.create_task(self._jobs.get())
        try:
            while True:
                await asyncio.wait({line, job}, return_when=asyncio.FIRST_COMPLETED)
                if line.done():  # a call that comes in goes first
                    if line.result() == "RING":
                        fax = await modem.receive()
                        if fax:
                            await self._deliver(fax)
                    line = asyncio.create_task(modem.line())
                elif job.done():
                    line.cancel()
                    number, attachments = job.result()
                    job = asyncio.create_task(self._jobs.get())
                    await self._transmit(modem, number, attachments)
                    line = asyncio.create_task(modem.line())
        finally:
            line.cancel()
            if job.done() and not job.cancelled():
                self._jobs.put_nowait(job.result())  # not lost when the modem restarts
            job.cancel()

    async def _deliver(self, fax: ReceivedFax) -> None:
        images, unreadable = [], 0
        for number, (data, fine) in enumerate(fax.pages, 1):
            try:
                image = await asyncio.to_thread(decode_page, data, fine)
                images.append((f"fax-page-{number}.png", image))
            except FaxImageError as exc:
                log.warning("Page %d from %s: %s", number, fax.caller, exc)
                unreadable += 1
        text = f"Fax from: {printable(fax.caller)}"
        if not fax.complete:
            text += " (the call was cut off, so pages may be missing)"
        if unreadable:
            text += f" ({unreadable} unreadable page{'s' if unreadable > 1 else ''})"
        log.info("Received a fax from %s with %d pages", fax.caller, len(fax.pages))
        for start in range(0, max(len(images), 1), FILES_PER_MESSAGE):
            self._post(text if start == 0 else f"Fax from: {printable(fax.caller)} (continued)",
                       images[start:start + FILES_PER_MESSAGE])

    async def _transmit(self, modem: FaxModem, number: str, attachments: list[dict]) -> None:
        shown = printable(number)
        try:
            pages = await self._fetch(attachments)
            await modem.send(number, pages)
        except (FaxError, FaxImageError) as exc:
            log.warning("Fax to %s failed: %s", number, exc)
            self._post(f"Fax to {shown} failed: {exc}.")
        except ModemError:
            self._post(f"Fax to {shown} failed: the fax modem stopped.")
            raise
        else:
            log.info("Sent a fax to %s with %d pages", number, len(pages))
            self._post(f"Fax to {shown} was delivered.")

    async def _fetch(self, attachments: list[dict]) -> list[bytes]:
        """Downloads the attachments and turns them into fax pages."""
        pages = []
        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(trust_env=True, timeout=timeout) as http:
            for attachment in attachments:
                try:
                    async with http.get(attachment["url"]) as resp:
                        resp.raise_for_status()
                        data = bytearray()
                        async for chunk in resp.content.iter_chunked(65536):
                            data += chunk
                            if len(data) > MAX_FILE:
                                raise FaxError("an attachment is too large")
                except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, TypeError, ValueError) as exc:
                    log.warning("Could not download an attachment: %r", exc)
                    raise FaxError("an attachment could not be downloaded") from exc
                pages.append(await asyncio.to_thread(encode_page, bytes(data)))
        return pages
