"""Drain dispatcher work and restart each managed server as its role locks become free."""

import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from importlib.metadata import version
from pathlib import Path

from . import agents, chief_attach, config, launchd, upgrade_pending


@contextmanager
def pending_marks(homes: list[Path]) -> Iterator[dict[Path, Path]]:
    with ExitStack() as cleanup:
        marks = {}
        for home in homes:
            mark = upgrade_pending.mark(home)
            cleanup.callback(mark.unlink, missing_ok=True)
            marks[home] = mark
        yield marks


def _restart(home: Path, prepare: Callable[[], int] | None, *, quiet: bool) -> int:
    with ExitStack() as locks:
        for role in launchd.SERVER_LOCKS:
            locks.enter_context(agents.locked(home, role))
        result = prepare() if prepare else 0
        label = launchd.job_label(home, "serve")
        subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"],
                       check=True, capture_output=quiet)
    return result


def _upgrade_chief(home: Path) -> None:
    """Ask once after the new server is in place. The chief host never holds up the upgrade."""
    try:
        reply = chief_attach.query(home, "upgrade", sm_version=version("shape-manipulator"))
        if reply == {}:  # Hosts with only the original handover reject unknown fields.
            reply = chief_attach.query(home, "upgrade")
        if reply is None or reply.get("type") == "current":
            return
        if reply.get("type") == "ended" and reply.get("reason") == "upgrade":
            print(f"{home.name}: idle chief host stopped. The Mac app will resume the conversation on the new version.", flush=True)
            return
        reason = reply.get("reason")
        if (reply.get("type") != "refused"
                or reason not in ("turn running", "approval pending", "still starting", "already stopping")):
            # A host predating handovers silently closes an unknown request.
            # Status is diagnostic only. Never follow it with a Stop.
            status = chief_attach.query(home, "status")
            if not status or not status.get("running"):
                print(f"{home.name}: could not confirm chief host handover. Check chief-host --status.", flush=True)
                return
            reason = "host does not support upgrade handover"
            if status.get("pending"):
                reason += ", approval pending"
            elif status.get("busy"):
                reason += ", turn running"
    except OSError:
        print(f"{home.name}: could not reach the chief host for upgrade. Check chief-host --status.", flush=True)
        return
    print(f"{home.name}: chief host is still on the old version ({reason})", flush=True)


def restart_servers(managed: list[Path], *, refresh_jobs: bool = False,
                    preparations: dict[Path, Callable[[], int]] | None = None, poll: float = 10.0,
                    quiet: bool = False) -> int:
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
                            launchd.install(config.load(home / "config.toml"), home, upgrading=True)
                            pending[home] = True
                        what = "restart the server"
                        result |= _restart(home, preparations.get(home), quiet=quiet)
                    else:
                        result |= preparations[home]()
                except agents.LockBusy as busy:
                    if not quiet:
                        print(f"{home.name}: waiting to {what} ({busy})", flush=True)
                    continue
                except (ValueError, RuntimeError, subprocess.CalledProcessError, OSError) as exc:
                    if not quiet:
                        print(f"{home.name}: could not {what}: {exc}", file=sys.stderr)
                    result = 1
                else:
                    if home in marks:
                        marks[home].unlink()
                        release = f" on sm {version('shape-manipulator')}" if refresh_jobs else ""
                        if not quiet:
                            print(f"{home.name}: server restarted{release}", flush=True)
                        launchd.kick_dispatcher(home)
                    if refresh_jobs:
                        _upgrade_chief(home)
                del pending[home]
            if pending:
                time.sleep(poll)
        return result
