"""Upgrade the pinned install to the newest release tag and refresh its LaunchAgents."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, nullcontext
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib.metadata import version
from pathlib import Path

from . import agents, chief_copy, command_log, config, implementer, launchd, server_restart
from .core import record_hold
from .store import Store, utc_iso

REPO = "https://github.com/swimj/shape-manipulator"
_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def latest_tag() -> str:
    out = subprocess.run(["git", "ls-remote", "--tags", "--refs", REPO],
                         check=True, capture_output=True, text=True).stdout
    tags = [ref.rsplit("/", 1)[1] for ref in (line.split()[1] for line in out.splitlines())]
    found = [(tuple(map(int, m.groups())), tag) for tag in tags if (m := _TAG.match(tag))]
    if not found:
        raise RuntimeError(f"no vX.Y.Z tags at {REPO}")
    return max(found)[1]


def _parse(v: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", v)[:3])


def upgrade() -> int:
    started = time.monotonic_ns()
    installed = version("shape-manipulator")
    tag = latest_tag()
    if _parse(tag) <= _parse(installed):
        print(f"sm {installed} is current (latest release {tag}).")
        return prepare_instances()
    print(f"Upgrading sm {installed} -> {tag}")
    with server_restart.pending_marks(managed_instances()):
        subprocess.run(["uv", "tool", "install", "--reinstall", f"git+{REPO}@{tag}"], check=True)
        # exec keeps the marks active until the new release restarts each server.
        sm = shutil.which("sm") or sys.argv[0]
        os.execve(sm, [sm, "upgrade", "--finish"], {**os.environ, command_log.UPGRADE_START_ENV: str(started)})
    return 1


def managed_instances() -> list[Path]:
    homes = [config.root() / name for name in config.instances()]
    return [home for home in homes if launchd.job_installed(home, "*")]


def configured_homes() -> list[Path]:
    return [config.home()] if os.environ.get("SM_HOME") else [config.root() / name for name in config.instances()]


def _request_hold_review(store: Store, days: int, now: datetime) -> None:
    if store.query_one("SELECT 1 FROM events WHERE kind = 'hold_review_requested'"):
        return
    review, explicit = [], []
    for row in store.query("""
        SELECT i.*, e.actor, e.ts, json_extract(e.payload, '$.revisit_kind') AS recorded_kind
        FROM items i JOIN events e ON e.seq = i.updated_seq
        WHERE i.state = 'held' AND i.revisit_kind = 'interval' AND i.revisit_due_seq IS NULL
        ORDER BY i.created_seq
    """):
        # Justin identified these two waits as time to develop his own judgment.
        words = re.sub(r"[^a-z]+", " ", f"{row['text']} {row['note']}".lower())
        named = re.search(r"\b(smart release proposals?|chief as (?:an )?entity)\b", words)
        # Old chief events did not say whether the interval was supplied. Protect
        # custom dates and let the shaper check the wording on default intervals.
        custom = (row["actor"] == "human:chief" and row["recorded_kind"] is None
                  and datetime.fromisoformat(row["revisit_at"]) - datetime.fromisoformat(row["ts"])
                  != timedelta(days=days))
        if named or custom or "experiment" in json.loads(row["labels"]):
            explicit.append(row["updated_seq"])
        elif row["revisit_at"] > utc_iso(now):
            review.append(row["updated_seq"])
    store.append("hold_review_requested", actor="system:upgrade", subject="intake",
                 payload={"hold_seqs": review, "explicit_seqs": explicit})


def _prepare_holds(cfg: config.Config) -> int:
    if not cfg.db_path.exists():
        return 0
    with closing(Store(cfg.db_path)) as store, store.transaction():
        items = store.query("SELECT id, note FROM items WHERE state = 'held' AND revisit_at IS NULL ORDER BY created_seq")
        now = datetime.now(UTC)
        for item in items:
            record_hold(store, "system:upgrade", item["id"], item["note"], now, cfg.policy["hold_revisit_days"])
        _request_hold_review(store, cfg.policy["hold_revisit_days"], now)
        return len(items)


def _prepare(home: Path, *, wait: bool, shaper_locked: bool = False) -> int:
    try:
        cfg = config.load(home / "config.toml")
        config.ensure_reviewer_token(cfg, home, wait=wait)
        if home.name == "sm-dev" and "merge_policy" not in cfg.project:
            with config.edit_config(home / "config.toml", wait=wait) as doc:
                if doc.get("policy", {}).get("handoff_lanes", 1) == 1:
                    doc.setdefault("project", {}).setdefault("merge_policy", "auto")
    except (OSError, ValueError) as exc:
        print(f"{home.name}: could not load configuration: {exc}", file=sys.stderr)
        return 1
    from .policy_cleanup import notice

    notice(home, cfg)
    if warning := cfg.packet_choice({}).get("guide_warning"):
        print(f"{home.name}: {warning}", file=sys.stderr)
    failed = False
    try:
        if count := _prepare_holds(cfg):
            print(f"{home.name}: scheduled revisits for {count} undated intake holds")
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"{home.name}: could not prepare intake holds: {exc}", file=sys.stderr)
        failed = True
    if cfg.project.get("repo_path"):
        try:
            # A managed restart already holds the shaper lock. Standalone upgrades
            # must also leave the checkout untouched throughout a running pass.
            with nullcontext() if shaper_locked else agents.locked(home, "shaper", wait=wait):
                result = chief_copy.refresh(cfg, home, wait=wait)
                chief_copy.prepare_shaper(cfg, home, revision=result["commit"])
            print(f"{home.name}: chief and shaper copies at {result['commit']}")
        except agents.LockBusy:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"{home.name}: could not refresh project copies: {exc}", file=sys.stderr)
            failed = True
    if agents.is_app_server(cfg):
        try:
            implementer.settings(cfg, home, wait=wait)
        except agents.LockBusy:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"{home.name}: could not prepare implementer settings: {exc}. Retry with sm config.", file=sys.stderr)
            failed = True
    return int(failed)


def prepare_instances() -> int:
    result = 0
    for home in configured_homes():
        result |= _prepare(home, wait=True)
    return result


def finish(poll: float = 10.0) -> int:
    managed = managed_instances()
    preparations = {home: partial(_prepare, home, wait=False, shaper_locked=home in managed)
                    for home in configured_homes()}
    result = 0
    if launchd.job_installed(config.root(), "client"):
        try:
            launchd.install_client(upgrading=True)
        except (agents.LockBusy, OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"Could not refresh client service: {exc}", file=sys.stderr)
            result = 1
    return result | server_restart.restart_servers(managed, refresh_jobs=True, preparations=preparations, poll=poll)
