"""Drain dispatcher work and restart each managed server as its role locks become free."""

import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from importlib.metadata import version
from pathlib import Path

from . import agents, config, launchd, upgrade_pending


@contextmanager
def pending_marks(homes: list[Path]) -> Iterator[dict[Path, Path]]:
    with ExitStack() as cleanup:
        marks = {}
        for home in homes:
            mark = upgrade_pending.mark(home)
            cleanup.callback(mark.unlink, missing_ok=True)
            marks[home] = mark
        yield marks


def _restart(home: Path, prepare: Callable[[], int] | None) -> int:
    with ExitStack() as locks:
        for role in launchd.SERVER_LOCKS:
            locks.enter_context(agents.locked(home, role))
        result = prepare() if prepare else 0
        label = launchd.job_label(home, "serve")
        subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"], check=True)
    return result


def restart_servers(managed: list[Path], *, refresh_jobs: bool = False,
                    preparations: dict[Path, Callable[[], int]] | None = None, poll: float = 10.0) -> int:
    """Upgrades also refresh jobs and prepare configured instances, including unmanaged ones."""
    preparations = preparations or {}
    with pending_marks(managed) as marks:
        pending = dict.fromkeys([*marks, *preparations], False)
        result = 0
        while pending:
            for home, jobs_refreshed in list(pending.items()):
                what = "prepare the instance"
                try:
                    if home in marks:
                        if refresh_jobs and not jobs_refreshed:
                            what = "refresh LaunchAgents"
                            launchd.install(config.load(home / "config.toml"), home)
                            pending[home] = True
                        what = "restart the server"
                        result |= _restart(home, preparations.get(home))
                    else:
                        result |= preparations[home]()
                except agents.LockBusy as busy:
                    print(f"{home.name}: waiting to {what} ({busy})", flush=True)
                    continue
                except (ValueError, RuntimeError, subprocess.CalledProcessError, OSError) as exc:
                    print(f"{home.name}: could not {what}: {exc}", file=sys.stderr)
                    result = 1
                else:
                    if home in marks:
                        marks[home].unlink()
                        release = f" on sm {version('shape-manipulator')}" if refresh_jobs else ""
                        print(f"{home.name}: server restarted{release}", flush=True)
                        launchd.kick_dispatcher(home)
                del pending[home]
            if pending:
                time.sleep(poll)
        return result
