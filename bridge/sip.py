# SPDX-License-Identifier: GPL-2.0-or-later
"""The SIP side: a PJSIP client that registers with Asterisk, answers calls and dials.

All control of PJSIP happens in its own thread. The rest of the program sends commands
to it and gets events back on the asyncio loop.
"""
import asyncio
import gc
import itertools
import logging
import queue
import re
import socket
import threading
import time
from typing import Callable
from urllib.parse import unquote

import pjsua2 as pj

from .audio import FRAME_MS, RATE, SILENCE, Mixer, Uplink
from .config import Config

log = logging.getLogger("sip")

DTMF_IS_UPDATE = 1  # PJMEDIA_STREAM_DTMF_IS_UPDATE

GC_INTERVAL = 10

CODECS = {"opus/48000": 250, "G722/16000": 240, "PCMA/8000": 230, "PCMU/8000": 220}


class _FluxerPort(pj.AudioMediaPort):
    """The voice channel as a participant in PJSIP's conference bridge."""

    def __init__(self, mixer: Mixer, uplink: Uplink) -> None:
        super().__init__()
        self._mixer = mixer
        self._uplink = uplink

    def onFrameRequested(self, frame: pj.MediaFrame) -> None:
        frame.type = pj.PJMEDIA_FRAME_TYPE_AUDIO
        frame.buf = pj.ByteVector(self._mixer.pull())

    def onFrameReceived(self, frame: pj.MediaFrame) -> None:
        if frame.type == pj.PJMEDIA_FRAME_TYPE_AUDIO and frame.size:
            self._uplink.push(bytes(frame.buf))
        else:
            self._uplink.push(SILENCE)


class _Call(pj.Call):
    def __init__(
        self, client: "SipClient", acc: pj.Account, key: int, call_id: int = pj.PJSUA_INVALID_ID
    ) -> None:
        super().__init__(acc, call_id)
        self.client = client
        self.key = key  # our own, because PJSIP reuses its call numbers
        self.bridged = False
        self.audio: pj.AudioMedia | None = None
        self.tones: pj.ToneGenerator | None = None

    def onCallState(self, prm: pj.OnCallStateParam) -> None:
        info = self.getInfo()
        if info.state == pj.PJSIP_INV_STATE_DISCONNECTED:
            self.client.call_ended(self, info.lastStatusCode, info.lastReason)
        elif info.state == pj.PJSIP_INV_STATE_CONFIRMED:
            self.client.emit(self.client.on_answered, self.key)

    def onCallMediaState(self, prm: pj.OnCallMediaStateParam) -> None:
        self.audio = None
        info = self.getInfo()  # must stay alive while info.media is in use
        for i, media in enumerate(info.media):
            if media.type == pj.PJMEDIA_TYPE_AUDIO and media.status == pj.PJSUA_CALL_MEDIA_ACTIVE:
                self.audio = self.getAudioMedia(i)
                break
        if self.audio:
            self.client.media_ready(self)

    def onDtmfEvent(self, prm: pj.OnDtmfEventParam) -> None:
        if prm.flags & DTMF_IS_UPDATE:
            return  # same key press, just longer
        self.client.emit(self.client.on_dtmf, self.key, prm.digit)


class _Account(pj.Account):
    def __init__(self, client: "SipClient") -> None:
        super().__init__()
        self.client = client

    def onRegState(self, prm: pj.OnRegStateParam) -> None:
        if prm.code // 100 == 2:
            log.info("Registered with Asterisk" if prm.expiration else "Unregistered")
        else:
            log.error("Registration failed: %s %s", prm.code, prm.reason)
        self.client.registered = prm.code // 100 == 2 and prm.expiration > 0

    def onIncomingCall(self, prm: pj.OnIncomingCallParam) -> None:
        self.client.incoming(self, prm)


class SipClient:
    def __init__(self, cfg: Config, mixer: Mixer, uplink: Uplink, loop: asyncio.AbstractEventLoop) -> None:
        self._cfg = cfg
        self._mixer = mixer
        self._uplink = uplink
        self._loop = loop
        self._commands: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._stop = threading.Event()
        self._started: asyncio.Future = loop.create_future()
        self._calls: dict[int, _Call] = {}
        self._thread = threading.Thread(target=self._run, name="sip", daemon=True)
        self._keys = itertools.count(1)
        self.registered = False
        self.on_call: Callable[[int, str], None] = lambda call, caller: None
        self.on_dtmf: Callable[[int, str], None] = lambda call, digit: None
        self.on_answered: Callable[[int], None] = lambda call: None
        self.on_ended: Callable[[int, int, str], None] = lambda call, code, reason: None

    # Called from asyncio

    async def start(self) -> None:
        self._thread.start()
        await self._started

    async def stop(self) -> None:
        self._stop.set()
        await asyncio.to_thread(self._thread.join, 10)

    def new_key(self) -> int:
        return next(self._keys)

    def dial(self, key: int, number: str) -> None:
        """Calls a number through Asterisk. The call is bridged as soon as it has audio."""
        def action() -> None:
            call = _Call(self, self._account, key)
            call.bridged = True  # lets the channel hear announcements before the answer
            self._calls[key] = call
            try:
                call.makeCall(f"sip:{number}@{self._remote}", pj.CallOpParam(True))
            except pj.Error as exc:
                self._calls.pop(key, None)
                self.emit(self.on_ended, key, 0, exc.reason)
        self._commands.put(action)

    def ringing(self, key: int) -> None:
        self._do(key, lambda call: self._answer(call, 180))

    def answer(self, key: int) -> None:
        self._do(key, lambda call: self._answer(call, 200))

    def hangup(self, key: int, code: int = 0) -> None:
        def action(call: _Call) -> None:
            prm = pj.CallOpParam()
            prm.statusCode = code
            call.hangup(prm)
        self._do(key, action)

    def bridge(self, key: int) -> None:
        def action(call: _Call) -> None:
            call.bridged = True
            self._wire(call)
        self._do(key, action)

    def tone(self, key: int, freq: int, on_ms: int, off_ms: int = 100, count: int = 1) -> None:
        self._do(key, lambda call: self._tone(call, freq, on_ms, off_ms, count))

    def _do(self, key: int, action: Callable[[_Call], None]) -> None:
        def run() -> None:
            call = self._calls.get(key)
            if call:
                action(call)
        self._commands.put(run)

    # Runs in the SIP thread

    def emit(self, callback: Callable, *args: object) -> None:
        try:
            self._loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:
            pass

    def _run(self) -> None:
        # PJSIP aborts the process if one of its objects is freed in a foreign thread.
        # Python's garbage collector can otherwise run in any thread, so it is turned off
        # and run from here. gc.freeze() keeps each run short enough not to disturb the audio.
        gc.disable()
        ep = pj.Endpoint()
        try:
            self._setup(ep)
        except Exception as exc:
            text = exc.info() if isinstance(exc, pj.Error) else str(exc)
            self.emit(self._started.set_exception, RuntimeError(f"SIP did not start: {text}"))
            return
        self.emit(self._started.set_result, None)

        gc.collect()
        gc.freeze()
        next_gc = time.monotonic() + GC_INTERVAL
        while not self._stop.is_set():
            ep.libHandleEvents(10)
            self._run_commands()
            if time.monotonic() >= next_gc:
                gc.collect()
                next_gc = time.monotonic() + GC_INTERVAL
        ep.hangupAllCalls()
        try:
            self._account.setRegistration(False)
        except pj.Error:
            pass
        for _ in range(100):
            ep.libHandleEvents(10)
            self._run_commands()
            if not self._calls and not self.registered:
                break
        self._calls.clear()
        self._account.shutdown()
        del self._port, self._account
        self._run_commands()  # releases the last call objects
        gc.collect()
        ep.libDestroy()

    def _run_commands(self) -> None:
        while True:
            try:
                command = self._commands.get_nowait()
            except queue.Empty:
                return
            try:
                command()
            except pj.Error as exc:
                log.warning("SIP command failed: %s", exc.reason)

    def _setup(self, ep: pj.Endpoint) -> None:
        cfg = self._cfg
        self._peers = self._resolve_peers()
        ep.libCreate()
        conf = pj.EpConfig()
        conf.logConfig.level = conf.logConfig.consoleLevel = cfg.sip_log_level
        conf.uaConfig.threadCnt = 0
        conf.uaConfig.maxCalls = cfg.max_calls + 2
        conf.uaConfig.userAgent = "fluxer-sip-bridge"
        conf.medConfig.clockRate = conf.medConfig.sndClockRate = RATE
        conf.medConfig.audioFramePtime = FRAME_MS
        conf.medConfig.ecTailLen = 0
        conf.medConfig.noVad = True
        ep.libInit(conf)

        transport = pj.TransportConfig()
        transport.port = cfg.sip_local_port
        kind = {
            "udp": pj.PJSIP_TRANSPORT_UDP, "tcp": pj.PJSIP_TRANSPORT_TCP, "tls": pj.PJSIP_TRANSPORT_TLS,
        }[cfg.sip_transport]
        if cfg.sip_transport == "tls":
            transport.tlsConfig.verifyServer = True
            transport.tlsConfig.CaListFile = "/etc/ssl/certs/ca-certificates.crt"
        ep.transportCreate(kind, transport)
        ep.libStart()
        ep.audDevManager().setNullDev()

        for codec in ep.codecEnum2():
            wanted = next((p for name, p in CODECS.items() if codec.codecId.startswith(name)), 0)
            ep.codecSetPriority(codec.codecId, wanted)

        fmt = pj.MediaFormatAudio()
        fmt.init(pj.PJMEDIA_FORMAT_PCM, RATE, 1, FRAME_MS * 1000, 16)
        self._port = _FluxerPort(self._mixer, self._uplink)
        self._port.createPort("fluxer", fmt)

        suffix = "" if cfg.sip_transport == "udp" else f";transport={cfg.sip_transport}"
        acc = pj.AccountConfig()
        acc.idUri = f"sip:{cfg.sip_user}@{cfg.sip_server}"
        self._remote = f"{cfg.sip_server}:{cfg.sip_server_port}{suffix}"
        acc.regConfig.registrarUri = f"sip:{self._remote}"
        acc.regConfig.timeoutSec = 300
        acc.regConfig.retryIntervalSec = acc.regConfig.firstRetryIntervalSec = 15
        acc.sipConfig.authCreds.append(pj.AuthCredInfo("digest", "*", cfg.sip_user, 0, cfg.sip_password))
        acc.mediaConfig.transportConfig.port = cfg.rtp_port
        acc.mediaConfig.transportConfig.portRange = (cfg.max_calls + 2) * 2
        if cfg.sip_transport == "tls":
            acc.mediaConfig.srtpUse = pj.PJMEDIA_SRTP_OPTIONAL
        self._account = _Account(self)
        self._account.create(acc)

    def _resolve_peers(self) -> set[str]:
        peers: set[str] = set()
        for host in [self._cfg.sip_server, *self._cfg.sip_allowed_peers]:
            peers |= {info[4][0] for info in socket.getaddrinfo(host, None)}
        return peers

    def incoming(self, account: pj.Account, prm: pj.OnIncomingCallParam) -> None:
        call = _Call(self, account, self.new_key(), prm.callId)
        self._calls[call.key] = call
        source = prm.rdata.srcAddress.rsplit(":", 1)[0].strip("[]")
        if source not in self._peers:
            log.warning("Rejecting call from unknown address %s", source)
            self.hangup(call.key, 403)
            return
        match = re.search(r"sips?:([^@>;]+)@", call.getInfo().remoteUri)
        self.emit(self.on_call, call.key, unquote(match.group(1)) if match else "unknown")

    def call_ended(self, call: _Call, code: int, reason: str) -> None:
        log.info("Call %s ended (%s %s)", call.key, code, reason)

        # The object must not be freed inside its own callback.
        self._commands.put(lambda: self._calls.pop(call.key, None))
        self.emit(self.on_ended, call.key, code, reason)

    def media_ready(self, call: _Call) -> None:
        if call.tones:
            call.tones.startTransmit(call.audio)
        if call.bridged:
            self._wire(call)

    def _answer(self, call: _Call, code: int) -> None:
        prm = pj.CallOpParam()
        prm.statusCode = code
        call.answer(prm)

    def _wire(self, call: _Call) -> None:
        """Connects the call to the voice channel and to the other callers."""
        if not call.audio:
            return  # done once the audio is running
        self._port.startTransmit(call.audio)
        call.audio.startTransmit(self._port)
        for other in self._calls.values():
            if other is not call and other.bridged and other.audio:
                call.audio.startTransmit(other.audio)
                other.audio.startTransmit(call.audio)

    def _tone(self, call: _Call, freq: int, on_ms: int, off_ms: int, count: int) -> None:
        if not call.tones:
            call.tones = pj.ToneGenerator()
            call.tones.createToneGenerator(RATE)
            if call.audio:
                call.tones.startTransmit(call.audio)
        tones = pj.ToneDescVector()
        for _ in range(count):
            tone = pj.ToneDesc()
            tone.freq1, tone.freq2, tone.on_msec, tone.off_msec = freq, 0, on_ms, off_ms
            tones.append(tone)
        call.tones.stop()
        call.tones.play(tones)
