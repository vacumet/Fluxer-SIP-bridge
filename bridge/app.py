# SPDX-License-Identifier: GPL-2.0-or-later
"""Ties the SIP calls to the voice channel."""
import asyncio
import hmac
import logging
from dataclasses import dataclass, field
from typing import Callable

from .chat import Chat
from .config import Config
from .fax import FaxService
from .numbers import parse_number, printable
from .sip import SipClient
from .voice import VoiceError, VoiceSession

log = logging.getLogger("bridge")

PIN_TIMEOUT = 20
PIN_ATTEMPTS = 3


@dataclass
class CallState:
    number: str
    outgoing: bool = False
    dialed: bool = False
    answered: asyncio.Event = field(default_factory=asyncio.Event)
    digits: asyncio.Queue = field(default_factory=asyncio.Queue)
    task: asyncio.Task | None = None


class Bridge:
    def __init__(
        self, cfg: Config, sip: SipClient, voice: VoiceSession, chat: Chat,
        fax: FaxService | None = None,
    ) -> None:
        self._cfg = cfg
        self._sip = sip
        self._voice = voice
        self._chat = chat
        self._fax = fax
        self._calls: dict[int, CallState] = {}
        self._leaving: asyncio.Task | None = None
        sip.on_call = self._on_call
        sip.on_dtmf = self._on_dtmf
        sip.on_answered = self._on_answered
        sip.on_ended = self._on_ended

    def voice_lost(self, reason: str) -> None:
        log.warning("Hanging up all calls: %s", reason)
        for key in list(self._calls):
            self._hangup(key)

    # Commands in the text chat of the voice channel

    def on_message(self, message: dict) -> None:
        author = message.get("author") or {}
        text = message.get("content") or ""
        prefix = self._cfg.command_prefix
        channel = str(message.get("channel_id"))
        if (
            channel not in (self._cfg.channel_id, self._cfg.fax_channel_id)
            or author.get("bot")
            or message.get("webhook_id")
            or not text.startswith(prefix)
        ):
            return
        command, _, argument = text[len(prefix):].strip().partition(" ")
        actions: dict[str, Callable[[str], None]] = {}
        if channel == self._cfg.channel_id:
            actions = {"call": self._command_call, "hangup": self._command_hangup}
        if self._fax is not None and channel == self._cfg.fax_channel_id:
            actions["fax"] = lambda text: self._command_fax(text, message)
        action = actions.get(command.lower())
        if not action:
            return
        roles = (message.get("member") or {}).get("roles") or []
        if self._cfg.dial_roles and not set(self._cfg.dial_roles) & {str(r) for r in roles}:
            log.warning("User %s may not use %s%s", author.get("id"), prefix, command)
            self._chat.post("You do not have a role that may make calls.", channel=channel)
            return
        log.info("User %s: %s%s %r", author.get("id"), prefix, command, argument[:64])
        action(argument.strip())

    def _command_call(self, argument: str) -> None:
        number = parse_number(argument)
        if not number:
            self._chat.post(f"Usage: `{self._cfg.command_prefix}call <number>`")
            return
        if len(self._calls) >= self._cfg.max_calls:
            self._chat.post("All lines are busy.")
            return
        key = self._sip.new_key()
        state = self._calls[key] = CallState(number, outgoing=True)
        state.task = asyncio.create_task(self._dial(key, state))

    def _command_hangup(self, argument: str) -> None:
        number = parse_number(argument) if argument else None
        keys = [k for k, s in self._calls.items() if not argument or s.number == number]
        if not keys:
            self._chat.post("There is no such call." if argument else "There are no calls.")
        for key in keys:
            self._hangup(key)

    def _command_fax(self, argument: str, message: dict) -> None:
        assert self._fax is not None
        number, attachments = parse_number(argument), message.get("attachments") or []
        if number and attachments:
            self._fax.send(number, attachments)
        else:
            self._chat.post(
                f"Usage: `{self._cfg.command_prefix}fax <number>` with the pages attached as images",
                channel=self._cfg.fax_channel_id,
            )

    async def _dial(self, key: int, state: CallState) -> None:
        self._chat.post(f"Calling: {printable(state.number)}")
        try:
            await asyncio.shield(asyncio.ensure_future(self._voice.join()))
        except VoiceError as exc:
            log.error("Could not join the voice channel: %s", exc)
            self._on_ended(key, 0, "could not join the voice channel")
            return
        state.dialed = True
        self._sip.dial(key, state.number)
        try:
            await asyncio.wait_for(state.answered.wait(), self._cfg.dial_timeout)
        except asyncio.TimeoutError:
            self._sip.hangup(key)

    def _hangup(self, key: int) -> None:
        state = self._calls[key]
        if state.outgoing and not state.dialed:
            self._on_ended(key, 0, "cancelled")  # the SIP side does not know the call yet
        else:
            self._sip.hangup(key)

    # Events from the SIP side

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
        self._chat.post(f"Call from: {printable(caller)}")
        state.task = asyncio.create_task(self._handle(key, state))

    def _on_dtmf(self, key: int, digit: str) -> None:
        if key in self._calls:
            self._calls[key].digits.put_nowait(digit)

    def _on_answered(self, key: int) -> None:
        if key in self._calls:
            self._calls[key].answered.set()

    def _on_ended(self, key: int, code: int, reason: str) -> None:
        state = self._calls.pop(key, None)
        if state and state.outgoing and not state.answered.is_set():
            self._chat.post(f"No connection to {printable(state.number)}: {printable(reason)}")
        if state and state.task and state.task is not asyncio.current_task():
            state.task.cancel()
        if not self._calls and not self._leaving:
            self._leaving = asyncio.create_task(self._leave_when_idle())

    async def _leave_when_idle(self) -> None:
        try:
            await asyncio.sleep(self._cfg.leave_delay)
            if not self._calls:
                # Also when not connected: a join may still be under way.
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
                log.warning("Call %s from %s: wrong or no PIN", key, state.number)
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
