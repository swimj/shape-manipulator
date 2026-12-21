"""Carry sm hand-ins from an offline shell to the existing instance socket.

The stdio adapter forwards bytes to one fixed endpoint. It never opens a
submitted document or supplies credentials. A short atomic FIFO write names
each independent exchange so a dead sender can't corrupt the next upload.
"""

from __future__ import annotations

import json
import os
import re
import select
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from . import handin_files, handoff_socket, inspection
from .core import HandleError

INBOX = ".sm-handoff"
LIMIT = handoff_socket.WIRE_LIMIT + 1 + handin_files.MAX_TOTAL_BYTES


@contextmanager
def _pipe(directory: int, name: str, mode: int = os.O_RDWR):
    # Scratch is untrusted, including after a terminal or app resume.
    fd = os.open(name, mode | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISFIFO(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise HandleError("Expected a private research hand-in pipe")
        yield fd
    finally:
        os.close(fd)


def _read(fd: int, size: int, deadline: float) -> bytes:
    data = bytearray()
    while len(data) < size:
        if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
            raise TimeoutError("Research hand-in timed out")
        chunk = os.read(fd, min(65536, size - len(data)))
        if not chunk:
            raise ConnectionError("Truncated research hand-in frame")
        data.extend(chunk)
    return bytes(data)


def _write(fd: int, data: bytes, deadline: float) -> None:
    remaining = memoryview(data)
    while remaining:
        if not select.select([], [fd], [], max(0, deadline - time.monotonic()))[1]:
            raise TimeoutError("Research hand-in timed out")
        remaining = remaining[os.write(fd, remaining):]


def submit(scratch: Path, data: bytes) -> bytes:
    with handin_files.transfer_resources() as resources:
        try:
            directory = Path(resources.enter_context(TemporaryDirectory(dir=scratch, prefix=".send-")))
            for name in ("request", "reply"):
                os.mkfifo(directory / name, 0o600)
            parent = resources.enter_context(inspection.open_readonly(directory, directory=True))
            request = resources.enter_context(_pipe(parent, "request"))
            reply = resources.enter_context(_pipe(parent, "reply"))
            with inspection.open_readonly(scratch, directory=True) as base, _pipe(base, INBOX, os.O_WRONLY) as inbox:
                os.write(inbox, directory.name.encode() + b"\n")
        except OSError:
            raise HandleError("Cannot open the research hand-in pipes. Check that the thread is open and joined.") from None
        deadline = time.monotonic() + handoff_socket.UPLOAD_TIMEOUT + 10
        _write(request, len(data).to_bytes(4) + data, deadline)
        size = int.from_bytes(_read(reply, 4, deadline))
        if size > 4096:
            raise ValueError("Invalid research hand-in response")
        return _read(reply, size, deadline)


def _forward(root: Path, name: str) -> None:
    with (inspection.open_readonly(root / "tmp" / name, directory=True) as directory,
          _pipe(directory, "request") as request, _pipe(directory, "reply") as reply):
        deadline = time.monotonic() + handoff_socket.UPLOAD_TIMEOUT
        size = int.from_bytes(_read(request, 4, deadline))
        if size > LIMIT:
            raise ValueError("Research hand-in too large")
        data = _read(request, size, deadline)
        header, sep, files = data.partition(b"\n")
        if not sep or len(header) > handoff_socket.WIRE_LIMIT:
            raise ValueError("Invalid research hand-in")
        try:
            result = handoff_socket.exchange(handoff_socket.path(root.parent.parent), header, files)
        except HandleError as exc:
            result = json.dumps({"error": str(exc)}).encode()
        except (ValueError, OSError, RecursionError):
            result = json.dumps({"error": handoff_socket.UNCERTAIN}).encode()
        _write(reply, len(result).to_bytes(4) + result, time.monotonic() + 5)


def serve(root: Path) -> None:
    with (inspection.open_readonly(root / "tmp", directory=True) as scratch,
          _pipe(scratch, INBOX) as inbox):
        os.set_blocking(inbox, True)
        with open(inbox, "rb", closefd=False) as messages:
            while line := messages.readline(128):
                if re.fullmatch(rb"\.send-[a-z0-9_]+\n", line):
                    try:
                        _forward(root, line.strip().decode())
                    except (OSError, ValueError):
                        continue  # Abandoned or malformed request.


def start(root: Path) -> None:
    if (root / "tmp" / INBOX).is_fifo():
        threading.Thread(target=serve, args=(root,), daemon=True).start()
