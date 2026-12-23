"""Bring back a missing hosted conversation from the instance's login server."""

import asyncio
import logging
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path

from . import agents, chief_attach as wire, launchd, upgrade_pending

CHECK_SECONDS = 5
KICK_TIMEOUT = 15
STABLE_SECONDS = 30
log = logging.getLogger(__name__)


def failed(record: dict, detail: str) -> None:
    record.pop("kick_at", None)
    record.update(reason="failed", text=f"Chief stopped after {wire.MAX_RESTARTS} restart attempts. {detail}")


def check(home: Path) -> None:
    """Reserve one launch under the host lock. Even a failed kick or a hard crash costs an attempt."""
    if not (home / wire.CURRENT).exists() and not (home / wire.LAST_END).exists():
        return
    wire.private_home(home)
    try:
        with agents.locked(home, "chief-host"):
            last = wire.last_conversation(home)
            if not wire.supervised(home, last) or upgrade_pending.is_pending(home):
                return
            now = int(time.time())
            if "kick_at" in last and 0 <= now - last["kick_at"] < KICK_TIMEOUT:
                return  # launchd may still be scheduling the job.
            attempts = last.get("attempts", 0)
            if attempts >= wire.MAX_RESTARTS:
                failed(last, "Check the mini’s login and Chief installation." if "kick_at" in last
                       else "The host exited unexpectedly.")
                launchd._replace_file(home / wire.LAST_END, wire.encode(last))
                return
            last.update(attempts=attempts + 1, kick_at=now)
            launchd._replace_file(home / wire.LAST_END, wire.encode(last))
    except agents.LockBusy:
        return  # Starting, running or shutting down. A stale socket alone proves nothing.
    launchd.kick_chief(home)


@asynccontextmanager
async def supervise(home: Path):
    async def watch():
        while True:
            try:
                await asyncio.to_thread(check, home)
            except (OSError, subprocess.SubprocessError):
                log.warning("Could not restore Chief. Check the mini’s login and chief-host --status.")
            await asyncio.sleep(CHECK_SECONDS)

    task = asyncio.create_task(watch())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
