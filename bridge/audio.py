# SPDX-License-Identifier: GPL-2.0-or-later
"""Audio between the SIP media thread and asyncio. Everything is mono, 16 bit, 16 kHz."""
import asyncio
import threading

import numpy as np

RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = RATE * FRAME_MS // 1000
FRAME_BYTES = FRAME_SAMPLES * 2
SILENCE = bytes(FRAME_BYTES)

PREBUFFER = 3 * FRAME_BYTES   # 60 ms before a source starts playing
MAX_BUFFER = 12 * FRAME_BYTES  # 240 ms, then the oldest audio is dropped


class Mixer:
    """Fluxer -> SIP. Mixes the voice channel participants into one stream."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buffers: dict[str, bytearray] = {}
        self._playing: set[str] = set()

    def push(self, source: str, pcm: bytes) -> None:
        with self._lock:
            buf = self._buffers.setdefault(source, bytearray())
            buf += pcm
            if len(buf) > MAX_BUFFER:
                # The clocks are drifting apart: go back to the normal delay.
                del buf[: len(buf) - PREBUFFER]

    def remove(self, source: str) -> None:
        with self._lock:
            self._buffers.pop(source, None)
            self._playing.discard(source)

    def clear(self) -> None:
        with self._lock:
            self._buffers.clear()
            self._playing.clear()

    def pull(self) -> bytes:
        """Returns the next 20 ms. Called from the SIP media thread."""
        chunks = []
        with self._lock:
            for source, buf in self._buffers.items():
                if source not in self._playing:
                    if len(buf) < PREBUFFER:
                        continue
                    self._playing.add(source)
                if len(buf) < FRAME_BYTES:
                    self._playing.discard(source)
                    continue
                chunks.append(bytes(buf[:FRAME_BYTES]))
                del buf[:FRAME_BYTES]
        if not chunks:
            return SILENCE
        if len(chunks) == 1:
            return chunks[0]
        total = np.sum([np.frombuffer(c, dtype="<i2") for c in chunks], axis=0, dtype=np.int32)
        return np.clip(total, -32768, 32767).astype("<i2").tobytes()


class Uplink:
    """SIP -> Fluxer. The buffer is short, and the oldest audio is dropped when it is full."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=8)

    def push(self, pcm: bytes) -> None:
        """Called from the SIP media thread."""
        try:
            self._loop.call_soon_threadsafe(self._put, pcm)
        except RuntimeError:
            pass  # the loop is closed

    def _put(self, pcm: bytes) -> None:
        if self._queue.full():
            self._queue.get_nowait()
        self._queue.put_nowait(pcm)

    async def get(self) -> bytes:
        return await self._queue.get()

    def clear(self) -> None:
        while not self._queue.empty():
            self._queue.get_nowait()
