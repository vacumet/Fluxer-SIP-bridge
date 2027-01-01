# SPDX-License-Identifier: GPL-2.0-or-later
"""Converts between ordinary images and fax pages.

A fax page here is T.4 one-dimensional (MH) data with the first pixel in the top bit of each
byte. Pillow's libtiff does the coding, so a page is wrapped in or taken out of a TIFF file.
"""
import io
import re
import struct

from PIL import Image, ImageOps

WIDTH = 1728           # 204 pixels per inch over the width of an A4 page
HEIGHT = 2291          # 196 lines per inch over its height
ASPECT = 196 / 204     # the lines are slightly further apart than the pixels
MARGIN = 48

TIFF_STRIP_OFFSETS, TIFF_ROWS_PER_STRIP, TIFF_STRIP_BYTES = 273, 278, 279

END_OF_PAGE = b"\x00\x10\x01\x00\x10\x01\x00\x10\x01"  # six end-of-line codes


class FaxImageError(Exception):
    pass


def encode_page(data: bytes) -> bytes:
    """Turns an image file into an A4 fax page in fine resolution."""
    try:
        with Image.open(io.BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source)
            if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
                image = image.convert("RGBA")
                paper = Image.new("RGBA", image.size, "white")
                image = Image.alpha_composite(paper, image)
            image = image.convert("L")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise FaxImageError("the file is not an image that can be read") from exc

    scale = min((WIDTH - 2 * MARGIN) / image.width, (HEIGHT - 2 * MARGIN) / (image.height * ASPECT))
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale * ASPECT)))
    image = image.resize(size, Image.Resampling.LANCZOS)

    # Text and line art stay sharp with a threshold. Photos need dithering.
    histogram = image.histogram()
    if sum(histogram[64:192]) < 0.15 * size[0] * size[1]:
        image = image.point(lambda v: 255 if v >= 150 else 0).convert("1", dither=Image.Dither.NONE)
    else:
        image = ImageOps.autocontrast(image, cutoff=1).convert("1")

    page = Image.new("1", (WIDTH, HEIGHT), 1)
    page.paste(image, ((WIDTH - size[0]) // 2, MARGIN))
    # Fax codes white as 0. Pillow stores it as 1.
    out = io.BytesIO()
    ImageOps.invert(page.convert("L")).convert("1").save(
        out, "TIFF", compression="group3", tiffinfo={TIFF_ROWS_PER_STRIP: HEIGHT}
    )
    with Image.open(io.BytesIO(out.getvalue())) as tiff:
        (offset,), (length,) = tiff.tag_v2[TIFF_STRIP_OFFSETS], tiff.tag_v2[TIFF_STRIP_BYTES]
    return out.getvalue()[offset:offset + length] + END_OF_PAGE


def count_rows(data: bytes) -> int:
    """Counts the rows of a page: the end-of-line codes up to the end of the page."""
    bits = bin(int.from_bytes(b"\x01" + data, "big"))[3:]
    rows, previous = 0, None
    for match in re.finditer("0{11,}1", bits):
        if previous is not None and match.end() - previous == 12:
            break  # two in a row end the page
        # The first code stands before the first row, if there is one.
        rows += 1 if match.start() > 0 else 0
        previous = match.end()
    return rows


def decode_page(data: bytes, fine: bool, width: int = WIDTH) -> bytes:
    """Turns a received page into a PNG file."""
    rows = count_rows(data)
    if not rows:
        raise FaxImageError("the page is empty")
    tags = [
        (256, 4, width), (257, 4, rows), (258, 3, 1), (259, 3, 3), (262, 3, 0), (266, 3, 1),
        (273, 4, 0), (277, 3, 1), (278, 4, rows), (279, 4, len(data)), (292, 4, 0),
    ]
    start = 8 + 2 + 12 * len(tags) + 4
    tags[6] = (273, 4, start)
    tiff = b"II*\0" + struct.pack("<IH", 8, len(tags))
    for tag, kind, value in tags:
        tiff += struct.pack("<HHII", tag, kind, 1, value)
    tiff += struct.pack("<I", 0) + data
    try:
        with Image.open(io.BytesIO(tiff)) as page:
            image = page.convert("1")
    except (OSError, ValueError, SyntaxError) as exc:
        raise FaxImageError("the page could not be decoded") from exc
    if not fine:
        image = image.resize((image.width, image.height * 2), Image.Resampling.NEAREST)
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()
