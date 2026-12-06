#!/usr/bin/env python3
"""Generate the tiny placeholder PNG assets referenced by Package.appxmanifest.

Run from anywhere: ``python xbox-receiver/tools/generate_assets.py``.
Only uses the Python standard library so it also works on a clean Windows box.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

ASSETS = Path(__file__).resolve().parent.parent / "Assets"

BG = (11, 15, 20)
ACCENT = (124, 231, 177)
DARK_ACCENT = (32, 70, 58)
WHITE = (236, 242, 246)
MUTED = (124, 139, 153)


def _png(path: Path, width: int, height: int, pixel) -> None:
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # filter type: none
        for x in range(width):
            rows.extend(pixel(x, y))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png)


def tile(width: int, height: int):
    """Dark tile with a bright equalizer-ish accent and a small horizon line."""

    def pixel(x: int, y: int) -> tuple[int, int, int]:
        margin = max(2, min(width, height) // 12)
        if x < margin or y < margin or x >= width - margin or y >= height - margin:
            return BG
        # Baseline.
        if int(height * 0.62) <= y <= int(height * 0.62) + max(2, height // 70):
            return DARK_ACCENT
        # Four vertical bars.
        bar_count = 4
        bar_w = max(2, width // 18)
        gap = max(2, width // 28)
        total = bar_count * bar_w + (bar_count - 1) * gap
        start = (width - total) // 2
        for index in range(bar_count):
            bx = start + index * (bar_w + gap)
            height_frac = (0.18, 0.34, 0.26, 0.42)[index]
            top = int(height * (0.62 - height_frac))
            if bx <= x < bx + bar_w and top <= y < int(height * 0.62):
                return ACCENT if index % 2 == 0 else WHITE
        return BG

    return pixel


def wide(width: int, height: int):
    base = tile(width, height)

    def pixel(x: int, y: int) -> tuple[int, int, int]:
        # Add a muted "GTAR" style underline block on the right third.
        if width * 0.62 <= x <= width * 0.9 and int(height * 0.78) <= y <= int(
            height * 0.80
        ):
            return MUTED
        return base(x, y)

    return pixel


def splash(width: int, height: int):
    base = tile(width, height)

    def pixel(x: int, y: int) -> tuple[int, int, int]:
        cx, cy = width // 2, int(height * 0.55)
        radius = min(width, height) // 5
        dx, dy = x - cx, y - cy
        if radius - 4 <= max(abs(dx), abs(dy)) <= radius:
            return ACCENT
        return base(x, y)

    return pixel


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    targets = (
        ("StoreLogo.png", 50, 50, tile),
        ("Square44x44Logo.png", 44, 44, tile),
        ("Square150x150Logo.png", 150, 150, tile),
        ("Square310x310Logo.png", 310, 310, tile),
        ("Wide310x150Logo.png", 310, 150, wide),
        ("SplashScreen.png", 620, 300, splash),
    )
    for name, width, height, factory in targets:
        path = ASSETS / name
        _png(path, width, height, factory(width, height))
        print(f"wrote {path} ({width}x{height})")


if __name__ == "__main__":
    main()
