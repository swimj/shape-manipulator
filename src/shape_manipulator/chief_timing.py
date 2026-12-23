"""Private, monotonic measurements for one hosted Chief launch."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

from . import launchd


def sample(home: Path, step: str, started: float, *, service_start: float | None = None) -> None:
    """The status and kickstart callers can be separate processes from the host."""
    end = time.monotonic()
    try:
        launchd._replace_file(home / f".chief-{step}", json.dumps([started, end, service_start]).encode())
    except OSError:
        pass


class Timings:
    def __init__(self, start: float | None = None):
        self.start = start if start is not None else time.monotonic()
        self.ms: dict[str, float] = {}
        self.boot: tuple[Path, Path, int] | None = None
        self.probes: Future[tuple[str, list[str]]] | None = None

    def defer_probes(self, probe) -> None:
        def run():
            with self.measure("diagnostic_probes"):
                return probe()

        # Start at launch so an upgrade during the conversation cannot change
        # what we probe. Only the off-loop diagnostics writer waits for results.
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            self.probes = pool.submit(run)
        except RuntimeError:
            pass
        finally:
            pool.shutdown(wait=False)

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
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_size > 128 or info.st_mode & 0o077:
                        continue
                    start, end, service = json.loads(f.read(128))
                if not (type(start) is float and type(end) is float and 0 <= start <= end <= time.monotonic()):
                    continue
                if step == "stopped_status":
                    if not self.start - 15 <= end <= self.start:
                        continue
                    if type(service) is float and 0 <= service <= start:
                        self.ms["service_access"] = round((start - service) * 1000, 3)
                elif not start <= self.start <= end:
                    continue
                self.ms[step] = round((end - start) * 1000, 3)
            except (OSError, ValueError, TypeError):
                pass

    def save(self) -> None:
        if self.boot is None:
            return
        db, home, launch_id = self.boot
        self.opening(home)
        version, parents = "unknown", []
        if self.probes:
            try:
                version, parents = self.probes.result()
            except Exception:
                pass  # A failed probe supplies no text, including its exception.
        status = "complete" if version != "unknown" and parents else "Version or parent processes unavailable."
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, isolation_level=None)) as conn:
                conn.execute("""
                    UPDATE chief_launches
                    SET record=json_set(record, '$.timings_ms', json(?), '$.claude.version', ?,
                                        '$.parent_processes', json(?), '$.diagnostic_probes', ?)
                    WHERE id=? AND json_type(record, '$.timings_ms') IS NULL
                """, (json.dumps(self.ms), version, json.dumps(parents), status, launch_id))
        except (OSError, sqlite3.Error, ValueError):
            pass  # Diagnostics must never stop a conversation.
