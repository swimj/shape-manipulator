"""The `sm` command."""

from __future__ import annotations

import time

_CLI_START = time.monotonic()

import argparse
import hashlib
import json
import os
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import tomlkit

from . import (
    app_actions, arcs, chief_config, command_log, config, feedback_reply, handin_files, handins, lessons, project_context,
    upgrade_pending,
)
from .core import (
    HANDIN_BODY_BYTES, HANDLES, Caller, Core, HandleError, HandinReviewed, RoleError, available_handles,
    observe_due_sync, pending_handins, receive_handin, reference_sources, research_status, sync_status, unseen_app_actions,
)
from .ids import is_handle
from .inspection import public_identifier, public_routes
from .settings_view import (EDITABLE, policy_label, catalog_view, research_catalog, research_choices, runbook_warning,
                            settings_view, validation_message)
from .store import Store, dumps

if TYPE_CHECKING:
    from .chief_launch import Session


def _store(cfg: config.Config) -> Store:
    return Store(cfg.db_path)


def _core(cfg: config.Config) -> Core:
    from . import chief_copy, pr_feedback, restack
    from .dispatch import nudge_if_waiting

    store = _store(cfg)
    instance_dir = cfg.instance_dir or cfg.db_path.parent

    def nudge_dispatcher() -> None:
        nudge_if_waiting(store, instance_dir)

    return Core(store, policy=cfg.policy, project=cfg.project, instance_dir=instance_dir,
                rebase_pr=lambda ref, actor, seq: restack.request_rebase(cfg, store, instance_dir, ref, actor, seen_through=seq),
                feedback_pr=lambda ref, message, actor: pr_feedback.request(cfg, store, instance_dir, ref, message, actor),
                refresh_chief_copy=lambda: chief_copy.refresh(cfg, instance_dir),
                on_lane_freed=nudge_dispatcher, on_reply_queued=nudge_dispatcher)


def _print(value: Any) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def _parse_kv(pairs: list[str], *, text_key: str | None = None, verbatim: str | None = None) -> dict[str, Any]:
    """key=value pairs; values are parsed as JSON when they parse, else kept as strings."""
    out: dict[str, Any] = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not sep:
            raise SystemExit(f"expected key=value, got {pair!r}")
        packet_handle = key in ("builds_on", "before") and is_handle(raw.lower())
        if key == verbatim or (key == text_key and not raw.startswith('"')) or packet_handle:
            out[key] = raw
            continue
        try:
            out[key] = json.loads(raw)
        except json.JSONDecodeError:
            out[key] = raw
    return out


def _failure(args: argparse.Namespace, code: int, detail: Exception | str, prefix: str = "",
             summary: str = "Invalid command arguments") -> int:
    print(f"{prefix}{detail}", file=sys.stderr)
    # Exception text can quote arguments, file contents or subprocess output.
    if isinstance(detail, str):  # Only literals from the CLI itself.
        summary = detail
    elif isinstance(detail, OSError) and isinstance(detail.errno, int) and 0 < detail.errno < 4096:
        summary = os.strerror(detail.errno)
    elif isinstance(detail, config.LockBusy):
        summary = "Instance lock is busy"
    elif isinstance(detail, subprocess.CalledProcessError):
        summary = f"Subprocess exited with status {detail.returncode}"
    elif isinstance(detail, json.JSONDecodeError):
        summary = "Invalid JSON"
    args._error = summary
    return code


def _invoke(args: argparse.Namespace, cfg: config.Config, role: str, name: str, kwargs: dict[str, Any]) -> int:
    try:
        _print(_core(cfg).call(Caller.for_role(role, "cli"), name, **kwargs))
    except (RoleError, HandleError, TypeError) as exc:
        summary = "Role refused" if isinstance(exc, RoleError) else "Invalid handle arguments or state"
        return _failure(args, 2, exc, "error: ", summary)
    return 0


def cmd_call(args: argparse.Namespace) -> int:
    text_key = {"event_query": "subject", "deployment_status": "id", "service_deploy": "commit", "handoff_run": "id",
                "pr_read": "id", "pr_checks": "id", "pr_rebase": "id", "pr_feedback": "id", "handoff_control": "id",
                "guidance_add": "packet_id", "guidance_edit": "packet_id", "guidance_withdraw": "packet_id",
                "packet_shelve": "id", "packet_move_shelved": "id", "packet_drop_shelved": "id",
                "packet_decide": "id", "packet_route": "id", "packet_dismiss": "id", "packet_prioritize": "id"}.get(args.handle)
    verbatim = {"packet_shelve": "reason", "packet_drop_shelved": "reason",
                "pr_feedback": "message", "guidance_add": "message", "guidance_edit": "message",
                "pr_read": "path", "research_ask": "question", "open_research_thread": "framing",
                "open_sync_thread": "topics", "sync_schedule": "gist"}
    kwargs = json.loads(args.json) if args.json else _parse_kv(
        args.args, text_key=text_key, verbatim=verbatim.get(args.handle))
    return _invoke(args, config.load(), args.role, args.handle, kwargs)


def cmd_add(args: argparse.Namespace) -> int:
    return _invoke(args, config.load(), "chief", "intake_add", {"text": " ".join(args.text)})


def cmd_handoff(args: argparse.Namespace) -> int:
    endpoint = os.environ.get("SM_HANDOFF_SOCKET")
    try:
        if args.body_file == "-":
            body = sys.stdin.buffer.read(HANDIN_BODY_BYTES + 1)
        else:
            with Path(args.body_file).open("rb") as f:
                body = f.read(HANDIN_BODY_BYTES + 1)
    except OSError as exc:
        return _failure(args, 2, exc, "error reading hand-in body: ")
    if endpoint:
        from .handoff_socket import submit

        handin_id = submit(endpoint, args.instance or os.environ.get("SM_INSTANCE"),
                           args.summary, args.source, body, args.ref, args.label, args.attach)
    else:
        try:
            cfg = config.load()
            with closing(_store(cfg)) as store:
                handin_id = receive_handin(store, args.summary, args.source, body, args.ref, args.label,
                                           attachments=args.attach, instance_dir=cfg.instance_dir)
        except (sqlite3.OperationalError, OSError) as exc:
            return _failure(args, 1, exc, "cannot write the selected instance: ", "Instance write failed")
    print(handin_id)
    return 0


def board(cfg: config.Config, store: Store, instance_dir: "Path") -> str:
    """A readable overview of open work, with the next step for each packet."""
    from . import conflicts, merge_checks, replies
    from .core import LESSONS_BY_STATE, _rows, can_prioritize, feedback_stage
    from .dependencies import ordered_packets, pr_stacks
    from .projector import OPEN_PACKET
    from .research_threads import list_threads
    from .steering import RECENT_STEERS

    name = cfg.name
    route_settings = cfg.route_settings
    paused = upgrade_pending.is_pending(instance_dir)
    packets = _rows(ordered_packets(store.query, f"p.*, {replies.stage_sql()} AS reply_stage", OPEN_PACKET))
    tensions = _rows(store.query("SELECT * FROM tensions WHERE state = 'open' ORDER BY created_seq"))
    merged = _rows(store.query("""
        SELECT p.*,r.completion_seq,json_extract(e.payload,'$.completion.summary') AS summary
        FROM merge_records r JOIN packets p ON p.id=r.packet_id LEFT JOIN events e ON e.seq=r.completion_seq
        WHERE p.state='merged' ORDER BY r.seq DESC LIMIT 5"""))
    gaps = store.query_one("SELECT COUNT(*) FROM wiki_gaps")[0]
    items = store.query_one("SELECT COUNT(*) FROM items WHERE state IN ('open', 'held')")[0]
    cost = store.query_one(
        "SELECT COUNT(*), ROUND(SUM(COALESCE(cost_usd, 0)), 2), SUM(code_reads) FROM runs"
        " WHERE role IN ('shaper', 'compactor', 'reviewer', 'research', 'chief')"
    )

    def packet_title(p: dict) -> str:
        title = p["title"] if len(p["title"]) <= 72 else p["title"][:71] + "…"
        if p["state"] == "proposed" and p["revised_seq"] is not None:
            title += " (revised)"
        elif p["revision_kept_go"]:
            title += " (revised by shaper after go)"
        if p["urgent"]:
            title += " (urgent)"
        return title

    def show_feedback(p: dict, *, in_stack: bool = False) -> None:
        if checks := p.get("check_fix"):
            if checks["failed"]:
                out.append(f"      Checks failed at {checks['head'][:12]} · " + ", ".join(checks["failed"]))
            if stage := checks.get("stage"):
                label = {"queued": "queued", "agent": "running", "verify": "verifying the reply"}[stage]
                out.append(f"      Check fix {label}")
            elif checks["failed"] and checks["pending"]:
                out.append("      Waiting for remaining checks")
            if (checks.get("attention") and checks["attention"] != checks.get("diagnosis")
                    and p["state"] in ("pr_open", "merge_blocked")):
                out.append(f"      Needs you · {checks['attention']}")
            if checks.get("diagnosis"):
                label = feedback_reply.CHECK_LABELS.get(checks["outcome"], "Unverified diagnosis")
                out.append(f"      {label} at {checks['diagnosed_head'][:12]} · {checks['diagnosis']}")
        if question := p["feedback_question"]:
            label = "PR feedback question" if p["feedback_outcome"] == "needs_decision" else "PR feedback problem"
            if in_stack:
                label = "Needs you · " + label
            out.append(f"      {label} · {question}")
            if p["feedback_reply"] and p["feedback_reply"] != question:
                out.append(f"      Agent reply · {p['feedback_reply']}")
        elif outcome := p["feedback_outcome"]:
            out.append(f"      {feedback_reply.LABELS[outcome]} · {p['feedback_reply']}")

    groups = [
        ("proposed", lambda p: not p["go_on_clear"], "Waiting for your decision",
         f"decide in `sm -i {name} chief`: go (optionally attached), no-go, discuss, or defer"),
        ("proposed", lambda p: p["go_on_clear"], "Fast lane, in shaper review", "runs as soon as the shaper clears it"),
        ("discuss", lambda p: p["discussion_owner"] == "human", "Flagged by the shaper for your input", None),
        ("discuss", lambda p: p["discussion_owner"] == "shaper", "Waiting on shaper", None),
        ("blocked", lambda p: p["stop_reason"] == "check_in", "Needs you · check-in in Codex", None),
        ("blocked", lambda p: p["stop_reason"] == "handback", "Review complete · waiting to resume", None),
        ("blocked", lambda p: p["stop_reason"] == "plan_ready", "Needs you · attached plan ready to join", None),
        ("blocked", lambda p: p["reply_stage"] in replies.LABELS, "Queued", None),
        ("blocked", lambda p: replies.issue(p), "Needs you · answered hand-off", None),
        ("blocked", lambda p: p["stop_reason"] == "parent_closed" and not p["reply_stage"],
         "Needs you · parent PR closed", None),
        ("blocked", lambda p: p["stop_reason"] not in ("plan_ready", "parent_closed", "check_in", "handback") and not p["reply_stage"],
         "Needs you: the agent stopped without a PR", None),
        ("running", None, "Being worked on", None),
        ("merge_blocked", None, "Needs you · hand-off PR still open", None),
        ("pr_open", lambda p: p["merge_policy"] == "auto" or p["pr_state"] in ("CLOSED", "MERGED"), "PR waiting for harvest", None),
        ("pr_open", lambda p: p["merge_policy"] != "auto" and p["pr_state"] in (None, "OPEN"), "PR open, waiting for review and merge", f"after merging, run `sm -i {name} harvest --once`"),
        ("queued", None, "Queued for startup", None),
        ("approved", None, "Approved, not dispatched yet", None if paused else f"start with `sm -i {name} dispatch --once`"),
        ("failed", None, "Failed", None),
        ("shelved", None, "Shelved", None),
        ("deferred", None, "Deferred", None),
    ]
    def n(count: int, word: str) -> str:
        return f"{count} {word}" + ("" if count == 1 else "s")

    plan, _ = arcs.read(store.conn)
    intake = f"{n(items, 'idea')} in intake"
    if plan:
        saved = store.query_one("SELECT COUNT(*) FROM items WHERE state='saved'")[0]
        intake += f", {saved} saved"
    out = [f"{name}: {intake}, {n(len(tensions), 'open question')}, {n(gaps, 'wiki gap')}", ""]
    if plan:
        arc = arcs.summary(store.conn, plan)
        parts = [arc.get("goal")]
        if "vision" in arc:
            coverage = "Delivers" if arc["coverage"] == "delivers" else "Part of"
            parts.append(f"{coverage} {arc['vision']} ({arc['vision_path']})")
        parts.extend([arc.get("vision_issue"), arc["stage"]])
        out.extend(["Arc: " + " · ".join(filter(None, parts)), f"Progress: {arc['progress'] or '—'}",
                    f"Unknowns: {arc['unknowns'] or '—'}", ""])
    sync = sync_status(store, datetime.now(UTC))
    timing = sync["next_at"] or "unscheduled"
    out.extend([f"Next sync: {timing}" + (" (due)" if sync["due"] else ""), ""])
    if paused:
        out.extend([upgrade_pending.PAUSED, ""])
    if failures := merge_checks.active(store.conn):
        out.append("Needs you · checks after merge")
        for f in failures:
            out.extend([f"  {f['handle']} · {f['title']} · {merge_checks.label(f)} · {f['sha'][:10]}",
                        f"    {f['detail']}  {f['link']}", f"    {f['pr_url']}",
                        f"    Dismiss with sm -i {name} dismiss-check {f['seq']}"])
        out.append("")
    if context := project_context.status(store, cfg.project):
        state = "bound" if context["bound"] else "unbound"
        out.append(f"Project context · {state} · version {context['version']}")
        if "hint" in context:
            out.append(f"  Bind this clone with {context['hint']}")
        out.append("")
    if cfg.service_runbook:
        from .service import describe, history

        service = history(store)
        out.extend(["Needs you · service" if service["needs_you"] else "Service", f"  {describe(service)}", ""])
    if collections := handins.collection_status(store.conn, cfg):
        out.append("App collections")
        for entry in collections:
            last = entry["last_entry"] or "none"
            if entry["entry_at"]:
                last += f" at {entry['entry_at']}"
            out.append(f"  {entry['name']}  · last successful check {entry['last_success'] or 'never'}"
                       f"  · last entry {last}")
            if entry["problem"]:
                out.append(f"      {entry['problem']}")
        out.append("")
    actions = unseen_app_actions(store)
    if actions:
        out.append("Mac app actions since the chief's last look")
        for action in actions:
            note = f" · {action['note']}" if action["note"] else ""
            out.append(f"  {action['ts']}  {action.get('handle') or action['handin_id']}  {action['title']}  · {action['action']}{note}")
            if action.get("sender"):
                out.append(f"      {handins.PROJECT_LABEL}{action['sender']}")
        out.append("")
    inbox = pending_handins(store, store.get_cursor("chief:status"), datetime.now(UTC))
    if inbox:
        out.append("Pending hand-ins")
        for handin in inbox:
            new = " · new since chief's last look" if handin["new_since_last_look"] else ""
            count = handin["attachment_count"]
            files = f" · {count} attachment{'s' if count != 1 else ''}" if count else ""
            out.append(f"  {handin['id']}  {handin['summary']}  ({handin['source']}, {handin['age_hours']:g}h ago{files}{new})")
            if packet := handin.get("source_packet"):
                out.append(f"      {handins.caption(packet)}")
        out.append("")
    if sources := reference_sources(store):
        out.append("Reference sources")
        for source in sources:
            pin = " · pinned" if source["pinned"] else ""
            cited = f" · {n(source['citations'], 'citation')}" if source["citations"] else ""
            out.append(f"  {source['id']}  {source['summary']}{pin}{cited}")
            if message := source.get("project_message"):
                out.append(f"      {handins.PROJECT_LABEL}{message['sender']}")
            if packet := source.get("source_packet"):
                out.append(f"      {handins.caption(packet)}")
        out.append("")
    if threads := list_threads(store, cfg.name, since=store.get_cursor("chief:research"), peek=True):
        out.append("Interactive research")
        for thread in threads:
            reason = f" · {thread['reason']}" if thread["reason"] else ""
            out.append(f"  {thread['title']}  ({thread['first_turn']}{reason})  "
                       f"{thread['join_command'] or 'closed'}")
        out.append("")
    from .project_messages import question_status

    if exchanges := question_status(store, store.get_cursor("chief:research"), all_answers=True):
        out.append("Project questions")
        for row in exchanges:
            route = f"{row['sender']} → {row['recipient']}"
            out.append(f"  {row['id']}  {row['summary']}  ({route} · {row['state']} · {row['delivery']})")
            if row["answer"]:
                out.append(f"      {row['answer_id']}  {row['answer'][:240]}")
            if row["error"]:
                out.append(f"      {row['error']}")
        out.append("")
    research = research_status(store, store.get_cursor("chief:research"), all_answers=True)
    for group, heading in (("open", "Open research"), ("answered", "Answered research"), ("stopped", "Stopped research")):
        if research[group]:
            out.append(heading)
            for row in research[group]:
                detail = f"{row['agent']} · {row['reason'] or row['state']}"
                if group == "answered" and row["new_since_last_look"]:
                    detail += " · new since chief's last look"
                out.append(f"  {row['id']}  {row['question']}  ({detail})")
            out.append("")
    stacks = pr_stacks(packets)
    by_id = {p["id"]: p for p in packets}
    stacked = {pid for stack in stacks for pid in stack["packet_ids"]}
    # The landing row also shows the PR turn, its reply and any question.
    outside_landing = [p for p in packets if not p["landing"]]
    restack_attention = [p for p in outside_landing if p["state"] in ("pr_open", "merge_blocked") and p["restack_attention"]]
    stopped = [p for p in packets if p["dependency_issue"]]
    responding = [p for p in outside_landing if feedback_stage(p)]
    feedback_stopped = [p for p in outside_landing if p["feedback_question"] and p["state"] in ("pr_open", "merge_blocked")]
    check_jobs = [p for p in outside_landing if (p["check_fix"] or {}).get("stage")]
    landings = [p for p in packets if p["landing"]]
    rebasing = [p for p in outside_landing if conflicts.rebase_stage(p)]
    check_stopped = [p for p in outside_landing if (p["check_fix"] or {}).get("attention")
                     and p["state"] in ("pr_open", "merge_blocked") and p not in restack_attention + feedback_stopped]
    grouped = stacked.union(p["id"] for p in stopped + restack_attention + responding + feedback_stopped
                            + check_jobs + check_stopped + rebasing + landings)
    single = [p for p in packets if p["id"] not in grouped]
    sections = [("Needs you · landing", None, [p for p in landings if p["id"] not in stacked and p["landing"]["stage"] == "needs_you"]),
                ("Landing PRs", None, [p for p in landings if p["id"] not in stacked and p["landing"]["stage"] != "needs_you"]),
                ("Needs you · PR feedback", None, [p for p in feedback_stopped if p["id"] not in stacked]),
                ("Needs you · PR checks", None, [p for p in check_stopped if p["id"] not in stacked]),
                ("Check fixes", None, [p for p in check_jobs if p["id"] not in stacked]),
                ("Rebases in progress", None, [p for p in rebasing if p["id"] not in stacked]),
                ("PR feedback in progress", None, [p for p in responding if p["id"] not in stacked]),
                ("Needs you · restack pending", None, [p for p in restack_attention if p["id"] not in stacked]),
                ("Needs you · dependency stopped", None, stopped)]
    for state, pred, heading, hint in groups:
        rows = [p for p in single if p["state"] == state and (pred is None or pred(p))]
        sections.append((heading, hint, rows))
    for stack in stacks:
        sections.append((f"Open PR stack · {stack['label']}", None, [by_id[pid] for pid in stack["packet_ids"]]))
    for heading, hint, rows in sections:
        if not rows:
            continue
        out.append(f"{heading}" + (f"  ({hint})" if hint else ""))
        for p in rows:
            state = p["state"]
            mode = "attached" if p["execution"] == "attached" else "hand-off"
            out.append(f"  {p['handle']:<4}  {p['size']}  {mode:<8}  {packet_title(p)}")
            if p["urgent"] and can_prioritize(p):
                out.append(f"      Clear urgent with `sm -i {name} decide {p['handle']} not-urgent`")
            if state in ("proposed", "discuss", "deferred", "approved", "queued"):
                route = config.packet_route_name(p, route_settings)
                if route not in ("default", "pinned"):
                    out.append(f"      {route.capitalize()} route")
                elif route == "pinned":
                    out.append("      Pinned · " + " · ".join(f"{k}={v}" for k, v in p["implementer"].items()))
            elif p["model"] and (state == "running" or p["execution"] == "attached"):
                label = "Planning · " if p["execution"] == "attached" else ""
                settings = (p["model"], p["reasoning_effort"], p["service_tier"])
                out.append("      " + label + " · ".join(v for v in settings if v))
            if state == "deferred" and p["decision_note"]:
                out.append(f"      {p['decision_note']}")
            if state == "shelved":
                out.append(f"      {p['shelved_at']} · {p['shelve_reason']}")
                if p["pr_url"]:
                    out.append(f"      {p['pr_url']} · last known {p['pr_state'] or 'unknown'}")
                out.append(f"      return with `{cfg.attach_command(p['handle'])}`")
                continue
            if p["route_wait"]:
                out.append(f"      {p['route_wait']}")
            if p["waiting_on"]:
                reason = f" · parent {p['dependency_issue']}" if p["dependency_issue"] else ""
                if p["parent_state"] == "shelved":
                    reason = " · parent shelved"
                out.append(f"      waiting on {p['waiting_on']}{reason}")
            if p["landing"]:
                from .landing import LABELS

                item = p["landing"]
                out.append(f"      {LABELS[item['stage']]}" + (" · " + item["reason"] if item["reason"] else ""))
            show_feedback(p, in_stack=p["id"] in stacked)
            if feedback_stage(p) == "agent" or (p["check_fix"] or {}).get("stage") == "agent":
                log = instance_dir / "runs" / f"{p['restack_job']['run_id']}.log"
                out.append(f"      watch: tail -f {log}")
            if state == "merge_blocked" and p["id"] in stacked and p not in responding + check_jobs + rebasing + restack_attention:
                out.append("      Needs you · hand-off PR still open")
            if p["restack_attention"] and p["id"] in stacked:
                out.append("      Needs you · restack pending")
            if (note := conflicts.restack_note(store.query, p)) and note != p["question"]:
                out.append(f"      {note}")
            if state == "running":
                if p["joined"] or p["run_id"] == "attached":
                    out.append("      working with you")
                elif p["run_id"]:
                    log = instance_dir / "runs" / f"{p['run_id']}.log"
                    out.append(f"      watch: tail -f {log}")
            if label := replies.LABELS.get(p["reply_stage"]):
                out.append(f"      {label}")
            elif issue := replies.issue(p):
                out.append(f"      {issue}")
            elif state == "blocked":
                q = " ".join((p.get("question") or "").split())
                out.append(f"      said: {q[:200] + ('…' if len(q) > 200 else '') if q else '(see the thread)'}")
                if p["stop_reason"] in ("check_in", "handback"):
                    out.append(f"      sm: {p['title']} · codex://threads/{p['thread_id']}")
                elif p.get("thread_id") and p["execution"] == "handoff":
                    out.append(f"      answer the shaper's question in `sm -i {name} chief`")
                elif not p.get("thread_id") and p.get("worktree"):
                    out.append(f"      worktree: {p['worktree']}")
            if p["joined"] and p["execution"] == "handoff" and p["stop_reason"] != "handback" and state != "shelved":
                out.append(f"      with you · return with `sm -i {name} hand-back {p['handle']}`")
            if p.get("thread_id") and p.get("worktree") and state in ("running", "blocked", "merge_blocked", "failed"):
                out.append(f"      join with `{cfg.attach_command(p['handle'])}`")
            if p.get("pr_url"):
                out.append(f"      {p['pr_url']}")
            if p.get("worktree") and state in ("pr_open", "merge_blocked", "failed"):
                out.append(f"      worktree: {p['worktree']}")
            if state in ("merge_blocked", "failed") and p.get("failure") and p not in responding + rebasing + restack_attention:
                out.append(f"      {p['failure'][:200]}")
        out.append("")
    if not packets:
        out += ["No packets in progress.", ""]
    active_lessons = store.query(LESSONS_BY_STATE, ("active",))
    if active_lessons:
        out.append("Active lessons")
        for lesson in active_lessons:
            packet = lesson["handle"] or lesson["packet_id"]
            out.append(f"  #{lesson['id']}  packet {packet}  {lesson['what_happened']}")
            out.append(f"      {lesson['why_premature']}")
        out.append("")
    proposals = lessons.proposals(store, cfg.policy["lesson_issue_repo"], cfg.project)
    if proposals:
        out.append(f"Lesson proposals  (review in `sm -i {name} chief`)")
        for p in proposals:
            target = f" ({p['issue_repo'] or 'local intake'})" if p["outcome"] == lessons.SM else ""
            out.append(f"  #{p['proposal_id']}  lesson #{p['lesson_id']}  {p['outcome']}{target}  {p['rationale']}")
            if p["state"] == "approved":
                out.append(f"      Approved · awaiting issue filing. {p['error'] or ''}".rstrip())
        out.append("")
    restacks = store.query("SELECT p.handle, json_extract(e.payload,'$.note') AS note FROM events e"
                           " JOIN packets p ON p.id=e.subject WHERE e.kind='pr_restacked' ORDER BY e.seq DESC LIMIT 10")
    if restacks:
        out.append("Recent restacks")
        out.extend(f"  {row['handle']}  {row['note']}" for row in restacks)
        out.append("")
    steers = store.query(RECENT_STEERS)
    if steers:
        out.append("Recent hand-off steers")
        for s in steers:
            reason = f" ({s['reason']})" if s["reason"] else ""
            out.append(f"  {s['handle']}  {s['actor']}  {s['status']}{reason}  {s['message']}")
        out.append("")
    if tensions:
        out.append(f"Open questions for you  (answer in `sm -i {name} chief`)")
        out += [f"  {t['id']}  {t['title']}" for t in tensions]
        out.append("")
    if merged:
        out.append("Recently merged")
        for p in merged:
            out.append(f"  {p['handle']:<4}  {packet_title(p)}  {p['pr_url'] or ''}")
            if p["completion_seq"] is None:
                out.append("      Summary pending")
            elif p["summary"]:
                out.append("      " + " ".join(p["summary"].split()))
            show_feedback(p)
        out.append("")
    if cost and cost[0]:
        reads = f", {cost[2]} chief code reads" if cost[2] is not None else ""
        out.append(f"sm overhead so far: {cost[0]} runs, ${cost[1]} recorded{reads}  (details: `sm -i {name} runs`)")
    return "\n".join(out).rstrip() + "\n"


def cmd_status(args: argparse.Namespace) -> int:
    cfg = config.load()
    home = config.config_path().parent
    if args.json:
        core = _core(cfg)
        with core.store.transaction():
            status = core.status(Caller.for_role("chief", "cli"), peek=True, full=True)
            # Keep app actions, PR replies, research answers and due holds pending for the chief.
            if not command_log.from_chief():
                core.store.set_cursor("chief:status", status["through_seq"])
        _print(status)
    else:
        print(board(cfg, _store(cfg), home), end="")
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    store = _store(config.load())
    after = max(store.max_seq() - args.last, 0) if args.after is None else args.after
    for e in store.events(after=after):
        print(f"{e.seq:>6} {e.ts[:19]} {e.ledger:<12} {e.kind:<20} {e.subject:<32} {e.actor}")
        if args.payload:
            print("       " + json.dumps(e.payload, ensure_ascii=False))
    return 0


def mcp_client_config(
    cfg: config.Config, role: str, run_id: str | None = None, name: str = "sm", *,
    chief_channel: bool = False, hosted: bool = False, conversation: UUID | None = None,
) -> dict[str, Any]:
    """MCP config for `claude --mcp-config` (also the shape `.mcp.json` uses).

    Headless role runs connect to one instance and use the name `sm` (tools: mcp__sm__*).
    Interactive sessions that see several instances need a distinct name per instance.
    """
    headers = {"Authorization": f"Bearer {cfg.tokens[role]}"}
    if role == "chief":
        if hosted:
            headers["X-SM-Surface"] = "hosted"
        elif chief_channel:
            headers["X-SM-Channel"] = "chief"
            if conversation:
                headers["X-SM-Conversation"] = str(conversation)
    if run_id:
        headers["X-SM-Run"] = run_id
    return {"mcpServers": {name: {"type": "http", "url": cfg.mcp_url, "headers": headers}}}


def cmd_mcp_config(args: argparse.Namespace) -> int:
    text = json.dumps(mcp_client_config(config.load(), args.role, args.run_id, args.name), indent=2)
    if args.out:
        import os

        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text + "\n")
        print(f"Wrote {args.out} (contains the {args.role} token; mode 0600)")
    else:
        print(text)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .mcp_server import serve

    cfg = config.load()
    if args.port:
        cfg.port = args.port
    serve(_core(cfg), cfg)
    return 0


@dataclass(frozen=True)
class ChiefLaunch:
    cwd: Path
    session: Session
    mcp_path: Path
    db_path: Path
    settings: dict
    tools: list[str]
    allowed: list[str]
    prompt: str
    flags: dict[str, str]
    fingerprint: str
    role: config.RoleSettings
    permission_mode: Literal["auto", "default"]

    def argv(self) -> list[str]:
        selector = (["--session-id", self.session.id] if self.session.resume_arg is None else [])
        argv = [
            "claude", *selector, "--setting-sources", "", "--strict-mcp-config", "--mcp-config", str(self.mcp_path),
            "--settings", json.dumps(self.settings), "--permission-mode", self.permission_mode,
            *(word for name, value in self.flags.items() for word in ("--" + name, value)),
            "--tools", ",".join(self.tools), "--allowedTools", *self.allowed, *self.role.flags(),
            "--append-system-prompt", self.prompt,
        ]
        if self.session.resume_arg is not None:
            argv.extend(["--resume", self.session.resume_arg])
        if self.session.kind != "fresh":
            argv.extend(["--system-prompt-snapshot", "off"])
        return argv


def chief_command(cfg: config.Config, instance_dir: Path, *args, **kwargs) -> tuple[Path, list[str], Path]:
    launch = chief_launch_config(cfg, instance_dir, *args, **kwargs)
    return launch.cwd, launch.argv(), launch.mcp_path


def chief_launch_config(cfg: config.Config, instance_dir: Path, allow_bash: bool | None = None,
                        snapshot: dict[str, str] | None = None, *, session: Session | None = None,
                        launch_id: int | None = None, prepare_uploads: bool = False,
                        read_socket: str | None = None, scratch: Path | None = None, hosted: bool = False) -> ChiefLaunch:
    """One launch definition shared by the terminal and Agent SDK."""
    from . import agents, chief_copy, chief_guidance, chief_launch, chief_memory, chief_reads, chief_shell, research
    from .chief_catchup import POST_TOOL_MATCHER

    instance = instance_dir.name
    instance_dir = instance_dir.resolve()
    memory = chief_copy.memory_dir(instance_dir)
    session = session or chief_launch.Session.select(instance_dir)
    uploads = chief_reads.session_uploads(session.id, prepare=prepare_uploads)
    rex_granted = chief_reads.rex_uploads_available()
    handins = handin_files.root(instance_dir)
    handins_granted = not handins.is_symlink() and (not handins.exists() or handins.is_dir())
    if handins_granted and prepare_uploads:
        handins.mkdir(mode=0o700, exist_ok=True)
    repo = cfg.project.get("repo_path")
    code = chief_copy.current(instance_dir) if repo else None
    db = str(cfg.db_path.resolve())
    # A terminal launch can coexist with a hosted conversation for this instance.
    mcp_path = instance_dir / ("mcp-chief-host.json" if hosted else "mcp-chief.json")
    guard = shlex.join([sys.executable, "-I", chief_memory.__file__, str(memory)])
    guard_args = [sys.executable, "-I", chief_reads.__file__, str(memory),
                  "workspace" if code else "memory", str(code) if code else "", db,
                  str(Path(repo).expanduser().absolute()) if repo else "",
                  "--rex-uploads" if rex_granted else "", instance, "--handins" if handins_granted else ""]
    read_guard = shlex.join([*guard_args, "", "--hosted"] if hosted else guard_args)
    settings = {
        "autoMemoryEnabled": True,
        "autoMemoryDirectory": str(memory),
        "env": {"CLAUDE_CODE_FORK_SUBAGENT": "0"},
        "permissions": {"blockReadsOutsideWorkingDirectories": True, "blockWritesOutsideWorkingDirectories": True},
        "hooks": {"PreToolUse": [
            {"matcher": "^(Edit|Write)$", "hooks": [{"type": "command", "command": guard, "onFailure": "block"}]},
            {"matcher": "^(Read|Grep|Glob|mcp__sm__status|mcp__sm__pr_read|mcp__sm__pr_land.*|mcp__sm__service_.*|mcp__sm__project_.*)$",
             "hooks": [{"type": "command", "command": read_guard, "onFailure": "block"}]},
        ]},
    }
    facts = []
    if launch_id is not None:
        facts.append(f"This boot's diagnostics are available with chief_launch(launch_id={launch_id}).")
    if snapshot:
        facts.append(f"At launch, {snapshot['ref']} was {snapshot['commit']} (checked {snapshot['checked_at']}).")
    if scratch:
        facts.append(f"Use $SM_CHIEF_SCRATCH ({scratch / 'work'}) for tests, builds and diagnostic output. "
                     "It lasts only for this launch.")
    # Claude's outside-read block also applies to hook approvals. Its directory
    # grants are loaded at startup and skip directories that don't exist yet.
    directories = []
    write_denials = []
    if uploads is not None:
        directories.append(str(uploads))
        write_denials.append("~/.claude/uploads")
        facts.append(f"This chat's attachment directory is {uploads}.")
    if rex_granted:
        rex = chief_reads.REX_UPLOADS
        directories.append(str(rex.expanduser()))
        write_denials.append(str(rex))
        facts.append(f"The Rex uploads directory is {rex.expanduser()}.")
    if handins_granted:
        directories.append(str(handins))
        write_denials.append(f"/{handins}")  # Claude permission rules use // for absolute paths.
        facts.append(f"The read-only hand-in attachment directory is {handins}.")
    if directories:
        settings["permissions"]["additionalDirectories"] = directories
        settings["permissions"]["deny"] = [f"Edit({root}/**)" for root in write_denials]
    start_hooks = [{"type": "command", "command": read_guard}]
    settings["hooks"]["SessionStart"] = [{"matcher": "startup|resume", "hooks": start_hooks}]
    tools = [*agents.READ_TOOLS, "Edit", "Write", "AskUserQuestion", "TaskStop", "ScheduleWakeup", *research.WEB_TOOLS]
    if allow_bash is None:
        allow_bash = cfg.policy["chief_shell"]
    if allow_bash:
        # Monitor can execute a shell command and uses Bash's permission checks.
        tools.extend(["Bash", "Monitor"])
        shell_guard = shlex.join([*guard_args, "--scratch-shell", "--hosted" if hosted else ""])
        chief_shell.configure(settings, cfg, instance_dir, shell_guard)
        if scratch and not code:
            facts.append(f"Use the absolute path {memory} for memory reads and searches.")
    chief_tools = [f"mcp__sm__{name}" for name, spec in available_handles(cfg).items()
                   if "chief" in spec.roles and name != "pr_read"]
    definitions = {
        # An empty main-agent prompt preserves Claude's system prompt and our appended chief instructions.
        "chief": {"description": "Interactive chief of staff", "prompt": "",
                  "tools": ["Agent(investigator)", *tools, *chief_tools]},
        "investigator": {"description": "Research a focused question about code, public facts or sm state.",
                         "prompt": research.investigator_prompt(cfg, code, attachments=handins_granted),
                         "model": "inherit", "omitClaudeMd": True,
                         "mcpServers": [{"packet_files": research.packet_file_server(cfg)}],
                         "tools": research.investigator_tools(cfg)},
    }
    if allow_bash:
        definitions["chief"]["tools"].append(chief_config.CHANGE_TOOL)
        definitions["chief"]["mcpServers"] = [{"chief_settings": {
            "type": "stdio", "command": sys.executable,
            "args": ["-I", "-m", "shape_manipulator.chief_config", str(instance_dir)],
        }}]
        settings["permissions"]["ask"] = [chief_config.CHANGE_TOOL]
    # Use the CLI definitions on both paths to preserve investigator-only MCP servers and omitClaudeMd.
    flags = {"agents": json.dumps(definitions), "agent": "chief"}
    catchup = {"type": "command", "timeout": 1,
               "command": shlex.join([sys.executable, "-I", "-m", "shape_manipulator.chief_catchup",
                                      db, str(instance_dir)])}
    settings["hooks"]["PostToolUse"] = [{
        "matcher": POST_TOOL_MATCHER,
        "hooks": [catchup],
    }]
    if not hosted:
        settings["statusLine"] = {
            "type": "command", "command": shlex.join([sys.executable, "-I", "-m", "shape_manipulator.chief_limits", db]),
        }
    if not hosted and cfg.policy["chief_live_notices"]:
        flags["dangerously-load-development-channels"] = "server:sm"
        facts.append("Live sm notices are enabled for this terminal launch.")
        catchup = catchup | {"command": catchup["command"] + " --actions-only"}
    settings["hooks"]["UserPromptSubmit"] = [{"hooks": [catchup]}]
    allowed = ["Agent(investigator)", "mcp__sm", *research.FILE_TOOLS, *research.WEB_TOOLS]
    guidance = chief_guidance.build(cfg.project, cfg, hosted=hosted)
    # Hash the actual grants, hooks, sandbox and agent definitions before binding
    # the boot ID, published revision, scratch directory and private read socket.
    # Tokens affect MCP authentication and redaction. Keep this digest in memory.
    role = cfg.role_settings("chief")
    # An explicit mode overrides the transcript on both path and UUID resumes.
    # Claude Code falls back to manual ("default") when auto is unavailable.
    permission_mode = "auto" if cfg.policy["chief_permission_mode"] == "auto" else "default"
    fingerprint = hashlib.sha256(dumps([
        version("shape-manipulator"), guidance.version, guidance.tools_version,
        settings, flags, tools, allowed, vars(role), permission_mode,
        cfg.mcp_url, cfg.tokens, cfg.base_branch if repo else None, cfg.policy["chief_idle_seconds"],
    ]).encode()).hexdigest()
    if facts:
        start_hooks.insert(0, {"type": "command", "command": shlex.join(["printf", "%s\\n", *facts])})
    if allow_bash:
        chief_shell.bind_resources(settings, read_socket, scratch)
    return ChiefLaunch(chief_copy.launch_dir(instance_dir, allow_bash), session, mcp_path, Path(db), settings,
                       ["Agent", *tools], allowed, guidance.prompt, flags, fingerprint, role, permission_mode)


def _start_interactive(session: ExitStack, argv: list[str], pass_fds: tuple[int, ...]) -> subprocess.Popen:
    # The client shares the foreground terminal and handles its own Ctrl-C.
    client = session.enter_context(subprocess.Popen(argv, restore_signals=False, pass_fds=pass_fds))

    # A terminal hangup or a kill directed at sm must also reach its client.
    def forward(signum: int, frame: Any) -> None:
        client.send_signal(signum)

    for signum in (signal.SIGHUP, signal.SIGTERM):
        if signal.getsignal(signum) == signal.SIG_DFL:
            signal.signal(signum, forward)
            session.callback(signal.signal, signum, signal.SIG_DFL)
    return client


def _wait_interactive(client: subprocess.Popen) -> int:
    while True:
        try:
            return client.wait()
        except KeyboardInterrupt:
            continue


def _interactive(argv: list[str], *, pass_fds: tuple[int, ...] = ()) -> int:
    with ExitStack() as session:
        return _wait_interactive(_start_interactive(session, argv, pass_fds))


def cmd_chief_host(args: argparse.Namespace) -> int:
    if args.if_detached and not (args.reattach or (args.attach and args.resume and args.stream)):
        return _failure(args, 2, "--if-detached requires --reattach or --attach --resume with --stream")
    if args.attach or args.reattach or args.status:
        from . import chief_attach

        return chief_attach.run(args)
    launch_override = args.resume is not None or args.continue_session or args.allow_bash is not None
    if args.after or args.stream or args.keepalive or (args.serve and launch_override):
        return _failure(args, 2, "Invalid chief-host options")
    from .chief_timing import Timings

    args._timings = Timings(_CLI_START)
    with args._timings.measure("host_import"):
        from . import chief_host

    return chief_host.start(args, _prepare_chief)


def cmd_chief(args: argparse.Namespace) -> int:
    with ExitStack() as stack:
        prepared = _prepare_chief(args, stack)
        if isinstance(prepared, int):
            return prepared
        launch, _ = prepared
        os.chdir(launch.cwd)
        return _interactive(launch.argv())


def _prepare_chief(args: argparse.Namespace, stack: ExitStack, *, runtime=None) -> int | tuple[ChiefLaunch, config.Config]:
    from . import agents, chief_copy, chief_launch
    from .chief_timing import Timings
    from .dispatch import CommandError
    from .project_messages import file_grant

    hosted_timings = getattr(args, "_timings", None) if getattr(args, "serve", False) else None
    timings = hosted_timings or Timings()
    with timings.measure("config"):
        cfg = config.load()
    hosted = args.command == "chief-host"
    allow_bash = cfg.policy["chief_shell"] if args.allow_bash is None else args.allow_bash
    instance_dir = config.config_path().parent.absolute()
    session = chief_launch.Session.select(instance_dir, continue_session=args.continue_session, resume=args.resume)
    snapshot = None
    launch_id = None
    if not args.dry_run:
        def record(error=None):
            return chief_launch.record(cfg, instance_dir, session, allow_bash, snapshot, error, check,
                                       hosted=hosted, timings=hosted_timings)

        check = chief_launch.SessionCheck("not_checked")
        if session.resume_arg is not None:
            workspace = chief_copy.launch_dir(instance_dir, allow_bash)
            cwd = workspace if workspace.is_dir() and not workspace.is_symlink() else instance_dir
            with timings.measure("session_check"):
                check = chief_launch.session_check(session.id, cwd, session.resume_arg)
            if check.status == "running":
                record()
                if hosted:
                    return _failure(args, 1, "Chief conversation is already running")
                where = "in another terminal" if check.interactive else "in the background"
                print(f"The {instance_dir.name} chief conversation {session.id} is still running {where}.",
                      check.recovery(session.id, instance_dir.name),
                      "Avoid `claude attach` and `--fork-session`. They bypass sm's chief arguments, hooks and tools.",
                      sep="\n", file=sys.stderr)
                args._error = "Chief conversation is already running"
                return 1
        # Some Claude builds omit SDK sessions from the active listing. Serialize both
        # sm launch paths by UUID even when the external check was inconclusive.
        try:
            uid = UUID(session.id)
        except ValueError:
            uid = None  # Terminal --resume also accepts a free-form selector.
        if uid:
            try:
                with timings.measure("session_lock"):
                    stack.enter_context(agents.locked(instance_dir, f"chief-{uid}"))
            except config.LockBusy:
                check = chief_launch.SessionCheck("running", "sm")
                record()
                return _failure(args, 1, "Chief conversation is already running")
        publishing = False
        preparation_error = None
        try:
            with timings.measure("workspace"):
                imported = chief_copy.prepare_memory(instance_dir)
                if allow_bash:
                    chief_copy.prepare_shell(instance_dir, with_code=bool(cfg.project.get("repo_path")))
            if imported:
                print(f"Both chief memory directories contained files. Imported chief-memory/ into {imported}.",
                      file=sys.stderr, flush=True)
            if cfg.project.get("repo_path"):
                publishing = True
                with timings.measure("publish"):
                    snapshot = chief_copy.refresh(cfg, instance_dir, timings=timings)
        except (CommandError, OSError, ValueError) as exc:
            preparation_error = exc
        launch_id = record(preparation_error if publishing else None)
        if preparation_error:
            return _failure(args, 1, preparation_error, "Could not start chief: ", "Could not prepare chief memory or checkout")
        if snapshot and args.command == "chief":
            print(f"{snapshot['ref']} at {snapshot['commit']} (checked {snapshot['checked_at']})", flush=True)
    try:
        scratch = endpoint = None
        if allow_bash and not args.dry_run:
            with timings.measure("scratch"):
                scratch = stack.enter_context(chief_copy.scratch(cfg, instance_dir, snapshot))
            with timings.measure("read_socket"):
                endpoint = stack.enter_context(chief_config.listen(instance_dir))
        if runtime is not None:
            # The fingerprint and grants must be built against the actual SDK tool definitions.
            with timings.measure("runtime_wait"):
                runtime.result()
        with timings.measure("launch_config"):
            launch = chief_launch_config(cfg, instance_dir, allow_bash, snapshot, session=session,
                                         launch_id=launch_id, prepare_uploads=not args.dry_run,
                                         read_socket=endpoint, scratch=scratch, hosted=hosted)
    except (OSError, RuntimeError) as exc:
        return _failure(args, 1, exc, "Could not prepare chief session: ")
    if args.dry_run:
        argv = launch.argv()
        print(f"cd {shlex.quote(str(launch.cwd))}")
        prompt_index = argv.index("--append-system-prompt") + 1
        stamp = argv[prompt_index].splitlines()[-1]
        print(shlex.join([*argv[:prompt_index], f"<chief prompt> {stamp}", *argv[prompt_index + 1:]]))
        return 0
    # Check the inode before truncation. A second link in a readable tree
    # would expose the bearer under a name the sandbox cannot anticipate.
    try:
        with timings.measure("mcp_config"):
            fd = os.open(launch.mcp_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, "w") as f:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return _failure(args, 1, "The chief MCP config must be a private regular file without links.")
                os.fchmod(fd, 0o600)
                f.truncate(0)
                client = mcp_client_config(cfg, "chief", chief_channel=cfg.policy["chief_live_notices"],
                                           hosted=hosted, conversation=uid)
                directories = launch.settings["permissions"].get("additionalDirectories", [])
                client["mcpServers"]["sm"]["headers"]["X-SM-Files"] = stack.enter_context(
                    file_grant(instance_dir.resolve(), directories, session.id, scratch))
                f.write(json.dumps(client, indent=2))
    except OSError as exc:
        return _failure(args, 1, exc, "Could not prepare chief MCP config: ")
    return launch, cfg


def _clean_worktrees(cfg: config.Config, store: Store, *, preview: bool = False) -> int:
    from . import worktree_cleanup

    try:
        notes = worktree_cleanup.cleanup(cfg, store, preview=preview)
    except worktree_cleanup.ERRORS as exc:
        print(f"Worktree cleanup failed: {exc}", file=sys.stderr)
        return 1
    for note in notes:
        print(note)
    if not notes and preview:
        print("No packet worktrees due for cleanup.")
    return int(any("cleanup failed:" in note for note in notes))


def cmd_worktree_cleanup(args: argparse.Namespace) -> int:
    cfg = config.load()
    with closing(Store(cfg.db_path, initialize=False)) as store:
        return _clean_worktrees(cfg, store, preview=args.preview)


def cmd_check_shaper(args: argparse.Namespace) -> int:
    from . import agents
    from .research_threads import list_threads

    cfg = config.load()
    with closing(_store(cfg)) as store:
        now = datetime.now(UTC)
        observe_due_sync(store, now)
        list_threads(store, cfg.name)  # Recover lost first-turn owners.
        agents.wake_shaper(store, cfg, config.home())
        try:
            handin_files.cleanup(store, cfg.instance_dir or config.home(), now)
        except (OSError, ValueError) as exc:
            return _failure(args, 1, exc, "cannot clean up expired hand-in attachments: ")
        return _clean_worktrees(cfg, store)


def cmd_tick(args: argparse.Namespace) -> int:
    from . import agents, wiki
    from .dispatch import CommandError

    cfg = config.load()
    instance_dir = config.config_path().parent
    store = _store(cfg)
    timeout = args.timeout
    if timeout is None:
        timeout = 3600 if args.role == "compactor" and cfg.role_settings("compactor").agent == "codex" else 1800
    try:
        with agents.locked(instance_dir, args.role) as lock:
            if args.role == "research":
                from . import research

                return research.tick(cfg, store, instance_dir, timeout=timeout, dry_run=args.dry_run,
                                     lock_fd=lock.f.fileno())
            if args.role == "compactor":
                return wiki.compact(cfg, store, instance_dir, force=args.force, scheduled=args.scheduled,
                                    dry_run=args.dry_run, timeout=timeout, pass_fds=(lock.f.fileno(),))
            if args.role == "reviewer":
                if not store.query_one(f"SELECT 1 {lessons.REVIEWABLE} LIMIT 1"):
                    print("reviewer: no lessons awaiting review")
                    return 0
                plan = agents.plan_reviewer(cfg, instance_dir)
            else:
                if not args.force and not (agents.should_shape(store, cfg.policy)
                                           or (args.custodial and agents.has_work(store, "shaper"))):
                    print("shaper: nothing due")
                    return 0
                try:
                    plan = agents.plan_shaper(cfg, instance_dir, dry_run=args.dry_run)
                except (CommandError, OSError, ValueError) as exc:
                    return _failure(args, 1, exc, "Could not prepare shaper checkout: ", "Could not prepare shaper checkout")
            if args.dry_run:
                print(f"cd {plan.cwd}")
                if cfg.custom(plan.role):
                    print(f"{plan.role}: custom command")
                else:
                    print(shlex.join([*plan.argv[:-1], "<prompt>"]))
                return 0
            attempted_through = store.max_seq()
            print(f"{plan.role} run {plan.run_id} started; watch: tail -f {plan.log_path}", flush=True)
            result = agents.execute(cfg, plan, timeout=timeout)
            agents.record(store, plan, result)
            if args.role == "reviewer":
                return result.exit_code
    except agents.LockBusy as exc:
        print(str(exc))
        return 0

    try:
        agents.wake_shaper(store, cfg, instance_dir, attempted_through=attempted_through)
    except OSError as exc:
        print(f"shaper follow-up wake failed: {exc}", file=sys.stderr)
    cost = result.usage.get("cost_usd")
    print(f"shaper run {plan.run_id} exited {result.exit_code} in {result.duration_s}s"
          + (f", ${cost:.4f}" if isinstance(cost, (int, float)) else ""))
    # Deliver a reply or a fast-lane go as soon as the shaper finishes.
    from .dispatch import pending_reply

    urgent = store.query_one("SELECT COUNT(*) FROM packets WHERE state = 'approved' AND urgent = 1")
    if (urgent and urgent[0]) or pending_reply(store, lanes=cfg.handoff_lanes):
        _dispatch(store, instance_dir)
    return result.exit_code


def _dispatch(store: Store, instance_dir: Path) -> None:
    from . import agents
    from .dispatch import dispatch_once

    try:
        with agents.locked(instance_dir, "dispatcher"):
            cfg = config.load(instance_dir / "config.toml")
            print(dispatch_once(cfg, store, instance_dir, drain=True), flush=True)
    except agents.LockBusy as exc:
        print(str(exc))


def cmd_dispatch(args: argparse.Namespace) -> int:
    home = config.config_path().parent
    if upgrade_pending.is_pending(home):
        print(upgrade_pending.PAUSED)
        return 0
    cfg = config.load()
    _dispatch(_store(cfg), home)
    return 0


def cmd_harvest(args: argparse.Namespace) -> int:
    from . import agents
    from .harvest import harvest_once

    cfg = config.load()
    instance_dir = config.config_path().parent
    try:
        notes = harvest_once(cfg, _store(cfg), instance_dir)
    except agents.LockBusy as exc:
        print(str(exc))
        return 0
    if notes:
        print("\n".join(notes))
    elif sys.stdout.isatty():
        print("nothing to harvest")
    return 0


def cmd_collect(args: argparse.Namespace) -> int:
    from . import agents, collector

    cfg = config.load()
    try:
        # Share the job lock with other passes, but exclude a launchd reload.
        with agents.locked(cfg.instance_dir, "collect", shared=True), closing(_store(cfg)) as store:
            collector.run_once(cfg, store)
    except config.LockBusy:
        pass
    return 0


def cmd_complete_merges(args: argparse.Namespace) -> int:
    from . import merge_completion

    cfg = config.load()
    with closing(_store(cfg)) as store:
        try:
            merge_completion.run_once(cfg, store, cfg.instance_dir)
        except config.LockBusy:
            pass  # Another worker owns the completion conversation.
    return 0


def cmd_check_merges(args: argparse.Namespace) -> int:
    from . import merge_checks

    cfg = config.load()
    with closing(_store(cfg)) as store:
        try:
            merge_checks.run_once(cfg, store, config.home())
        except config.LockBusy:
            pass
    return 0


def cmd_dismiss_check(args: argparse.Namespace) -> int:
    return _invoke(args, config.load(), "chief", "merge_check_dismiss", {"seq": args.seq})


def cmd_feedback(args: argparse.Namespace) -> int:
    return _invoke(args, config.load(), "chief", "pr_feedback", {"id": args.packet, "message": args.message})


def cmd_handin(args: argparse.Namespace) -> int:
    from .agents import call_and_wake

    cfg = config.load()
    if args.action == "show":
        _store(cfg).close()  # Bring an older index up to date, as for sm snapshot.
        detail = handins.app_detail(cfg, args.id)
        if detail is None:
            raise HandleError(f"no hand-in {args.id!r}")
        _print(detail)
        return 0
    # Require a complete JSON string. Truncated input must never become a default decision.
    value = json.load(sys.stdin)
    if not isinstance(value, str):
        raise ValueError("expected a JSON string")
    name, kwargs = app_actions.review(args.id, args.action, value)
    core = _core(cfg)
    with closing(core.store):
        try:
            call_and_wake(core, cfg, app_actions.CALLER, name, kwargs)
        except HandinReviewed as exc:
            _print({"state": exc.state, "applied": False})
        else:
            _print({"state": "accepted" if args.action == "accept" else "dismissed", "applied": True})
    return 0


def cmd_decide(args: argparse.Namespace) -> int:
    from .agents import call_and_wake

    try:
        name, kwargs = app_actions.decision(args.packet, args.action, args.seen_through, args.note, args.other, args.revision)
    except ValueError as exc:
        return _failure(args, 2, str(exc))
    cfg = config.load()
    core = _core(cfg)
    with closing(core.store):
        result = call_and_wake(core, cfg, app_actions.CALLER, name, kwargs)
        if name == "pr_land_cancel":
            if result.get("submitted"):
                raise HandleError("GitHub already received a merge request. Check Work for remaining PRs.")
            if result["state"] != "cancelled":
                raise HandleError(f"Merge {result['state']}. Check Work for remaining PRs.")
        _print(result)
    return 0


def cmd_rebase(args: argparse.Namespace) -> int:
    return _invoke(args, config.load(), "chief", "pr_rebase", {"id": args.packet})


def cmd_land(args: argparse.Namespace) -> int:
    from . import agents, landing

    cfg = config.load()
    core = _core(cfg)
    caller = Caller("chief", "human:land")

    def show(pr: dict, label: str = "") -> None:
        print(f"{label}{pr['handle']} · {pr['pr_url']}")
        if pr["reason"]:
            print("  " + pr["reason"])
        if pr["failed"]:
            print("  Failed checks · " + ", ".join(pr["failed"]))

    def refusals(problems: list[dict]) -> None:
        for problem in problems:
            print(f"Couldn't queue {problem['ref']} · {problem['reason']}", file=sys.stderr)

    with closing(core.store):
        if args.cancel or args.preview:
            if len(args.packet) != 1:
                raise HandleError("Use one packet or PR with --preview or --cancel")
            action = core.pr_land_cancel if args.cancel else core.pr_land_preview
            _print(action(caller, args.packet[0]))
            return 0
        plans, rejected = landing.prepare(cfg, core.store, core.instance_dir, args.packet)
        refusals(rejected)
        members = {pr["id"]: pr for plan in plans for pr in plan["prs"]}
        for pr in members.values():
            show(pr)
        if not any(not pr.get("existing") for pr in members.values()):
            return int(bool(rejected))
        print("sm waits for current work and squashes when GitHub allows. Optional checks can fail. "
              "Verified rebases and agent pushes keep approval. Outside pushes stop it. New feedback cancels it.")
        try:
            answer = input("Approve background landing? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("No landing approved.")
            return 0
        refs = [plan["prs"][-1]["id"] for plan in plans]
        result = landing.queue(config.load(), core, caller.actor, refs, confirmed=plans)
        if result["prs"]:
            agents.wake_after(core, cfg, "pr_land", {}, result)
        for pr in result["prs"]:
            show(pr, "Queued · ")
        for pr in result["existing"]:
            show(pr, "Already queued · ")
        refusals(result["rejected"])
        if result["prs"]:
            print(f"Cancel with sm -i {cfg.name} land <handle> --cancel")
        return int(bool(rejected or result["rejected"]))


def cmd_link(args: argparse.Namespace) -> int:
    from .agents import LockBusy
    from .dispatch import CommandError
    from .harvest import link_pr

    cfg = config.load()
    try:
        print(link_pr(cfg, _store(cfg), config.home(), args.packet, args.pr))
    except (CommandError, ValueError, OSError, LockBusy) as exc:
        return _failure(args, 2, exc, "error: ", "Could not link the packet to the pull request")
    return 0


def cmd_runs(args: argparse.Namespace) -> int:
    store = _store(config.load())
    rows = store.query("SELECT * FROM runs ORDER BY recorded_seq DESC LIMIT ?", (args.last,))
    for r in rows:
        tokens = sum(r[k] or 0 for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens"))
        cost = f"${r['cost_usd']:.4f}" if r["cost_usd"] is not None else "-"
        reads = f"  code reads {r['code_reads']}" if r["code_reads"] is not None else ""
        context = ""
        if r["context_version"]:
            base = f"  base {r['base_commit'][:12]}" if r["base_commit"] else ""
            context = f"{base}  context {r['context_version']}"
        exit_code = r["exit_code"] if r["exit_code"] is not None else "-"
        turns = r["num_turns"] if r["num_turns"] is not None else "-"
        role = "/".join(r[key] for key in ("role", "agent", "model", "effort")
                        if r[key] and (key == "agent" or r[key] != "custom"))
        print(f"{r['run_id']}  {role:<12} {r['subject'] or '-':<32} exit {exit_code}  "
              f"{r['duration_s'] or 0:>6.0f}s  {cost:>9}  in {tokens:>8}  out {r['output_tokens'] or 0:>6}  "
              f"turns {turns}{reads}{context}")
    total = store.query_one("SELECT COUNT(*), ROUND(SUM(COALESCE(cost_usd, 0)), 4) FROM runs")
    print(f"{total[0]} runs, ${total[1] or 0} total")
    return 0


def cmd_routes(args: argparse.Namespace) -> int:
    from . import routes

    since = args.since or datetime.now(UTC).date() - timedelta(days=29)
    report = routes.report(config.load().db_path, since)
    if args.json:
        _print(report)
    else:
        print(routes.render(report))
    return 0


def cmd_spend(args: argparse.Namespace) -> int:
    from .spend import report

    if args.days < 1:
        return _failure(args, 2, "--days must be positive", "error: ")
    print(report(config.load().db_path, args.days, args.by))
    return 0


def cmd_chief_tokens(args: argparse.Namespace) -> int:
    from . import chief_tokens

    if args.days < 1:
        return _failure(args, 2, "--days must be positive", "error: ")
    report = chief_tokens.report(config.load().db_path, args.days)
    if args.json:
        _print(report)
    else:
        print(chief_tokens.render(report, args.calls))
    return 0


def cmd_record_chief(args: argparse.Namespace) -> int:
    from . import agents, chief_usage

    try:
        count = chief_usage.record(_store(config.load()), config.home())
    except agents.LockBusy as exc:
        print(str(exc))
        return 0
    print(f"Recorded {count} chief usage runs")
    return 0


def cmd_context(args: argparse.Namespace) -> int:
    cfg = config.load()
    try:
        with closing(_store(cfg)) as store:
            folder = project_context.sync(store, cfg.instance_dir, cfg.project, args.action)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return _failure(args, 1, exc, "Project context: ", "Could not update project context")
    if folder is None:
        print("Project context unbound")
    else:
        print(f"Project context {'bound to' if args.action == 'bind' else 'published at'} {folder}")
    return 0


def cmd_service(args: argparse.Namespace) -> int:
    from .service import Service, ServiceError, describe

    cfg = config.load()
    try:
        with closing(_store(cfg)) as store:
            service = Service(cfg, store)
            if args.action == "logs":
                print(service.logs(args.last), end="")
                return 0
            if args.action == "status":
                status = service.status()
                state = "running" if status["running"] else "stopped" if status["loaded"] else "not loaded"
                print(f"{cfg.name}: {state} · {describe(status)}")
                return 0
            if args.action == "deploy":
                result = service.deploy(args.commit)
            elif args.action == "rollback":
                result = service.rollback()
            else:
                result = service.restart()
            for warning in result["warnings"]:
                print(f"warning: {warning}", file=sys.stderr)
            if result["release"] is None:
                print(f"{cfg.name}: rollback stopped the unconfirmed first release")
            else:
                print(f"{cfg.name}: {args.action} succeeded · {result['release']} · health check passed")
    except (config.LockBusy, ServiceError, OSError, subprocess.SubprocessError) as exc:
        return _failure(args, 1, exc, "service: ", "Service command failed")
    return 0


def cmd_client(args: argparse.Namespace) -> int:
    from . import agents, client_service, client_store, launchd

    action = args.client_command
    try:
        if action == "serve":
            bind = client_service.settings(host=args.host, port=args.port)
            with agents.locked(client_store.prepare(), "serve"):
                client_service.serve(bind)
        elif action == "install":
            client_service.settings()
            launchd.install_client(args.render_only)
        elif action == "restart":
            client_service.settings()
            launchd.restart_client()
        elif action == "status":
            bind = client_service.settings()
            if not client_service.healthy(bind):
                return _failure(args, 1, f"Client service unavailable on {bind.host}:{bind.port}")
            print(f"Client service v1 ready on {bind.host}:{bind.port}")
        elif action == "mini-id":
            print(client_store.mini_id())
        else:
            store = client_store.ClientStore()
            if action == "pair":
                print(store.pair(args.name))
            elif action == "devices":
                for device in store.devices():
                    grants = [name for name in ("write", "chat") if device[f"can_{name}"]]
                    state = "active, can " + " and ".join(grants) if grants else "active, read-only"
                    if device["revoked"]:
                        state = f"revoked {device['revoked']}"
                    print(f"{device['id']}  {device['name']}  {state}  created {device['created']}"
                          f"  last used {device['last_used'] or 'never'}")
            elif action in ("grant-write", "remove-write"):
                enabled = action == "grant-write"
                if not store.set_write(args.device_id, enabled):
                    return _failure(args, 2, "No active device with that ID")
                print("Device can change all projects." if enabled else "Device write access removed.")
            elif action in ("grant-chat", "remove-chat"):
                enabled = action == "grant-chat"
                if not store.set_chat(args.device_id, enabled):
                    return _failure(args, 2, "No active device with that ID")
                print("Device can chat with Chief in all projects." if enabled else "Device chat access removed.")
            elif action == "revoke":
                if not store.revoke(args.device_id):
                    return _failure(args, 2, "No active device with that ID")
                print("Device revoked.")
    except (agents.LockBusy, OSError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        return _failure(args, 1, exc, "Client service error: ")
    return 0


def cmd_install_launchd(args: argparse.Namespace) -> int:
    from . import agents, launchd

    try:
        launchd.install(config.load(), config.home(), args.render_only)
    except (agents.LockBusy, ValueError, subprocess.CalledProcessError, OSError) as exc:
        return _failure(args, 1, exc, "LaunchAgent installation failed: ", "Could not install LaunchAgents")
    return 0


def cmd_upgrade(args: argparse.Namespace) -> int:
    from . import agents, upgrade

    try:
        return upgrade.finish() if args.finish else upgrade.upgrade()
    except (agents.LockBusy, ValueError, RuntimeError, subprocess.CalledProcessError, OSError) as exc:
        return _failure(args, 1, exc, "upgrade failed: ", "Could not complete the upgrade")


def _config_key(key: str) -> str:
    if key in ("cleanup", "merge_policy", "routes", "routes.default") or key in config.DEFAULT_ROUTE_ALIASES:
        return key
    if key == "policy.notify_command_configured" or (
            key.startswith("policy.") and key[7:] in config.DEFAULT_POLICY and key != "policy.notify_command"):
        return key
    if key in EDITABLE:
        return key
    if key.startswith("routes."):
        if config.valid_route_name(key.removeprefix("routes.")):
            return key
        raise argparse.ArgumentTypeError(config.ROUTE_ERROR)
    raise argparse.ArgumentTypeError(f"invalid choice: {key!r}")


def _route_config(home: Path, args: argparse.Namespace, doc: tomlkit.TOMLDocument | None) -> tuple[str, str]:
    from .settings_batch import stage_batch

    cfg = config.load(home / "config.toml")
    for warning in cfg.route_warnings():
        print(warning, file=sys.stderr)
    routes = public_routes(cfg, config.ImplementerSettings(cfg.implementer), cfg.routes)
    if args.key == "routes":
        current = json.dumps(routes)
        return current, current
    name = args.key.removeprefix("routes.")
    if name not in config.BUILTIN_ROUTES and (name not in cfg.routes or args.value is not None):
        raise ValueError(config.ROUTE_ERROR)
    if public_identifier(cfg, name) != name:
        raise ValueError("A route name must be a public identifier")
    old = json.dumps(routes[name])
    if doc is None:
        return old, old
    if name not in config.BUILTIN_ROUTES:
        # Only --clear is allowed on existing custom entries.
        doc.get("routes", {}).pop(name, None)
        return old, "(unset)"
    if args.offline:
        pair = {"model": args.value, "reasoning_effort": args.effort}
        config.validate_packet_implementer(pair)
        if name == "default":
            config.set_implementer_pins(doc, pair)
        else:
            if name == "light":
                doc.get("policy", {}).pop("light_implementers", None)
            doc.setdefault("routes", {})[name] = pair
    else:
        edit = {"clear": True} if args.clear else {"value": args.value}
        if args.effort is not None:
            edit["effort"] = args.effort
        try:
            stage_batch(doc, cfg, home, {args.key: edit})
        except ValueError as exc:
            raise ValueError(validation_message(cfg, exc)) from None
    settings = config.ImplementerSettings(doc.get("implementer", {}))
    updated = public_routes(cfg, settings, config.configured_routes(doc))
    return old, json.dumps(updated[name])


RESEARCH_MODELS = ("policy.research_model", "policy.research_thread_model")


def _thread_labels(cfg: config.Config) -> dict[str, str]:
    pins = cfg.research_thread_pins()
    return {"model": public_identifier(cfg, pins.get("model") or None) or "(catalog default)",
            "effort": (public_identifier(cfg, pins["effort"] or None) or "(no effort)")
            if "effort" in pins else "(catalog default)"}


def _config_value(home: Path, args: argparse.Namespace, doc: tomlkit.TOMLDocument | None,
                  until: datetime | None = None) -> tuple[str, str]:
    """Read one value or stage an edit and report the before and after labels."""
    from . import implementer

    key, value = args.key, args.value
    if key == "routes" or key.startswith("routes."):
        return _route_config(home, args, doc)
    path = home / "config.toml"
    if key == "project.context_path":
        old = str(config.context_folder(config.load(path).project) or "(unset)")
        if doc is None:
            return old, old
        config.set_context_path(doc, value)
        staged = config.from_document(path, doc.unwrap())
        return old, str(config.context_folder(staged.project) or "(unset)")
    if key == "service.runbook":
        cfg = config.load(path)
        old = cfg.service_runbook or "(unset)"
        if doc is None:
            return old, old
        config.set_service_runbook(doc, value)
        if warning := runbook_warning(cfg, value):
            print(f"{home.name}: {warning}", file=sys.stderr)
        return old, value or "(unset)"
    if key.startswith("policy."):
        from .settings_batch import stage_batch

        cfg = config.load(path)

        def label(current):
            if key in config.THREAD_KEYS:
                pair = _thread_labels(current)
                result = pair[config.THREAD_KEYS[key]]
            else:
                result = policy_label(current, key)
                if key == "policy.research_model":
                    pair = vars(current.role_settings("research"))
            if doc is not None and key in RESEARCH_MODELS:
                return f"{result} (effort: {pair['effort'] or 'not available'})"
            return result

        old = label(cfg)
        if doc is None:
            return old, old
        edits = {key: {"clear": True} if args.clear else {"value": value}}
        if args.effort is not None:
            edits[key.removesuffix("model") + "effort"] = {"value": args.effort}
        stage_batch(doc, cfg, home, edits)
        return old, label(config.from_document(path, doc.unwrap()))
    if key.startswith("implementer."):
        cfg = config.load(path)
        pin = key.removeprefix("implementer.")
        old = config.ImplementerSettings(cfg.implementer).label(pin, cfg)
        if doc is None:
            return old, old
        settings, _, _ = implementer.configure_document(doc, cfg, home, key=pin, value=value, until=until)
        return old, settings.label(pin, cfg)
    if doc is None:
        cfg = config.load(path)
        current = cfg.merge_policy
        return current, current

    assert value is not None
    old_policy = doc.get("project", {}).get("merge_policy", config.DEFAULT_MERGE_POLICY)
    old_lanes = doc.get("policy", {}).get("handoff_lanes", config.DEFAULT_POLICY["handoff_lanes"])
    policy = config.validate_merge_policy(value)
    config.validate_handoff_lanes(old_lanes, policy)
    if old_policy != policy:
        doc.setdefault("project", {})["merge_policy"] = policy
    return old_policy, policy


def _apply_config_changes(args: argparse.Namespace, homes: list[Path], changed: list[Path]) -> int:
    from .settings_batch import notify_change

    result = 0
    for home in changed:
        context = args.key == "project.context_path" or "project.context_path" in getattr(args, "_edits", {})
        if not notify_change(home, context=context):
            print(f"{home.name}: Settings saved. Could not publish project context or refresh the binding. "
                  "Retry with sm context publish.", file=sys.stderr)
            result = 1
    if not args.restart:
        return result

    from . import launchd, server_restart

    if not changed:
        print("Nothing changed. Restarting to apply the saved settings.", flush=True)
    managed = []
    restart_result = 0
    # Directory aliases share a serve job. Separate homes can share just the config file.
    for home in dict.fromkeys(home.resolve() for home in changed or homes):
        if launchd.job_installed(home, "serve"):
            managed.append(home)
        else:
            print(f"{home.name}: not managed by launchd; restart `sm serve` yourself", file=sys.stderr)
            restart_result = 1
    restart_result |= server_restart.restart_servers(managed)
    if restart_result:
        args._error = "Could not restart every requested server"
        if args.if_current:
            print("Settings were saved, but the server restart failed.", file=sys.stderr)
    return result | restart_result


def _config_all(args: argparse.Namespace, until: datetime | None) -> int:
    if args.instance is not None:
        return _failure(args, 2, "--all-instances cannot be combined with -i/--instance", "error: ")
    if args.key is None:
        return _failure(args, 2, "--all-instances requires a config key", "error: ")

    homes = [config.root() / name for name in config.instances()]
    args._log_homes = list(dict.fromkeys(home.resolve() for home in homes))
    if not homes:
        raise config.InstanceError(f"no instances under {config.root()}")
    if len(homes) > 1 and args.key == "project.context_path" and args.value is not None:
        raise ValueError("Each project needs its own context folder. Set project.context_path per instance.")
    paths = {home: (home / "config.toml").resolve() for home in homes}
    editing = args.value is not None or args.clear_override or args.clear
    reports = {}
    failures = []
    with ExitStack() as edits:
        # Symlinked configs can share a file or a directory lock.
        locked_dirs = set()
        documents = {}
        for home, path in sorted(paths.items(), key=lambda item: item[1].parent):
            try:
                if editing and path not in documents:
                    if path.parent not in locked_dirs:
                        edits.enter_context(config.lock_config_directory(path.parent))
                        locked_dirs.add(path.parent)
                    reset = args.clear and args.key.startswith("policy.")
                    documents[path] = edits.enter_context(config.edit_locked_config(path, migrate=not reset))
                labels = _config_value(home, args, documents.get(path), until)
                if path in reports and reports[path][1] != labels[1]:
                    raise ValueError(f"shared config {path} would receive different values")
                reports.setdefault(path, labels)
            except (Exception, SystemExit) as exc:
                # Report malformed settings and catalog responses per instance.
                # config.load also raises SystemExit for obsolete role names.
                failures.append(f"{home.name}: {exc}")
        if failures:
            # An exception discards every staged edit as the contexts unwind.
            raise ValueError("\n".join(failures))
        if until is not None and until <= config.implementer_now():
            raise ValueError("--until must be in the future")
    for home, path in paths.items():
        old, new = reports[path]
        if not editing:
            print(f"{home.name}: {args.key} = {new}")
        elif new == old:
            print(f"{home.name}: {args.key} {old} (unchanged)")
        else:
            print(f"{home.name}: {args.key} {old} -> {new}")
    changed = [home for home, path in paths.items() if reports[path][0] != reports[path][1]]
    return _apply_config_changes(args, homes, changed)


def _public_config(args: argparse.Namespace, home: Path, until: datetime | None) -> int:
    """Read without bootstrapping pins, or validate confirmed edits under the usual lock."""
    # The picker always sends a full instance name. An inherited SM_HOME or a
    # newly unique prefix must never silently send an app edit to another project.
    if os.environ.get(command_log.CALLER_ENV) == "app" and args.instance != home.name:
        return _failure(args, 2, "The selected instance does not match the project. Check SM_HOME on the mini.")
    if args.json:
        research_models = args.catalog and args.key in RESEARCH_MODELS and args.value is None
        if (args.key and not research_models) or args.if_current is not None:
            return _failure(args, 2, "--json reads all public settings without a key", "error: ")
        try:
            if research_models:
                _print(research_catalog(config.load(home / "config.toml"), interactive=args.key in config.THREAD_KEYS))
                return 0
            view = catalog_view if args.catalog else settings_view
            _print(view(config.load(home / "config.toml"), home))
        except (Exception, SystemExit):
            # Malformed private TOML can appear verbatim in parser diagnostics.
            if research_models:
                return _failure(args, 1, "Could not read the research model choices on the mini.")
            if args.catalog:
                return _failure(args, 1, "Could not read the Codex model catalog on the mini.")
            return _failure(args, 1, "Could not read public settings. Check config.toml on the mini.")
        return 0
    if args.batch is None and args.value is None and not args.clear and not args.clear_override:
        return _failure(args, 2, "--if-current requires a config edit", "error: ")

    class RejectedEdit(ValueError):
        """A user-facing validation failure, safe to relay over SSH."""

    from .settings_batch import StaleRevision, confirmed_view, finalize, parse_batch, stage_public

    try:
        with config.edit_config(home / "config.toml", migrate=False) as doc:
            cfg = config.from_document(home / "config.toml", doc.unwrap())
            view = confirmed_view(cfg, home, args.if_current)
            try:
                if args.batch is not None:
                    args._edits = parse_batch(args.batch, cfg, view)
                    changed, warning = stage_public(doc, cfg, home, args._edits)
                    if warning:
                        print(warning, file=sys.stderr)
                else:
                    old, new = _config_value(home, args, doc, until)
                    changed = old != new
                edits = getattr(args, "_edits", {args.key: {"clear": args.clear}})
                resets, staged = finalize(doc, home, edits)
            except ValueError as exc:
                raise RejectedEdit(validation_message(cfg, exc)) from None
    except (RejectedEdit, StaleRevision):
        raise
    except (Exception, SystemExit):
        return _failure(args, 1, "Could not update settings. Check config.toml on the mini.")
    for key in resets:
        print(f"{key} = {policy_label(staged, key)}")
    # Do not echo unfiltered CLI labels, including pins exposed by clearing an override.
    return _apply_config_changes(args, [home], [home] if changed else [])


def _cleanup(args: argparse.Namespace, home: Path) -> int:
    from . import policy_cleanup
    from .settings_batch import stage_batch

    if (args.value is not None or args.all_instances or args.json or args.batch is not None
            or args.restart or args.offline or args.clear or args.clear_override
            or args.until is not None or args.effort is not None
            or bool(args.remove) != (args.if_current is not None)):
        return _failure(args, 2, "Use sm config cleanup alone or with --if-current REVISION and --remove KEY.")
    class CleanupError(ValueError):
        """Safe to show without including private TOML parser diagnostics."""

    path = home / "config.toml"
    try:
        if not args.remove:
            rows = policy_cleanup.candidates(config.load(path))
            if not rows:
                print("No saved policy settings match known defaults.")
                return 0
            width = max(map(len, rows))
            saved_width = max(len("Saved"), *(len(saved) for saved, _ in rows.values()))
            print(f"{'Setting':<{width}}   {'Saved':<{saved_width}}   Current default")
            for key, (saved, default) in rows.items():
                print(f"{key:<{width}}   {saved:<{saved_width}}   {default}")
            print("Repeat --remove for each key you want to clear.")
            command = "sm" if os.environ.get("SM_HOME") else f"sm -i {shlex.quote(home.name)}"
            print(f"{command} config cleanup --if-current {policy_cleanup.revision(home, rows)} --remove KEY")
            return 0
        with config.edit_config(path, migrate=False) as doc:
            cfg = config.from_document(path, doc.unwrap())
            rows = policy_cleanup.candidates(cfg)
            if args.if_current != policy_cleanup.revision(home, rows):
                raise CleanupError("The list changed. Review sm config cleanup again.")
            if not set(args.remove) <= rows.keys():
                raise CleanupError("Only keys listed by sm config cleanup can be removed.")
            args._edits = edits = {key: {"clear": True} for key in args.remove}
            try:
                stage_batch(doc, cfg, home, edits)
                staged = config.from_document(path, doc.unwrap())
            except ValueError as exc:
                raise CleanupError(validation_message(cfg, exc)) from None
    except CleanupError as exc:
        return _failure(args, 1, exc, "instance settings: ")
    except (Exception, SystemExit):
        return _failure(args, 1, "Could not review or clear policy settings. Check config.toml on the mini.")
    defaults = staged.policy_defaults()
    for key in edits:
        name = key[7:]
        if name not in defaults:
            print(f"{key} removed (retired)")
        else:
            public = "policy.notify_command_configured" if name == "notify_command" else key
            print(f"{public} = {policy_label(staged, public)}")
    if policy_cleanup.LAUNCHD_KEYS.intersection(edits):
        print("Refresh the schedule with sm install-launchd.")
    return _apply_config_changes(args, [home], [home])


def cmd_config(args: argparse.Namespace) -> int:
    from . import implementer

    chief = command_log.from_chief()
    if chief and args.all_instances:
        return _failure(args, 2, "The chief shell can only use its own instance")
    if args.key == "cleanup":
        return _cleanup(args, config.home())
    if args.remove:
        return _failure(args, 2, "--remove requires config cleanup")
    if args.key and args.key.startswith("policy.") and args.key not in EDITABLE and (args.value is not None or args.clear):
        return _failure(args, 2, "Read-only policy setting. Review matching defaults with sm config cleanup.")
    implementer_key = args.key and args.key.startswith("implementer.")
    route_key = args.key == "routes" or bool(args.key and args.key.startswith("routes."))
    if args.catalog and not args.json:
        return _failure(args, 2, "--catalog requires --json", "error: ")
    if args.batch is not None:
        if (args.if_current is None or args.key or args.json or args.clear or args.clear_override
                or args.effort is not None or args.until is not None):
            return _failure(args, 2, "--batch requires --if-current and accepts only --restart", "error: ")
    elif args.restart and args.key is None:
        return _failure(args, 2, "--restart requires a config key", "error: ")
    reset = args.clear and args.key in EDITABLE and args.key.startswith("policy.") and args.key not in config.THREAD_KEYS
    if args.clear and (args.value is not None or not (
            reset or route_key or args.key in ("service.runbook", "project.context_path"))):
        return _failure(args, 2, "--clear requires an editable policy default, routes.NAME, service.runbook or project.context_path without a value", "error: ")
    if args.key == "routes" and (args.value is not None or args.clear):
        return _failure(args, 2, "set or clear routes.NAME", "error: ")
    if args.effort is not None and not ((route_key or args.key in RESEARCH_MODELS) and args.value is not None):
        return _failure(args, 2, "--effort requires a route, background research or interactive research model", "error: ")
    if args.until is not None and (not implementer_key or args.value is None):
        return _failure(args, 2, "--until requires an implementer key and value", "error: ")
    if args.clear_override and (not implementer_key or args.value is not None):
        return _failure(args, 2, "--clear-override requires an implementer key without a value", "error: ")
    if args.offline and not ((implementer_key and args.value is not None) or
                             (route_key and args.value is not None and args.effort is not None)):
        return _failure(args, 2, "--offline requires an implementer key and value or routes.NAME MODEL --effort EFFORT", "error: ")
    cfg = None
    try:
        until = config.parse_until(args.until) if args.until is not None else None
        if args.json or args.if_current is not None or (reset and not args.all_instances):
            if args.all_instances or args.offline:
                return _failure(args, 2, "Public settings require a single instance and online validation", "error: ")
            return _public_config(args, config.home(), until)
        if args.all_instances:
            return _config_all(args, until)
        home = config.home()
        if args.key and not implementer_key:
            if args.value is not None or args.clear:
                with config.edit_config(home / "config.toml") as doc:
                    old, new = _config_value(home, args, doc)
            else:
                old, new = _config_value(home, args, None)
            label = "project.merge_policy" if args.key == "merge_policy" else args.key
            print(f"{label} = {new}")
            return _apply_config_changes(args, [home], [home] if old != new else [])
        cfg = config.load(home / "config.toml")
        key = args.key.removeprefix("implementer.") if args.key else None
        edit_key = key if args.value is not None or args.clear_override else None
        if chief and not edit_key:
            # Keep Chief reads offline.
            settings, choices, routes = config.ImplementerSettings(cfg.implementer), {}, cfg.routes
        else:
            settings, choices, routes = implementer.configure(cfg, home, key=edit_key, value=args.value,
                                                              until=until, show_choices=key is None, offline=args.offline)
        if key is None:
            for warning in cfg.route_warnings():
                print(warning, file=sys.stderr)
            print(f"project.merge_policy = {cfg.merge_policy}")
            for name in config.DEFAULT_POLICY:
                if "policy." + name not in config.ROLE_KEYS:
                    policy_key = "policy.notify_command_configured" if name == "notify_command" else "policy." + name
                    print(f"{policy_key} = {policy_label(cfg, policy_key)}")
            for role in config.ROLE_DEFAULTS:
                if cfg.custom(role):
                    print(f"agents.{role} = custom")
                else:
                    for field in vars(cfg.role_settings(role)):
                        policy_key = f"policy.{role}_{field}"
                        print(f"{policy_key} = {policy_label(cfg, policy_key)}")
                    if role == "research" and not chief:
                        print(f"  {research_choices(cfg)}")
            for field, value in _thread_labels(cfg).items():
                print(f"policy.research_thread_{field} = {value}")
            print(f"routes = {json.dumps(public_routes(cfg, settings, routes))}")
            for field in config.PACKET_IMPLEMENTER_KEYS:
                if field in choices:
                    options = ", ".join(public_identifier(cfg, v) for v in choices[field])
                    print(f"  {field} choices: {options or '(none)'}")
    except (ValueError, OSError, RuntimeError) as exc:
        if cfg is not None and isinstance(exc, ValueError) and implementer_key:
            exc = ValueError(validation_message(cfg, exc))
        return _failure(args, 1, exc, "instance settings: ", "Could not read or update instance settings")
    name = key or "service_tier"
    line = f"implementer.{name} = {settings.label(name, cfg)}"
    if key is None:
        if name in choices:
            tiers = ", ".join(public_identifier(cfg, v) for v in choices[name])
            line += f"  (choices: {tiers or '(none)'})"
        elif choices and settings.values.get("model") not in choices["model"]:
            line += "  (configured model is missing from the catalog)"
        elif choices:
            line += "  (Codex omits tier choices, so only identifier syntax is checked)"
        line += "  (all routes)"
    print(line)
    before = config.ImplementerSettings(cfg.implementer, settings.now)
    changed = args.restart and before.label(key, cfg) != settings.label(key, cfg)
    return _apply_config_changes(args, [home], [home] if changed else [])


def cmd_wiki_rebuild(args: argparse.Namespace) -> int:
    from . import agents, wiki
    from .dispatch import CommandError

    if args.yes and not args.apply:
        return _failure(args, 2, "--yes requires --apply", "error: ")
    if args.allow_removals and not args.apply:
        return _failure(args, 2, "--allow-removals requires --apply", "error: ")
    cfg = config.load()
    try:
        with agents.locked(config.home(), "compactor"):
            return wiki.rebuild(cfg, _store(cfg), config.home(), args.timeout, apply=args.apply, yes=args.yes,
                                allow_removals=args.allow_removals)
    except agents.LockBusy as exc:
        print(exc)
        args._error = "Compactor lock is busy"
        return 1 if args.apply else 0
    except (CommandError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        return _failure(args, 1, exc, "Wiki rebuild failed: ", "Could not rebuild the wiki")


def cmd_wiki_unwrap(args: argparse.Namespace) -> int:
    from . import agents, wiki

    cfg = config.load()
    try:
        with agents.locked(config.home(), "compactor"):
            return wiki.unwrap(cfg, _store(cfg), yes=args.yes)
    except (agents.LockBusy, ValueError, OSError) as exc:
        return _failure(args, 1, exc, "Wiki unwrap failed: ", "Could not unpack the wiki")


def cmd_snapshot(args: argparse.Namespace) -> int:
    from .overview import snapshot

    cfg = config.load()
    _store(cfg).close()  # brings an index from an older version up to date before the read-only read
    slim = os.environ.get("SM_SNAPSHOT_SLIM") == "1"
    if args.wiki:
        result = snapshot(cfg, view="wiki")
    else:
        cursor = os.environ.get("SM_SNAPSHOT_REVISIONS_AFTER")
        result = snapshot(cfg, view="live" if slim else "full",
                          selected_packet=os.environ.get("SM_SNAPSHOT_PACKET"),
                          revisions_after=int(cursor) if cursor is not None else None)
    if args.wiki or slim:
        print(json.dumps(result, separators=(",", ":"), ensure_ascii=False))
    else:
        _print(result)
    return 0


def cmd_merges(args: argparse.Namespace) -> int:
    from .overview import merge_page

    page = merge_page(config.load(), args.after, args.before, args.limit)
    if args.json:
        print(json.dumps(page, separators=(",", ":"), ensure_ascii=False))
    else:
        _print(page)
    return 0


def cmd_notices(args: argparse.Namespace) -> int:
    from .chief_events import notice_page

    page = notice_page(config.load(), args.after, args.limit, waiting_only=args.waiting)
    if args.json:
        print(json.dumps(page, separators=(",", ":"), ensure_ascii=False))
    else:
        _print(page)
    return 0


def cmd_heartbeat(args: argparse.Namespace) -> int:
    from .overview import heartbeat

    print(json.dumps(heartbeat(config.load()), separators=(",", ":")))
    return 0


def _resume_command(cfg: config.Config, store: Store, packet: dict) -> list[str]:
    from . import codex_app, codex_resume, implementer
    from .dispatch import Project
    from .worktree_cleanup import restore_if_needed

    if not packet["thread_id"]:
        if packet["state"] in ("proposed", "discuss", "deferred", "approved", "queued", "rejected"):
            raise ValueError(f"{packet['handle']} has no recorded thread. Its implementer has not started yet.")
        reason = ("This legacy run or harness did not record a thread ID." if packet["run_id"]
                  else "The run ended before a thread was recorded.")
        raise ValueError(f"{packet['handle']} has no recorded thread. {reason}")
    if not packet["worktree"]:
        raise ValueError(f"{packet['handle']} has no recorded worktree for its thread")
    if packet["harness"] != "codex":
        raise ValueError(f"no resume command for the recorded harness {packet['harness']!r}")
    instance_dir = cfg.instance_dir or cfg.db_path.parent
    worktree = Path(packet["worktree"]).resolve()
    thread_id = packet["thread_id"]
    if not shutil.which("codex"):
        raise ValueError("could not find the resume command 'codex' on PATH")

    project = Project.from_config(cfg, instance_dir)
    restored = restore_if_needed(project, store, packet)
    roots = project.git_writable_roots(worktree)
    # Codex restores the thread's model, effort and tier. CLI 0.179.0
    # refuses --add-dir on resume, even in the original linked worktree.
    command = codex_resume.local_command("sandbox_workspace_write.network_access=true",
                                         f"sandbox_workspace_write.writable_roots={tomlkit.item(roots).as_string()}")
    os.chdir(worktree)
    if restored or packet["execution"] == "handoff":
        argv = implementer.app_server_argv(cfg)
        codex_app.set_thread_archived(argv, worktree, thread_id, archived=False, any_cwd=packet["state"] == "merged")
    return [*command, thread_id]


def _plan_startup_failed(cfg: config.Config, packet: dict, client: subprocess.Popen) -> bool:
    from . import codex_app, implementer

    # Only investigate an immediate error. An interactive session can end with
    # any exit status, even after the user has done real work.
    try:
        status = client.wait(timeout=1)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        return False
    if status <= 0:
        return False
    # Codex requires terminal input and output. In a terminal, check for a
    # new turn even if the client exited inside the startup window.
    if not os.isatty(0) or not os.isatty(1):
        return True
    turn = packet["blocked_turn_id"]
    return bool(turn) and codex_app.still_at_plan(
        implementer.app_server_argv(cfg), Path(packet["worktree"]), packet["thread_id"], turn)


def _record_join(store: Store, packet: dict, after_turn: str | None = None) -> None:
    from . import checkins

    payload = {"thread_id": packet["thread_id"]}
    if after_turn:
        payload["after_turn"] = after_turn
    if packet["state"] == "shelved":
        payload["shelved_seq"] = packet["shelved_seq"]
    store.append("run_joined", actor="human:attach", subject=packet["id"], payload=payload)
    if (packet["handback"] or {}).get("stage") in ("queued", "running"):
        checkins.pause(store, packet, "human:attach", after_turn)


def _start_waiting(cfg: config.Config, store: Store, packet: dict, session: ExitStack, lock_fd: int) -> subprocess.Popen:
    from . import shelving
    from .codex_app import AppServerError
    from .dispatch import CommandError

    shelved = packet["state"] == "shelved"

    def still_waiting() -> bool:
        if shelved:
            return bool(store.query_one(
                "SELECT 1 FROM packets WHERE id=? AND state='shelved' AND shelved_seq=?",
                (packet["id"], packet["shelved_seq"])))
        return bool(store.query_one(
            "SELECT 1 FROM packets WHERE id=? AND state='blocked' AND joined=0 AND blocked_seq=?",
            (packet["id"], packet["blocked_seq"])))

    def retry() -> None:
        where = "The packet is still shelved" if shelved else "The plan is still waiting in Needs you"
        print(f"{where}. Retry in a terminal with `{cfg.attach_command(packet['handle'])}`.", file=sys.stderr)

    try:
        argv = _resume_command(cfg, store, packet)
        previous_turn = None
        if shelved:
            prompt, previous_turn = shelving.recap(cfg, store, packet)
            argv.append(prompt)
        client = _start_interactive(session, argv, (lock_fd,))
    except (OSError, ValueError, CommandError, AppServerError):
        if still_waiting():
            retry()
        raise

    # Harvest can advance the packet while the terminal opens. Never hold
    # the SQLite writer across startup or turn inspection.
    failed = (shelving.startup_failed(cfg, packet, client, previous_turn) if shelved
              else _plan_startup_failed(cfg, packet, client))
    if failed:
        if still_waiting():
            retry()
    else:
        with store.transaction():
            if still_waiting():
                _record_join(store, packet)
    return client


def cmd_sync(args: argparse.Namespace) -> int:
    cfg = config.load()
    with closing(_store(cfg)) as store:
        result = Core(store, instance_dir=cfg.instance_dir).open_sync_thread(Caller("chief", "human:cli"))
    print(result["title"], result["first_turn"])
    if result["reason"]:
        print(result["reason"], file=sys.stderr)
    print(result["app_url"])
    print(result["join_command"])
    return 0


def cmd_research_thread(args: argparse.Namespace) -> int:
    from . import research_threads
    from .codex_app import AppServerError

    cfg = config.load()
    with closing(_store(cfg)) as store:
        core = Core(store, instance_dir=cfg.instance_dir)
        caller = Caller("chief", "human:cli")
        if args.action == "browser":
            result = core.research_thread_browser(caller, args.thread_id)
            print(result["effect"])
            return 0
        if args.action == "servers":
            result = core.research_thread_servers(caller, args.thread_id)
            print("Available:", ", ".join(result["available_servers"]) or "(none)")
            if args.thread_id:
                print("Allowed:", ", ".join(result["allowed_servers"]) or "(none)")
                print("Unattended:", ", ".join(result["unattended_servers"]) or "(none)")
            return 0
        if args.action in ("allow", "remove"):
            if args.action == "allow":
                result = core.research_thread_allow(caller, args.thread_id, args.server, args.unattended)
                print(result["warning"])
            else:
                result = core.research_thread_remove(caller, args.thread_id, args.server)
            print("Allowed:", ", ".join(result["allowed_servers"]) or "(none)")
            print(result["effect"])
            return 0
        if args.action == "open":
            framing = ""
            if args.framing_file:
                try:
                    data = sys.stdin.buffer.read() if args.framing_file == "-" else Path(args.framing_file).read_bytes()
                    framing = data.decode("utf-8")
                except (OSError, UnicodeError):
                    raise HandleError("Cannot read the UTF-8 framing file") from None
            elif not args.idle:
                raise HandleError("Supply --framing-file PATH (or - for stdin), or use --idle")
            result = core.open_research_thread(caller, args.title, framing, args.ref, args.idle,
                                               args.allow_server, args.unattended, args.browser)
            if "warning" in result:
                print(result["warning"], result["effect"], file=sys.stderr)
            if result["reason"]:
                print(result["reason"], file=sys.stderr)
            print(result["join_command"])
            return 0
        if args.action == "close":
            result = core.close_research_thread(caller, args.thread_id)
            print(f"{result['thread_id']} closed")
            if result.get("archive_warning"):
                print(result["archive_warning"], file=sys.stderr)
            return 0
        if args.action == "list":
            for thread in research_threads.list_threads(store, cfg.name):
                reason = f" ({thread['reason']})" if thread["reason"] else ""
                print(f"{thread['state']}  {thread['first_turn']}{reason}  {thread['title']}  "
                      f"{thread['join_command'] or thread['thread_id']}")
                if thread.get("browser"):
                    print("  App browser enabled")
                if thread["allowed_servers"]:
                    print("  MCP:", ", ".join(name + (" (unattended)" if name in thread["unattended_servers"] else "")
                                              for name in thread["allowed_servers"]))
            return 0
        try:
            with research_threads.join(cfg, store, args.thread_id) as (argv, lock_fd):
                status = _interactive(argv, pass_fds=(lock_fd,))
                if "--remote" in argv:
                    # The TUI's own reconnect hint points at a temporary socket.
                    print(f"Rejoin with {research_threads.join_command(cfg.name, args.thread_id)}")
                return status
        except (OSError, AppServerError) as exc:
            return _failure(args, 2, exc, "error: ", "Could not join the research thread")


def cmd_hand_back(args: argparse.Namespace) -> int:
    from . import checkins, launchd
    from .codex_app import AppServerError

    try:
        cfg = config.load()
        with closing(_store(cfg)) as store:
            packet = Core(store)._packet(args.packet)
            checkins.request(cfg, store, packet, manual=True)
        launchd.kick_dispatcher(cfg.instance_dir or cfg.db_path.parent)
        print(f"{packet['handle']}: hand-back queued. sm will wait for Codex to release the thread.")
        return 0
    except (OSError, ValueError, AppServerError) as exc:
        return _failure(args, 2, exc, "error: ", "Could not hand back the packet")


def cmd_attach(args: argparse.Namespace) -> int:
    from . import checkins, codex_app, implementer
    from .agents import locked
    from .codex_app import AppServerError
    from .core import holds_handoff_lane
    from .dispatch import CommandError, nudge_if_waiting

    try:
        cfg = config.load()
        instance_dir = cfg.instance_dir or cfg.db_path.parent
        with ExitStack() as session:
            with closing(_store(cfg)) as store:
                packet = Core(store)._packet(args.packet)
                # Multiple terminals can join. Link needs this lock exclusively.
                try:
                    lock = session.enter_context(locked(instance_dir, f"attach-{packet['id']}",
                                                        wait=packet["state"] != "merged", shared=True))
                except config.LockBusy:
                    raise ValueError("The merged thread is busy. Retry after the current operation finishes.") from None
                client = None
                held_lane = False
                with implementer.join_lock(instance_dir, packet["id"]):
                    # Another terminal may have joined or a PR question may be pending.
                    packet = Core(store)._packet(packet["id"])
                    if (packet["restack_job"] or {}).get("merged"):
                        raise ValueError("A read-only question about this merge is pending. Retry after the reply.")
                    waiting_plan = (packet["execution"] == "attached" and packet["state"] == "blocked"
                                    and packet["stop_reason"] == "plan_ready" and not packet["joined"])
                    if waiting_plan or packet["state"] == "shelved":
                        client = _start_waiting(cfg, store, packet, session, lock.f.fileno())
                    else:
                        argv = _resume_command(cfg, store, packet)
                        after = None
                        if checkins.eligible(packet):
                            try:
                                turn = codex_app.latest_turn(implementer.app_server_argv(cfg), instance_dir, packet["thread_id"])
                                after = turn["id"] if turn else None
                            except (OSError, AppServerError, KeyError, TypeError):
                                pass  # Keep the terminal fallback even if history is unavailable.
                            hint = f"Ask Codex to reply with exactly {checkins.SIGNAL}, or " if after else ""
                            print(f"To return this hand-off: {hint}run sm -i {cfg.name} hand-back {packet['handle']}.",
                                  file=sys.stderr)
                        with store.transaction():
                            held_lane = holds_handoff_lane(store, packet["id"])
                            _record_join(store, Core(store)._packet(packet["id"]), after)
                if held_lane:
                    nudge_if_waiting(store, instance_dir)
            if client is not None:
                return _wait_interactive(client)
            return _interactive(argv, pass_fds=(lock.f.fileno(),))
    except (OSError, ValueError, AppServerError, CommandError) as exc:
        return _failure(args, 2, exc, "error: ", "Could not join the packet thread")


def cmd_init(args: argparse.Namespace) -> int:
    cfg, created = config.init(force=args.force, project_name=args.project, port=args.port)
    _store(cfg).close()
    where = config.config_path()
    print(f"{'Created' if created else 'Already exists:'} {where}")
    print(f"Database: {cfg.db_path}")
    print(f"Project: {cfg.name}   MCP: {cfg.mcp_url}")
    return 0


def cmd_rebuild_index(args: argparse.Namespace) -> int:
    store = _store(config.load())
    n = store.rebuild_index()
    print(f"Replayed {n} events into a fresh index.")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    store = _store(config.load())
    problems = store.verify()
    if problems:
        args._error = "Index differs from event replay"
        print(f"Index differs from a replay of the log ({len(problems)} rows):")
        for p in problems[:50]:
            print("  " + p)
        return 1
    print(f"OK: index matches a replay of {store.max_seq()} events.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sm", description="shape-manipulator control plane")
    parser.add_argument("--version", action="version", version=f"sm {version('shape-manipulator')}")
    parser.add_argument("-i", "--instance", metavar="PROJECT",
                        help="select one instance by project name or unique prefix. If omitted, sm uses SM_INSTANCE "
                             "or the sole instance. SM_HOME, when set, takes precedence.")
    sub = parser.add_subparsers(title="commands (default scope in brackets)", metavar="COMMAND",
                                dest="command", required=True)

    def command(name: str, scope: str, summary: str, *, description: str | None = None) -> argparse.ArgumentParser:
        selection = ("Uses the selected instance by default. Pass -i PROJECT before the command, set SM_INSTANCE, "
                     "or let sm select the sole instance. Both -i and SM_INSTANCE accept a full name or unique "
                     "prefix. SM_HOME, when set, takes precedence.")
        return sub.add_parser(name, help=f"[{scope}] {summary}", description=description or summary,
                              epilog=selection if scope == "one instance" else None)

    command("instances", "all instances", "list all instances and their ports").set_defaults(func=cmd_instances)

    p = command("client", "all instances", "run the private client service and manage signed-in devices")
    p.set_defaults(func=cmd_client)
    client = p.add_subparsers(dest="client_command", required=True)
    serve = client.add_parser("serve", help="run on loopback in the foreground")
    serve.add_argument("--host", help="listen address (only 127.0.0.1)")
    serve.add_argument("--port", type=int, help="listen port (default 8736)")
    install = client.add_parser("install", help="install one login LaunchAgent for all projects")
    install.add_argument("--render-only", type=Path, metavar="DIR", help="preview the plist without installing")
    client.add_parser("restart", help="restart the installed client LaunchAgent")
    client.add_parser("status", help="check service health over loopback")
    client.add_parser("mini-id", help="read this mini's client service identifier")
    client.add_parser("pair", help="print a one-use sign-in code valid for five minutes").add_argument("name")
    client.add_parser("devices", help="list device IDs, names, permissions and last use")
    client.add_parser("grant-write", help="allow changes to all projects, including go").add_argument("device_id")
    client.add_parser("remove-write", help="remove device write access").add_argument("device_id")
    client.add_parser("grant-chat", help="allow Chief chat and approvals in all projects").add_argument("device_id")
    client.add_parser("remove-chat", help="disconnect and block Chief chat").add_argument("device_id")
    client.add_parser("revoke", help="sign out one device").add_argument("device_id")

    p = command("init", "no instance required", "create an instance for the named project",
                description="Create the config, role tokens and database for the named project.")
    p.add_argument("--force", action="store_true", help="overwrite config and regenerate tokens")
    p.add_argument("project", help="name of the one project (codeline) this instance manages")
    p.add_argument("--port", type=int, help=f"MCP port; give each instance its own (default {config.DEFAULT_PORT})")
    p.set_defaults(func=cmd_init)

    command("rebuild-index", "one instance", "drop the index and replay the log").set_defaults(
        func=cmd_rebuild_index
    )
    command("verify", "one instance", "compare the live index with a replay of the log").set_defaults(
        func=cmd_verify
    )

    p = command("call", "one instance", "call a local handle as a role, e.g. sm call packet_list state=proposed")
    # This debugging command lets its caller select a role. Cross-project
    # messaging requires the Chief's authenticated server session.
    p.add_argument("handle", choices=sorted(name for name in HANDLES if not name.startswith("project_")))
    p.add_argument("args", nargs="*", help="key=value arguments. Use builds_on=<parent handle or id> with "
                                          "packet_propose or packet_revise. With packet_decide, use id=<handle> "
                                          "and decision=go, no_go, discuss, or defer. Use decision=undefer to "
                                          "return a deferred packet to proposed. Values are parsed as JSON if possible.")
    p.add_argument("--role", default="chief", choices=config.ROLES)
    p.add_argument("--json", help="arguments as one JSON object instead of key=value pairs")
    p.set_defaults(func=cmd_call)

    p = command("add", "one instance", "add an intake item (chief role)")
    p.add_argument("text", nargs="+")
    p.set_defaults(func=cmd_add)

    command("sync", "one instance", "open or find the project's Codex sync").set_defaults(func=cmd_sync)

    p = command("research-thread", "one instance", "manage interactive Codex research and personal MCP access")
    actions = p.add_subparsers(dest="action", required=True)
    start = actions.add_parser("open", help="start an interactive investigation and print the join command")
    start.add_argument("title", help="short name for lists, Codex and hand-ins")
    start.add_argument("--framing-file", metavar="PATH", help="Justin's exact UTF-8 framing, or - for stdin")
    start.add_argument("--idle", action="store_true", help="wait for Justin's first message instead of starting a turn")
    start.add_argument("--browser", action="store_true", help="inspect the approved app, including on the first turn")
    browser = actions.add_parser("browser", help="enable the app browser at this thread's next terminal join")
    browser.add_argument("thread_id")
    start.add_argument("--allow-server", metavar="NAME", help="allow one configured personal MCP server at join")
    unattended = "also allow this server and its tools without prompting in the unattended first turn"
    start.add_argument("--unattended", action="store_true", help=unattended)
    start.add_argument("--ref", action="append", default=[],
                       help="item or tension ID, wiki path, packet handle or ID, answered question (q-…) "
                            "or hand-in (hin_…) accepted or filed as a reference")
    actions.add_parser("list", help="show open and closed research threads and commands to join open ones")
    servers = actions.add_parser("servers", help="list available MCP server names and optionally a thread's grants")
    servers.add_argument("thread_id", nargs="?")
    allow = actions.add_parser("allow", help="allow a personal MCP server on this thread at the next join")
    allow.add_argument("thread_id")
    allow.add_argument("server")
    allow.add_argument("--unattended", action="store_true", help=unattended)
    remove = actions.add_parser("remove", help="remove a personal MCP server on this thread at the next join")
    remove.add_argument("thread_id")
    remove.add_argument("server")
    close = actions.add_parser("close", help="retire the session and remove its checkout and scratch space")
    close.add_argument("thread_id")
    app_help = ("To continue in the Codex desktop or phone app, type /app in that session, then exit terminal Codex. "
                "Until you exit Codex, the app reports that another app controls the thread. "
                "If the thread is missing on another device, send one message in it on the mini.")
    join = actions.add_parser("join", help="resume the session in terminal Codex",
                              description=f"Resume the research thread in a terminal on the mini. {app_help}")
    join.add_argument("thread_id")
    p.set_defaults(func=cmd_research_thread)

    p = command("handoff", "one instance", "submit an outside hand-in for review")
    p.add_argument("--summary", required=True, help="one-line summary, up to 280 characters")
    p.add_argument("--body-file", required=True, metavar="PATH", help="UTF-8 write-up, up to 32 KiB (use - for stdin)")
    p.add_argument("--source", required=True, help="source thread or agent, up to 160 characters")
    p.add_argument("--attach", action="append", type=Path, default=[], metavar="FILE",
                   help="copy a regular file (repeatable, up to 10 files, 10 MiB each, 32 MiB total)")
    p.add_argument("--ref", action="append", default=[], help="supporting reference (repeatable)")
    p.add_argument("--label", action="append", default=[], help="intake label (repeatable)")
    p.set_defaults(func=cmd_handoff)

    p = command("config", "one instance", "show or set instance settings (all instances with --all-instances)",
                description="Set a route with routes.default MODEL --effort EFFORT or routes.NAME MODEL --effort EFFORT. "
                            "Choose default, light or complex. --clear resets to built-in. Default overrides survive edits. "
                            "implementer.model and implementer.reasoning_effort are aliases for its saved values. "
                            "Use policy.research_model MODEL [--effort LEVEL] for background research. "
                            "Use policy.research_thread_model MODEL [--effort LEVEL] for interactive Codex research. "
                            "Read their choices with --json --catalog policy.research_model. "
                            "Service tier applies to all routes. A packet model change must support "
                            "the selected effort and tier. If the catalog omits tier information, "
                            "service_tier accepts a nonempty identifier without whitespace.")
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.epilog += ("\n\nPolicy values show (default) or (saved), even when equal. Use KEY --clear to inherit again.\n"
                 "Setting policy.max_pending_proposals or policy.max_hands_on to none removes the limit. Clearing restores the default.\n"
                 "sm config cleanup lists saved current and earlier defaults, including read-only settings.\n"
                 "sm config cleanup --if-current REVISION --remove KEY [--remove KEY ...] clears only your picks.\n"
                 "Run sm install-launchd after clearing a launchd interval.")
    p.add_argument("--remove", action="append", metavar="KEY", help="clear a listed config cleanup key (repeatable)")
    p.epilog += "\n\nWhen changes take effect\n" + "\n".join(
        f"  {key}  {note}" for key, note in EDITABLE.items())
    p.add_argument("--json", action="store_true", help="read public settings and their revision without changing pins")
    p.add_argument("--catalog", action="store_true", help="with --json, read Codex choices or add policy.research_model for research choices")
    p.add_argument("--batch", metavar="JSON", help='with --if-current, apply a JSON object of public edits together, '
                   'e.g. {"policy.handoff_lanes":{"value":"2"}}')
    p.add_argument("--if-current", metavar="REVISION", help="edit only if the public settings still match --json")
    p.add_argument("key", nargs="?", type=_config_key,
                   help="shaper and hold rules listed below, project.merge_policy, policy.handoff_lanes, "
                        "policy.chief_permission_mode (auto or manual), "
                        "policy.chief_shell, policy.chief_live_notices and policy.auto_answer_questions (true or false), "
                        "policy.chief_idle_seconds, policy.research_thread_timeout_seconds, policy.ROLE_agent/model/effort, project.context_path, "
                        "service.runbook, implementer.KEY, routes or routes.NAME")
    p.add_argument("value", nargs="?")
    scope = p.add_mutually_exclusive_group()
    scope.add_argument("--all-instances", action="store_true",
                       help="read a key for every instance listed by 'sm instances', or validate it for all before writing")
    scope.add_argument("--offline", action="store_true",
                       help="save an explicit implementer value or route model/effort pair without a catalog check")
    override = p.add_mutually_exclusive_group()
    override.add_argument("--until", metavar="TIME",
                          help="override an implementer pin until local HH:MM today or an ISO datetime")
    override.add_argument("--clear-override", action="store_true",
                          help="cancel the named implementer override and restore its pin")
    override.add_argument("--clear", action="store_true", help="reset a policy or route to built-in, or remove a legacy route, service declaration or context path setting")
    p.add_argument("--effort", metavar="EFFORT",
                   help="effort for a route or research model (required for offline routes)")
    p.add_argument("--restart", action="store_true",
                   help="with any key, restart managed servers after active work finishes")
    p.set_defaults(func=cmd_config)

    status_help = ("Show work that needs you, deferred and shelved packets, open PR stacks, waiting dependencies, "
                   "answered hand-offs waiting to resume, pending hand-ins and lesson proposals.")
    p = command("status", "one instance", "show open work and what needs you", description=status_help)
    p.add_argument("--json", action="store_true", help="the chief's raw status digest")
    p.set_defaults(func=cmd_status)

    p = command("events", "one instance", "print the event log")
    p.add_argument("--after", type=int, help="print events after this seq")
    p.add_argument("--last", type=int, default=30, help="print the last N events (default 30)")
    p.add_argument("--payload", action="store_true", help="also print payloads")
    p.set_defaults(func=cmd_events)

    p = command("serve", "one instance", "run the MCP server (streamable HTTP, localhost only)")
    p.add_argument("--port", type=int, help="override the configured port")
    p.set_defaults(func=cmd_serve)

    p = command("context", "one instance", "publish project context or bind or unbind the local clone")
    p.add_argument("action", choices=("bind", "unbind", "publish"))
    p.set_defaults(func=cmd_context)

    p = command("service", "one instance", "manage the project's local server declared in [service]")
    actions = p.add_subparsers(dest="action", required=True)
    deploy = actions.add_parser("deploy", help="build and activate a fetched base-branch commit")
    deploy.add_argument("--commit", metavar="SHA", help="commit on the base branch (default: latest fetched tip)")
    actions.add_parser("status", help="show running state, current and previous releases and last deploy")
    logs = actions.add_parser("logs", help="tail build and server output")
    logs.add_argument("-n", dest="last", metavar="N", type=int, default=40, help="lines to show (default 40)")
    actions.add_parser("restart", help="restart and health-check the current release")
    actions.add_parser("rollback", help="activate and health-check the previous release")
    p.set_defaults(func=cmd_service)

    p = command("install-launchd", "one instance", "install this instance's server and timer jobs at login")
    p.add_argument("--render-only", type=Path, metavar="DIR", help="write plists to DIR for inspection")
    p.set_defaults(func=cmd_install_launchd)
    p = command("upgrade", "all instances", "upgrade sm and restart managed instances",
                description="Install the newest release if newer, then refresh LaunchAgents and restart servers "
                            "for every managed instance.")
    p.add_argument("--finish", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_upgrade)
    p = command("wiki-rebuild", "one instance", "compare a fresh wiki rebuild or apply it after review",
                description="Build a candidate wiki and record the comparison. By default the command only compares.")
    p.add_argument("--apply", action="store_true", help="show the full diff and confirm replacement, including page removals")
    p.add_argument("--yes", action="store_true", help="confirm --apply without a prompt (required for noninteractive use)")
    p.add_argument("--allow-removals", action="store_true",
                   help="allow --apply --yes to remove more than half of the existing wiki pages")
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_wiki_rebuild)
    p = command("wiki-unwrap", "one instance", "unpack a wiki page map stored in index.md",
                description="If index.md contains a wiki page map, show the diff and confirm publishing its pages.")
    p.add_argument("--yes", action="store_true", help="confirm the repair without a prompt")
    p.set_defaults(func=cmd_wiki_unwrap)
    p = command("snapshot", "one instance", "read-only JSON snapshot for the native Mac app",
                description="Show the full snapshot. Set SM_SNAPSHOT_SLIM=1 for compact live data and the wiki sequence.")
    p.add_argument("--wiki", action="store_true", help="show only the wiki pages, compactions, rebuild comparison and sequence")
    p.set_defaults(func=cmd_snapshot)
    p = command("merges", "one instance", "read a page of merges, newest first")
    p.add_argument("--after", type=int, default=0, help="exclusive lower event sequence")
    p.add_argument("--before", type=int, help="exclusive upper event sequence")
    p.add_argument("--limit", type=int, default=50, help="maximum entries, 1 to 500 (default 50)")
    p.add_argument("--json", action="store_true", help="compact JSON for the Mac app")
    p.set_defaults(func=cmd_merges)
    p = command("notices", "one instance", "read a page of Inbox notices in event order")
    p.add_argument("--waiting", action="store_true", help="only requests still waiting for a reply")
    p.add_argument("--after", type=int, default=0, help="exclusive event sequence (default 0)")
    p.add_argument("--limit", type=int, default=200, help="maximum notices, 1 to 500 (default 200)")
    p.add_argument("--json", action="store_true", help="compact JSON for the Mac app")
    p.set_defaults(func=cmd_notices)
    command("heartbeat", "one instance", "latest event sequence and Needs you fingerprint").set_defaults(func=cmd_heartbeat)

    dispatch_help = ("Start urgent hand-offs in their own lanes and fill the configured ordinary lanes. "
                     "A blocked hand-off frees its lane. "
                     "Ordinary lanes take queued replies first, then open PR feedback, then new approvals. "
                     "Agents share three slots for rebases and check fixes, independently of the lanes. "
                     "A builds_on child can start on an open review PR branch or after its parent merges. "
                     "Archive an unjoined Codex hand-off thread when its PR is recorded or its run fails.")
    p = command("dispatch", "one instance", "dispatch eligible hand-offs and queued replies", description=dispatch_help)
    p.add_argument("--once", action="store_true", help="finish active runs and exit when no eligible work remains (default)")
    p.set_defaults(func=cmd_dispatch)

    p = command("worktree-cleanup", "one instance", "remove one batch of finished packet worktrees")
    p.add_argument("--preview", action="store_true", help="list the next batch and checkout sizes without removing anything")
    p.set_defaults(func=cmd_worktree_cleanup)
    p = command("harvest", "one instance", "record PR outcomes, restack review children and check hand-off PRs for conflicts after merges")
    p.add_argument("--once", action="store_true", help="one pass (the only mode for now)")
    p.set_defaults(func=cmd_harvest)
    command("complete-merges", "one instance", "write pending merge summaries in order").set_defaults(func=cmd_complete_merges)
    command("check-merges", "one instance", "follow checks on merged PRs and base commits").set_defaults(func=cmd_check_merges)
    command("collect", "one instance", "collect approved app entries into the Inbox").set_defaults(func=cmd_collect)

    p = command("dismiss-check", "one instance", "dismiss a check failure after merge")
    p.add_argument("seq", type=int, help="notice sequence shown by sm status")
    p.set_defaults(func=cmd_dismiss_check)

    p = command("feedback", "one instance", "ask about an unjoined Codex hand-off, check it or revise an open PR")
    p.add_argument("packet", help="packet handle or full id")
    p.add_argument("message", help="Justin's exact question or feedback, quoted as one argument")
    p.set_defaults(func=cmd_feedback)

    p = command("handin", "one instance", "read or review one hand-in from the Mac app")
    p.add_argument("id")
    p.add_argument("action", choices=("show", "accept", "dismiss"),
                   help="accept and dismiss read a JSON string from stdin (empty for default wording or no reason)")
    p.set_defaults(func=cmd_handin)

    p = command("decide", "one instance", "Record a packet decision or change queue priority.")
    p.add_argument("packet", help="packet handle or full id")
    p.add_argument("action", choices=(*app_actions.PACKET_ACTIONS, "before"),
                   help="run-next moves to the front of the ordinary queue. urgent starts a ready hand-off in its "
                        "own lane. not-urgent clears urgency. before moves without changing urgency.")
    p.add_argument("other", nargs="?", help="target packet handle or full id for before")
    p.add_argument("--note", help="reason for dismiss, or an optional note for no-go and defer")
    p.add_argument("--seen-through", type=int,
                   help="reject changes since this Mac snapshot sequence. With this option urgent means Run next")
    p.add_argument("--revision", help="confirmed landing preview revision")
    p.set_defaults(func=cmd_decide)

    p = command("land", "one instance", "queue review PRs and their open parents for background landing")
    p.add_argument("packet", nargs="+", help="packet handles, full IDs, PR numbers or PR links")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="print the live PRs, heads and failures as JSON")
    mode.add_argument("--cancel", action="store_true", help="withdraw the unsubmitted part of this landing")
    p.set_defaults(func=cmd_land)

    rebase_help = ("Rebase an unjoined hand-off PR onto its open parent or the project base. "
                   "Its original thread can help if Git fails. Request again to retry a stopped rebase.")
    p = command("rebase", "one instance", rebase_help)
    p.add_argument("packet", help="packet handle or full id")
    p.set_defaults(func=cmd_rebase)

    p = command("link", "one instance", "link a PR to a blocked, failed, or idle running attached or joined packet",
                description="Record a missed PR for a blocked or failed packet, or a running packet that is attached "
                            "or joined. For a running packet, wait for its dispatcher or PR turn to finish and close "
                            "any sm attach session. If the PR already merged, the next harvest queues its summary.")
    p.add_argument("packet", help="packet handle or full id")
    p.add_argument("pr", help="pull request number or URL")
    p.set_defaults(func=cmd_link)

    command("work", "one instance", "overview of open work").set_defaults(func=cmd_status, json=False)
    p = command("attach", "one instance", "join a packet's recorded thread in its worktree",
                description=f"Join the packet in a terminal on the mini. Shelved work resumes with a recap. {app_help}")
    p.add_argument("packet", help="packet handle or full id")
    p.set_defaults(func=cmd_attach)
    p = command("hand-back", "one instance", "return a joined Codex hand-off for one continuation")
    p.add_argument("packet", help="packet handle or full id")
    p.set_defaults(func=cmd_hand_back)

    command("record-chief", "one instance", "record chief usage and backfill transcript measurements"
            ).set_defaults(func=cmd_record_chief)

    p = command("chief-tokens", "one instance", "chief tokens, Claude limits, cache reuse and estimated cost",
                description="Compare live Claude usage limit changes with hourly record-chief measurements. Show largest results, "
                "median and p90 input, session starts, compactions, rapid refill, likely cache expiry, "
                "large rewrite costs and cache lifetime switches.")
    p.add_argument("--days", type=int, default=30, metavar="N", help="UTC calendar days including today (default 30)")
    p.add_argument("--calls", action="store_true", help="include each call's model, token counts and estimated cost")
    p.add_argument("--json", action="store_true", help="include every result and call as JSON (null means unknown)")
    p.set_defaults(func=cmd_chief_tokens)

    p = command("runs", "one instance", "recent runs with tokens, cost and chief code reads")
    p.add_argument("--last", type=int, default=20)
    p.set_defaults(func=cmd_runs)

    p = command("routes", "one instance", "compare hand-off outcomes, tokens and rework by implementer route")
    p.add_argument("--since", type=date.fromisoformat, metavar="YYYY-MM-DD",
                   help="include hand-offs first started on or after this UTC date (default last 30 days)")
    p.add_argument("--json", action="store_true", help="show per-packet records and per-route totals as JSON")
    p.set_defaults(func=cmd_routes)

    p = command("spend", "one instance", "Claude spend trends, cost per merge, cache hits and shaper context",
                description="Show recorded Claude spend by role, merge efficiency, cache hits and context size.")
    p.add_argument("--days", type=int, default=30, metavar="N", help="UTC calendar days including today (default 30)")
    p.add_argument("--by", choices=("day", "week"), default="day", help="group by day (default) or Monday-start week")
    p.set_defaults(func=cmd_spend)

    command("check-shaper", "one instance", "wake the shaper if due and clean up expired attachments and finished packet worktrees"
            ).set_defaults(func=cmd_check_shaper)

    tick_help = "Run a shaper, wiki compactor, research or weekly lesson reviewer pass when work is due."
    p = command("tick", "one instance", tick_help)
    p.add_argument("role", choices=["shaper", "compactor", "reviewer", "research"])
    p.add_argument("--scheduled", action="store_true", help="apply the compactor interval and batch threshold")
    p.add_argument("--custodial", action="store_true", help="shape any new external events on the daily pass")
    p.add_argument("--force", action="store_true", help="run the shaper or compactor even with nothing new")
    p.add_argument("--dry-run", action="store_true", help="print the command instead of running it")
    p.add_argument("--timeout", type=int, help="seconds before the run is killed (default 1800, "
                   "3600 for Codex compaction, research capped at 600)")
    p.set_defaults(func=cmd_tick)

    p = command("chief", "one instance", "start an interactive chief Claude session",
                description="After an sm upgrade that changes the chief's tools or prompt, exit the chief "
                            "and use --continue or --resume to keep the conversation with the current tools "
                            "and prompt.")
    p.add_argument("--dry-run", action="store_true", help="print the command instead of running it")
    host = command("chief-host", "one instance", "stream a chief session over JSON lines")
    host.set_defaults(func=cmd_chief_host, dry_run=False)
    mode = host.add_mutually_exclusive_group()
    mode.add_argument("--attach", action="store_true", help="attach or start the login session's chief")
    mode.add_argument("--reattach", action="store_true", help="attach only if a chief is already running")
    mode.add_argument("--status", action="store_true", help="inspect the detached chief without taking over")
    mode.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    host.add_argument("--if-detached", action="store_true", help="reconnect or resume only if free and not deliberately stopped")
    host.add_argument("--after", type=int, default=0, help="last event sequence received")
    host.add_argument("--stream", help="require this stream on reconnect or its matching record with --attach --resume")
    host.add_argument("--keepalive", action="store_true", help="expect a blank line from the app every 15 seconds")
    p.set_defaults(func=cmd_chief)
    for chief_parser in (p, host):
        session = chief_parser.add_mutually_exclusive_group()
        session.add_argument("--continue", dest="continue_session", action="store_true",
                             help="continue this instance's most recent chief conversation")
        session.add_argument("--resume", metavar="SESSION_ID", help="resume a chief conversation by session ID")
        shell = chief_parser.add_mutually_exclusive_group()
        shell.add_argument("--no-bash", dest="allow_bash", action="store_false", default=None,
                           help="disable Bash and Monitor for this launch (default from policy.chief_shell)")
        shell.add_argument("--allow-bash", action="store_true", help="enable Bash and Monitor for this launch")

    p = command("mcp-config", "one instance", "print an MCP client config for a role (contains its token)")
    p.add_argument("role", choices=config.ROLES)
    p.add_argument("--run-id", help="sent as X-SM-Run so events record <role>:<run id>")
    p.add_argument("--name", default="sm", help="MCP server name (default sm; use sm-<project> when a "
                   "session connects to several instances)")
    p.add_argument("--out", help="write to this file with mode 0600 instead of stdout")
    p.set_defaults(func=cmd_mcp_config)
    return parser


def cmd_instances(args: argparse.Namespace) -> int:
    names = config.instances()
    if not names:
        print(f"No instances under {config.root()}. Create one with `sm init <project>`.")
    for name in names:
        cfg = config.load(config.root() / name / "config.toml")
        print(f"{name:<24} {cfg.mcp_url}")
    return 0


def _run(args: argparse.Namespace) -> int:
    try:
        return args.func(args)
    except (config.InstanceError, FileNotFoundError, ValueError) as exc:
        return _failure(args, 2, exc, "error: ", "Invalid instance or arguments")


def _log_homes(args: argparse.Namespace) -> list[Path]:
    if (args.command == "config" and getattr(args, "all_instances", False) and args.instance is None
            and not command_log.from_chief()):
        return list(dict.fromkeys((config.root() / name).resolve() for name in config.instances()))
    if args.command == "upgrade":
        from . import upgrade

        homes = upgrade.configured_homes()
        if getattr(args, "finish", False):
            homes.extend(upgrade.managed_instances())
        return list(dict.fromkeys(home.resolve() for home in homes))
    return [config.home().resolve()]


def _select_instance(args: argparse.Namespace) -> None:
    if args.command == "init":
        config.select(args.project, creating=True)
    elif args.command in {"instances", "upgrade", "client"} or (getattr(args, "all_instances", False) and args.instance is None):
        config.select(None)
    else:
        config.select(args.instance if args.instance is not None else os.environ.get("SM_INSTANCE") or None)


def main(argv: list[str] | None = None) -> int:
    started = time.monotonic_ns()
    args = argparse.Namespace()
    try:
        build_parser().parse_args(argv, namespace=args)
    except SystemExit as exc:
        # argparse sets the subcommand on the parent namespace before parsing its
        # options. Even a rejected argument can be attributed without storing raw argv.
        if (exc.code == 2 and getattr(args, "command", None) and args.command not in command_log.UNLOGGED_COMMANDS
                and not os.environ.get("SM_HANDOFF_SOCKET") and not os.environ.get(chief_config.SOCKET_ENV)):
            with suppress(Exception):
                _select_instance(args)
                command_log.record(args, _log_homes(args), started, 2, "Invalid command arguments")
        raise

    if os.environ.get("SM_HANDOFF_SOCKET"):
        if args.command != "handoff":
            return _failure(args, 2, "Only sm handoff is available in this research session")
        return _run(args)

    if endpoint := os.environ.get(chief_config.SOCKET_ENV):
        return chief_config.request(endpoint, sys.argv[1:] if argv is None else argv)

    try:
        _select_instance(args)
    except config.InstanceError as exc:
        return _failure(args, 2, exc, "error: ")
    if args.command == "worktree-cleanup" and args.preview:
        return _run(args)
    if args.command == "config" and args.key == "cleanup" and not args.remove:
        return _run(args)
    if args.command in command_log.UNLOGGED_COMMANDS or getattr(args, "scheduled", False):
        return _run(args)

    homes = []
    # Resolve before an interactive command changes directory. A missing or ambiguous
    # instance still gets its usual CLI error, without creating a directory to log it.
    with suppress(Exception):
        homes = _log_homes(args)
    code, error = 1, None
    try:
        code = _run(args)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
        error = "Command exited early"
        raise
    except KeyboardInterrupt:
        code, error = 130, "Interrupted"
        raise
    except Exception as exc:
        error = type(exc).__name__
        raise
    finally:
        # Popen represents death by signal as a negative number. Record the shell
        # status, then give the caller the same signal termination as the client.
        client_signal = -code if code < 0 and args.command in {"chief", "attach", "research-thread"} else None
        with suppress(Exception):
            status = 128 + client_signal if client_signal else code
            command_log.record(args, getattr(args, "_log_homes", homes), started, status, getattr(args, "_error", error))
    if client_signal:
        if client_signal != signal.SIGKILL:
            signal.signal(client_signal, signal.SIG_DFL)
        signal.raise_signal(client_signal)
    return code


if __name__ == "__main__":
    sys.exit(main())
