"""Check the bundled Mac icon without requiring macOS tools."""

import shutil
import struct
import subprocess
from pathlib import Path

import pytest

MACOS = Path(__file__).resolve().parents[1] / "macos"


def test_tangram_contains_all_png_sizes():
    data = (MACOS / "Tangram.icns").read_bytes()
    assert struct.unpack_from(">4sI", data) == (b"icns", len(data))

    sizes = {}
    offset = 8
    while offset < len(data):
        kind, length = struct.unpack_from(">4sI", data, offset)
        assert 8 <= length <= len(data) - offset
        payload = data[offset + 8:offset + length]
        offset += length
        if payload.startswith(b"\x89PNG\r\n\x1a\n"):
            assert payload[8:16] == b"\x00\x00\x00\rIHDR"
            assert payload[-8:-4] == b"IEND"
            assert kind not in sizes
            sizes[kind] = struct.unpack_from(">II", payload, 16)

    assert sizes == {
        b"ic04": (16, 16), b"ic11": (32, 32),
        b"ic05": (32, 32), b"ic12": (64, 64),
        b"ic07": (128, 128), b"ic13": (256, 256),
        b"ic08": (256, 256), b"ic14": (512, 512),
        b"ic09": (512, 512), b"ic10": (1024, 1024),
    }


@pytest.mark.parametrize("args", [[], ["--updates", "https://example.org/appcast.xml", "key"]])
@pytest.mark.parametrize("empty", [False, True], ids=["missing", "empty"])
def test_build_requires_icon_before_compiling(tmp_path, args, empty):
    macos = tmp_path / "macos"
    macos.mkdir()
    build = shutil.copy(MACOS / "build.sh", macos)
    if empty:
        (macos / "Tangram.icns").touch()

    result = subprocess.run([build, *args], capture_output=True, text=True)
    assert result.returncode == 1
    assert "macos/Tangram.icns is missing or empty" in result.stderr
