"""What can be tested of the LiveKit part without a LiveKit server."""
import asyncio

import numpy as np
import pytest
from livekit import rtc

from bridge.audio import FRAME_SAMPLES, RATE, Mixer, Uplink
from bridge.room import LiveKitRoom


def test_unreachable_server_raises_and_closes():
    async def go():
        room = LiveKitRoom(Mixer(), Uplink(asyncio.get_running_loop()), lambda r: None)
        with pytest.raises(Exception):
            await room.connect("ws://127.0.0.1:9", "tok", "abcDEF_-123")
        await room.close()
    asyncio.run(go())


def test_uplink_pump_keeps_real_time():
    async def go():
        loop = asyncio.get_running_loop()
        uplink = Uplink(loop)
        room = LiveKitRoom(Mixer(), uplink, lambda r: None)
        room._source = rtc.AudioSource(RATE, 1, queue_size_ms=100)
        room._pump = asyncio.create_task(room._send_audio())
        pcm = np.zeros(FRAME_SAMPLES, "<i2").tobytes()
        for _ in range(50):
            uplink.push(pcm)
            await asyncio.sleep(0.02)
        assert not room._pump.done()
        assert uplink._queue.qsize() < 8
        await room.close()
    asyncio.run(go())
