import asyncio

import pytest

import bridge.voice as voice_mod
from bridge.gateway import Gateway
from bridge.voice import VoiceError, VoiceSession
from tests.fakes import FakeGateway, FakeRoom


async def until(cond, timeout=8):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.02)


def scenario(coro):
    async def wrapped():
        FakeRoom.instances.clear()
        fake = FakeGateway()
        gw = Gateway("secret", gateway_url=await fake.start())
        lost = []
        from bridge.audio import Mixer, Uplink
        m, u = Mixer(), Uplink(asyncio.get_running_loop())
        v = VoiceSession(gw, "10", "20", lambda cb: FakeRoom(m, u, cb), lost.append)
        task = asyncio.create_task(gw.run())
        try:
            await coro(fake, gw, v, lost)
        finally:
            await v.leave()
            task.cancel()
    asyncio.run(wrapped())


def test_join_and_leave():
    async def go(fake, gw, v, lost):
        await v.join()
        await v.join()  # must not open a second connection
        assert fake.identifies[0]["properties"]["e2ee_capable"] is True
        assert FakeRoom.instances[0].args == ("ws://livekit", "tok", "key")
        assert len(fake.voice) == 1 and "connection_id" not in fake.voice[0]
        await v.leave()
        await until(lambda: len(fake.voice) == 2)
        assert fake.voice[1]["channel_id"] is None and fake.voice[1]["connection_id"] == "c1"
    scenario(go)


def test_refused_join():
    async def go(fake, gw, v, lost):
        fake.error = {"code": "VOICE_PERMISSION_DENIED", "message": "Missing voice permissions"}
        with pytest.raises(VoiceError, match="VOICE_PERMISSION_DENIED"):
            await v.join()
        fake.error = {"code": "VOICE_E2EE_REQUIRED", "fluxer_voice": True}
        with pytest.raises(VoiceError, match="new Fluxer voice server"):
            await v.join()
        fake.error = None
        await v.join()
        assert v.connected
    scenario(go)


def test_kicked_hangs_up():
    async def go(fake, gw, v, lost):
        await v.join()
        await fake.dispatch("VOICE_STATE_UPDATE", {"user_id": "99", "connection_id": "c1", "channel_id": None})
        FakeRoom.instances[0].on_lost(FakeRoom.instances[0])  # the room closes at the same time
        await until(lambda: lost)
        await asyncio.sleep(1)
        assert not v.connected and len(fake.voice) == 1
    scenario(go)


def test_moved_to_new_room():
    async def go(fake, gw, v, lost):
        await v.join()
        await fake.grant("c1", channel="21")
        await until(lambda: len(FakeRoom.instances) == 2 and v.connected)
        assert FakeRoom.instances[0].closed and not lost
    scenario(go)


def test_resume_keeps_room_and_lost_room_rejoins():
    async def go(fake, gw, v, lost):
        await v.join()
        await fake.ws.close(1012)
        await until(lambda: fake.resumes)
        assert fake.resumes[0]["session_id"] == "s1" and len(FakeRoom.instances) == 1
        FakeRoom.instances[0].on_lost(FakeRoom.instances[0])
        await until(lambda: len(FakeRoom.instances) == 2 and v.connected)
        assert not lost
    scenario(go)


def test_gives_up_when_rejoin_fails(monkeypatch):
    monkeypatch.setattr(voice_mod, "RETRY_DELAYS", (0.05, 0.05))

    async def go(fake, gw, v, lost):
        await v.join()
        fake.error = {"code": "VOICE_CHANNEL_FULL"}
        FakeRoom.instances[0].on_lost(FakeRoom.instances[0])
        await until(lambda: lost)
        assert not v.connected
    scenario(go)
