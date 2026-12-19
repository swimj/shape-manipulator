"""Run one queued chief question with scoped reads and a question-scoped bearer."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shlex
import sys
import time
from pathlib import Path
from shutil import which

from . import agents, chief_copy, chief_reads, headless_codex
from .config import ROLE_DEFAULTS, Config
from .core import HandleError, available_handles
from .ids import new_id
from .store import Store

MAX_TURNS = 20
MAX_SECONDS = 600
TOKEN_PREFIX = "sm-research."
THREAD_TOKEN_PREFIX = "sm-thread."
WEB_TOOLS = ["WebSearch", "WebFetch"]
FILE_TOOLS = ["mcp__packet_files__read", "mcp__packet_files__search"]


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def packet_file_server(cfg: Config) -> dict:
    args = ["-I", "-m", "shape_manipulator.investigator_files", str(cfg.db_path.resolve())]
    if cfg.service_runbook:
        args.append(str((cfg.instance_dir or cfg.db_path.parent).resolve()))
    return {"type": "stdio", "command": sys.executable, "args": args}


def read_handles(cfg: Config) -> list[str]:
    return [name for name, spec in available_handles(cfg.service_runbook).items()
            if "research" in spec.roles and not spec.writes]


def investigator_tools(cfg: Config) -> list[str]:
    reads = [f"mcp__sm__{name}" for name in read_handles(cfg)]
    return [*agents.READ_TOOLS, *WEB_TOOLS, *FILE_TOOLS, *reads]


def _read_guidance(code: Path | None, *, codex: bool, service: bool, attachments: bool = False) -> str:
    base = "This instance has no code copy."
    if codex:
        web = "Use live web search for public facts and sm_research for sm tools. No shell or direct file access."
        read, search = "`packet_files` read", "`packet_files` search"
        if code:
            base = f"For the published base use `packet_files` read and search under the absolute path {code}."
    else:
        web = "Use WebSearch and WebFetch for public facts."
        read, search = (f"`{tool}`" for tool in FILE_TOOLS)
        if code:
            base = f"Use Read on the published base at {code}."
        if code or attachments:
            base += " Give Grep and Glob an explicit directory and a relative glob."

    if attachments:
        handins = "Use `handin_get` and Read relevant attachments at the paths it returns."
    else:
        handins = ("Use `handin_get` for text and attachment metadata only. You cannot open attachments. "
                   "Say when an unopened attachment limits the answer.")
    reads = agents.prompt("research-reads.md").format(web=web, base=base, handins=handins, read=read, search=search)
    if service:
        reads += (f"\nUse `service_logs` for recent lines. For older output, pass `service/logs/service.log` "
                  f"to {read} and page with `next_offset`. Only the combined log is readable. "
                  "Stay out of releases and app data.\n")
    return reads


def investigator_prompt(code: Path | None, *, service: bool, attachments: bool) -> str:
    reads = _read_guidance(code, codex=False, service=service, attachments=attachments)
    return "\n".join((agents.prompt("investigator.md"), agents.prompt("research-standards.md"), reads))


def _plan_claude(plan: agents.RunPlan, code: Path | None, guidance: str, tools: list[str]) -> None:
    home = plan.cwd.parent
    read_guard = shlex.join([sys.executable, "-I", chief_reads.__file__, str(chief_copy.memory_dir(home)),
                             "memory", str(code) if code else ""])
    settings = {
        "autoMemoryEnabled": False,
        "permissions": {"blockReadsOutsideWorkingDirectories": True,
                        "additionalDirectories": [str(code.parent)] if code and code.parent.is_dir() else []},
        "hooks": {"PreToolUse": [{"matcher": "^(Read|Grep|Glob)$",
                                 "hooks": [{"type": "command", "command": read_guard}]}]},
    }
    allowed = [*agents.READ_TOOLS, *WEB_TOOLS, *FILE_TOOLS, *(f"mcp__sm__{name}" for name in tools)]
    definition = {"description": "Submit the assigned background report.", "omitClaudeMd": True, "tools": allowed,
                  "prompt": guidance}
    assert plan.settings
    plan.argv = [
        "claude", "-p", *plan.settings.flags(), "--setting-sources", "", "--strict-mcp-config", "--mcp-config", str(plan.mcp_path),
        "--no-session-persistence", "--disable-slash-commands", "--permission-mode", "dontAsk",
        "--settings", json.dumps(settings), "--agents", json.dumps({"investigator": definition}),
        "--agent", "investigator", "--tools", ",".join([*agents.READ_TOOLS, *WEB_TOOLS]),
        "--allowedTools", *allowed, "--max-turns", str(MAX_TURNS), "--output-format", "json",
    ]


CODEX = headless_codex.Policy(web_search=True, max_responses=MAX_TURNS, servers=("sm_research", "packet_files"))


def _plan_codex(plan: agents.RunPlan, code: Path | None, guidance: str, tools: list[str]) -> None:
    assert plan.mcp_servers
    sm, files = plan.mcp_servers["sm"], plan.mcp_servers["packet_files"]
    if code:
        files["args"].extend(["--published", str(code)])
    common = {"required": True, "default_tools_approval_mode": "approve"}
    plan.mcp_servers = {
        "sm_research": {**common, "url": sm["url"], "http_headers": sm["headers"], "enabled_tools": tools},
        "packet_files": {**common, "command": files["command"], "args": files["args"], "enabled_tools": ["read", "search"]},
    }
    headless_codex.configure(plan, CODEX, guidance)


ADAPTERS = {"claude": _plan_claude, "codex": _plan_codex}


def require_available(agent: str, cfg: Config | None) -> None:
    """Check the requested harness before appending a question. Probe alternatives only on refusal."""
    def unavailable(name: str) -> str | None:
        if not which(name):
            return f"{name} is missing from PATH"
        if name == "codex":
            try:
                selection = cfg.role_settings("research", name) if cfg else ROLE_DEFAULTS["research"][name]
                headless_codex.probe(CODEX, selection)
            except HandleError as exc:
                return str(exc)
        return None

    reason = unavailable(agent) if isinstance(agent, str) and agent in ADAPTERS else "unknown agent"
    if reason:
        choices = [name for name in ADAPTERS if name != agent and not unavailable(name)]
        raise HandleError(f"Research agent {agent!r} unavailable ({reason}). Available agents: {', '.join(choices) or 'none'}.")


def plan_run(cfg: Config, home: Path, question: dict, token: str, run_id: str) -> agents.RunPlan:
    runs = home.resolve() / "runs"
    code = chief_copy.current(home) if cfg.project.get("repo_path") else None
    assignment = dict(question)
    agent = assignment.pop("agent", "claude")
    if agent not in ADAPTERS:
        raise HandleError("Unknown research agent")
    # An explicit override keeps its provider defaults even if the instance
    # switches to that provider while the question waits.
    settings = (ROLE_DEFAULTS["research"][agent] if assignment.pop("agent_override", False)
                else cfg.role_settings("research", agent))
    servers = {"sm": {"type": "http", "url": cfg.mcp_url, "headers": {"Authorization": f"Bearer {token}"}},
               "packet_files": packet_file_server(cfg)}
    plan = agents.RunPlan("research", run_id, runs, [], json.dumps(assignment, ensure_ascii=False),
                          runs / f"{run_id}.log", runs / f"{run_id}.mcp.json", subject=question["id"],
                          mcp_servers=servers, settings=settings)
    reads = _read_guidance(code, codex=agent == "codex", service=bool(cfg.service_runbook))
    guidance = "\n".join((agents.prompt("research.md"), agents.prompt("research-standards.md"), reads))
    ADAPTERS[agent](plan, code, guidance, [*read_handles(cfg), "research_report"])
    return plan


def tick(cfg: Config, store: Store, home: Path, *, timeout: int, dry_run: bool, lock_fd: int) -> int:
    """The caller holds the research lock through selection, execution and finalization."""
    queued = store.query_one("""
        SELECT q.id, q.question, q.refs, q.agent, json_extract(e.payload, '$.agent_override') AS agent_override
        FROM research_questions q JOIN events e ON e.seq=q.created_seq
        WHERE q.state='queued' ORDER BY q.created_seq LIMIT 1
    """)
    if not dry_run:
        for row in store.query("SELECT id, run_id FROM research_questions WHERE state='running'"):
            # The prior worker exited without recording its outcome. Never replay its question.
            store.append("research_finished", actor="sm:research", subject=row["id"],
                         payload={"state": "failed", "reason": "Research worker interrupted"})
            if re.fullmatch(r"run_[0-9A-HJKMNP-TV-Z]{26}", row["run_id"] or ""):
                (home / "runs" / f"{row['run_id']}.mcp.json").unlink(missing_ok=True)
    if queued is None:
        return 0
    run_id = new_id("run")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    question = {**dict(queued), "refs": json.loads(queued["refs"])}
    if dry_run:
        print(shlex.join(plan_run(cfg, home, question, token, run_id).argv))
        return 0
    limit = max(0, min(timeout, MAX_SECONDS))
    store.append("research_started", actor="sm:research", subject=queued["id"],
                 payload={"run_id": run_id, "agent": queued["agent"],
                          "token_hash": token_hash(token), "expires_at": time.time() + limit})
    plan = None
    try:
        plan = plan_run(cfg, home, question, token, run_id)
        print(f"Research {plan.subject} started on {plan.settings.agent}. Log: {plan.log_path}", flush=True)
        result = agents.execute(cfg, plan, timeout=limit, pass_fds=(lock_fd,))
    except (OSError, ValueError) as exc:
        result = agents.RunResult(run_id, 1, "", 0)
        reason = f"Could not run the researcher ({type(exc).__name__})"
    else:
        reason = ""
    with store.transaction():
        reported = store.query_one("SELECT report IS NOT NULL FROM research_questions WHERE id=?", (queued["id"],))[0]
        if result.exit_code == 124:
            state, reason = "capped", f"Reached the {limit}-second wall-clock limit"
        elif result.usage.get("turn_limit_reached"):
            state, reason = "capped", f"Reached the {MAX_TURNS}-turn limit"
        elif reason or result.exit_code or result.usage.get("is_error"):
            state, reason = "failed", reason or f"Research harness failed (exit {result.exit_code})"
        elif not reported:
            state, reason = "failed", "Run ended without submitting a report"
        else:
            state = "answered"
        store.append("research_finished", actor="sm:research", subject=queued["id"],
                     payload={"state": state, "reason": reason or None})
        if plan is not None:
            agents.record(store, plan, result)
    print(f"{queued['id']} {state}" + (f" · {reason}" if reason else ""))
    return 0 if state == "answered" else (result.exit_code or 1)
