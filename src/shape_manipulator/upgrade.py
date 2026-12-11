"""Upgrade the pinned install to the newest release tag and refresh its LaunchAgents."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from functools import partial
from importlib.metadata import version
from pathlib import Path

from . import agents, chief_copy, command_log, config, implementer, launchd, server_restart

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


def _prepare(home: Path, *, wait: bool) -> int:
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
    failed = False
    if cfg.project.get("transition"):
        try:
            result = chief_copy.refresh(cfg, home, wait=wait)
            print(f"{home.name}: chief copy at {result['commit']}")
        except agents.LockBusy:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"{home.name}: could not refresh chief copy: {exc}", file=sys.stderr)
            failed = True
    if agents.is_app_server(cfg):
        try:
            implementer.settings(cfg, home, wait=wait)
        except agents.LockBusy:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"{home.name}: could not pin implementer settings: {exc}. Retry with sm config.", file=sys.stderr)
            failed = True
    return int(failed)


def prepare_instances() -> int:
    result = 0
    for home in configured_homes():
        result |= _prepare(home, wait=True)
    return result


def finish(poll: float = 10.0) -> int:
    preparations = {home: partial(_prepare, home, wait=False) for home in configured_homes()}
    return server_restart.restart_servers(managed_instances(), refresh_jobs=True, preparations=preparations, poll=poll)
