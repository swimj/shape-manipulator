"""Private, monotonic measurements for one hosted Chief launch."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from . import launchd


def sample(home: Path, step: str, started: float) -> None:
    """The status and kickstart callers can be separate processes from the host."""
    end = time.monotonic()
    try:
        launchd._replace_file(home / f".chief-{step}", json.dumps([started, end]).encode())
    except OSError:
        pass


class Timings:
    def __init__(self, start: float | None = None):
        self.start = start if start is not None else time.monotonic()
        self.ms: dict[str, float] = {}
        self.boot: tuple[Path, int] | None = None

    def elapsed(self, step: str, started: float) -> None:
        self.ms[step] = round((time.monotonic() - started) * 1000, 3)

    @contextmanager
    def measure(self, step: str):
        started = time.monotonic()
        try:
            yield
        finally:
            self.elapsed(step, started)

    def opening(self, home: Path) -> None:
        # Context only. Never use a sample to choose a conversation or authorize a launch.
        for step in ("stopped_status", "host_connect"):
            try:
                fd = os.open(home / f".chief-{step}", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as f:
                    start, end = json.loads(f.read(128))
                if (type(start) is float and type(end) is float and 0 <= start <= end <= time.monotonic()
                        and end - start < 120
                        and (self.start - 15 <= end <= self.start if step == "stopped_status"
                             else start <= self.start <= end)):
                    self.ms[step] = round((end - start) * 1000, 3)
            except (OSError, ValueError, TypeError):
                pass

    def save(self) -> None:
        if self.boot is None:
            return
        db, launch_id = self.boot
        self.opening(db.parent)
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, isolation_level=None)) as conn:
                conn.execute("UPDATE chief_launches SET record=json_insert(record, '$.timings_ms', json(?)) "
                             "WHERE id=?", (json.dumps(self.ms), launch_id))
        except (OSError, sqlite3.Error, ValueError):
            pass  # Diagnostics must never stop a conversation.
