"""Upgrade the pinned install to the newest release tag and refresh its LaunchAgents."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from importlib.metadata import version
from pathlib import Path

from . import agents, chief_copy, command_log, config, implementer, launchd, upgrade_pending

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
    with _pending_marks():
        subprocess.run(["uv", "tool", "install", "--reinstall", f"git+{REPO}@{tag}"], check=True)
        # exec keeps the marks active until the new release restarts each server.
        sm = shutil.which("sm") or sys.argv[0]
        os.execve(sm, [sm, "upgrade", "--finish"], {**os.environ, command_log.UPGRADE_START_ENV: str(started)})
    return 1


def managed_instances() -> list[Path]:
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    homes = [config.root() / name for name in config.instances()]
    return [h for h in homes if any(agents_dir.glob(f"{launchd.job_label(h, '*')}.plist"))]


@contextmanager
def _pending_marks() -> Iterator[dict[Path, Path]]:
    with ExitStack() as cleanup:
        marks = {}
        for home in managed_instances():
            mark = upgrade_pending.mark(home)
            cleanup.callback(mark.unlink, missing_ok=True)
            marks[home] = mark
        yield marks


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


def _restart(home: Path, prepare: bool) -> int:
    with ExitStack() as locks:
        for role in launchd.SERVER_LOCKS:
            locks.enter_context(agents.locked(home, role))
        result = _prepare(home, wait=False) if prepare else 0
        label = launchd.job_label(home, "serve")
        subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"], check=True)
    return result


def finish(poll: float = 10.0) -> int:
    with _pending_marks() as marks:
        configured = configured_homes()
        # A successful refresh only needs to run once, even if the restart has to wait.
        pending = dict.fromkeys([*marks, *configured], False)
        result = 0
        while pending:
            for home, agents_refreshed in list(pending.items()):
                what = "prepare the instance"
                try:
                    if home in marks:
                        if not agents_refreshed:
                            what = "refresh LaunchAgents"
                            launchd.install(config.load(home / "config.toml"), home)
                            pending[home] = True
                        what = "restart the server"
                        result |= _restart(home, home in configured)
                    else:
                        result |= _prepare(home, wait=False)
                except agents.LockBusy as busy:
                    print(f"{home.name}: waiting to {what} ({busy})", flush=True)
                    continue
                except (ValueError, RuntimeError, subprocess.CalledProcessError, OSError) as exc:
                    print(f"{home.name}: could not {what}: {exc}", file=sys.stderr)
                    result = 1
                else:
                    if home in marks:
                        marks[home].unlink()
                        print(f"{home.name}: server restarted on sm {version('shape-manipulator')}", flush=True)
                        launchd.kick_dispatcher(home)
                del pending[home]
            if pending:
                time.sleep(poll)
        return result
