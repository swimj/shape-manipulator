"""Run one queued question with scoped reads and a question-scoped bearer."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shlex
import sys
import time
from contextlib import nullcontext
from pathlib import Path

from . import adapters, agents, chief_copy, headless_codex, inspection, project_messages
from .adapters.claude import FILE_TOOLS, WEB_TOOLS
from .config import Config
from .core import HANDLES, HandleError, available_handles
from .ids import new_id
from .store import Store

MAX_TURNS = 20
MAX_SECONDS = 600
TOKEN_PREFIX = "sm-research."
THREAD_TOKEN_PREFIX = "sm-thread."
FLOW = adapters.Flow("research", "headless",
                     frozenset({"web search", "published code", "packet files", "named sm tools"}), MAX_TURNS)
PROJECT_FLOW = adapters.Flow("research", "headless",
                             frozenset({"offline", "published code", "named sm tools"}), MAX_TURNS)
# Positive list so new research capabilities cannot silently extend an outside grant.
PROJECT_READS = frozenset({
    "wiki_read", "context_read", "status", "item_get", "item_list", "packet_get", "packet_list",
    "tension_get", "tension_list", "followup_list", "lesson_list",
})


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def packet_file_server(cfg: Config, *, published_only: bool = False) -> dict:
    args = ["-I", "-m", "shape_manipulator.investigator_files", str(cfg.db_path.resolve())]
    if published_only:
        args.append("--published-only")
    elif cfg.service_runbook:
        args.append(str((cfg.instance_dir or cfg.db_path.parent).resolve()))
    return {"type": "stdio", "command": sys.executable, "args": args}


def read_handles(cfg: Config, *, project: bool = False) -> list[str]:
    return [name for name, spec in available_handles(cfg).items()
            if "research" in spec.roles and not spec.writes and (not project or name in PROJECT_READS)]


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
    # Agentless assignments predate agent selection, just as in event replay.
    agent = assignment.pop("agent", "claude")
    project = assignment.pop("message_id", None) is not None
    flow = PROJECT_FLOW if project else FLOW
    adapter = flow.adapter(agent)
    # An explicit override keeps its provider defaults even if the instance
    # switches to that provider while the question waits.
    settings = (flow.defaults[agent] if assignment.pop("agent_override", False)
                else cfg.role_settings("research", agent))
    grant = adapters.Grant((*read_handles(cfg, project=project), "research_report"), token,
                           packet_file_server(cfg, published_only=project), code)
    plan = agents.RunPlan("research", run_id, runs, [], json.dumps(assignment, ensure_ascii=False),
                          runs / f"{run_id}.log", runs / f"{run_id}.mcp.json", subject=question["id"],
                          settings=settings)
    names = adapter.tool_names(code)
    if project:
        base = f"The published base is {code}." if code else "This instance has no code copy."
        reads = agents.prompt("research-project.md").format(base=base, read=names.read, search=names.search)
    else:
        reads = _read_guidance(cfg, names)
    guidance = "\n".join((agents.prompt("research.md"), agents.prompt("research-standards.md"), reads))
    adapter.configure(cfg, plan, flow, grant, guidance)
    return plan


def _recover(cfg: Config, store: Store, home: Path) -> None:
    # The lock is free only after the previous worker exits. Even an already
    # submitted report cannot establish that an interrupted run succeeded.
    for row in store.query("SELECT id, run_id, message_id FROM research_questions WHERE state='running'"):
        with store.transaction():
            store.append("research_finished", actor="sm:research", subject=row["id"],
                         payload={"state": "failed", "reason": "Research worker interrupted"})
            if row["message_id"]:
                project_messages.save_answer(store, row["message_id"], "failed", "The research worker was interrupted.")
        if re.fullmatch(r"run_[0-9A-HJKMNP-TV-Z]{26}", row["run_id"] or ""):
            (home / "runs" / f"{row['run_id']}.mcp.json").unlink(missing_ok=True)
    if not cfg.policy["auto_answer_questions"]:
        with store.transaction():
            for row in store.query("SELECT message_id FROM research_questions"
                                   " WHERE state='queued' AND message_id IS NOT NULL ORDER BY created_seq"):
                project_messages.save_answer(store, row["message_id"], "waiting", project_messages.WAITING)


def _answer(cfg: Config, report: str) -> str:
    # Export only the evidence intended for the asker, never local wiki advice,
    # harness diagnostics, tool output or the run's identity.
    fields = inspection.client_public(json.loads(report), cfg)
    sources = "\n".join(f"- {s}" for s in fields["sources"]) or "None cited."
    open_points = "\n".join(f"- {s}" for s in fields["open_points"]) or "None reported."
    return f"{fields['findings']}\n\nSources\n{sources}\n\nOpen points\n{open_points}"


def _launch_failure(agent: str, error: ValueError) -> str:
    # Outside replies may identify a known cause, never the local diagnostic
    # (which can include private settings, paths or the provider catalog).
    if agent == "codex":
        if isinstance(error, adapters.UnknownModel):
            return "Codex does not offer the configured research model."
        if isinstance(error, adapters.Unavailable):
            if isinstance(error.reason, adapters.MissingExecutable):
                return "The configured agent is unavailable. Codex is missing from PATH."
            if isinstance(error.reason, headless_codex.SignedOut):
                return "Codex is not signed in on the receiving project’s machine."
    if isinstance(error, adapters.ModelError):
        return "The researcher could not start because its model settings are unsupported."
    if isinstance(error, adapters.Unavailable):
        return "The researcher could not start because the configured agent is unavailable."
    return "The researcher could not start. Check the receiving project's research settings."


def tick(cfg: Config, store: Store, home: Path, *, timeout: int, dry_run: bool, lock_fd: int) -> int:
    """The caller holds the research lock through selection, execution and finalization."""
    if not dry_run:
        _recover(cfg, store, home)
        project_messages.deliver_answers(store, home)
    run_id = new_id("run")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    limit = max(0, min(timeout, MAX_SECONDS))
    # Selection and claim share a snapshot. A local question already waiting
    # at claim time takes priority, with FIFO order within each group.
    with store.transaction() if not dry_run else nullcontext():
        queued = store.query_one("""
            SELECT q.id, q.question, q.refs, q.agent, q.message_id, json_extract(e.payload, '$.agent_override') AS agent_override
            FROM research_questions q JOIN events e ON e.seq=q.created_seq
            WHERE q.state='queued' AND (? OR q.message_id IS NULL)
            ORDER BY q.message_id IS NOT NULL, q.created_seq LIMIT 1
        """, (cfg.policy["auto_answer_questions"],))
        if queued is None:
            return 0
        project = queued["message_id"] is not None
        if not dry_run:
            store.append("research_started", actor="sm:research", subject=queued["id"],
                         payload={"run_id": run_id, "agent": queued["agent"],
                                  "read_tools": read_handles(cfg, project=project),
                                  "token_hash": token_hash(token), "expires_at": time.time() + limit})
    question = {**dict(queued), "refs": json.loads(queued["refs"])}
    if dry_run:
        print(shlex.join(plan_run(cfg, home, question, token, run_id).argv))
        return 0
    plan = None
    try:
        plan = plan_run(cfg, home, question, token, run_id)
        print(f"Research {plan.subject} started on {plan.settings.agent}. Log: {plan.log_path}", flush=True)
        flow = PROJECT_FLOW if project else FLOW
        result = flow.execute(cfg, plan, timeout=limit, pass_fds=(lock_fd,))
    except HandleError as exc:
        result = agents.RunResult(run_id, 1, "", 0, launch_error=exc)
    except (OSError, ValueError) as exc:
        error = HandleError(f"Could not run the researcher ({type(exc).__name__})")
        result = agents.RunResult(run_id, 1, "", 0, launch_error=error)
    reason = str(result.launch_error or "")
    with store.transaction():
        report = store.query_one("SELECT report FROM research_questions WHERE id=?", (queued["id"],))[0]
        if result.exit_code == 124:
            state, reason = "capped", f"Reached the {limit}-second wall-clock limit"
            failure = "Research timed out."
        elif result.usage.get("turn_limit_reached"):
            state, reason = "capped", f"Reached the {MAX_TURNS}-turn limit"
            failure = "Research reached the response limit."
        elif result.launch_error or result.exit_code or result.usage.get("is_error"):
            if result.launch_error:
                failure = _launch_failure(queued["agent"], result.launch_error)
            else:
                failure = "The researcher exited with an error."
            state, reason = "failed", reason or f"Research harness failed (exit {result.exit_code})"
        elif not report:
            state, reason = "failed", "Run ended without submitting a report"
            failure = "Research ended without a report."
        else:
            state = "answered"
        store.append("research_finished", actor="sm:research", subject=queued["id"],
                     payload={"state": state, "reason": reason or None})
        if plan is not None:
            agents.record(store, plan, result)
        if project:
            if state == "answered":
                project_messages.save_answer(store, queued["message_id"], "answered", _answer(cfg, report))
            else:
                project_messages.save_answer(store, queued["message_id"], "failed", failure)
    if project:
        project_messages.deliver_answers(store, home, question_id=queued["message_id"])
    print(f"{queued['id']} {state}" + (f" · {reason}" if reason else ""))
    return 0 if state == "answered" else (result.exit_code or 1)
