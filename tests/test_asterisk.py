"""Runs the bridge against a local Asterisk. Skipped unless RUN_ASTERISK is set.

Asterisk plays the caller (a tone) and records what it hears.
"""
import asyncio
import glob
import os
import re
import signal
import subprocess
import wave

import pytest

from bridge.__main__ import run
from bridge.config import Config
from tests.fakes import FakeGateway, FakeRoom, level

pytestmark = pytest.mark.skipif("RUN_ASTERISK" not in os.environ, reason="requires Asterisk")


def ast(cmd):
    return subprocess.run(["asterisk", "-rx", cmd], capture_output=True, text=True).stdout


async def until(cond, timeout=10):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.05)


def heard(name):
    """What Asterisk received from the bridge, without the first second."""
    with wave.open(f"/tmp/ast/{name}-rx.wav") as w:
        rate = w.getframerate()
        return w.readframes(w.getnframes())[rate * 2:], rate


def call(ext):
    ast(f"channel originate PJSIP/fluxer extension {ext}@test")


def channels():
    return ast("core show channels count").split()[0]


def scenario(coro, **overrides):
    async def main():
        FakeRoom.instances.clear()
        for f in glob.glob("/tmp/ast/*"):
            os.remove(f)
        fake = FakeGateway()
        await fake.start()
        cfg = Config(
            fluxer_url=await fake.start_api(), gateway_url="", bot_token="t", guild_id="10", channel_id="20",
            sip_server="127.0.0.1", sip_server_port=5060, sip_user="fluxer", sip_password="secret",
            leave_delay=1, **overrides,
        )
        task = asyncio.create_task(run(cfg, room_class=FakeRoom))
        try:
            await until(lambda: task.done() or "Contact:  fluxer/sip" in ast("pjsip show aor fluxer"))
            await coro(fake)
        finally:
            ast("channel request hangup all")
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.wait_for(task, 15)
        assert "Contact:  fluxer/sip" not in ast("pjsip show aor fluxer")  # unregistered
    asyncio.run(main())


def test_two_way_audio_two_callers_and_leave():
    async def go(fake):
        call("talk1000")
        await until(lambda: FakeRoom.instances)
        call("talk1500")
        await until(lambda: channels() == "2")
        await asyncio.sleep(5)
        room = FakeRoom.instances[0]
        sent = bytes(room.sent[-3 * 32000:])
        ast("channel request hangup all")
        await until(lambda: room.closed)
        await until(lambda: fake.voice[-1]["channel_id"] is None)
        assert len(FakeRoom.instances) == 1

        print("the channel hears", {f: round(level(sent, 16000, f)) for f in (440, 1000, 1500)})
        # The channel hears both callers but not its own echo.
        assert level(sent, 16000, 1000) > 1000 and level(sent, 16000, 1500) > 1000
        assert level(sent, 16000, 440) < 50
        # The callers hear the channel and each other, but not themselves.
        for own, other in ((1000, 1500), (1500, 1000)):
            pcm, rate = heard(f"talk{own}")
            print(own, "hears", rate, {f: round(level(pcm, rate, f)) for f in (440, 1000, 1500)})
            assert level(pcm, rate, 440) > 3000
            assert level(pcm, rate, other) > 500
            assert level(pcm, rate, own) < 50
    scenario(go)


def test_caller_is_announced():
    async def go(fake):
        ast("channel originate Local/cid0701234567@test extension talk1000@test")
        await until(lambda: fake.posts)
        channel, body = fake.posts[0]
        assert channel == "20" and body["content"] == "Call from: 0701234567"
        assert body["allowed_mentions"] == {"parse": []}
    scenario(go)


def test_dial_from_chat():
    async def go(fake):
        await fake.say("!call 070-123 45 67")
        await until(lambda: glob.glob("/tmp/ast/dialed-rx.wav"))
        await asyncio.sleep(4)
        room = FakeRoom.instances[0]
        assert level(room.sent[-2 * 32000:], 16000, 1000) > 1000
        await fake.say("!hangup")
        await until(lambda: channels() == "0")
        pcm, rate = heard("dialed")
        assert level(pcm, rate, 440) > 1000
        await until(lambda: room.closed)
        assert fake.texts == ["Calling: 0701234567", "Hanging up: #1 (0701234567)"]
        await fake.say("!history")
        await until(lambda: len(fake.posts) == 3)
        assert re.search(r"#1 · voice · to 0701234567 · <t:\d+:f> · 0:0\d · hung up by command", fake.texts[2])
    scenario(go)


def test_dial_failures_and_cancel():
    async def go(fake):
        await fake.say("!call 2001")  # busy
        await until(lambda: len(fake.posts) == 2)
        await fake.say("!call 999")  # not in the dialplan
        await until(lambda: len(fake.posts) == 4)
        await fake.say("!call 2002")  # rings without an answer until DIAL_TIMEOUT
        await until(lambda: channels() == "1")
        await until(lambda: len(fake.posts) == 6)
        await until(lambda: channels() == "0")
        await fake.say("!call 2002")
        await until(lambda: channels() == "1")
        await fake.say("!hangup 2002")
        await until(lambda: len(fake.posts) == 8)
        print(fake.texts)
        assert "Busy" in fake.texts[1] and "Not Found" in fake.texts[3]
        await until(lambda: FakeRoom.instances[-1].closed)
    scenario(go, dial_timeout=3)


def test_pin():
    async def go(fake):
        call("code1234")
        await asyncio.sleep(4)
        assert channels() == "1"  # gets another try
        assert not FakeRoom.instances  # wrong PIN: not even the bot joins
        ast("channel request hangup all")
        await asyncio.sleep(1)
        call("code4711")
        await until(lambda: FakeRoom.instances)
        await asyncio.sleep(3)
        assert level(FakeRoom.instances[0].sent[-32000:], 16000, 1000) > 1000
    scenario(go, pin="4711")


def test_refused_join_and_caller_filter():
    async def go(fake):
        fake.error = {"code": "VOICE_PERMISSION_DENIED"}
        call("talk1000")
        await until(lambda: fake.voice)
        await until(lambda: channels() == "0")
    scenario(go)

    async def blocked(fake):
        call("talk1000")
        await asyncio.sleep(2)
        assert channels() == "0" and not fake.voice
    scenario(blocked, allowed_callers=["123"])


def test_many_short_calls():
    # Provokes errors in how the PJSIP objects are created and freed.
    async def go(fake):
        for i in range(25):
            call("talk1000")
            await asyncio.sleep(0.05 * (i % 5))
            if i % 3 == 2:
                ast("channel request hangup all")
        ast("channel request hangup all")
        await until(lambda: channels() == "0")
        await asyncio.sleep(2)
        call("talk1000")
        await until(lambda: FakeRoom.instances and not FakeRoom.instances[-1].closed)
        await asyncio.sleep(3)
        assert level(FakeRoom.instances[-1].sent[-32000:], 16000, 1000) > 1000
    scenario(go)


def test_kick_hangs_up():
    async def go(fake):
        call("talk1000")
        await until(lambda: FakeRoom.instances)
        await asyncio.sleep(1)
        assert channels() == "1"
        await fake.dispatch("VOICE_STATE_UPDATE", {"user_id": "99", "connection_id": "c1", "channel_id": None})
        await until(lambda: channels() == "0")
    scenario(go)
