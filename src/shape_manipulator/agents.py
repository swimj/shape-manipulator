"""Launching headless role runs (`claude -p`) for an instance.

A run takes the role's lock, gets a run id, writes a short-lived MCP config
carrying the role token and `X-SM-Run: <run id>` (so its events are attributed
to `<role>:<run id>`), and logs to `runs/<run id>.log`. Claude runs use
`--output-format json`, so each run's tokens and cost are recorded as a
`run_recorded` event.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any

from .config import Config
from .ids import new_id
from .store import Store

READ_TOOLS = ["Read", "Grep", "Glob"]

SHAPER_TASK = (
    "Run one shaping pass now, following your instructions: start with shaper_context, "
    "act with the sm tools, finish with run_complete, then reply with a short summary."
)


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
    subject: str = ""


@dataclass
class RunResult:
    run_id: str
    exit_code: int
    text: str
    duration_s: float
    usage: dict[str, Any] = field(default_factory=dict)


def has_work(store: Store, role: str) -> bool:
    """New events from anyone but this role since its cursor."""
    cursor = store.get_cursor(role)
    return any(not e.actor.startswith(f"{role}:") for e in store.events(after=cursor))


def _fill(cfg: Config, role: str, mcp_path: Path, prompt_text: str, worktree: Path | None) -> list[str]:
    return [
        a.replace("{mcp_config}", str(mcp_path))
        .replace("{prompt_text}", prompt_text)
        .replace("{worktree}", str(worktree or ""))
        .replace("{mcp_url}", cfg.mcp_url)
        for a in cfg.agents[role]
    ]


def plan_shaper(cfg: Config, instance_dir: Path) -> RunPlan:
    run_id = new_id("run")
    transition = bool(cfg.project.get("transition"))
    mode = prompt("shaper-transition.md" if transition else "shaper-wiki-only.md")
    prompt_text = prompt("shaper.md").replace("{project}", cfg.name).replace("{mode_section}", mode)
    mcp_path = instance_dir / "runs" / f"{run_id}.mcp.json"
    argv = _fill(cfg, "shaper", mcp_path, prompt_text, None)
    cwd = instance_dir
    if transition:
        repo = cfg.project.get("repo_path")
        if not repo:
            raise ValueError("transition = true needs [project] repo_path")
        cwd = Path(repo).expanduser()
        if "--tools" in argv:  # read-only file tools in place of none
            argv[argv.index("--tools") + 1] = ",".join(READ_TOOLS)
        if "--allowedTools" in argv:
            i = argv.index("--allowedTools") + 1
            argv[i:i] = READ_TOOLS
    return RunPlan("shaper", run_id, cwd, argv, SHAPER_TASK, instance_dir / "runs" / f"{run_id}.log", mcp_path)


def plan_implementer(cfg: Config, instance_dir: Path, packet: dict[str, Any], worktree: Path, base: str) -> RunPlan:
    run_id = new_id("run")
    prompt_text = prompt("implementer.md").replace("{project}", cfg.name)
    mcp_path = instance_dir / "runs" / f"{run_id}.mcp.json"
    argv = _fill(cfg, "implementer", mcp_path, prompt_text, worktree)
    return RunPlan(
        "implementer", run_id, worktree, argv, packet_task(packet, base),
        instance_dir / "runs" / f"{run_id}.log", mcp_path, subject=packet["id"],
    )


def packet_task(packet: dict[str, Any], base: str) -> str:
    note = packet.get("decision_note")
    parts = [
        f"Implement packet {packet['id']}: {packet['title']}",
        f"You are on branch sm/{packet['id']}, cut from {base}.",
        "",
        packet["body_md"],
    ]
    if note:
        parts += ["", "## Justin's note on approving this packet", note]
    return "\n".join(parts)


def parse_claude_json(stdout: str) -> tuple[str, dict[str, Any]]:
    """(result text, usage) from `claude -p --output-format json`; falls back to raw text."""
    try:
        data = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else {}
    except (json.JSONDecodeError, IndexError):
        return stdout, {}
    if not isinstance(data, dict):
        return stdout, {}
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    out = {
        "cost_usd": data.get("total_cost_usd"),
        "num_turns": data.get("num_turns"),
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "cache_read_tokens": usage.get("cache_read_input_tokens"),
        "cache_write_tokens": usage.get("cache_creation_input_tokens"),
        "is_error": data.get("is_error"),
    }
    return str(data.get("result") or ""), {k: v for k, v in out.items() if v is not None}


def execute(cfg: Config, plan: RunPlan, *, timeout: int = 1800, env: dict[str, str] | None = None) -> RunResult:
    from .cli import mcp_client_config

    plan.log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(plan.mcp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(mcp_client_config(cfg, plan.role, plan.run_id)))
    started = time.monotonic()
    try:
        proc = subprocess.run(
            plan.argv, cwd=plan.cwd, input=plan.task, text=True, capture_output=True,
            timeout=timeout, env={**os.environ, **(env or {})},
        )
        code, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        code, stdout, stderr = 124, (exc.stdout or b"").decode() if isinstance(exc.stdout, bytes) else (exc.stdout or ""), "timeout"
    finally:
        plan.mcp_path.unlink(missing_ok=True)  # it holds the role token
    duration = round(time.monotonic() - started, 1)
    text, usage = parse_claude_json(stdout)
    with open(plan.log_path, "w") as log:
        log.write(f"# {plan.role} run {plan.run_id}\n# cwd: {plan.cwd}\n# exit {code}, {duration}s\n")
        if usage:
            log.write(f"# usage: {json.dumps(usage)}\n")
        log.write("\n" + text + "\n")
        if stderr.strip():
            log.write("\n## stderr\n" + stderr)
    return RunResult(plan.run_id, code, text, duration, usage)


def record(store: Store, plan: RunPlan, result: RunResult) -> None:
    store.append(
        "run_recorded",
        actor=f"{plan.role}:{plan.run_id}",
        subject=plan.subject,
        payload={
            "run_id": plan.run_id,
            "role": plan.role,
            "exit_code": result.exit_code,
            "duration_s": result.duration_s,
            **{k: v for k, v in result.usage.items() if k != "is_error"},
        },
    )


class LockBusy(RuntimeError):
    pass


class locked:
    """Exclusive non-blocking lock for a role on this instance."""

    def __init__(self, instance_dir: Path, role: str):
        self.path = instance_dir / "locks" / f"{role}.lock"
        self.role = role

    def __enter__(self) -> locked:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "w")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.f.close()
            raise LockBusy(f"{self.role} is already running for this instance")
        return self

    def __exit__(self, *exc: Any) -> None:
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()
