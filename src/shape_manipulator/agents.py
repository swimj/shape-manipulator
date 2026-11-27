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
from typing import Any, Callable

from .activity import RunActivity
from .codex_app import DEFER_ANSWER, ReplyTurn
from .config import DEFAULT_AGENTS, Config
from .core import blocked_without_tension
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
    env: dict[str, str] = field(default_factory=dict)
    last_message_path: Path | None = None
    thread_name: str = ""
    use_mcp: bool = True
    reply: ReplyTurn | None = None
    defer_answer: str = DEFER_ANSWER


@dataclass
class RunResult:
    run_id: str
    exit_code: int
    text: str
    duration_s: float
    usage: dict[str, Any] = field(default_factory=dict)
    thread_id: str | None = None
    asked: list[str] = field(default_factory=list)
    turn_id: str | None = None


def has_work(store: Store, role: str) -> bool:
    """New external events, or a blocked question still waiting for its first tension."""
    cursor = store.get_cursor(role)
    if any(not e.actor.startswith(f"{role}:") for e in store.events(after=cursor)):
        return True
    return role == "shaper" and bool(blocked_without_tension(store))


def _fill(cfg: Config, role: str, values: dict[str, str]) -> list[str]:
    out = []
    for a in cfg.agents[role]:
        for key, value in values.items():
            a = a.replace("{" + key + "}", value)
        out.append(a)
    return out


def plan_shaper(cfg: Config, instance_dir: Path) -> RunPlan:
    run_id = new_id("run")
    transition = bool(cfg.project.get("transition"))
    mode = prompt("shaper-transition.md" if transition else "shaper-wiki-only.md")
    prompt_text = prompt("shaper.md").replace("{project}", cfg.name).replace("{mode_section}", mode)
    mcp_path = instance_dir / "runs" / f"{run_id}.mcp.json"
    argv = _fill(cfg, "shaper", {"mcp_config": str(mcp_path), "prompt_text": prompt_text, "mcp_url": cfg.mcp_url})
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


def plan_implementer(cfg: Config, instance_dir: Path, packet: dict[str, Any], repo: Path,
                     amendment: dict[str, Any] | None = None) -> RunPlan:
    """The implementer gets the packet as a plain brief and nothing from the control plane:
    no sm instructions, no MCP server, no token. The codeline's own guidance does the rest."""
    run_id = amendment["run_id"] if amendment else new_id("run")
    last_message = instance_dir / "runs" / f"{run_id}.last.txt"
    mcp_path = instance_dir / "runs" / f"{run_id}.mcp.json"  # written empty: no servers
    argv = _fill(cfg, "implementer", {
        "mcp_config": str(mcp_path), "packet_id": packet["id"], "last_message": str(last_message),
    })
    if amendment and not is_app_server(cfg):
        argv = DEFAULT_AGENTS["implementer"]  # this thread predates the configured harness change
    task = amendment["reply"] if amendment else packet_task(packet)
    defer_answer = DEFER_ANSWER
    if packet.get("execution") == "attached":
        task = prompt("implementer-attached.md").replace("{packet}", task.rstrip())
        defer_answer = "Justin will join this thread. End this turn with your plan and questions. Leave the worktree untouched."
    return RunPlan(
        "implementer", run_id, repo, argv, task,
        instance_dir / "runs" / f"{run_id}.log",
        mcp_path, subject=packet["id"], last_message_path=last_message,
        thread_name=f"sm: {packet['title']}", use_mcp=False, defer_answer=defer_answer,
        reply=ReplyTurn(packet["thread_id"], packet["blocked_turn_id"], run_id) if amendment else None,
    )


def is_app_server(cfg: Config) -> bool:
    """Return whether the configured implementer uses the Codex app-server protocol."""
    argv = cfg.agents["implementer"]
    return bool(argv) and Path(argv[0]).name == "codex" and "app-server" in argv


def execute_app_thread(plan: RunPlan, *, git_dirs: list[str], timeout: int = 3600,
                       pass_fds: tuple[int, ...] = (), on_thread_started: Callable[[str], None] | None = None) -> RunResult:
    """Run the implementer as a named Codex app-server thread, logging live."""
    from functools import partial
    from .codex_app import AppServer, run_thread

    plan.log_path.parent.mkdir(parents=True, exist_ok=True)
    # Codex protects the linked worktree's Git directory even when its parent is writable.
    config = {"sandbox_workspace_write": {"network_access": True, "writable_roots": git_dirs}}
    with open(plan.log_path, "a", buffering=1) as log:
        log.write(f"# {plan.role} run {plan.run_id} for {plan.subject}\n# cwd: {plan.cwd}\n")
        r = run_thread(plan.argv, cwd=plan.cwd, env=plan.env, name=plan.thread_name,
                       task=plan.task, config=config, log=log, timeout=timeout, reply=plan.reply,
                       defer_answer=plan.defer_answer,
                       activity_path=plan.log_path.with_suffix(".activity.jsonl"), on_thread_started=on_thread_started,
                       server_factory=partial(AppServer, pass_fds=pass_fds))
        log.write(f"\n# exit {r.exit_code}, {r.duration_s}s\n")
        if r.usage:
            log.write(f"# usage: {json.dumps(r.usage)}\n")
        log.write("\n## final message\n\n" + r.text + "\n")
    return RunResult(plan.run_id, r.exit_code, r.text, r.duration_s, r.usage,
                     thread_id=r.thread_id, asked=r.asked, turn_id=r.turn_id)


def stop_message(result: RunResult, *, planning: bool = False) -> str:
    """Keep the full attached plan, including questions asked separately during the turn."""
    final = result.text.strip()
    if planning and final:
        return "\n\n".join([final, *(q for q in result.asked if q not in final)])
    if result.asked:
        return " | ".join(result.asked)
    return final or f"the run ended (exit {result.exit_code}) without a message"


def notify(cfg: Config, title: str, message: str) -> bool:
    """Run the configured notify_command, if any. Never raises."""
    argv = cfg.policy.get("notify_command") or []
    if not argv:
        return False
    try:
        subprocess.run([a.replace("{title}", title).replace("{message}", message) for a in argv],
                       capture_output=True, timeout=30)
        return True
    except Exception:
        return False


def packet_task(packet: dict[str, Any]) -> str:
    """The brief an agent gets: what to build, in product terms, plus Justin's note in his words."""
    parts = [f"# {packet['title']}", "", packet["body_md"].strip()]
    if packet.get("decision_note"):
        parts += ["", packet["decision_note"].strip()]
    return "\n".join(parts) + "\n"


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
    result = data.get("structured_output")
    text = json.dumps(result, ensure_ascii=False) if result is not None else str(data.get("result") or "")
    return text, {k: v for k, v in out.items() if v is not None}


def parse_codex_jsonl(stdout: str) -> tuple[str, dict[str, Any]]:
    """(last agent message, usage) from `codex exec --json`. Codex reports tokens, not cost."""
    text, usage = "", {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "num_turns": 0}
    for line in stdout.splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(e, dict):
            continue
        item = e.get("item") if isinstance(e.get("item"), dict) else {}
        if e.get("type") == "item.completed" and item.get("type") == "agent_message":
            text = str(item.get("text") or "")
        elif e.get("type") == "turn.completed" and isinstance(e.get("usage"), dict):
            u = e["usage"]
            cached = int(u.get("cached_input_tokens") or 0)
            usage["input_tokens"] += int(u.get("input_tokens") or 0) - cached
            usage["cache_read_tokens"] += cached
            usage["output_tokens"] += int(u.get("output_tokens") or 0)
            usage["num_turns"] += 1
    return text, (usage if usage["num_turns"] else {})


def parse_output(argv: list[str], stdout: str) -> tuple[str, dict[str, Any]]:
    if argv and Path(argv[0]).name == "codex":
        return parse_codex_jsonl(stdout)
    return parse_claude_json(stdout)


def _log_harness_line(activity: RunActivity, line: str) -> None:
    try:
        e = json.loads(line)
    except json.JSONDecodeError:
        if line.rstrip():
            activity.log.write(line.rstrip() + "\n")
        return
    if not isinstance(e, dict):
        return
    item = e.get("item") if isinstance(e.get("item"), dict) else {}
    if e.get("type") in ("item.started", "item.completed"):
        activity.item(item, started=e["type"] == "item.started")
    elif e.get("type") in ("turn.failed", "error"):
        activity.error(e.get("error") or e.get("message"))


def execute(cfg: Config, plan: RunPlan, *, timeout: int = 1800, env: dict[str, str] | None = None) -> RunResult:
    """Run the harness, writing a readable live log as it goes (`tail -f` it)."""
    import threading

    from .cli import mcp_client_config

    plan.log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(plan.mcp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(mcp_client_config(cfg, plan.role, plan.run_id) if plan.use_mcp else {"mcpServers": {}}))
    started = time.monotonic()
    out_lines: list[str] = []
    err_lines: list[str] = []
    log = open(plan.log_path, "w", buffering=1)
    activity_path = plan.log_path.with_suffix(".activity.jsonl") if plan.role == "implementer" else None
    activity = RunActivity(log, activity_path, plan.cwd)
    log.write(f"# {plan.role} run {plan.run_id}{' for ' + plan.subject if plan.subject else ''}\n# cwd: {plan.cwd}\n\n")
    try:
        proc = subprocess.Popen(
            plan.argv, cwd=plan.cwd, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env={**os.environ, **plan.env, **(env or {})},
        )
        err_thread = threading.Thread(target=lambda: err_lines.extend(proc.stderr), daemon=True)
        err_thread.start()
        assert proc.stdin and proc.stdout
        proc.stdin.write(plan.task)
        proc.stdin.close()
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        for line in proc.stdout:
            out_lines.append(line)
            _log_harness_line(activity, line)
        code = proc.wait()
        timer.cancel()
        err_thread.join(timeout=5)
        if code < 0:
            code = 124  # killed on timeout
    finally:
        plan.mcp_path.unlink(missing_ok=True)  # it holds the role token
    duration = round(time.monotonic() - started, 1)
    text, usage = parse_output(plan.argv, "".join(out_lines))
    if plan.last_message_path and plan.last_message_path.exists():
        text = plan.last_message_path.read_text() or text
        plan.last_message_path.unlink(missing_ok=True)
    log.write(f"\n# exit {code}, {duration}s\n")
    if usage:
        log.write(f"# usage: {json.dumps(usage)}\n")
    log.write("\n## final message\n\n" + text + "\n")
    if "".join(err_lines).strip():
        log.write("\n## stderr\n" + "".join(err_lines)[-4000:])
    log.close()
    return RunResult(plan.run_id, code, text, duration, usage)


def record(store: Store, plan: RunPlan, result: RunResult) -> None:
    store.append(
        "run_recorded",
        actor=f"{plan.role}:{plan.run_id}",
        subject=plan.subject,
        payload={
            "run_id": plan.run_id,
            "role": plan.role,
            **({"thread_id": result.thread_id} if result.thread_id else {}),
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
