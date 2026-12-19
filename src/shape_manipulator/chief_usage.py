"""Locate the interactive chief's Claude Code transcripts and record their usage."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from . import agents, chief_copy, chief_uploads, config, inspection
from .chief_measurements import Measurements
from .ids import new_id
from .store import Store

# Standard USD per million tokens (input, output, cache hit), checked 2026-11-27.
# Cache writes cost 1.25x input for five minutes and 2x for one hour.
# https://platform.claude.com/docs/en/about-claude/pricing
PRICES = {
    "claude-opus-5-5": (4, 20, .20),
    "claude-opus-5": (5, 25, .50),
    **{f"claude-opus-4-{n}": (5, 25, .50) for n in (5, 6, 7, 8)},
    "claude-opus-4-1": (15, 75, 1.50),
    "claude-opus-4": (15, 75, 1.50),
    "claude-sonnet-5-5": (2, 10, .10),
    "claude-sonnet-5": (2, 10, .20),
    **{name: (3, 15, .30) for name in ("claude-sonnet-4", "claude-sonnet-4-5", "claude-sonnet-4-6")},
    "claude-haiku-4-5": (1, 5, .10),
}


def _count(data: dict, key: str) -> int:
    value = data.get(key)
    return value if type(value) is int and 0 <= value < 2**63 else 0


def _usage(usage: dict) -> dict[str, int]:
    writes = _count(usage, "cache_creation_input_tokens")
    cache = usage.get("cache_creation")
    hour = min(_count(cache, "ephemeral_1h_input_tokens"), writes) if isinstance(cache, dict) else 0
    return {
        "input_tokens": _count(usage, "input_tokens"),
        "output_tokens": _count(usage, "output_tokens"),
        "cache_read_tokens": _count(usage, "cache_read_input_tokens"),
        "cache_write_tokens": writes,
        "hour_write_tokens": hour,
    }


def estimate_cost(model: str, tokens: dict) -> float | None:
    rates = PRICES.get(re.sub(r"-\d{8}$", "", model))
    if rates is None:
        return None
    base, output, hit = rates
    return (base * (tokens["input_tokens"] + 1.25 * tokens["cache_write_tokens"] + .75 * tokens["hour_write_tokens"])
            + output * tokens["output_tokens"] + hit * tokens["cache_read_tokens"]) / 1_000_000


def _code_read(block: dict, cwd: Path, code: Path) -> bool:
    name, args = block.get("name"), block.get("input")
    if name not in ("Read", "Grep", "Glob") or not isinstance(args, dict):
        return False
    path = args.get("file_path") if name == "Read" else (args.get("path") or ".")
    if not isinstance(path, str) or not path:
        return False
    try:
        target = (cwd / Path(path).expanduser()).resolve()
    except (ValueError, RuntimeError, OSError):
        return False
    # The chief workspace contains the published link and its rotating checkout slots.
    if target in (code.parent, chief_copy.launch_dir(code.parent.parent, True)):
        return name in ("Grep", "Glob")
    return target.is_relative_to(code) or any(
        target.is_relative_to(code.parent / slot) for slot in chief_copy.CHECKOUT_SLOTS
    )


class UsageDelta:
    def __init__(self, store: Store, pending: dict[str, dict]):
        self.pending = pending
        self.store = store
        self.receipts: dict[str, dict] = {}
        self.tokens = _usage({})
        self.turns = self.reads = 0
        self.cost: float | None = 0

    def previous(self, key: str) -> dict | None:
        if key in self.receipts:
            return self.receipts[key]
        if key in self.pending:
            return self.pending[key]
        row = self.store.query_one("SELECT counts FROM chief_usage_receipts WHERE id = ?", (key,))
        return json.loads(row[0]) if row else None

    def add_usage(self, key: str, msg: dict) -> bool:
        usage = msg.get("usage")
        if not isinstance(usage, dict) or not usage:
            return False
        previous = self.previous(key) or {}
        # Earlier blocks can carry provisional usage. Record only new tokens.
        counts = {k: max(n, previous.get(k, 0)) for k, n in _usage(usage).items()}
        if counts == previous:
            return False
        delta = {k: n - previous.get(k, 0) for k, n in counts.items()}
        self.receipts[key] = counts
        self.turns += int(not previous)
        for k, n in delta.items():
            self.tokens[k] += n
        cost = estimate_cost(str(msg.get("model", "")), delta)
        self.cost = None if cost is None or self.cost is None else self.cost + cost
        return True

    def assistant(self, row: dict, cwd: Path, code: Path, fallback_id: str) -> bool:
        msg = row.get("message")
        if not isinstance(msg, dict) or msg.get("model") == "<synthetic>":
            return False
        entry = row.get("uuid") or fallback_id
        response_id = msg.get("id") or row.get("requestId") or entry
        changed = self.add_usage(f"message:{response_id}", msg)
        content = msg.get("content")
        if not isinstance(content, list):
            return changed
        for index, block in enumerate(content):
            if not isinstance(block, dict) or block.get("type") != "tool_use" or not _code_read(block, cwd, code):
                continue
            tool_id = block.get("id") or f"{entry}:{index}"
            key = f"tool:{tool_id}"
            if self.previous(key) is None:
                self.receipts[key] = {}
                self.reads += 1
                changed = True
        return changed


def _timestamp(row: dict) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(row["timestamp"])
        return stamp if stamp.tzinfo is not None else None
    except (KeyError, TypeError, ValueError):
        return None


def _record_file(store: Store, stream: BinaryIO, path: Path, launch_cwd: Path, code: Path, subject: str,
                 cfg: config.Config) -> int:
    cursor = store.query_one("SELECT * FROM chief_transcript_cursors WHERE path = ?", (str(path),))
    owner = cursor["launch_cwd"] if cursor else None
    if owner and owner != str(launch_cwd):
        return 0
    start = cursor["byte_offset"] if cursor else 0
    previous = datetime.fromisoformat(cursor["last_ts"]) if cursor and cursor["last_ts"] else None
    # A resume can change the requested effort before the next usage poll.
    session = path.parent.parent.name if subject else path.stem
    launches = []
    for entry in store.query("SELECT record FROM chief_launches WHERE session_id=? ORDER BY id DESC", (session,)):
        boot = json.loads(entry[0])
        if boot.get("role_settings") and boot["running_session_check"]["status"] != "running":
            launches.append((datetime.fromisoformat(boot["launched_at"]), boot["role_settings"]))
    # On upgrade the usage cursor can already be at EOF. Backfill only the
    # measurements before that offset, leaving the interval and receipts alone.
    measurements = None if subject else Measurements(store, cfg, path)
    offset = min(start, measurements.offset) if measurements else start
    initial = offset
    stream.seek(offset)
    pending = {}
    delta = UsageDelta(store, pending)
    batches = []
    settings = None
    first = last = None
    for raw in stream:
        if not raw.endswith(b"\n"):
            break
        try:
            row = json.loads(raw)
            if not isinstance(row, dict):
                raise ValueError("expected an object")
        except (ValueError, RecursionError):
            print(f"Invalid transcript record at {path}:{offset}", file=sys.stderr)
            break
        line_offset = offset
        offset += len(raw)
        stamp = _timestamp(row)
        if measurements and line_offset >= measurements.offset:
            measurements.observe(row, line_offset, stamp)
        if line_offset < start or row.get("type") not in ("assistant", "user"):
            continue
        cwd = Path(row["cwd"]) if isinstance(row.get("cwd"), str) else launch_cwd
        if owner is None:
            # Project names can collide. Once attributed, follow that session across cwd changes.
            if not cwd.is_relative_to(launch_cwd):
                return 0
            owner = str(launch_cwd)
        if row["type"] == "assistant":
            requested = next((s for at, s in launches if not stamp or stamp >= at),
                             vars(config.ROLE_DEFAULTS["chief"]["claude"]))
            current = dict(requested)
            message = row.get("message")
            if isinstance(message, dict):
                model = inspection.public_identifier(cfg, message.get("model"), r"[\w./+~\[\]-]+")
                if model and model != "[redacted]":
                    current["model"] = model
            if settings != current and delta.receipts:
                batches.append((settings, delta, start, line_offset, first, last))
                pending.update(delta.receipts)
                delta = UsageDelta(store, pending)
                start = line_offset
                first = last = None
            settings = current
            if not delta.assistant(row, cwd, code, f"{session}:{path.stem}:{line_offset}"):
                # Copied history in a resumed transcript must not start a new interval.
                previous = None
                continue
            if stamp:
                first = first or min(previous or stamp, stamp)
                last = max(last or stamp, stamp)
        previous = stamp or previous

    if offset == initial:
        return 0
    with store.transaction() as conn:
        if measurements and offset > measurements.offset:
            measurements.save(offset)
        if offset <= start:
            return 0
        if delta.receipts:
            batches.append((settings, delta, start, offset, first, last))
        for settings, delta, start, end, first, last in batches:
            run_id = new_id("run")
            store.append("run_recorded", actor=f"chief:{run_id}", subject=subject, payload={
                "run_id": run_id, "role": "chief", "transcript": path.name,
                **settings, "from_offset": start, "through_offset": end, "receipts": delta.receipts,
                "period_start": first.isoformat() if first else None, "period_end": last.isoformat() if last else None,
                "duration_s": (last - first).total_seconds() if first and last else None,
                "num_turns": delta.turns, "code_reads": delta.reads, "cost_usd": delta.cost,
                "cost_source": "model_price_estimate" if delta.cost is not None else "unknown_model",
                **{k: n for k, n in delta.tokens.items() if k != "hour_write_tokens"},
            })
        conn.execute("INSERT OR REPLACE INTO chief_transcript_cursors (path, launch_cwd, byte_offset, last_ts)"
                     " VALUES (?, ?, ?, ?)", (str(path), owner, offset, previous.isoformat() if previous else None))
    return len(batches)


def transcript_paths(cwd: Path, pattern: str) -> Iterator[Path]:
    projects = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser() / "projects"
    slug = re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))
    # Claude suffixes a truncated project name with a runtime-specific hash.
    directory = slug if len(slug) <= 200 else slug[:200] + "-*"
    return projects.glob(f"{directory}/{pattern}")


def launch_directories(home: Path) -> tuple[Path, ...]:
    return (chief_copy.launch_dir(home, True), chief_copy.launch_dir(home, False), home.resolve() / "chief-memory")


def latest_conversation(home: Path) -> Path | None:
    """Select one interactive transcript for both --resume and its directory grant."""
    candidates = []
    for cwd in launch_directories(home):
        for path in transcript_paths(cwd, "*.jsonl"):
            try:
                candidates.append((path.stat().st_mtime_ns, path, cwd))
            except OSError:
                continue  # Unreadable or pruned after discovery.
    for _, path, cwd in sorted(candidates, reverse=True):
        chief = False
        try:
            with path.open("rb") as stream:
                for line in stream:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        continue
                    if row.get("type") == "agent-setting":
                        chief = row.get("agentSetting") == "chief"
                    if row.get("type") == "user":
                        # Project slugs can collide. Only include SDK conversations marked as chief.
                        source = row.get("entrypoint", "cli")
                        if row.get("cwd") == str(cwd) and (source == "cli" or (source == "sdk-py" and chief)):
                            return path
                        break
        except (OSError, ValueError, RecursionError):
            continue
    return None


def record(store: Store, home: Path) -> int:
    """Include sessions launched from the legacy chief-memory directory."""
    cfg = config.load_for_server(home) or config.Config()
    code = chief_copy.current(home)
    runs = 0
    with agents.locked(home, "chief-usage"):
        chief_uploads.cleanup(store)
        for cwd in launch_directories(home):
            transcripts = [(path, "") for path in sorted(transcript_paths(cwd, "*.jsonl"))]
            for meta in sorted(transcript_paths(cwd, "*/subagents/agent-*.meta.json")):
                try:
                    info = json.loads(meta.read_bytes())
                except (FileNotFoundError, ValueError):
                    continue  # Pruned, or metadata still being written.
                if isinstance(info, dict) and info.get("agentType") == "investigator":
                    transcripts.append((meta.with_suffix("").with_suffix(".jsonl"), "investigator"))
            for path, subject in transcripts:
                try:
                    stream = path.open("rb")
                except FileNotFoundError:
                    continue  # Claude pruned the session after discovery.
                with stream:
                    runs += _record_file(store, stream, path, cwd, code, subject, cfg)
    return runs
