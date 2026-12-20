"""Content-free Claude limit observations from the two interactive chiefs."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from claude_agent_sdk import RateLimitInfo

EVENT = "chief_limit_changed"
WINDOWS = ("five_hour", "seven_day")
SDK_WINDOWS = (*WINDOWS, "seven_day_opus", "seven_day_sonnet", "overage")
STATUSES = ("allowed", "allowed_warning", "rejected")
NEAR = 80
MAX_AGE = timedelta(hours=1)
BUSY_SECONDS = .05


def _reset(value) -> int | None:
    return value if type(value) is int and 0 < value < 253402300800 else None


def _status(value) -> str:
    return value if value in STATUSES else "unknown"


def _window(percent, reset, status=None, *, fraction=False) -> dict:
    fields = {}
    if type(percent) in (int, float) and 0 <= percent <= (1 if fraction else 100):
        fields["used_percentage"] = percent * 100 if fraction else percent
    if stamp := _reset(reset):
        fields["resets_at"] = stamp
    if status is not None:
        fields["status"] = _status(status)
    return fields


def terminal(data: dict) -> dict | None:
    """Only read the subscription windows from status-line stdin."""
    if not isinstance(data, dict) or not isinstance(limits := data.get("rate_limits"), dict):
        return None
    agent = data.get("agent")
    if agent is not None and (not isinstance(agent, dict) or agent.get("name") != "chief"):
        return None
    windows = {}
    for name in WINDOWS:
        row = limits.get(name)
        if isinstance(row, dict) and (window := _window(row.get("used_percentage"), row.get("resets_at"))):
            windows[name] = window
    return {"windows": windows} if windows else None


def hosted(info: RateLimitInfo) -> dict:
    # The Python SDK models the representative window. Claude Code also sends
    # individual windows and the actual overage flag in the untyped extension.
    result = _window(info.utilization, info.resets_at, info.status, fraction=True)
    if info.rate_limit_type is not None:
        result["rate_limit_type"] = info.rate_limit_type if info.rate_limit_type in SDK_WINDOWS else "unknown"
    if info.overage_status is not None:
        result["overage_status"] = _status(info.overage_status)
    if stamp := _reset(info.overage_resets_at):
        result["overage_resets_at"] = stamp
    raw = info.raw if isinstance(info.raw, dict) else {}
    if type(using := raw.get("isUsingOverage")) is bool:
        result["is_using_overage"] = using
    windows = result["windows"] = {}
    if isinstance(unified := raw.get("unifiedWindows"), dict):
        for name in SDK_WINDOWS:
            row = unified.get(name)
            if isinstance(row, dict):
                window = _window(row.get("utilization"), row.get("resetsAt"), row.get("status"), fraction=True)
                if window:
                    windows[name] = window
    return result


def _band(row: dict) -> str:
    used = row.get("used_percentage")
    if used is None:
        return "unknown"
    return "full" if used >= 100 else "near" if used >= NEAR else "below"


def _signature(reading: dict) -> dict:
    """Ignore percentage ticks within a band, retaining actual values at changes."""
    def banded(row):
        return {**row, "used_percentage": _band(row)}

    return {**banded(reading), "windows": {k: banded(v) for k, v in reading["windows"].items()}}


def expires(at: datetime, reading: dict) -> datetime:
    deadline = at + MAX_AGE
    for row in (reading, *reading["windows"].values()):
        if reset := row.get("resets_at"):
            deadline = min(deadline, datetime.fromtimestamp(reset, UTC))
    if reset := reading.get("overage_resets_at"):
        deadline = min(deadline, datetime.fromtimestamp(reset, UTC))
    return deadline


def classify(reading: dict) -> tuple[str, bool | None]:
    """Return the subscription state and whether there is an early warning."""
    windows = reading["windows"]
    evidence = [row for name, row in windows.items() if name != "overage"]
    if reading.get("rate_limit_type") != "overage":
        evidence.append(reading)
    if reading.get("is_using_overage") or any(
            r.get("status") == "rejected" or _band(r) == "full" for r in evidence):
        return "at_limit", False
    near = any(r.get("status") == "allowed_warning" or _band(r) == "near" for r in evidence)
    unfamiliar = reading.get("rate_limit_type") == "unknown" or any(r.get("status") == "unknown" for r in evidence)
    allowed = reading.get("status") in ("allowed", "allowed_warning") and reading.get("rate_limit_type") != "overage"
    measured = all("used_percentage" in windows.get(name, {}) for name in WINDOWS)
    if not unfamiliar and (allowed or measured):
        return "not_at_limit", near
    return "unknown", True if near else None


def _changed(db, client: str, reading: dict, at: datetime) -> bool:
    previous = db.execute("SELECT ts, payload FROM events WHERE kind=? AND subject=? ORDER BY seq DESC LIMIT 1",
                          (EVENT, client)).fetchone()
    if not previous:
        return True
    last = datetime.fromisoformat(previous[0])
    if at < last:
        return False  # An overlapping invocation already committed newer evidence.
    prior = json.loads(previous[1])
    return (_signature(prior) != _signature(reading)
            or at - last >= MAX_AGE and at < expires(at, reading))


def record(path: Path, client: str, reading: dict, at: datetime) -> None:
    # Most refreshes need just an indexed read. Only import the full store on
    # a possible change, then compare again under its immediate transaction.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=BUSY_SECONDS)) as db:
        if not _changed(db, client, reading, at):
            return
    from .store import Store, utc_iso

    with closing(Store(path, initialize=False, timeout=BUSY_SECONDS)) as store, store.transaction() as db:
        if _changed(db, client, reading, at):
            store.append(EVENT, actor="system:chief-limits", subject=client, payload=reading, ts=utc_iso(at))


def main() -> None:
    try:
        at = datetime.now(UTC)
        data = sys.stdin.buffer.read(65537)
        if len(data) <= 65536 and (reading := terminal(json.loads(data))):
            record(Path(sys.argv[1]), "terminal", reading, at)
    except Exception:
        # Never block the terminal or echo any part of the input or error.
        pass


if __name__ == "__main__":
    main()
