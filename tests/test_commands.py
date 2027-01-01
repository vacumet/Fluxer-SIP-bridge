import asyncio

import pytest

from bridge.app import Bridge
from bridge.numbers import parse_number, printable
from bridge.chat import Chat
from bridge.config import Config
from bridge.voice import VoiceError
from tests.fakes import FakeGateway


class Sip:
    def __init__(self):
        self.keys, self.log = 0, []

    def new_key(self):
        self.keys += 1
        return self.keys

    def __getattr__(self, name):
        return lambda *args: self.log.append((name, *args))


class Voice:
    connected, error, delay = False, None, 0

    async def join(self):
        await asyncio.sleep(self.delay)
        if self.error:
            raise VoiceError(self.error)
        self.connected = True

    async def leave(self):
        self.connected = False


class Notes(list):
    def post(self, text, files=(), channel=""):
        self.append(text)


def setup(**extra):
    cfg = Config(
        fluxer_url="", gateway_url="x", bot_token="t", guild_id="10", channel_id="20",
        sip_server="s", sip_server_port=5060, sip_user="u", sip_password="p", leave_delay=0, **extra)
    sip, voice, notes = Sip(), Voice(), Notes()
    return Bridge(cfg, sip, voice, notes), sip, voice, notes


def message(text, channel="20", roles=(), **author):
    return {"channel_id": channel, "content": text, "author": {"id": "5", **author},
            "member": {"roles": list(roles)}}


@pytest.mark.parametrize("text, number", [
    ("070-123 45 67", "0701234567"), ("+46 (70) 1234567", "+46701234567"), ("*43", "*43"),
    ("", None), ("anna", None), ("100@evil.example", None), ("100;x=y", None), ("1+2", None),
    ("1" * 21, None), ("٣٤٥", None), ("sip:100", None),
])
def test_parse_number(text, number):
    assert parse_number(text) == number


def test_printable():
    assert printable("*43") == r"\*43"
    assert printable("<@123> [x](http://a) @everyone") == "123 xhttpa everyone"
    assert printable("`") == "unknown"


def test_ignored_messages():
    async def go():
        bridge, sip, _, notes = setup()
        for m in (message("!call 100", channel="21"), message("!call 100", bot=True),
                  message("call 100"), message("!play 100"), {**message("!call 1"), "webhook_id": "7"},
                  {"channel_id": "20"}):
            bridge.on_message(m)
        await asyncio.sleep(0.05)
        assert not sip.log and not notes
        bridge.on_message(message("!call 100@evil.example"))
        assert notes == ["Usage: `!call <number>`"]
        bridge.on_message(message("!hangup"))
        assert notes[-1] == "There are no calls."
    asyncio.run(go())


def test_roles_and_prefix():
    async def go():
        bridge, sip, _, notes = setup(dial_roles=["7"], command_prefix="?")
        bridge.on_message(message("?call 100", roles=["8"]))
        await asyncio.sleep(0.05)
        assert not sip.log and "role" in notes[0]
        bridge.on_message(message("?CALL 100", roles=["8", "7"]))
        await asyncio.sleep(0.05)
        assert ("dial", 1, "100") in sip.log
    asyncio.run(go())


def test_fax_command():
    class Fax(list):
        def send(self, number, attachments):
            self.append((number, attachments))

    async def go():
        bridge, sip, _, notes = setup(fax_sip_user="f", fax_channel_id="30")
        bridge._fax = fax = Fax()
        files = [{"url": "http://x/1.png"}]
        bridge.on_message({**message("!fax 08-123 456", channel="30"), "attachments": files})
        assert fax == [("08123456", files)] and not notes
        bridge.on_message(message("!fax 08123456", channel="30"))
        bridge.on_message({**message("!fax", channel="30"), "attachments": files})
        assert len(fax) == 1 and len(notes) == 2 and "Usage" in notes[0]
        # Each command works in its own channel only.
        bridge.on_message({**message("!fax 08123456"), "attachments": files})
        bridge.on_message(message("!call 100", channel="30"))
        await asyncio.sleep(0.05)
        assert len(fax) == 1 and not sip.log
    asyncio.run(go())


def test_line_limit_and_join_error():
    async def go():
        bridge, sip, voice, notes = setup(max_calls=1)
        voice.error = "full"
        bridge.on_message(message("!call 100"))
        bridge.on_message(message("!call 101"))
        await asyncio.sleep(0.05)
        assert notes == ["All lines are busy.", "Calling: 100",
                         "No connection to 100: could not join the voice channel"]
        assert not sip.log and not bridge._calls
    asyncio.run(go())


def test_hangup_during_join_leaves_the_channel():
    async def go():
        bridge, sip, voice, notes = setup()
        voice.delay = 0.05
        bridge.on_message(message("!call 100"))
        await asyncio.sleep(0.01)
        bridge.on_message(message("!hangup"))
        assert not bridge._calls and notes[-1].endswith("cancelled")
        await asyncio.sleep(0.1)
        assert not any(entry[0] == "dial" for entry in sip.log)
    asyncio.run(go())


def test_chat_retries_keeps_order_and_reports_refusal(caplog):
    async def go():
        fake = FakeGateway()
        fake.url = "ws://unused"
        chat = Chat("t", "20", instance_url=await fake.start_api())
        fake.http_errors = [429, 502]
        chat.post("one")
        chat.post("two")
        await chat._last
        assert fake.texts == ["one", "two"]
        fake.http_errors = [403]
        chat.post("three")
        await chat._last
        assert len(fake.posts) == 2 and "Could not write in the chat: 403" in caplog.text
        await chat.close()
        await fake.runner.cleanup()
    asyncio.run(go())
