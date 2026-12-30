# SPDX-License-Identifier: GPL-2.0-or-later
"""The connection to the LiveKit room that Fluxer assigns."""
import asyncio
import logging
from typing import Callable

from livekit import rtc

from .audio import FRAME_SAMPLES, FRAME_MS, RATE, Mixer, Uplink

log = logging.getLogger("room")


class LiveKitRoom:
    def __init__(self, mixer: Mixer, uplink: Uplink, on_lost: Callable[["LiveKitRoom"], None]) -> None:
        self._mixer = mixer
        self._uplink = uplink
        self._on_lost = on_lost
        self._closing = False
        self._room = rtc.Room()
        self._source: rtc.AudioSource | None = None
        self._pump: asyncio.Task | None = None
        self._readers: dict[str, asyncio.Task] = {}

    async def connect(self, endpoint: str, token: str, e2ee_key: str | None) -> None:
        room = self._room
        room.on("track_published", lambda pub, _p: self._subscribe(pub))
        room.on("track_subscribed", self._on_track)
        room.on("track_unsubscribed", lambda track, _pub, _p: self._stop_reader(track.sid))
        room.on("disconnected", self._on_disconnected)
        room.on("e2ee_state_changed", lambda p, state: log.debug("Encryption %s: %s", p.identity, state))

        encryption = None
        if e2ee_key:
            # The Fluxer client passes the key to LiveKit as text, meaning PBKDF2 over the
            # bytes of the string. It must therefore not be base64 decoded.
            encryption = rtc.E2EEOptions(
                key_provider_options=rtc.KeyProviderOptions(shared_key=e2ee_key.encode())
            )
        await room.connect(
            endpoint, token, rtc.RoomOptions(auto_subscribe=False, encryption=encryption)
        )
        for participant in room.remote_participants.values():
            for pub in participant.track_publications.values():
                self._subscribe(pub)

        self._source = rtc.AudioSource(RATE, 1, queue_size_ms=100)
        track = rtc.LocalAudioTrack.create_audio_track("sip", self._source)
        self._uplink.clear()
        self._pump = asyncio.create_task(self._send_audio())
        options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        await room.local_participant.publish_track(track, options)
        log.info("In the voice channel (%s)", "encrypted audio" if e2ee_key else "unencrypted audio")

    def _subscribe(self, pub: rtc.RemoteTrackPublication) -> None:
        if pub.kind == rtc.TrackKind.KIND_AUDIO:
            pub.set_subscribed(True)

    def _on_track(self, track: rtc.Track, _pub, participant: rtc.RemoteParticipant) -> None:
        if track.kind != rtc.TrackKind.KIND_AUDIO:
            return
        log.debug("Receiving audio from %s", participant.identity)
        self._stop_reader(track.sid)
        self._readers[track.sid] = asyncio.create_task(self._read_audio(track, track.sid))

    async def _read_audio(self, track: rtc.Track, sid: str) -> None:
        stream = rtc.AudioStream.from_track(
            track=track, sample_rate=RATE, num_channels=1, frame_size_ms=FRAME_MS, capacity=10
        )
        try:
            async for event in stream:
                self._mixer.push(sid, bytes(event.frame.data))
        finally:
            self._mixer.remove(sid)
            await stream.aclose()

    def _stop_reader(self, sid: str) -> None:
        task = self._readers.pop(sid, None)
        if task:
            task.cancel()

    async def _send_audio(self) -> None:
        assert self._source
        while True:
            pcm = await self._uplink.get()
            await self._source.capture_frame(rtc.AudioFrame(pcm, RATE, 1, FRAME_SAMPLES))

    def _on_disconnected(self, reason: object = None) -> None:
        if not self._closing:
            log.warning("Lost the LiveKit room (%s)", reason)
            self._on_lost(self)

    async def close(self) -> None:
        self._closing = True
        tasks = [t for t in (self._pump, *self._readers.values()) if t]
        self._readers.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await asyncio.wait_for(self._room.disconnect(), 5)
        except Exception as exc:
            log.debug("Error while closing the room: %r", exc)
        if self._source:
            await self._source.aclose()
