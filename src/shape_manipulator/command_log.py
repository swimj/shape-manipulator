"""Bounded, per-instance operational history for the sm CLI."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .config import CHIEF_PERMISSION_MODES, RESEARCH_AGENTS
from .ids import is_handle
from .store import now_iso

FILENAME = "commands.jsonl"
MAX_BYTES = 256 * 1024
CALLER_ENV = "_SM_CALLER"
UPGRADE_START_ENV = "_SM_UPGRADE_START_NS"
UNLOGGED_COMMANDS = {"client", "instances", "serve", "check-shaper", "tick", "record-chief", "dispatch", "harvest",
                     "check-merges", "complete-merges", "collect", "heartbeat", "snapshot", "notices", "merges"}
REDACTED = "[redacted]"
# These fields have choices enforced by the CLI parser.
CHOICE_FIELDS = {
    "handin": {"action"},
    "service": {"action"},
    "context": {"action"},
    "research-thread": {"action"}, "decide": {"action"}, "call": {"handle", "role"}, "config": {"key"}, "mcp-config": {"role"}, "spend": {"by"},
}
PUBLIC_SETTINGS = {
    "merge_policy": ("review", "auto"), "project.merge_policy": ("review", "auto"),
    "policy.chief_permission_mode": CHIEF_PERMISSION_MODES,
    "policy.chief_shell": ("true", "false"),
    "policy.chief_live_notices": ("true", "false"),
    "policy.auto_answer_questions": ("true", "false"),
    "policy.shape_on_request": ("true", "false"),
    "policy.max_hands_on": ("none",),
    "policy.max_pending_proposals": ("none",),
    "policy.research_agent": RESEARCH_AGENTS,
    "implementer.reasoning_effort": ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
    "implementer.service_tier": ("default", "priority", "fast", "flex"),
}


def from_chief() -> bool:
    return os.environ.get(CALLER_ENV) == "chief"


def _arguments(args: argparse.Namespace, code: int) -> dict:
    """Keep typed options and parser choices. Free-form input is private by default."""
    result = {}
    for key, value in vars(args).items():
        if key.startswith("_") or key in {"instance", "func", "command"}:
            continue
        if value is None or value is False or value == []:
            continue
        if key == "packet" and args.command == "land":
            # Keep the usual single-packet history. A list may contain private links.
            value = value[0] if len(value) == 1 else REDACTED
        numeric_option = key in {"after", "last", "days", "timeout", "port"} and type(value) is int
        if args.command == "config" and key == "batch" and hasattr(args, "_edits"):
            result[key] = [_arguments(argparse.Namespace(command="config", key=name, **edit), code)
                           for name, edit in args._edits.items()]
        elif args.command == "config" and key == "remove" and hasattr(args, "_edits"):
            result[key] = list(args._edits)  # Only after matching public cleanup candidates.
        elif args.command == "config" and key == "key" and value.startswith("routes."):
            result[key] = "routes.[redacted]"
        elif key in CHOICE_FIELDS.get(args.command, ()) or type(value) is bool or (numeric_option and value.bit_length() <= 63):
            result[key] = value
        elif args.command == "config" and key == "value" and value in PUBLIC_SETTINGS.get(args.key, ()):
            result[key] = value
        elif key == "packet" and code == 0 and (
            is_handle(value.lower()) or re.fullmatch(r"pkt_[0-9A-HJKMNP-TV-Z]{26}", value)
        ):
            result[key] = value
        elif args.command == "link" and key == "pr" and code == 0 and re.fullmatch(r"[0-9]{1,10}", value):
            result[key] = value
        else:
            result[key] = REDACTED
    return result


@contextmanager
def _lock(home: Path, mode: int) -> Iterator[None]:
    # The directory inode stays put across rotations. Readers create no files.
    directory = os.open(home / "locks", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, mode)
        yield
    finally:
        os.close(directory)


def _open(path: Path, flags: int) -> int:
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("Expected a regular command log")
    return fd


def _append(home: Path, line: bytes) -> None:
    if not (home / "config.toml").is_file():
        return
    (home / "locks").mkdir(exist_ok=True)
    path = home / FILENAME
    with _lock(home, fcntl.LOCK_EX):
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Expected a regular command log")
            if info.st_size + len(line) + 1 > MAX_BYTES:
                path.replace(home / (FILENAME + ".1"))
        with os.fdopen(_open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND), "a+b") as log:
            size = os.fstat(log.fileno()).st_size
            # A killed writer can leave a partial line. Keep the next record readable.
            if size and os.pread(log.fileno(), 1, size - 1) != b"\n":
                log.write(b"\n")
            log.write(line)


def record(args: argparse.Namespace, homes: list[Path], started_ns: int, code: int, error: str | None) -> None:
    arguments = _arguments(args, code)
    if args.command == "upgrade" and getattr(args, "finish", False):
        inherited = os.environ.get(UPGRADE_START_ENV, "")
        if inherited.isascii() and inherited.isdigit() and len(inherited) <= 20 and 0 < int(inherited) <= started_ns:
            started_ns = int(inherited)
            arguments.pop("finish")
    row = {"ts": now_iso(), "command": args.command, "args": arguments, "exit_code": code,
           "duration_s": round((time.monotonic_ns() - started_ns) / 1e9, 6),
           "error": (error or f"Command exited with status {code}") if code else None}
    if os.environ.get(CALLER_ENV) in ("chief", "app"):
        row["caller"] = os.environ[CALLER_ENV]
    line = (json.dumps(row, separators=(",", ":")) + "\n").encode()
    for home in homes:
        try:
            _append(home, line)
        except OSError:
            continue  # An unavailable instance must not hide the upgrade from the others.


def recent(home: Path, command: str | None, limit: int | None) -> list[dict]:
    records = []
    try:
        with _lock(home, fcntl.LOCK_SH):
            for name in (FILENAME, FILENAME + ".1"):
                try:
                    with os.fdopen(_open(home / name, os.O_RDONLY), "rb") as f:
                        lines = f.read(MAX_BYTES).splitlines()
                except FileNotFoundError:
                    continue
                for line in reversed(lines):
                    try:
                        row = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(row, dict) or not isinstance(row.get("command"), str):
                        continue
                    if command is None or row["command"] == command:
                        records.append(row)
                        if len(records) == limit:
                            return records
    except FileNotFoundError:
        pass  # Instances without history have no lock directory yet.
    return records
