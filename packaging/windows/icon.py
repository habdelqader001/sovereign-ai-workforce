#!/usr/bin/env python3
"""Draws the app's icon (the dashboard's mark on its accent colour) as a Windows .ico file.

    packaging/windows/icon.py app.ico           the app's icon
    packaging/windows/icon.py dim.ico --dim     the same without colour, for "the dashboard is not running"
    packaging/windows/icon.py small.png         the icon in the corner of the installer
    packaging/windows/icon.py side.png          the picture at the side of its last page

The mark and its colours are those of packaging/mac/icon.swift. Standard library only.
"""
from __future__ import annotations

import struct
import sys
import zlib
from typing import Tuple

SIZES = (16, 20, 24, 32, 40, 48, 64, 256)
COLOURS = ((0x66, 0x73, 0xEE), (0x41, 0x4C, 0xC4))            # top and bottom of the plate
GREYS = ((0x9A, 0x9E, 0xA8), (0x74, 0x78, 0x82))
TOP, LEFT, RIGHT, MIDDLE = (12.0, 7.6), (7.8, 16.0), (16.2, 16.0), (12.0, 11.7)       # one node on top of two, on a 24 grid


def _plate(x: float, y: float, size: float) -> float:
    """How far this point is outside the rounded plate (negative: inside), in pixels."""
    half, corner = size * 0.47, size * 0.21
    dx, dy = abs(x - size / 2) - (half - corner), abs(y - size / 2) - (half - corner)
    return (max(dx, 0.0) ** 2 + max(dy, 0.0) ** 2) ** 0.5 + min(max(dx, dy), 0.0) - corner


def _line(x: float, y: float, a: Tuple[float, float], b: Tuple[float, float]) -> float:
    vx, vy = b[0] - a[0], b[1] - a[1]
    along = max(0.0, min(1.0, ((x - a[0]) * vx + (y - a[1]) * vy) / (vx * vx + vy * vy)))
    return ((x - a[0] - along * vx) ** 2 + (y - a[1] - along * vy) ** 2) ** 0.5


def framed(size: int, inside: int) -> bytes:
    """The icon with nothing around it, in the middle of a larger square."""
    pixels, edge = draw(inside), (size - inside) // 2
    rows = b"".join(bytes(4 * edge) + pixels[row * inside * 4:(row + 1) * inside * 4] + bytes(4 * (size - inside - edge)) for row in range(inside))
    return bytes(4 * size * edge) + rows + bytes(4 * size * (size - inside - edge))


def draw(size: int, colours=COLOURS, height: int = 0) -> bytes:
    """The picture as rows of red, green, blue, opacity, from the top. With a height it is not an icon but fills that space."""
    plain, high = bool(height), height or size
    unit = size * (0.0485 if size > 32 else 0.054)             # the mark is a little larger where there are few pixels
    out = bytearray()
    for row in range(high):
        share = row / max(1, high - 1)
        ground = [colours[0][i] + (colours[1][i] - colours[0][i]) * share for i in range(3)]
        for column in range(size):
            px, py = column + 0.5, row + 0.5
            solid = 1.0 if plain else max(0.0, min(1.0, 0.5 - _plate(px, py, size)))
            x, y = (px - size / 2) / unit + 12, (py - high / 2) / unit + 11.8
            lines = min(_line(x, y, MIDDLE, end) for end in (TOP, LEFT, RIGHT)) - 0.675
            nodes = min(((x - n[0]) ** 2 + (y - n[1]) ** 2) ** 0.5 for n in (TOP, LEFT, RIGHT)) - 1.9
            white = max(0.0, min(1.0, 0.5 - min(lines, nodes) * unit))
            out += bytes(int(round(c + (255 - c) * white)) for c in ground) + bytes([int(round(255 * solid))])
    return bytes(out)


def png(size: int, pixels: bytes) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    high = len(pixels) // (size * 4)
    rows = b"".join(b"\0" + pixels[row * size * 4:(row + 1) * size * 4] for row in range(high))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">2I5B", size, high, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b"")


def bitmap(size: int, pixels: bytes) -> bytes:
    """What every Windows reads for the small sizes: blue, green, red, opacity, from the bottom, and an empty mask."""
    rows = []
    for row in reversed(range(size)):
        line = bytearray(pixels[row * size * 4:(row + 1) * size * 4])
        line[0::4], line[2::4] = line[2::4], line[0::4]
        rows.append(bytes(line))
    mask = bytes(((size + 31) // 32) * 4 * size)
    return struct.pack("<3I2H6I", 40, size, size * 2, 1, 32, 0, size * size * 4 + len(mask), 0, 0, 0, 0) + b"".join(rows) + mask


def ico(colours=COLOURS) -> bytes:
    images = [(size, png(size, draw(size, colours)) if size >= 256 else bitmap(size, draw(size, colours))) for size in SIZES]
    head, at = struct.pack("<3H", 0, 1, len(images)), 6 + 16 * len(images)
    for size, data in images:
        head += struct.pack("<4B2H2I", size % 256, size % 256, 0, 0, 1, 32, len(data), at)
        at += len(data)
    return head + b"".join(data for _size, data in images)


def main() -> None:
    name = sys.argv[1].replace("\\", "/").rsplit("/", 1)[-1]
    data = {"small.png": lambda: png(147, framed(147, 107)), "side.png": lambda: png(328, draw(328, height=628))}.get(name, lambda: ico(GREYS if "--dim" in sys.argv[2:] else COLOURS))()
    with open(sys.argv[1], "wb") as handle:
        handle.write(data)


if __name__ == "__main__":
    main()
