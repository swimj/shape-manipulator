"""Upgrade the pinned install to the newest release tag and refresh its LaunchAgents."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from importlib.metadata import version
from pathlib import Path

from . import agents, chief_copy, config, implementer, launchd

REPO = "https://github.com/swimj/shape-manipulator"
ROLES = ["shaper", "compactor", "dispatcher", "harvester"]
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
    installed = version("shape-manipulator")
    tag = latest_tag()
    if _parse(tag) <= _parse(installed):
        print(f"sm {installed} is current (latest release {tag}).")
        return prepare_instances()
    print(f"Upgrading sm {installed} -> {tag}")
    subprocess.run(["uv", "tool", "install", "--reinstall", f"git+{REPO}@{tag}"], check=True)
    # The rest runs in the new code, so the LaunchAgents match the new release.
    sm = shutil.which("sm") or sys.argv[0]
    os.execv(sm, [sm, "upgrade", "--finish"])
    return 1


def managed_instances() -> list[Path]:
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    homes = [config.root() / name for name in config.instances()]
    return [h for h in homes if any((agents_dir / f"{label}.plist").exists()
                                    for label in launchd.definitions(config.load(h / "config.toml"), h))]


def _when_idle(home: Path, what: str, step, poll: float) -> None:
    while True:
        try:
            return step()
        except agents.LockBusy as busy:
            print(f"{home.name}: waiting to {what} ({busy})")
            time.sleep(poll)


def prepare_instances() -> int:
    homes = [config.home()] if os.environ.get("SM_HOME") else [config.root() / name for name in config.instances()]
    failed = False
    for home in homes:
        try:
            cfg = config.load(home / "config.toml")
        except (OSError, ValueError) as exc:
            print(f"{home.name}: could not load configuration: {exc}", file=sys.stderr)
            failed = True
            continue
        if cfg.project.get("transition"):
            try:
                result = chief_copy.refresh(cfg, home)
                print(f"{home.name}: chief copy at {result['commit']}")
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"{home.name}: could not refresh chief copy: {exc}", file=sys.stderr)
                failed = True
        try:
            if agents.is_app_server(cfg):
                implementer.settings(cfg, home)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"{home.name}: could not pin implementer settings: {exc}. Retry with sm config.", file=sys.stderr)
            failed = True
    return int(failed)


def finish(poll: float = 10.0) -> int:
    result = prepare_instances()
    for home in managed_instances():
        cfg = config.load(home / "config.toml")
        label = next(label for label in launchd.definitions(cfg, home) if label.endswith(".serve"))

        def restart() -> None:
            with ExitStack() as locks:
                for role in ROLES:
                    locks.enter_context(agents.locked(home, role))
                subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"], check=True)

        _when_idle(home, "refresh LaunchAgents", lambda: launchd.install(cfg, home), poll)
        _when_idle(home, "restart the server", restart, poll)
        print(f"{home.name}: server restarted on sm {version('shape-manipulator')}")
    return result
