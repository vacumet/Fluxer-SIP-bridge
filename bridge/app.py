# SPDX-License-Identifier: GPL-2.0-or-later
"""Ties the SIP calls to the voice channel."""
import asyncio
import hmac
import logging
from dataclasses import dataclass, field

from .config import Config
from .sip import SipClient
from .voice import VoiceError, VoiceSession

log = logging.getLogger("bridge")

PIN_TIMEOUT = 20
PIN_ATTEMPTS = 3


@dataclass
class CallState:
    caller: str
    digits: asyncio.Queue = field(default_factory=asyncio.Queue)
    task: asyncio.Task | None = None


class Bridge:
    def __init__(self, cfg: Config, sip: SipClient, voice: VoiceSession) -> None:
        self._cfg = cfg
        self._sip = sip
        self._voice = voice
        self._calls: dict[int, CallState] = {}
        self._leaving: asyncio.Task | None = None
        sip.on_call = self._on_call
        sip.on_dtmf = self._on_dtmf
        sip.on_ended = self._on_ended

    def voice_lost(self, reason: str) -> None:
        log.warning("Hanging up all calls: %s", reason)
        for key in self._calls:
            self._sip.hangup(key)

    def _on_call(self, key: int, caller: str) -> None:
        allowed = self._cfg.allowed_callers
        if allowed and caller not in allowed:
            log.warning("Rejecting call from %s, which is not in ALLOWED_CALLERS", caller)
            self._sip.hangup(key, 403)
            return
        if len(self._calls) >= self._cfg.max_calls:
            log.warning("Rejecting call from %s: MAX_CALLS reached", caller)
            self._sip.hangup(key, 486)
            return
        log.info("Call %s from %s", key, caller)
        state = CallState(caller)
        self._calls[key] = state
        state.task = asyncio.create_task(self._handle(key, state))

    def _on_dtmf(self, key: int, digit: str) -> None:
        if key in self._calls:
            self._calls[key].digits.put_nowait(digit)

    def _on_ended(self, key: int) -> None:
        state = self._calls.pop(key, None)
        if state and state.task:
            state.task.cancel()
        if not self._calls and not self._leaving:
            self._leaving = asyncio.create_task(self._leave_when_idle())

    async def _leave_when_idle(self) -> None:
        try:
            await asyncio.sleep(self._cfg.leave_delay)
            if not self._calls and self._voice.connected:
                await self._voice.leave()
                log.info("No calls left, the bot has left the channel")
        finally:
            self._leaving = None
        # Someone may have called in while the bot was leaving.
        if self._calls and not self._voice.connected:
            try:
                await self._voice.join()
            except VoiceError as exc:
                self.voice_lost(str(exc))

    async def _handle(self, key: int, state: CallState) -> None:
        answered = False
        if self._cfg.pin:
            self._sip.answer(key)
            answered = True
            if not await self._check_pin(key, state):
                log.warning("Call %s from %s: wrong or no PIN", key, state.caller)
                await self._reject(key)
                return
        else:
            self._sip.ringing(key)
        try:
            # Shielded so that a caller who hangs up does not cancel the join for the next one.
            await asyncio.shield(asyncio.ensure_future(self._voice.join()))
        except VoiceError as exc:
            log.error("Could not join the voice channel: %s", exc)
            if answered:
                await self._reject(key)
            else:
                self._sip.hangup(key, 503)
            return
        if not answered:
            self._sip.answer(key)
        self._sip.bridge(key)
        log.info("Call %s is connected to the voice channel", key)

    async def _check_pin(self, key: int, state: CallState) -> bool:
        await asyncio.sleep(0.5)  # let the audio start before the tone
        for _ in range(PIN_ATTEMPTS):
            self._sip.tone(key, 800, 300)
            entered = ""
            try:
                async with asyncio.timeout(PIN_TIMEOUT):
                    while len(entered) < len(self._cfg.pin):
                        digit = await state.digits.get()
                        if digit == "#":
                            break
                        entered += digit
            except TimeoutError:
                return False
            if hmac.compare_digest(entered.encode(), self._cfg.pin.encode()):
                return True
            self._sip.tone(key, 400, 200, 100, 3)
            await asyncio.sleep(1.5)
            while not state.digits.empty():  # e.g. a trailing #
                state.digits.get_nowait()
        return False

    async def _reject(self, key: int) -> None:
        self._sip.tone(key, 400, 300, 200, 3)
        await asyncio.sleep(1.8)
        self._sip.hangup(key)
