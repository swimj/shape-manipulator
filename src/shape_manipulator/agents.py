"""Launching headless role runs (`claude -p`) for an instance.

A run takes the role's lock, gets a run id, writes a short-lived MCP config
carrying the role token and `X-SM-Run: <run id>` (so its events are attributed
to `<role>:<run id>`), and logs stdout/stderr to `runs/<run id>.log`.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from .config import Config
from .ids import new_id
from .store import Store

READ_TOOLS = ["Read", "Grep", "Glob"]

TASKS = {
    "shaper": (
        "Run one shaping pass now, following your instructions: start with shaper_context, "
        "act with the sm tools, finish with run_complete, then reply with a short summary."
    ),
}


def prompt(name: str) -> str:
    return (files("shape_manipulator") / "prompts" / name).read_text()


@dataclass
class RunPlan:
    role: str
    run_id: str
    cwd: Path
    argv: list[str]
    task: str
    log_path: Path
    mcp_path: Path


def has_work(store: Store, role: str) -> bool:
    """New events from anyone but this role since its cursor, or a pending request."""
    cursor = store.get_cursor(role)
    for e in store.events(after=cursor):
        if not e.actor.startswith(f"{role}:"):
            return True
    return False


def plan_run(cfg: Config, instance_dir: Path, role: str) -> RunPlan:
    if role != "shaper":
        raise ValueError(f"no headless runner for role {role!r} yet")
    run_id = new_id("run")
    transition = bool(cfg.project.get("transition"))
    mode = prompt(f"{role}-transition.md" if transition else f"{role}-wiki-only.md")
    prompt_text = prompt(f"{role}.md").replace("{project}", cfg.name).replace("{mode_section}", mode)
    mcp_path = instance_dir / "runs" / f"{run_id}.mcp.json"

    argv = [
        a.replace("{mcp_config}", str(mcp_path)).replace("{prompt_text}", prompt_text)
        for a in cfg.agents[role]
    ]
    cwd = instance_dir
    if transition:
        repo = cfg.project.get("repo_path")
        if not repo:
            raise ValueError("transition = true needs [project] repo_path")
        cwd = Path(repo).expanduser()
        # Give read-only file tools in place of none.
        if "--tools" in argv:
            argv[argv.index("--tools") + 1] = ",".join(READ_TOOLS)
        if "--allowedTools" in argv:
            i = argv.index("--allowedTools") + 1
            argv[i:i] = READ_TOOLS
    return RunPlan(role, run_id, cwd, argv, TASKS[role], instance_dir / "runs" / f"{run_id}.log", mcp_path)


def execute(cfg: Config, plan: RunPlan, *, timeout: int = 1800) -> int:
    from .cli import mcp_client_config

    plan.log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(plan.mcp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(mcp_client_config(cfg, plan.role, plan.run_id)))
    try:
        with open(plan.log_path, "w") as log:
            log.write(f"# {plan.role} run {plan.run_id}\n# cwd: {plan.cwd}\n\n")
            log.flush()
            proc = subprocess.run(
                plan.argv, cwd=plan.cwd, input=plan.task, text=True,
                stdout=log, stderr=subprocess.STDOUT, timeout=timeout,
            )
        return proc.returncode
    finally:
        plan.mcp_path.unlink(missing_ok=True)  # it holds the role token


class LockBusy(RuntimeError):
    pass


def locked(instance_dir: Path, role: str):
    """Context manager: exclusive non-blocking lock for a role on this instance."""
    lock_path = instance_dir / "locks" / f"{role}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    class _Lock:
        def __enter__(self):
            self.f = open(lock_path, "w")
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.f.close()
                raise LockBusy(f"{role} is already running for this instance")
            return self

        def __exit__(self, *exc):
            fcntl.flock(self.f, fcntl.LOCK_UN)
            self.f.close()

    return _Lock()
