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

from . import adapters, agents, chief_copy
from .adapters.claude import FILE_TOOLS, WEB_TOOLS
from .config import DEFAULT_POLICY, Config
from .core import HANDLES, HandleError, available_handles
from .ids import new_id
from .store import Store

MAX_TURNS = 20
MAX_SECONDS = 600
TOKEN_PREFIX = "sm-research."
THREAD_TOKEN_PREFIX = "sm-thread."
FLOW = adapters.Flow("research", "headless",
                     frozenset({"web search", "published code", "packet files", "named sm tools"}), MAX_TURNS)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def packet_file_server(cfg: Config) -> dict:
    args = ["-I", "-m", "shape_manipulator.investigator_files", str(cfg.db_path.resolve())]
    if cfg.service_runbook:
        args.append(str((cfg.instance_dir or cfg.db_path.parent).resolve()))
    return {"type": "stdio", "command": sys.executable, "args": args}


def read_handles(cfg: Config) -> list[str]:
    return [name for name, spec in available_handles(cfg).items()
            if "research" in spec.roles and not spec.writes]


def recorded_reads(names: list[str]) -> frozenset[str]:
    """A saved grant cannot pick up new tools or authorize a write."""
    return frozenset(name for name in names if (spec := HANDLES.get(name))
                     and "research" in spec.roles and not spec.writes)


def investigator_tools(cfg: Config) -> list[str]:
    reads = [f"mcp__sm__{name}" for name in read_handles(cfg)]
    return [*agents.READ_TOOLS, *WEB_TOOLS, *FILE_TOOLS, *reads]


def _read_guidance(cfg: Config, names: adapters.ToolNames, *, attachments: bool = False) -> str:
    if attachments:
        handins = "Use `handin_get` and Read relevant attachments at the paths it returns."
    else:
        handins = ("Use `handin_get` for text and attachment metadata only. You cannot open attachments. "
                   "Say when an unopened attachment limits the answer.")
    reads = agents.prompt("research-reads.md").format(handins=handins, **vars(names))
    if cfg.diagnostics:
        reads += "\n" + agents.prompt("diagnostics.md")
    if cfg.service_runbook:
        reads += (f"\nUse `service_logs` for recent lines. For older output, pass `service/logs/service.log` "
                  f"to {names.read} and page with `next_offset`. Only the combined log is readable. "
                  "Stay out of the release and app data directories.\n")
    return reads


def investigator_prompt(cfg: Config, code: Path | None, *, attachments: bool) -> str:
    names = adapters.claude.tool_names(code, attachments=attachments)
    reads = _read_guidance(cfg, names, attachments=attachments)
    return "\n".join((agents.prompt("investigator.md"), agents.prompt("research-standards.md"), reads))


def plan_run(cfg: Config, home: Path, question: dict, token: str, run_id: str) -> agents.RunPlan:
    runs = home.resolve() / "runs"
    code = chief_copy.current(home) if cfg.project.get("repo_path") else None
    assignment = dict(question)
    agent = assignment.pop("agent", DEFAULT_POLICY["research_agent"])
    adapter = FLOW.adapter(agent)
    # An explicit override keeps its provider defaults even if the instance
    # switches to that provider while the question waits.
    settings = (FLOW.defaults[agent] if assignment.pop("agent_override", False)
                else cfg.role_settings("research", agent))
    grant = adapters.Grant((*read_handles(cfg), "research_report"), token, packet_file_server(cfg), code)
    plan = agents.RunPlan("research", run_id, runs, [], json.dumps(assignment, ensure_ascii=False),
                          runs / f"{run_id}.log", runs / f"{run_id}.mcp.json", subject=question["id"],
                          settings=settings)
    reads = _read_guidance(cfg, adapter.tool_names(code))
    guidance = "\n".join((agents.prompt("research.md"), agents.prompt("research-standards.md"), reads))
    adapter.configure(cfg, plan, FLOW, grant, guidance)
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
                          "read_tools": read_handles(cfg),
                          "token_hash": token_hash(token), "expires_at": time.time() + limit})
    plan = None
    try:
        plan = plan_run(cfg, home, question, token, run_id)
        print(f"Research {plan.subject} started on {plan.settings.agent}. Log: {plan.log_path}", flush=True)
        result = FLOW.execute(cfg, plan, timeout=limit, pass_fds=(lock_fd,))
    except HandleError as exc:
        result = agents.RunResult(run_id, 1, "", 0)
        reason = str(exc)
    except (OSError, ValueError) as exc:
        result = agents.RunResult(run_id, 1, "", 0)
        reason = f"Could not run the researcher ({type(exc).__name__})"
    else:
        reason = str(result.launch_error or "")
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
