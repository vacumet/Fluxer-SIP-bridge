# SPDX-License-Identifier: GPL-2.0-or-later
"""Faxes between the fax modem and the chat. The modem has one line, so one fax at a time."""
import asyncio
import logging
import tempfile
import time
from dataclasses import dataclass
from typing import Coroutine

import aiohttp

from .calls import Call, CallLog
from .chat import Chat
from .config import Config
from .fax_image import FaxImageError, decode_page, encode_page
from .fax_modem import FaxError, FaxModem, ModemError, ModemStuck, ReceivedFax
from .numbers import printable

log = logging.getLogger("fax")

MAX_QUEUE = 10
MAX_PAGES = 10
MAX_FILE = 25 * 1024 * 1024
FILES_PER_MESSAGE = 10


@dataclass
class Job:
    call: Call
    attachments: list[dict]


class FaxService:
    def __init__(self, cfg: Config, chat: Chat, calls: CallLog) -> None:
        self._cfg = cfg
        self._chat = chat
        self._log = calls
        self._queue: list[Job] = []
        self._wake = asyncio.Event()
        self._active: tuple[Call, asyncio.Task] | None = None

    def _post(self, text: str, files: list[tuple[str, bytes]] | None = None) -> None:
        self._chat.post(text, files or [], self._cfg.fax_channel_id)

    def send(self, number: str, attachments: list[dict]) -> None:
        if len(attachments) > MAX_PAGES:
            self._post(f"A fax can have at most {MAX_PAGES} pages.")
            return
        if len(self._queue) >= MAX_QUEUE:
            self._post("Too many faxes are waiting. Try again later.")
            return
        call = self._log.start("fax", number, True, lambda: self._hang_up(call), state="waiting")
        self._queue.append(Job(call, attachments))
        self._wake.set()
        pages = f"{len(attachments)} page{'s' if len(attachments) > 1 else ''}"
        self._post(f"Sending fax to: {printable(number)} ({pages})")

    async def run(self) -> None:
        """Keeps the modem running for as long as the bridge runs."""
        backoff = 5
        while True:
            started = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="fax-") as home:
                modem = self._make_modem(home)
                stuck = False
                try:
                    await modem.start()
                    log.info("Fax modem started")
                    await self._serve(modem)
                except ModemStuck as exc:
                    log.warning("Fax modem: %s", exc)
                    stuck = True
                except ModemError as exc:
                    log.error("Fax modem: %s", exc)
                finally:
                    await modem.stop()
            if stuck:
                continue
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

    def _hang_up(self, call: Call) -> None:
        call.result = "hung up by command"
        if self._active and self._active[0] is call:
            self._active[1].cancel()
            return
        self._queue = [job for job in self._queue if job.call is not call]
        self._log.end(call)

    async def _run_call(self, call: Call, work: Coroutine) -> bool:
        """Runs one fax in a task of its own, so that a command can cancel it.

        Returns False if a command did. Other errors pass through.
        """
        task = asyncio.create_task(work)
        self._active = (call, task)
        try:
            await asyncio.wait({task})
        finally:
            self._active = None
            if not task.done():  # the bridge is shutting down
                task.cancel()
                await asyncio.wait({task}, timeout=3)
                if task.done() and not task.cancelled():
                    task.exception()  # does not matter any more
        if task.cancelled():
            return False
        task.result()
        return True

    async def _serve(self, modem: FaxModem) -> None:
        while True:
            line = asyncio.create_task(modem.line())
            wake = asyncio.create_task(self._wake.wait())
            try:
                await asyncio.wait({line, wake}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                line.cancel()
                wake.cancel()
            if line.done() and not line.cancelled():  # a call that comes in goes first
                if line.result() == "RING":
                    await self._receive(modem)
            elif self._queue:
                await self._transmit(modem, self._queue.pop(0))
            else:
                self._wake.clear()

    async def _receive(self, modem: FaxModem) -> None:
        fax = ReceivedFax(await modem.read_caller())
        call = self._log.start("fax", fax.caller, False, lambda: self._hang_up(call))
        try:
            await self._run_call(call, modem.receive(fax, call.answer))
        except ModemError:
            call.result = call.result or "the fax modem stopped"
            raise
        finally:
            # The pages so far are confirmed to the sender, so they are posted in any case.
            pages = f"{len(fax.pages)} page{'' if len(fax.pages) == 1 else 's'}"
            self._log.end(call, pages if fax.complete else f"cut off after {pages}")
            if fax.pages:
                await self._deliver(fax)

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

    async def _transmit(self, modem: FaxModem, job: Job) -> None:
        call, shown = job.call, printable(job.call.number)
        call.state = "dialing"

        async def work() -> None:
            pages = await self._fetch(job.attachments)
            await modem.send(call.number, pages, call.answer)

        count = len(job.attachments)
        pages = f"{count} page{'' if count == 1 else 's'}"
        try:
            if await self._run_call(call, work()):
                log.info("Sent a fax to %s with %s", call.number, pages)
                self._log.end(call, f"delivered, {pages}")
                self._post(f"Fax to {shown} was delivered.")
        except (FaxError, FaxImageError) as exc:
            log.warning("Fax to %s failed: %s", call.number, exc)
            self._log.end(call, str(exc))
            self._post(f"Fax to {shown} failed: {exc}.")
        except ModemError:
            if not call.result:  # not hung up by a command
                self._post(f"Fax to {shown} failed: the fax modem stopped.")
            self._log.end(call, "the fax modem stopped")
            raise
        finally:
            self._log.end(call, "the bridge stopped")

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
