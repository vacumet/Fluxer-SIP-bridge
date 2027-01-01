import io

import pytest
from PIL import Image, ImageChops, ImageDraw

from bridge.fax_image import HEIGHT, WIDTH, FaxImageError, count_rows, decode_page, encode_page


def png(image):
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def sample(text="Hello fax", size=(1240, 1754)):
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    draw.text((100, 100), text, fill="black", font_size=90)
    for i in range(12):
        draw.line((100, 300 + i * 60, 100 + i * 80, 300 + i * 60), fill="black", width=5)
    return image


def dark(image):
    return image.convert("L").histogram()[0] / (image.width * image.height)


def test_round_trip_keeps_black_on_white():
    page = encode_page(png(sample()))
    assert count_rows(page) == HEIGHT
    image = Image.open(io.BytesIO(decode_page(page, True)))
    assert image.size == (WIDTH, HEIGHT) and image.mode == "1"
    assert 0.005 < dark(image) < 0.1
    assert image.getpixel((5, 5)) == 255
    # The same page comes out again.
    wanted = Image.new("L", image.size, 255)
    resized = sample().convert("L")
    scale = min((WIDTH - 96) / 1240, (HEIGHT - 96) / (1754 * 196 / 204))
    resized = resized.resize((round(1240 * scale), round(1754 * scale * 196 / 204)))
    wanted.paste(resized, ((WIDTH - resized.width) // 2, 48))
    difference = ImageChops.difference(wanted.point(lambda v: 255 * (v >= 150)), image.convert("L"))
    assert dark(difference) > 0.995


def test_normal_resolution_is_stretched():
    image = Image.open(io.BytesIO(decode_page(encode_page(png(sample())), False)))
    assert image.size == (WIDTH, 2 * HEIGHT)


@pytest.mark.parametrize("mode, size", [
    ("RGBA", (300, 300)), ("LA", (50, 2000)), ("P", (3000, 40)), ("L", (1, 1)), ("CMYK", (99, 99)),
    ("I;16", (40, 40)), ("1", (40, 40))])
def test_image_kinds(mode, size):
    out = io.BytesIO()
    Image.new(mode, size).save(out, "TIFF" if mode == "CMYK" else "PNG")
    image = Image.open(io.BytesIO(decode_page(encode_page(out.getvalue()), True)))
    assert image.size == (WIDTH, HEIGHT)
    if mode in ("RGBA", "LA"):
        assert dark(image) == 0  # transparent becomes white paper


def test_photo_is_dithered():
    gradient = Image.linear_gradient("L").resize((800, 1100))
    image = Image.open(io.BytesIO(decode_page(encode_page(png(gradient)), True)))
    assert 0.3 < dark(image) < 0.7


@pytest.mark.parametrize("data", [b"", b"not an image", png(sample())[:200]])
def test_unreadable_files(data):
    with pytest.raises(FaxImageError):
        encode_page(data)
    with pytest.raises(FaxImageError):
        decode_page(b"", True)
