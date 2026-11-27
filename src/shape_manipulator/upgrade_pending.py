"""Transient dispatch pauses owned by local upgrade processes."""

import os
import time
from pathlib import Path


_PREFIX = "upgrade-pending."
_MAX_AGE = 24 * 60 * 60
PAUSED = "Upgrade pending. Dispatch is paused."


def mark(home: Path) -> Path:
    # exec into the new sm keeps the PID. Overlapping upgrades clear only their own marks.
    path = home / "locks" / f"{_PREFIX}{os.getpid()}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


def is_pending(home: Path) -> bool:
    cutoff = time.time() - _MAX_AGE
    for path in (home / "locks").glob(f"{_PREFIX}*"):
        try:
            pid = int(path.name.removeprefix(_PREFIX))
            if pid > 0 and path.stat().st_mtime >= cutoff:
                os.kill(pid, 0)
                return True
        except (FileNotFoundError, ProcessLookupError, ValueError, OverflowError):
            continue
        except PermissionError:
            return True  # The owner exists, even if we cannot signal it.
    return False
