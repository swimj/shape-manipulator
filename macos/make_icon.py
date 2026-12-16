#!/usr/bin/env python3
"""Regenerate Tangram.icns on a Mac after editing Tangram.swift."""

import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

MACOS = Path(__file__).resolve().parent
# Point size -> (1x, 2x). Equal pixel dimensions can represent distinct sizes.
TYPES = {
    16: (b"ic04", b"ic11"),
    32: (b"ic05", b"ic12"),
    128: (b"ic07", b"ic13"),
    256: (b"ic08", b"ic14"),
    512: (b"ic09", b"ic10"),
}
PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def chunk(kind, data):
    return struct.pack(">4sI", kind, len(data) + 8) + data


def render(stage):
    master = stage / "icon.png"
    subprocess.run(["xcrun", "swift", "-module-cache-path", stage / "cache",
                    MACOS / "Tangram.swift", master], check=True)
    iconset = stage / "Tangram.iconset"
    iconset.mkdir()
    images = {}
    for size, kinds in TYPES.items():
        for scale, kind in enumerate(kinds, 1):
            suffix = "" if scale == 1 else "@2x"
            image = iconset / f"icon_{size}x{size}{suffix}.png"
            pixels = size * scale
            subprocess.run(["sips", "-z", str(pixels), str(pixels), master, "--out", image],
                           stdout=subprocess.DEVNULL, check=True)
            png = image.read_bytes()
            if not png.startswith(PNG_HEADER + struct.pack(">II", pixels, pixels)):
                raise ValueError(f"Unexpected PNG dimensions for {image.name}")
            images[kind] = png

    icon = stage / "Tangram.icns"
    if shutil.which("iconutil"):
        result = subprocess.run(["iconutil", "-c", "icns", iconset, "-o", icon],
                                stderr=subprocess.DEVNULL)
        if result.returncode == 0 and icon.is_file():
            # Keep native output only when all ten PNGs survived packing.
            data = icon.read_bytes()
            if all(chunk(kind, png) in data for kind, png in images.items()):
                return icon

    body = b"".join(chunk(kind, png) for kind, png in images.items())
    icon.write_bytes(chunk(b"icns", body))
    return icon


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=MACOS) as directory:
        render(Path(directory)).replace(MACOS / "Tangram.icns")
