"""Faxes through dmodemd and a local Asterisk, which has its own fax machine (spandsp).

Needs RUN_ASTERISK and the path of dmodemd in FAX_MODEM.
"""
import asyncio
import io
import os

import pytest
from PIL import Image, ImageChops

from bridge.fax_image import decode_page, encode_page
from tests.test_asterisk import ast, channels, scenario, until
from tests.test_fax_image import dark, png, sample

pytestmark = pytest.mark.skipif(
    "RUN_ASTERISK" not in os.environ or "FAX_MODEM" not in os.environ,
    reason="requires Asterisk and dmodemd")


def fax(**extra):
    return dict(fax_sip_user="fluxerfax", fax_sip_password="secret2", fax_channel_id="30",
                fax_id="+46101234567", fax_modem=os.environ.get("FAX_MODEM", ""), **extra)


def registered():
    return "Contact:  fluxerfax/sip" in ast("pjsip show aor fluxerfax")


def same(a, b):
    assert a.size == b.size
    return dark(ImageChops.difference(a.convert("L"), b.convert("L"))) == 1


def expected(image):
    return Image.open(io.BytesIO(decode_page(encode_page(png(image)), True)))


@pytest.mark.parametrize("number, t38", [("3001", True), ("3002", False)])
def test_send(number, t38):
    pages = [sample("Page one"), sample("Page two", (900, 400))]

    async def go(fake):
        await until(registered)
        fake.attachments = {"a.png": png(pages[0]), "b.png": png(pages[1])}
        await fake.say(f"!fax {number}", channel="30", files=["a.png", "b.png"])
        await until(lambda: len(fake.posts) == 2, 120)
        assert fake.texts == [f"Sending fax to: {number} (2 pages)", f"Fax to {number} was delivered."]
        assert {channel for channel, _ in fake.posts} == {"30"}
        await until(lambda: channels() == "0")
        with Image.open("/tmp/ast/received.tif") as got:
            assert got.n_frames == 2
            for index, page in enumerate(pages):
                got.seek(index)
                assert same(got, expected(page))
    scenario(go, **fax(fax_t38=t38))


@pytest.mark.parametrize("kind, t38", [("t38", True), ("audio", False)])
def test_receive(kind, t38):
    pages = [expected(sample("First")), expected(sample("Second"))]

    async def go(fake):
        pages[0].save("/tmp/ast/tosend.tif", compression="group3", dpi=(204, 196),
                      save_all=True, append_images=pages[1:])
        os.chmod("/tmp/ast/tosend.tif", 0o644)
        await until(registered)
        ast(f"channel originate Local/0812345678@faxcall extension {kind}@fax")
        await until(lambda: fake.posts, 120)
        assert fake.texts == ["Fax from: 0812345678"]
        assert len(fake.files[0]) == 2
        for page, data in zip(pages, fake.files[0]):
            got = Image.open(io.BytesIO(data))
            assert same(got.crop((0, 0, *page.size)), page)
    scenario(go, **fax(fax_t38=t38))


def test_failures_and_next_fax():
    async def go(fake):
        await until(registered)
        fake.attachments = {"a.png": png(sample()), "bad.txt": b"hello"}
        for number, file, text in (
            ("2001", "a.png", "the line is busy"), ("999", "a.png", "no connection"),
            ("3001", "bad.txt", "the file is not an image that can be read"),
        ):
            count = len(fake.posts)
            await fake.say(f"!fax {number}", channel="30", files=[file])
            await until(lambda: len(fake.posts) == count + 2, 60)
            assert fake.texts[-1] == f"Fax to {number} failed: {text}."
        # Two in the queue, and the line still works after the failures.
        await fake.say("!fax 3001", channel="30", files=["a.png"])
        await fake.say("!fax 3001", channel="30", files=["a.png"])
        await until(lambda: fake.texts.count("Fax to 3001 was delivered.") == 2, 120)
    scenario(go, **fax())


def test_modem_is_started_again():
    async def go(fake):
        await until(registered)
        os.system("pkill -x dmodemd")
        await until(lambda: not registered() or os.system("pgrep -x dmodemd >/dev/null") == 0, 30)
        await asyncio.sleep(11)
        fake.attachments = {"a.png": png(sample())}
        await fake.say("!fax 3001", channel="30", files=["a.png"])
        await until(lambda: "Fax to 3001 was delivered." in fake.texts, 90)
    scenario(go, **fax())
