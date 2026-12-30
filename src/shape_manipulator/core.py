"""The handles: every MCP tool as a plain function with a role check.

Each write handle validates against the current index, then appends events.
No handle edits index tables directly; the projector does that.
Each instance serves one project. Only project messages cross that boundary.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import sqlite3
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Callable

from . import (
    actions, arcs, checkins, command_log, conflicts, diagnostics, handin_files, handins, holds, implementer_tools, inspection, lessons,
    merge_checks, pr_checks, project_context, release_visions, replies, upgrade_pending,
)
from .chief_events import APP_ACTION_BY_EVENT
from .config import DEFAULT_EFFORT, DEFAULT_POLICY, EFFORT_GUIDES, ROLES, Config, LockBusy, load_for_server
from .dependencies import PACKETS_WITH_PARENT, ordered_packets, pr_stacks
from .feedback_reply import FEEDBACK_HISTORY
from .ids import PREFIXES, new_id, short_handle
from .projector import EXECUTIONS, FINISHED_PACKET_STATES, LIVE_PACKET_STATES, OPEN_PACKET
from .read_limits import DEFAULT_ROWS, MAX_ROWS
from .steering import GUIDANCE, PACKET_GUIDANCE, RECENT_STEERS, STEERS_WITH_ACTOR
from .store import Event, Store, dumps, utc_iso

ALL_ROLES = (*ROLES, "research", "implementer", "sync")
DIRECTION_PAGE = "direction.md"
DIRECTION_INDEX_LINE = f"- [Direction]({DIRECTION_PAGE})\n"
IN_FLIGHT_STATES = ("approved", "queued", "running", "pr_open")
# Only these packets compete for policy.handoff_lanes, from claim through harvest.
NEEDS_HANDOFF_LANE = "execution = 'handoff' AND joined = 0 AND urgent = 0"
STARTED_HANDOFF_LANE = f"""{NEEDS_HANDOFF_LANE} AND (
    state IN ('running', 'merge_blocked') OR
    (state = 'pr_open' AND (merge_policy = 'auto' OR
        (json_extract(restack_job,'$.kind') = 'feedback' AND json_extract(restack_job,'$.stage') = 'agent'))))"""
HOLDS_HANDOFF_LANE = f"""(({STARTED_HANDOFF_LANE}) OR
    ({NEEDS_HANDOFF_LANE} AND state = 'queued' AND waiting_on IS NULL))"""
AWAITING_DECISION_STATES = ("proposed", "discuss")
ITEM_STATES = ("open", "saved", "held", "in_packet", "subsumed", "dropped")
HANDIN_SUMMARY_CHARS = 280
HANDIN_BODY_BYTES = 32 * 1024
RESEARCH_REPORT_BYTES = 16 * 1024
ITEMS_WITH_BRIEFS = f"""(SELECT i.*, h.id AS handin_id, h.body, {handins.SOURCE_PACKET}, {handins.PROJECT_MESSAGE} FROM items i
                        LEFT JOIN handins h ON h.item_id = i.id
                        LEFT JOIN events e ON e.seq = h.created_seq)"""
EXPLICIT_SHAPE_REQUEST = "kind = 'shape_requested' AND subject NOT GLOB 'ten_*'"
EXTERNAL_WORK = """e.ledger NOT IN ('inbox', 'research', 'sync', 'service', 'candidate', 'arc', 'checks')
                   AND e.actor NOT GLOB 'research:*'"""
VISIBLE_TO_SHAPER = """NOT EXISTS (SELECT 1 FROM items i WHERE i.id = e.subject
                                    AND (i.state IN ('saved','dropped') OR (i.revisit_due_seq IS NULL AND i.revisit_at > ?)))"""
PACKET_SIZES = ("S", "M", "L")
DECISIONS = {
    "go": ("packet_go", ("proposed", "discuss", "deferred")),
    "no_go": ("packet_no_go", ("proposed", "discuss", "deferred")),
    "discuss": ("packet_discuss", ("proposed", "deferred")),
    "defer": ("packet_deferred", ("proposed", "discuss")),
    "undefer": ("packet_undeferred", ("deferred",)),
}
LESSON_OUTCOMES = ("integrated", "dropped")
LESSONS_BY_STATE = """
    SELECT i.seq AS id, i.packet_id, p.handle, i.what_happened, i.why_premature, i.state, i.note, i.closed_by
    FROM interventions i LEFT JOIN packets p ON p.id = i.packet_id
    WHERE i.state = ? ORDER BY i.seq
"""
JSON_COLUMNS = {"handback", "additions", "evidence", "referenced_by", "restack_job", "check_fix", "landing", "implementer", "refs", "labels", "item_ids",
                "wiki_refs", "source_seqs", "completion", "wiki_delta"}
TENSION_FIELDS = ("id", "title", "body", "item_ids", "packet_id", "blocked_seq", "suggested_reply", "state", "resolution")
CURRENT_PACKET_FIELDS = (
    "id", "handle", "title", "state", "execution", "joined", "merge_policy", "implementer",
    "model", "reasoning_effort", "service_tier", "builds_on", "pr_url", "pr_state",
)
SHELF_FIELDS = ("shelved_from", "shelved_at", "shelve_reason", "shelf_place")


class RoleError(PermissionError):
    """The caller's role may not call this handle."""


class HandleError(ValueError):
    """The call is well-formed but not valid against current state."""


class PacketChanged(HandleError):
    """The decision predates the current packet."""


class HandinReviewed(HandleError):
    def __init__(self, id: str, state: str):
        super().__init__(f"hand-in {id} is already {state}")
        self.state = state


@dataclass(frozen=True)
class Caller:
    role: str
    actor: str
    hosted: bool = False  # Chief presentation only. Never changes authority or attribution.
    tool_grant: frozenset[str] | None = None
    paged: bool = False  # Chief MCP presentation supplies its own outer page budget.
    implementer: implementer_tools.Grant | None = None
    sync_open_seq: int | None = None
    file_grant: str | None = None  # Private launch grant for chat uploads and scratch files.
    project_question: bool = False  # Set only from a bound background assignment.

    @classmethod
    def for_role(cls, role: str, run_id: str | None = None) -> Caller:
        if role not in ALL_ROLES:
            raise RoleError(f"unknown role {role!r}")
        if role == "implementer":
            raise RoleError("implementer access requires an active hand-off key")
        if role == "sync":
            raise RoleError("sync access requires an open sync thread key")
        if role == "chief":
            return cls(role, "human:chief")
        return cls(role, f"{role}:{run_id or 'manual'}")


@dataclass(frozen=True)
class HandleSpec:
    name: str
    roles: tuple[str, ...]
    writes: bool


HANDLES: dict[str, HandleSpec] = {}


def available_handles(cfg: Config | None) -> dict[str, HandleSpec]:
    """Discovery and agent grants. Calls still check the role and live declaration."""
    return {name: spec for name, spec in HANDLES.items()
            if (not name.startswith("service_") or (cfg and cfg.service_runbook))
            and (not name.startswith("diagnostic_") or (cfg and cfg.diagnostics))}


def handle(*roles: str, writes: bool = False) -> Callable:
    # Syncs share research lookups. Each additional handle opts in explicitly.
    if "research" in roles and not writes and "sync" not in roles:
        roles += ("sync",)
    for r in roles:
        assert r in ALL_ROLES, r

    def decorate(fn: Callable) -> Callable:
        spec = HandleSpec(fn.__name__, tuple(roles), writes)
        HANDLES[fn.__name__] = spec

        @functools.wraps(fn)
        def wrapper(self: Core, caller: Caller, *args: Any, **kwargs: Any) -> Any:
            if caller.role not in spec.roles:
                raise RoleError(
                    f"role {caller.role!r} may not call {spec.name}; allowed: {', '.join(spec.roles)}"
                )
            if caller.tool_grant is not None and spec.name not in caller.tool_grant:
                raise RoleError(f"{spec.name} is outside the {caller.role} tool grant")
            if caller.role == "sync":
                from .research_threads import check_sync_access

                if spec.writes:
                    # Serialize the check with both close and first-turn completion.
                    with self.store.transaction():
                        check_sync_access(self.store, caller, spec)
                        return fn(self, caller, *args, **kwargs)
                check_sync_access(self.store, caller, spec)
            if caller.role == "implementer":
                with self.store.transaction():
                    if (spec.name not in implementer_tools.TOOLS or not caller.implementer
                            or not caller.implementer.active(self.instance_dir, self.store)):
                        raise RoleError("inactive implementer grant")
                    return fn(self, caller, *args, **kwargs)
            return fn(self, caller, *args, **kwargs)

        wrapper.spec = spec  # type: ignore[attr-defined]
        return wrapper

    return decorate


def publish_context(fn: Callable) -> Callable:
    """Publish only after the event and any grant check have committed."""
    @functools.wraps(fn)
    def wrapper(self: Core, *args: Any, **kwargs: Any) -> dict:
        result = fn(self, *args, **kwargs)
        try:
            project_context.sync(self.store, self.instance_dir, self.project)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, sqlite3.Error) as exc:
            result["publication_error"] = f"Recorded, but publication failed. Retry with sm context publish. {exc}"
        return result

    return wrapper


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out.pop("queue_front", None)
    out.pop("route", None)
    if "route_wait" in out:
        out["settings_wait"] = out.pop("route_wait")
    out.pop("shelf_due_seq", None)
    if "shelved_at" in out and out["shelved_at"] is None:
        for key in (*SHELF_FIELDS, "shelved_seq"):
            out.pop(key, None)
    if "execution" in out and "hands_on" in out:
        # The stored flag marks extra input for a hand-off. Attached always counts.
        if out.pop("hands_on"):
            out["hands_on"] = True
    if source := out.pop("source_packet", None):
        out["source_packet"] = json.loads(source)
    if "project_message" in out:
        handins.origin(out)
    for k in JSON_COLUMNS & out.keys():
        out[k] = json.loads(out[k]) if out[k] is not None else None
    if (out.get("state") != "shelved" and out.get("check_fix")
            and (out.get("restack_job") or {}).get("kind") == "check_fix"):
        out["check_fix"]["stage"] = out["restack_job"]["stage"]
    return out


def _rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [_row(r) for r in rows]  # type: ignore[misc]


def holds_handoff_lane(store: Store, packet_id: str) -> bool:
    return store.query_one(f"SELECT 1 FROM {PACKETS_WITH_PARENT} WHERE id = ? AND {HOLDS_HANDOFF_LANE}", (packet_id,)) is not None


def can_prioritize(packet: dict) -> bool:
    return packet["state"] == "approved" and packet["run_started_at"] is None


def feedback_stage(p: dict) -> str | None:
    job = p.get("restack_job") or {}
    if (p["state"] in ("pr_open", "merge_blocked", "merged") and not p["joined"]
            and job.get("kind") == "feedback"):
        return job["stage"]
    return None


def packet_amendments(store: Store, packet_id: str) -> list[dict[str, Any]]:
    return _rows(store.query("SELECT seq, tension_id, answer, reply FROM packet_amendments"
                             " WHERE packet_id = ? ORDER BY seq", (packet_id,)))


def packet_steers(store: Store, packet_id: str) -> list[dict[str, Any]]:
    return _rows(store.query(f"SELECT * FROM {STEERS_WITH_ACTOR} WHERE packet_id=? ORDER BY seq", (packet_id,)))


BLOCKED_WITHOUT_TENSION = """
    FROM packets p WHERE p.state = 'blocked' AND p.execution = 'handoff' AND p.joined=0
    AND ((p.thread_id IS NOT NULL AND p.worktree IS NOT NULL) OR p.stop_reason = 'parent_closed')
    AND p.question IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM tensions t WHERE t.blocked_seq = p.blocked_seq)
"""


def blocked_without_tension(store: Store) -> list[dict[str, Any]]:
    return _rows(store.query(f"SELECT p.id, p.handle, p.title, p.question, p.item_ids"
                             f" {BLOCKED_WITHOUT_TENSION} ORDER BY p.blocked_seq"))


def intake_created_cutoff(now: datetime, policy: dict[str, Any]) -> str:
    return utc_iso(now - timedelta(minutes=policy["shaper_quiet_minutes"]))


def _require(cond: bool, message: str) -> None:
    if not cond:
        raise HandleError(message)


def _nonempty(value: str | None, name: str) -> str:
    _require(isinstance(value, str) and value.strip() != "", f"{name} must be a non-empty string")
    return value  # type: ignore[return-value]


def _candidate_evidence(reason: str | None, prompted_by: str | None, refs: list[str] | None) -> dict:
    _nonempty(reason, "reason")
    _nonempty(prompted_by, "prompted_by")
    if refs is not None:
        _require(isinstance(refs, list) and all(isinstance(r, str) and r.strip() for r in refs),
                 "refs must be a list of nonempty strings")
    return {"reason": reason, "prompted_by": prompted_by, "refs": refs or []}


def _check_guidance(message: str) -> None:
    _nonempty(message, "message")
    _require(not SM_ID.search(message), "guidance message must not cite sm ids")


def _utc_timestamp(value: str, name: str) -> str:
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            raise ValueError
        return utc_iso(instant)
    except (TypeError, ValueError, OverflowError):
        raise HandleError(f"{name} must be an ISO 8601 timestamp with a UTC offset or Z") from None


def _preview(row: dict, *fields: str) -> dict:
    """Shorten only named prose fields, preserving identifiers and structured values."""
    for field in fields:
        value = row.get(field)
        if isinstance(value, str) and len(value) > 120:
            row[field] = value[:119] + "…"
            row.setdefault("truncated", []).append(field)
    return row


def _completion_notice(event: Event) -> dict:
    if "completion_input" in event.payload:
        return {"packet_id": event.subject, "completion_pending": True}
    completion = event.payload.get("completion")
    if not isinstance(completion, dict):
        completion = {}
    return {"packet_id": event.subject, "summary": completion.get("summary")}


def _place(item: dict) -> dict:
    if not item.get("place"):
        return {}
    fields = {"place": item["place"], "arc_id": item["arc_id"]}
    if item.get("hands_on") is not None:
        fields["hands_on"] = bool(item["hands_on"])
    if item.get("start_now"):
        fields["start_now"] = True
    if item.get("early") or (item.get("save_on_return") and item["state"] != "saved"):
        fields["early"] = True
    return fields


def _item_preview(item: dict) -> dict:
    preview = {key: item[key] for key in ("id", "text", "state", "labels")}
    return _preview({**preview, **_place(item)}, "text")


def candidate_status(store: Store) -> dict:
    candidates = []
    for row in store.query("SELECT id, target, change FROM context_candidates WHERE state = 'open' ORDER BY created_seq"):
        line = " ".join(row["change"].split())
        candidates.append({"id": row["id"], "target": row["target"],
                           "change": line if len(line) <= 100 else line[:99] + "…"})
    return {"count": len(candidates), "open": candidates}


def sync_status(store: Store, now: datetime) -> dict[str, Any]:
    row = store.query_one("SELECT next_at, due OR next_at <= ? AS due, last_held_at FROM chief_sync", (utc_iso(now),))
    if row is None:
        return {"next_at": None, "due": False, "last_held_at": None}
    return {**dict(row), "due": bool(row["due"])}


def observe_due_sync(store: Store, now: datetime) -> None:
    as_of = utc_iso(now)
    with store.transaction():
        row = store.query_one("SELECT next_at FROM chief_sync WHERE due = 0 AND next_at <= ?", (as_of,))
        if row:
            store.append("sync_due", actor="system:clock", subject="chief_sync", ts=as_of,
                         payload={"next_at": row["next_at"]})


def _hold_deadline(now: datetime, days: int) -> str:
    _require(type(days) is int and days > 0, "revisit_after_days must be a positive whole number")
    try:
        return utc_iso(now.astimezone(UTC) + timedelta(days=days))
    except OverflowError as exc:
        raise HandleError("revisit_after_days is too large") from exc


def record_hold(store: Store, actor: str, item_id: str, reason: str, now: datetime, days: int,
                *, prerequisites: list[dict] | None = None, revisit_kind: str = "interval",
                revisit_at: str | None = None) -> Event:
    payload = {"reason": reason, "revisit_at": revisit_at or _hold_deadline(now, days),
               "revisit_kind": revisit_kind}
    if prerequisites:
        payload["prerequisites"] = prerequisites
    return store.append("item_held", actor=actor, subject=item_id, ts=utc_iso(now), payload=payload)


def _label(value: str) -> str:
    label = _nonempty(value, "label").strip().lower()
    _require(len(label) <= 64, "label must be at most 64 characters")
    return label


def _labels(values: list[str] | None) -> set[str]:
    _require(values is None or isinstance(values, list), "labels must be a list of strings")
    return {_label(value) for value in values or []}


SM_ID = re.compile(r"\b(?:" + "|".join(PREFIXES) + r")_[0-9A-HJKMNP-TV-Z]{26}\b")


def _handin_payload(summary: str, source: str, body: bytes, refs: list[str], labels: list[str]) -> dict:
    for value, field, limit in ((summary, "summary", HANDIN_SUMMARY_CHARS), (source, "source", 160)):
        _nonempty(value, field)
        _require(value.isprintable() and len(value) <= limit,
                 f"{field} must be a single printable line of at most {limit} characters")
    _require(len(body) <= HANDIN_BODY_BYTES, f"body exceeds {HANDIN_BODY_BYTES} bytes")
    try:
        brief = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HandleError("body must be UTF-8 text") from exc
    _nonempty(brief, "body")
    return {"summary": summary, "source": source, "body": brief, "refs": refs, "labels": sorted(_labels(labels))}


def receive_handin(store: Store, summary: str, source: str, body: bytes,
                   refs: list[str], labels: list[str], *,
                   attachments: list[Path] | list[handin_files.Attachment] | None = None,
                   instance_dir: Path | None = None, research_thread: str | None = None,
                   collection: str | None = None, entry_id: str | None = None, entry_at: str | None = None,
                   message_id: str | None = None, project_message: dict | None = None,
                   project_config: Config | None = None) -> str:
    """Record a hand-in, including any authenticated origin and retry identity."""
    payload = _handin_payload(summary, source, body, refs, labels)
    actor = "outside:handoff"
    if project_message is not None:
        _require(collection is None and research_thread is None and isinstance(message_id, str)
                 and bool(re.fullmatch(r"hin_[0-9A-HJKMNP-TV-Z]{26}", message_id)), "Expected one project message")
        payload["project_message"] = project_message
        actor = "system:project"
    else:
        _require(message_id is None, "Only project messages have a reserved receipt ID")
    if collection is not None:
        _require(research_thread is None and bool(entry_id), "Expected one collection entry")
        payload.update(collection=collection, entry_id=entry_id, entry_at=entry_at)
        actor = "system:collector"
    if research_thread is not None:
        # Bind the receipt to the authenticated thread and exact submitted fields.
        # Use the same bytes for matching and staging, independent of MIME detection.
        attachments = list(handin_files.read_files(attachments or []))
        documents = [(f.name, hashlib.sha256(f.data).hexdigest()) for f in attachments]
        submission = dumps([research_thread, summary, payload["body"], refs, labels, documents])
        payload["research_submission"] = hashlib.sha256(submission.encode()).hexdigest()

    with handin_files.transfer_resources() as files:
        if attachments:
            home = instance_dir or Path(store.path).resolve().parent
            stage = (handin_files.message_stage(store, home, message_id, attachments) if message_id
                     else handin_files.stage(home, attachments))
            tmp, payload["attachments"] = files.enter_context(stage)
        with store.transaction():
            if message_id:
                from .project_messages import received

                if received(store, message_id, project_message):
                    return message_id
            if collection is not None:
                if existing := handins.collected(store.conn, collection, entry_id):
                    return existing
            if research_thread is not None:
                from .research_threads import require_open

                # Close can win during upload. Serialize even a retry with close
                # and other submissions, regardless of the chief's review state.
                require_open(store, research_thread)
                receipt = store.query_one("""
                    SELECT subject FROM events WHERE kind='handin_received'
                    AND json_extract(payload, '$.research_submission')=?
                """, (payload["research_submission"],))
                if receipt:
                    return receipt["subject"]
            handin_id = message_id or new_id("hin")
            if attachments:
                # Keep rollback armed through the database commit.
                files.enter_context(handin_files.publish(home, handin_id, tmp))
            receipt = store.append("handin_received", actor=actor, subject=handin_id, payload=payload)
            if project_message and project_message.get("question") is True:
                from .project_messages import receive_question

                _require(project_config is not None, "Missing question destination")
                receive_question(store, receipt, project_config)
    return handin_id


def research_payload(question: str, refs: list[str] | None = None) -> dict:
    _nonempty(question, "question")
    _require(refs is None or isinstance(refs, list) and all(isinstance(r, str) for r in refs),
             "refs must be a list of strings")
    payload = {"question": question, "refs": refs or []}
    _require(len(dumps(payload).encode()) <= 16 * 1024, "question and refs exceed 16 KiB")
    return payload


def queue_research(store: Store, actor: str, payload: dict) -> Event:
    with store.transaction():
        return store.append("research_asked", actor=actor, subject=f"q-{store.max_seq() + 1}", payload=payload)


def pending_handins(store: Store, last_look: int, now: datetime) -> list[dict[str, Any]]:
    rows = _rows(store.query(f"""
        SELECT id, summary, source, source_packet, project_message, received_at, pending_seq,
               coalesce(json_array_length(attachments), 0) AS attachment_count
        FROM {handins.pending(store.conn)} ORDER BY pending_seq
    """))
    for row in rows:
        row["age_hours"] = round((now - datetime.fromisoformat(row.pop("received_at"))).total_seconds() / 3600, 2)
        row["new_since_last_look"] = row.pop("pending_seq") > last_look
    return rows


def reference_sources(store: Store) -> list[dict[str, Any]]:
    rows = _rows(store.query(f"""
        SELECT id, summary, source_packet, project_message, pinned, json_array_length(referenced_by) AS citations, attachment_cleanup_at
        FROM {handins.WITH_SOURCE} WHERE state='reference' ORDER BY created_seq
    """))
    return [{**row, "pinned": bool(row["pinned"])} for row in rows]


def unseen_app_actions(store: Store, *, compact: bool = False, since: int | None = None) -> list[dict[str, Any]]:
    if since is None:
        since = store.get_cursor("chief:app_actions")
    kinds = (*APP_ACTION_BY_EVENT, "packet_reprioritized", *handins.APP_ACTIONS)
    rows = store.query(f"""SELECT e.seq, p.handle, p.title, e.kind, e.ts, h.id AS handin_id, h.summary,
                                  {handins.REVIEW_SENDER},
                                  CASE e.kind WHEN 'item_added' THEN json_extract(e.payload, '$.text')
                                              WHEN 'handin_dismissed' THEN json_extract(e.payload, '$.reason')
                                              ELSE json_extract(e.payload, '$.note') END AS note,
                                  json_extract(e.payload, '$.action') AS priority,
                                  json_extract(e.payload, '$.urgent') AS urgent, target.handle AS before_handle
                           FROM events e LEFT JOIN packets p ON p.id = e.subject
                           {handins.APP_REVIEW_JOIN}
                           LEFT JOIN packets target ON target.id = json_extract(e.payload, '$.before')
                           WHERE e.seq > ? AND e.actor = 'human:app' AND (p.id IS NOT NULL OR h.id IS NOT NULL)
                           AND e.kind IN ({_placeholders(kinds)})
                           ORDER BY e.seq""", (since, *kinds))
    actions = []
    for row in rows:
        if row["handin_id"]:
            action = handins.APP_ACTIONS[row["kind"]]
        elif row["kind"] == "packet_reprioritized":
            if row["before_handle"]:
                action = f"before {row['before_handle']}"
            else:
                action = row["priority"] or ("run-next" if row["urgent"] else "not-urgent")
        else:
            action = APP_ACTION_BY_EVENT[row["kind"]]
        entry = {"action": action, "note": row["note"], "ts": row["ts"]}
        if row["handin_id"]:
            entry.update(handin_id=row["handin_id"], title=row["summary"])
            if row["sender"]:
                entry["sender"] = row["sender"]
        else:
            entry.update(handle=row["handle"], title=row["title"])
        if compact:
            _preview(entry, "title", "note")
            if "note" in entry.get("truncated", ()):
                entry["notice_seq"] = row["seq"]
        actions.append(entry)
    return actions


def research_status(store: Store, last_look: int, *, all_answers: bool = False) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {"open": [], "answered": [], "stopped": []}
    for row in store.query("SELECT id, question, agent, state, reason, updated_seq, message_id FROM research_questions"
                           " WHERE state!='skipped' AND (state != 'answered' OR updated_seq > ?) ORDER BY updated_seq DESC",
                           (0 if all_answers else last_look,)):
        entry = dict(row)
        if not entry["message_id"]:
            entry.pop("message_id")
        entry["new_since_last_look"] = entry.pop("updated_seq") > last_look
        state = entry["state"]
        group = "open" if state in ("queued", "running") else "answered" if state == "answered" else "stopped"
        groups[group].append(entry)
    return groups


def _brief_body(body_md: str | None) -> str:
    """A packet body goes to a coding agent as its brief, so it may not mention sm's records."""
    _nonempty(body_md, "body_md")
    found = SM_ID.findall(body_md or "")
    _require(not found, "body_md is the coding agent's brief and must not cite sm ids "
             f"({', '.join(sorted(set(found)))}); describe the product instead, and keep provenance "
             "in rationale, item_ids and wiki_refs")
    return body_md  # type: ignore[return-value]


def _placeholders(values: tuple | list) -> str:
    return ",".join("?" * len(values))


def validate_wiki_path(path: str) -> None:
    _nonempty(path, "path")
    _require(path.endswith(".md") and not path.startswith("/") and ".." not in path.split("/"),
             "path must be a relative .md path with no '..'")


def _check_compactor_paths(paths: set[str]) -> None:
    _require(DIRECTION_PAGE not in paths, "only the chief can change direction.md")


def _validate_page(path: str, content: str, source_seqs: list[int]) -> None:
    validate_wiki_path(path)
    _require(isinstance(content, str), "content must be a string")
    _require(isinstance(source_seqs, list) and all(type(s) is int for s in source_seqs),
             "source_seqs must be a list of event seqs")


def index_with_direction(content: str) -> str:
    if re.search(r"\[[^\]\n]+\]\((?:\./)?direction\.md\)", content):
        return content
    separator = "\n\n" if content and not content.endswith("\n") else ""
    return content + separator + DIRECTION_INDEX_LINE


def _check_index_link(store: Store, path: str, content: str) -> None:
    if path == "index.md" and store.query_one("SELECT 1 FROM wiki_pages WHERE path = ?", (DIRECTION_PAGE,)):
        _require(content == index_with_direction(content), "keep the link to direction.md in index.md")


def publish_wiki_batch(store: Store, caller: Caller, through_seq: int, pages: list[dict],
                       delete_paths: list[str], seqs: list[int], summary: str, *, advance_cursor: bool = True) -> int:
    """Commit validated page operations and acknowledgements against their original snapshot."""
    with store.transaction():
        _check_compactor_paths({p["path"] for p in pages}.union(delete_paths))
        mutations = ["page_written", "page_deleted", "wiki_compacted", "deltas_ingested"]
        _require(not store.events(after=through_seq, kinds=mutations, limit=1),
                 "wiki changed during compaction; retry in a new run")
        _require(store.get_cursor("compactor") <= through_seq, "compactor cursor already passed this batch")
        for page in pages:
            _check_index_link(store, page["path"], page["content"])
        ev = store.append("wiki_compacted", actor=caller.actor, subject=caller.actor.removeprefix("compactor:"),
                          payload={"through_seq": through_seq, "pages": pages, "seqs": seqs,
                                   "summary": summary, "delete_paths": delete_paths})
        for path in delete_paths:
            store.append("page_deleted", actor=caller.actor, subject=path)
        if advance_cursor:
            store.set_cursor("compactor", through_seq)
        return ev.seq


class Core:
    def __init__(
        self,
        store: Store,
        *,
        policy: dict[str, Any] | None = None,
        project: dict[str, Any] | None = None,
        instance_dir: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        on_lane_freed: Callable[[], None] | None = None,
        on_reply_queued: Callable[[], None] | None = None,
        rebase_pr: Callable[[str, str, int | None], str] | None = None,
        feedback_pr: Callable[[str, str, str], dict] | None = None,
        refresh_chief_copy: Callable[[], dict[str, str]] | None = None,
    ):
        self.store = store
        self.instance_dir = instance_dir or Path(store.path).resolve().parent
        self.policy = {**DEFAULT_POLICY, **(policy or {})}
        self.project = dict(project or {})
        self.clock = clock or (lambda: datetime.now(UTC))
        self.on_lane_freed = on_lane_freed
        self.on_reply_queued = on_reply_queued
        self.rebase_pr = rebase_pr
        self.feedback_pr = feedback_pr
        self.refresh_chief_copy = refresh_chief_copy

    def call(self, caller: Caller, name: str, **kwargs: Any) -> Any:
        """Dispatch a handle by name (used by the MCP layer and the CLI)."""
        if name not in HANDLES:
            raise HandleError(f"unknown handle {name!r}")
        return getattr(self, name)(caller, **kwargs)

    # -- lookups ---------------------------------------------------------------

    def _packet(self, ref: str, *, seen_through: int | None = None, current: bool = False) -> dict[str, Any]:
        """A packet by its full id or its handle. Exact match only: no prefixes, titles or guesses."""
        _require(isinstance(ref, str), "packet must be a full id (pkt_...) or a handle")
        fields = "*"
        if current:
            fields = f"""{', '.join(CURRENT_PACKET_FIELDS)}, route_wait, pr_conflicting, check_fix, restack_job, landing,
                worktree, thread_id, handback, stop_reason, question, blocked_seq, reply_deferred, failure, updated_seq,
                {", ".join(SHELF_FIELDS)},
                {replies.stage_sql()} AS reply_stage"""
        p = _row(self.store.query_one(f"SELECT {fields} FROM packets p WHERE id = ? OR handle = ?", (ref, ref.lower())))
        if p is None:
            raise HandleError(f"no packet with id or handle {ref!r}")
        if not current:
            p["restack_note"] = conflicts.restack_note(self.store.query, p)
        if seen_through is not None and p["updated_seq"] > seen_through:
            raise PacketChanged(f"Packet {p['handle']} has changed. Refresh and review it again.")
        return p

    def _parent_id(self, ref: str, packet_id: str) -> str:
        parent = self._packet(ref)
        ancestors = self.store.query_one("""
            WITH RECURSIVE ancestors(id) AS (
                SELECT ? UNION SELECT p.builds_on FROM packets p JOIN ancestors ON p.id = ancestors.id
            ) SELECT 1 FROM ancestors WHERE id = ?
        """, (parent["id"], packet_id))
        _require(ancestors is None, "builds_on cannot refer to this packet or form a cycle")
        return parent["id"]

    def _new_handle(self, packet_id: str) -> str:
        return short_handle(packet_id, {r[0] for r in self.store.query("SELECT handle FROM packets")})

    def _item(self, item_id: str) -> dict[str, Any]:
        i = _row(self.store.query_one(f"SELECT * FROM {ITEMS_WITH_BRIEFS} WHERE id = ?", (item_id,)))
        _require(i is not None, f"no item {item_id!r}")
        return i  # type: ignore[return-value]

    def _tension(self, tension_id: str) -> dict[str, Any]:
        t = _row(self.store.query_one("SELECT * FROM tensions WHERE id = ?", (tension_id,)))
        _require(t is not None, f"no tension {tension_id!r}")
        return t  # type: ignore[return-value]

    def _check_items(self, item_ids: list[str]) -> list[dict[str, Any]]:
        _require(isinstance(item_ids, list) and len(item_ids) > 0, "item_ids must be a non-empty list")
        _require(all(isinstance(i, str) for i in item_ids), "item_ids must contain strings")
        _require(len(set(item_ids)) == len(item_ids), "item_ids has duplicates")
        return [self._item(i) for i in item_ids]

    def _check_packet_items(self, item_ids: list[str], execution: str, partial_item_ids: list[str] | None,
                            *, existing: list[str] | None = None, early_reason: str | None = None) -> list[dict]:
        """Validate the requested links under the write lock and return only new members."""
        items = self._check_items(item_ids) if item_ids or existing is None else []
        if partial_item_ids is not None:
            _require(isinstance(partial_item_ids, list) and all(isinstance(i, str) for i in partial_item_ids),
                     "partial_item_ids must be a list of item IDs")
            _require(len(set(partial_item_ids)) == len(partial_item_ids), "partial_item_ids has duplicates")
            _require(set(partial_item_ids) <= set(item_ids), "partial_item_ids must be a subset of item_ids")
        if existing:
            items = [i for i in items if i["id"] not in existing]
        if any(i["state"] == "saved" for i in items):
            _require(existing is None, "Saved ideas need a separate early proposal")
            _nonempty(early_reason, "early_reason for saved ideas")
        else:
            _require(early_reason is None, "early_reason requires a saved idea")
        for item in items:
            _require(not item["split_completed_seq"], f"item {item['id']} is already complete")
            if item["state"] in ("open", "held", "saved"):
                if item["last_partial_merge_seq"] and item["id"] not in (partial_item_ids or []):
                    raise HandleError(f"item {item['id']} has merged work. Include it in partial_item_ids "
                                      "for every remaining part, including the last.")
                continue
            if item["state"] == "in_packet":
                # MIN is NULL with no live links, 0 if any one covers the whole item.
                live = self.store.query_one(f"""
                    SELECT min(l.partial), max(p.state='shelved') FROM item_packets l JOIN packets p ON p.id = l.packet_id
                    WHERE l.item_id = ? AND p.state IN ({_placeholders(LIVE_PACKET_STATES)})
                """, (item["id"], *LIVE_PACKET_STATES))
                _require(not live[1], f"item {item['id']} belongs to shelved work")
                if item["id"] in (partial_item_ids or []) and live[0] == 1:
                    continue
                raise HandleError(f"item {item['id']} is in_packet. Sharing requires a live packet and "
                                  "partial_item_ids on this packet and every live packet covering the item.")
            raise HandleError(f"items must be open/held. {item['id']} is {item['state']}")
        if execution == "handoff":
            labelled = [i["id"] for i in items if "attached" in i["labels"]]
            _require(not labelled, f'Items labelled "attached" cannot join a hand-off ({", ".join(labelled)}). '
                     'Propose them with execution="attached".')
        return items

    def _packets(self, states: tuple[str, ...]) -> list[dict[str, Any]]:
        return _rows(
            self.store.query(
                f"SELECT * FROM packets WHERE state IN ({_placeholders(states)}) ORDER BY created_seq",
                list(states),
            )
        )

    def _open_tensions(self) -> list[dict[str, Any]]:
        return _rows(self.store.query("SELECT * FROM tensions WHERE state = 'open' ORDER BY created_seq"))

    def _event_ts(self, seq: int) -> str | None:
        row = self.store.query_one("SELECT ts FROM events WHERE seq = ?", (seq,))
        return row[0] if row else None

    def _age_hours(self, seq: int) -> float | None:
        ts = self._event_ts(seq)
        if ts is None:
            return None
        then = datetime.fromisoformat(ts)
        return round((self.clock() - then).total_seconds() / 3600, 2)

    def _settings(self) -> Config:
        return load_for_server(self.instance_dir) or Config(policy=self.policy)

    def _pending_settings(self, packet: dict, cfg: Config | None = None) -> dict:
        if packet["state"] in (*AWAITING_DECISION_STATES, "deferred", "approved", "queued"):
            return (cfg or self._settings()).packet_choice(packet)
        return {}

    def _review(self, p: dict) -> dict:
        stage = (p.get("handback") or {}).get("stage")
        if stage not in ("queued", "user", "running"):
            return {}
        return {"review": stage, **checkins.details(p, self.project.get("name") or self._settings().name)}

    def _summary(self, p: dict[str, Any], cfg: Config | None = None) -> dict[str, Any]:
        keys = (
            "id", "handle", "title", "size", "state", "execution", "urgent", "item_ids", "pr_url",
            "decision_note", "review_note", "revised_seq", "revision_kept_go", "failure", "worktree", "supersedes", "builds_on",
            "implementer", "model", "reasoning_effort", "service_tier", "settings_wait",
            "feedback_question", "feedback_outcome", "feedback_reply", "check_fix", "landing",
        )
        if p["state"] == "shelved":
            keys += (*SHELF_FIELDS, "pr_state")
        return {**{k: p.get(k) for k in keys}, **self._review(p), **self._pending_settings(p, cfg), "feedback_stage": feedback_stage(p),
                "restack_note": conflicts.restack_note(self.store.query, p)}

    def _compact_packet(self, p: dict, cfg: Config | None = None) -> dict:
        keys = ("id", "handle", "title", "state", "size", "execution", "revision_kept_go")
        entry = {key: p[key] for key in keys}
        entry.update(self._pending_settings(p, cfg))
        entry.update(self._review(p))
        if p["state"] == "shelved":
            entry.update({k: p[k] for k in (*SHELF_FIELDS, "pr_url", "pr_state")})
            return _preview(entry, "title", "shelve_reason")
        for key in ("settings_wait", "urgent", "revised_seq", "pr_url", "model", "reasoning_effort", "service_tier",
                    "failure", "feedback_question", "feedback_outcome", "restack_attention", "pr_conflicting"):
            if p.get(key):
                entry[key] = p[key]
        if p.get("landing"):
            entry["landing"] = p["landing"]
        if stage := feedback_stage(p):
            entry["feedback_stage"] = stage
        if p.get("check_fix"):
            entry["check_fix"] = _preview(dict(p["check_fix"]), "attention", "diagnosis")
        if p["state"] == "discuss":
            entry.update(discussion_owner=p["discussion_owner"], review_note=p["review_note"],
                         decision_note=p["decision_note"])
        if p["state"] == "blocked":
            entry["plan" if p["stop_reason"] == "plan_ready" else "question"] = p["question"]
            if p["reply_deferred"]:
                entry["reply_deferred"] = p["reply_deferred"]
        return _preview(entry, "title", "failure", "feedback_question", "review_note", "decision_note",
                        "plan", "question", "reply_deferred")

    # -- chief -----------------------------------------------------------

    @handle("chief", writes=True)
    def open_sync_thread(self, caller: Caller, topics: str = "") -> dict:
        from . import config, research_turn

        _require(isinstance(topics, str), "topics must be a string")
        cfg = config.load(self.instance_dir / "config.toml")
        title = f"Sync · {cfg.name} · {self.clock().astimezone().date()}"
        try:
            return research_turn.launch(cfg, caller.actor, title, [], [], topics, {}, sync=True)
        except (OSError, json.JSONDecodeError) as exc:
            raise HandleError("Could not start the sync worker") from exc

    @handle("chief", writes=True)
    def open_research_thread(self, caller: Caller, title: str, framing: str = "", refs: list[str] | None = None,
                             idle: bool = False, allow_server: str | None = None, unattended: bool = False,
                             browser: bool = False) -> dict:
        from . import config, research_threads
        from .codex_app import AppServerError
        from .dispatch import CommandError

        _nonempty(title, "title")
        _require(title.isprintable() and len(title) <= 100, "title must be one line of at most 100 characters")
        _require(type(idle) is bool, "idle must be a boolean")
        _require(type(browser) is bool, "browser must be a boolean")
        _require(type(unattended) is bool, "unattended must be a boolean")
        _require(not unattended or allow_server is not None, "unattended requires a named MCP server")
        if allow_server is not None:
            _nonempty(allow_server, "allow_server")
        servers = {allow_server: unattended} if allow_server is not None else {}
        if not idle or framing:
            _nonempty(framing, "framing")
        _require(refs is None or isinstance(refs, list) and all(isinstance(r, str) and r for r in refs),
                 "refs must be a list of nonempty strings")
        refs = refs or []
        context = research_threads.references(self, caller, refs)
        cfg = config.load(self.instance_dir / "config.toml")
        try:
            if idle:
                with research_threads.prepare(cfg, self.store, caller.actor, title, refs, context,
                                              idle=True, framing=framing, servers=servers, browser=browser) as (event, _, _):
                    return research_threads.receipt(cfg, event)
            from . import research_turn

            return research_turn.launch(cfg, caller.actor, title, refs, context, framing, servers, browser)
        except HandleError:
            raise
        except (AppServerError, ValueError):
            raise HandleError("Codex could not prepare the research thread. Check the Codex configuration.") from None
        except (CommandError, OSError) as exc:
            raise HandleError(f"Could not prepare research thread: {exc}") from exc

    @handle("chief")
    def research_thread_servers(self, caller: Caller, id: str | None = None) -> dict:
        from . import research_mcp

        summary = research_mcp.summary(*research_mcp.grants(self.store, id)) if id is not None else {}
        return {"available_servers": research_mcp.available(self.instance_dir), **summary}

    @handle("chief", writes=True)
    def research_thread_allow(self, caller: Caller, id: str, server: str, unattended: bool = False) -> dict:
        from . import research_mcp

        _nonempty(server, "server")
        _require(type(unattended) is bool, "unattended must be a boolean")
        return research_mcp.change(self.store, self.instance_dir, caller, id, server, remove=False, unattended=unattended)

    @handle("chief", writes=True)
    def research_thread_remove(self, caller: Caller, id: str, server: str) -> dict:
        from . import research_mcp

        _nonempty(server, "server")
        return research_mcp.change(self.store, self.instance_dir, caller, id, server, remove=True)

    @handle("chief", writes=True)
    def research_thread_browser(self, caller: Caller, id: str) -> dict:
        from . import research_mcp

        return research_mcp.enable_browser(self.store, self.instance_dir, caller, id)

    @handle("chief", writes=True)
    def close_research_thread(self, caller: Caller, id: str) -> dict:
        from . import config, research_threads

        cfg = config.load(self.instance_dir / "config.toml")
        return research_threads.close(cfg, self.store, caller, id)

    @handle("chief", writes=True)
    def research_ask(self, caller: Caller, question: str, refs: list[str] | None = None,
                     agent: str | None = None) -> dict[str, Any]:
        from . import research

        payload = research_payload(question, refs)
        cfg = load_for_server(self.instance_dir)
        default = (cfg.policy if cfg else self.policy)["research_agent"]
        if agent is None:
            if cfg is None and (self.instance_dir / "config.toml").exists():
                raise HandleError("Cannot read policy.research_agent from the current instance settings")
            agent = default
        elif agent != default:
            payload["agent_override"] = True
        research.FLOW.preflight(cfg or Config(), agent)
        payload["agent"] = agent
        ev = queue_research(self.store, caller.actor, payload)
        return {"id": ev.subject, "agent": agent, "state": "queued", "seq": ev.seq}

    @handle("chief")
    def research_get(self, caller: Caller, id: str) -> dict[str, Any]:
        row = _row(self.store.query_one("SELECT id, question, refs, agent, state, run_id, report, reason, message_id"
                                        " FROM research_questions WHERE id=?", (id,)))
        if row is None:
            raise HandleError(f"no research question {id!r}")
        if not row["message_id"]:
            row.pop("message_id")
        if row["report"] is not None:
            row["report"] = json.loads(row["report"])
        return row

    @handle("research", writes=True)
    def research_report(self, caller: Caller, id: str, findings: str, sources: list[str],
                        open_points: list[str], wiki_worthy: list[str]) -> dict[str, Any]:
        _nonempty(findings, "findings")
        report = {"findings": findings, "sources": sources, "open_points": open_points, "wiki_worthy": wiki_worthy}
        for field in ("sources", "open_points", "wiki_worthy"):
            values = report[field]
            _require(isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values),
                     f"{field} must be a list of non-empty strings")
        _require(len(dumps(report).encode()) <= RESEARCH_REPORT_BYTES, "report exceeds 16 KiB")
        if caller.project_question:
            cfg = load_for_server(self.instance_dir)
            _require(cfg is not None, "Cannot check credentials for this report")
            report = inspection.client_public(report, cfg)
            _require(len(dumps(report).encode()) <= RESEARCH_REPORT_BYTES, "redacted report exceeds 16 KiB")
        with self.store.transaction():
            assigned = self.store.query_one("SELECT report FROM research_questions WHERE id=? AND state='running'"
                                            " AND run_id=? AND expires_at>?", (id, caller.actor.removeprefix("research:"),
                                            self.clock().timestamp()))
            if assigned is None:
                raise RoleError("this run may report only on its own active question")
            if assigned["report"] is not None:
                _require(assigned["report"] == dumps(report), "this run already submitted its report")
            else:
                self.store.append("research_reported", actor=caller.actor, subject=id, payload=report)
        return {"id": id, "recorded": True}

    @handle("chief", "research")
    def config_view(self, caller: Caller) -> dict[str, Any]:
        try:
            return inspection.public_config(self.instance_dir)
        except (OSError, ValueError, TypeError, SystemExit) as exc:
            # A parse or conversion error can quote a private config value.
            raise HandleError("Could not read the instance configuration") from exc

    @handle("chief", "research")
    def command_history(self, caller: Caller, command: str | None = None, limit: int = DEFAULT_ROWS) -> list[dict]:
        _require(type(limit) is int and 1 <= limit <= MAX_ROWS,
                 f"limit must be between 1 and {MAX_ROWS}")
        _require(command is None or isinstance(command, str), "command must be a string")
        try:
            return command_log.recent(self.instance_dir, command, None if caller.paged else limit)
        except OSError as exc:
            raise HandleError("Could not read the instance command history") from exc

    @handle("chief", "research")
    def event_query(self, caller: Caller, kinds: str | list[str] | None = None, subject: str | None = None,
                    after: int = 0, limit: int = DEFAULT_ROWS, since: str | None = None,
                    payload_seq: int | None = None) -> dict[str, Any]:
        if payload_seq is not None:
            _require(caller.role == "chief", "payload_seq is only available to the chief")
            _require(type(payload_seq) is int and 0 < payload_seq < 2**63, "expected an event sequence")
            _require(not after and kinds is None and subject is None and since is None, "use payload_seq alone")
            row = self.store.query_one("SELECT payload FROM events WHERE seq=?", (payload_seq,))
            _require(row is not None, "no such event")
            return {"seq": payload_seq, "payload_json": row[0]}
        _require(type(after) is int and 0 <= after <= 2**63 - 1, "after must be a nonnegative SQLite sequence")
        _require(type(limit) is int and 1 <= limit <= MAX_ROWS,
                 f"limit must be between 1 and {MAX_ROWS}")
        filters = [kinds] if isinstance(kinds, str) else kinds
        if filters is not None:
            _require(isinstance(filters, list) and filters and all(isinstance(k, str) and k for k in filters),
                     "kinds must be an event kind or a nonempty list of kinds")
        _require(subject is None or isinstance(subject, str), "subject must be a string")
        if since is not None:
            since = _utc_timestamp(since, "since")
        return inspection.event_page(self.store, filters or [], subject, after, limit, since,
                                     include_candidates=caller.role == "chief", paged=caller.paged)

    @handle("chief", "research")
    def handoff_run(self, caller: Caller, id: str, lines: int = 40) -> dict[str, Any]:
        _require(type(lines) is int and 1 <= lines <= inspection.MAX_LINES,
                 f"lines must be between 1 and {inspection.MAX_LINES}")
        return inspection.handoff_run(self.store, self.instance_dir, self._packet(id), lines)

    @handle("chief", "research")
    def diagnostic_list(self, caller: Caller) -> list[dict]:
        try:
            return diagnostics.list_endpoints(self._settings())
        except diagnostics.DiagnosticError as exc:
            raise HandleError(str(exc)) from None

    @handle("chief", "research")
    def diagnostic_call(self, caller: Caller, endpoint: str, params: dict[str, str] | None = None) -> dict:
        try:
            return diagnostics.call(self._settings(), endpoint, params)
        except diagnostics.DiagnosticError as exc:
            raise HandleError(str(exc)) from None

    @handle("chief")
    def deployment_status(self, caller: Caller, id: str | None = None) -> dict:
        from . import deployment

        packet = self._packet(id, current=True) if id is not None else None
        if packet:
            _require(packet["state"] == "merged", "Expected a merged packet")
        return deployment.check(self.instance_dir, self.store, packet["id"] if packet else None)

    @contextmanager
    def _service(self, caller: Caller):
        from .service import Service

        cfg = self._settings()
        _require(bool(cfg.service_runbook), "No managed service declared for this instance")
        try:
            yield Service(cfg, self.store, actor=caller.actor)
        except LockBusy as exc:
            raise HandleError("A service operation is already running for this instance") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise HandleError("Could not access the managed service or its log") from exc
        except ValueError as exc:
            raise HandleError(str(exc)) from exc

    @handle("chief")
    def service_status(self, caller: Caller) -> dict[str, Any]:
        with self._service(caller) as service:
            return service.status()

    @handle("chief", "research")
    def service_logs(self, caller: Caller, lines: int = 40) -> dict[str, str]:
        with self._service(caller) as service:
            _require(type(lines) is int and 1 <= lines <= inspection.MAX_LINES,
                     f"lines must be between 1 and {inspection.MAX_LINES}")
            return {"log_tail": service.logs(lines, max_bytes=inspection.ARTIFACT_BYTES)}

    @handle("chief", writes=True)
    def service_deploy(self, caller: Caller, commit: str | None = None) -> dict[str, Any]:
        from .service import COMMIT

        with self._service(caller) as service:
            _require(commit is None or (isinstance(commit, str) and bool(COMMIT.fullmatch(commit))),
                     "commit must be a commit SHA")
            return service.deploy(commit, background=True)

    @handle("chief", writes=True)
    def service_restart(self, caller: Caller) -> dict[str, Any]:
        with self._service(caller) as service:
            return service.restart(background=True)

    @handle("chief", writes=True)
    def service_rollback(self, caller: Caller) -> dict[str, Any]:
        with self._service(caller) as service:
            return service.rollback(background=True)

    @handle("chief", "research")
    def pr_read(self, caller: Caller, id: str, path: str | None = None, diff: bool = True) -> dict[str, Any]:
        _require(type(diff) is bool, "diff must be a boolean")
        return self._read_pr(id, inspection.pr_read, path=path, diff=diff, paged=caller.paged)

    @handle("chief", "research")
    def pr_checks(self, caller: Caller, id: str | None = None, check_id: str | None = None, *,
                  notice_seq: int | None = None, url: str | None = None, sha: str | None = None,
                  attempt: int | None = None, history: bool = False, log: bool = False,
                  search: str | None = None, after: int | str = 0) -> dict[str, Any]:
        _require(sum(x is not None for x in (id, notice_seq, url, sha)) == 1,
                 "Supply exactly one of id, notice_seq, url or sha.")
        if id is not None:
            _require(attempt is None and not history and not log and search is None and not after,
                     "Use the job link for Actions history and logs, or the run link for another attempt.")
            return self._read_pr(id, pr_checks.read, check_id=check_id)
        _require(check_id is None, "check_id requires a packet id.")
        notice = None
        if notice_seq is not None:
            _require(type(notice_seq) is int and 0 < notice_seq < 2**63, "Expected a positive notice_seq.")
            events = self.store.events(after=notice_seq - 1, through=notice_seq, kinds=["merge_check_failed"])
            _require(bool(events), "No merge_check_failed event at that notice_seq.")
            notice = events[0].payload
        return self._read_github(actions.read, notice=notice, url=url, sha=sha, attempt=attempt, history=history,
                                 log=log, search=search, after=after)

    def _read_pr(self, id: str, reader: Callable, **kwargs: Any) -> dict:
        packet = self._packet(id)
        _require(packet["pr_url"], "This packet has no recorded PR")
        return self._read_github(reader, packet["pr_url"], **kwargs)

    def _read_github(self, reader: Callable, *args: Any, **kwargs: Any) -> dict:
        try:
            return reader(self.instance_dir, *args, **kwargs)
        except inspection.PRReadError as exc:
            raise HandleError(str(exc)) from None
        except (OSError, KeyError, TypeError, ValueError, AttributeError, SystemExit):
            # Config, JSON and command errors can quote credentials or repository contents.
            raise HandleError("Could not read the project configuration or GitHub response") from None

    @handle("chief")
    def pr_land_preview(self, caller: Caller, id: str) -> dict[str, Any]:
        from . import landing

        cfg = self._settings()
        try:
            return landing.preview(cfg, self.store, self.instance_dir, id)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HandleError("Could not read the project or GitHub response. Try the landing preview again.") from exc
        except RuntimeError as exc:
            raise HandleError(landing.display(cfg, str(exc))) from exc

    @handle("chief", writes=True)
    def pr_land(self, caller: Caller, id: str | int | list[str | int], revision: str | None = None,
                *, seen_through: int | None = None) -> dict[str, Any]:
        from . import landing

        if revision is not None or seen_through is not None or caller.actor == "human:app":
            _require(isinstance(id, str) and bool(revision), "Confirm this packet's landing in Work")
            if caller.actor == "human:app" and revision.startswith("v2."):
                return landing.approve_review(self._settings(), self, caller.actor, id, revision, seen_through)
            plan = self.pr_land_preview(caller, id)
            return landing.approve(self, caller.actor, plan, revision, seen_through)
        return landing.queue(self._settings(), self, caller.actor, id if isinstance(id, list) else [id])

    @handle("chief", writes=True)
    def pr_land_cancel(self, caller: Caller, id: str, *, seen_through: int | None = None) -> dict[str, Any]:
        from . import landing

        return landing.cancel(self, caller.actor, id, seen_through)

    @handle("chief", writes=True)
    def pr_rebase(self, caller: Caller, id: str, *, seen_through: int | None = None) -> dict[str, str]:
        packet = self._packet(id)
        if self.rebase_pr is None:
            raise HandleError("No codeline configured for rebasing")
        try:
            note = self.rebase_pr(packet["id"], caller.actor, seen_through)
        except (RuntimeError, ValueError, OSError) as exc:
            raise HandleError(str(exc)) from exc
        return {"handle": packet["handle"], "note": note}

    @handle("chief", writes=True)
    def pr_feedback(self, caller: Caller, id: str, message: str) -> dict[str, Any]:
        _nonempty(message, "message")
        _require(not SM_ID.search(message), "feedback message must not cite sm ids")
        if self.feedback_pr is None:
            raise HandleError("No codeline configured for PR feedback")
        try:
            return self.feedback_pr(id, message, caller.actor)
        except (RuntimeError, ValueError, OSError) as exc:
            raise HandleError(str(exc)) from exc

    @handle("chief")
    def chief_launch(self, caller: Caller, launch_id: int | None = None) -> dict[str, Any]:
        if launch_id is not None:
            _require(type(launch_id) is int and 0 < launch_id < 2**63, "launch_id must be a positive integer")
        row = self.store.query_one("""
            SELECT boot.id, boot.record,
                   (SELECT MAX(id) FROM chief_launches
                     WHERE session_id = boot.session_id AND id < boot.id) AS previous_id
              FROM chief_launches AS boot
             WHERE boot.id = COALESCE(?, (SELECT MAX(id) FROM chief_launches))
        """, (launch_id,))
        if row is None:
            raise HandleError("No matching chief launch recorded for this instance")
        return {"launch_id": row["id"], "previous_session_launch_id": row["previous_id"], **json.loads(row["record"])}

    @handle("chief")
    def chief_refresh(self, caller: Caller) -> dict[str, str]:
        if self.refresh_chief_copy is None:
            raise HandleError("No codeline copy configured")
        try:
            return self.refresh_chief_copy()
        except (RuntimeError, ValueError, OSError) as exc:
            raise HandleError(f"Could not refresh chief copy: {exc}") from exc

    @handle("chief")
    def chief_reload(self, caller: Caller, tools_version: str = "") -> dict[str, Any]:
        from . import chief_guidance

        guidance = chief_guidance.build(self.project, self._settings(), hosted=caller.hosted)
        result = {
            "notice": "These chief instructions supersede the chief prompt and sm server instructions "
                      "you started with, and any earlier reload, wherever they conflict.",
            "prompt": guidance.prompt,
            "instructions": guidance.instructions,
            "guidance_version": guidance.version,
        }
        if notice := guidance.restart_notice(self.instance_dir.name, tools_version):
            result["tools_require_restart"] = notice
        return result

    @handle("chief", "shaper", "sync")
    def arc_get(self, caller: Caller, brief: bool = False) -> dict:
        with self.store.transaction() as conn:
            plan, seq = arcs.read(conn)
            result = {"arc": None, "seq": seq}
            if plan:
                result["arc"] = arcs.summary(conn, plan) if brief else {**plan, **arcs.goal_view(conn, plan, full=True)}
                result["hands_on"] = arcs.pacing(conn, self._settings().policy["max_hands_on"])
            if not brief:
                if visions := release_visions.choices(conn):
                    result["release_visions"] = visions
                result["saved"] = arcs.inventory(self.store) if plan else []
                result["shelved"] = arcs.shelved(self.store)
            return result

    @handle("chief", "sync", writes=True)
    def hands_on_work(self, caller: Caller, title: str | None = None, finish_seq: int | None = None) -> dict:
        with self.store.transaction() as conn:
            plan, _ = arcs.read(conn)
            _require(plan is not None, "No active arc")
            if finish_seq is None:
                _nonempty(title, "title")
                kind, fields = "hands_on_started", {"title": title}
            else:
                _require(title is None and type(finish_seq) is int and 0 < finish_seq < 2**63
                         and conn.execute("SELECT 1 FROM hands_on_sessions WHERE seq=?", (finish_seq,)).fetchone(),
                         "Supply just the start_seq of an active session as finish_seq. Check arc_get.")
                kind, fields = "hands_on_finished", {"start_seq": finish_seq}
            ev = self.store.append(kind, actor=caller.actor, subject=plan["id"], payload=fields)
            return {"seq": ev.seq, "hands_on": arcs.pacing(conn, self._settings().policy["max_hands_on"])}

    @handle("chief", "sync", writes=True)
    def arc_write(self, caller: Caller, action: str, seq: int = 0, plan: dict | None = None,
                  moves: dict[str, str | None] | None = None) -> dict:
        with self.store.transaction():
            return arcs.write(self.store, caller.actor, action, seq, plan, moves, self._settings().policy["max_hands_on"])

    @handle("chief", "sync", writes=True)
    def arc_progress(self, caller: Caller, seq: int, progress: str, unknowns: str) -> dict:
        for note in (progress, unknowns):
            _require(isinstance(note, str) and len(note) <= 400, "Keep progress and unknowns to 400 characters each")
        with self.store.transaction() as conn:
            plan = arcs.check_version(conn, seq)
            ev = self.store.append("arc_progressed", actor=caller.actor, subject=plan["id"],
                                   payload={"progress": progress, "unknowns": unknowns})
            return {"id": plan["id"], "seq": ev.seq}

    @handle("chief", "sync", writes=True)
    def item_append(self, caller: Caller, id: str, text: str) -> dict:
        _nonempty(text, "text")
        with self.store.transaction():
            item = self._item(id)
            _require(item["state"] == "saved", "Only a saved idea can be extended")
            ev = self.store.append("item_appended", actor=caller.actor, subject=id, payload={"text": text})
            return {"id": id, "seq": ev.seq, "place": item["place"], "state": "saved"}

    @handle("chief", "sync", writes=True)
    def item_move(self, caller: Caller, id: str, place: str) -> dict:
        with self.store.transaction() as conn:
            item = self._item(id)
            _require(item["state"] in ("open", "saved"), "Only open and saved ideas can move")
            plan, _ = arcs.read(conn)
            _require(plan is not None, "No active arc")
            _nonempty(place, "place")
            if place == "start":
                dest = {**arcs.placement(plan, item["place"]), "start": True}
                if item["state"] == "saved":
                    dest["saved"] = True
            else:
                dest = arcs.placement(plan, place)
                if item["hands_on"] or "attached" in item["labels"]:
                    dest = arcs.pace(conn, dest, True, self._settings().policy["max_hands_on"])
            ev = self.store.append("item_moved", actor=caller.actor, subject=id, payload=dest)
            return {"id": id, "seq": ev.seq, "place": dest["place"], "state": self._item(id)["state"]}

    @handle("chief", "sync", "shaper", writes=True)
    def item_attention(self, caller: Caller, id: str, hands_on: bool) -> dict:
        with self.store.transaction() as conn:
            plan, _ = arcs.read(conn)
            _require(plan is not None, "No active arc")
            item = self._item(id)
            _require(item["state"] == "open" or (caller.role != "shaper" and item["state"] == "saved"),
                     "Classify open intake. Only the Chief can correct saved ideas.")
            _require(type(hands_on) is bool and (hands_on or "attached" not in item["labels"]),
                     "Use a boolean. Remove the attached label before marking hands-off.")
            dest = arcs.placement(plan, item["place"] if item["arc_id"] == plan["id"] else None)
            if item["start_now"]:
                dest.update(start=True, saved=bool(item["save_on_return"]), hands_on=hands_on)
            else:
                dest = arcs.pace(conn, dest, hands_on, self._settings().policy["max_hands_on"])
            ev = self.store.append("item_moved", actor=caller.actor, subject=id, payload=dest)
            return {"id": id, "seq": ev.seq, "place": dest["place"], "state": self._item(id)["state"]}

    @handle("chief", "sync", writes=True)
    def intake_add(self, caller: Caller, text: str, refs: list[str] | None = None,
                   labels: list[str] | None = None, place: str | None = None,
                   hands_on: bool | None = None) -> dict[str, Any]:
        with self.store.transaction():
            return self._add_item(caller, text, refs, labels, place=place, hands_on=hands_on)

    def _add_item(self, caller: Caller, text: str, refs: list[str] | None, labels: list[str] | None,
                  handin_id: str | None = None, place: str | None = None,
                  hands_on: bool | None = None) -> dict[str, Any]:
        _nonempty(text, "text")
        refs = refs or []
        _require(isinstance(refs, list) and all(isinstance(r, str) for r in refs), "refs must be a list of strings")
        item_id = new_id("itm")
        dest = arcs.capture(self.store.conn, place)
        normalized = _labels(labels)
        if dest:
            _require(hands_on is None or type(hands_on) is bool, "hands_on must be a boolean")
            if "attached" in normalized:
                hands_on = True
            if hands_on is not None:
                dest = arcs.pace(self.store.conn, dest, hands_on, self._settings().policy["max_hands_on"])
        payload = {"text": text, "refs": refs, **dest}
        if handin_id is not None:
            payload["handin_id"] = handin_id
        if normalized:
            payload["labels"] = sorted(normalized)
        ev = self.store.append("item_added", actor=caller.actor, subject=item_id, payload=payload)
        return {"id": item_id, "seq": ev.seq, **dest}

    @handle("chief")
    def project_list(self, caller: Caller) -> list[str]:
        from .project_messages import projects

        return projects(self.instance_dir)

    @handle("chief", writes=True)
    def project_send(self, caller: Caller, request_id: str, recipient: str | None = None,
                     reply_to: str | None = None, summary: str | None = None, body: str | None = None,
                     attachments: list[str] | None = None, question: bool = False) -> dict:
        from .project_messages import send

        return send(self, caller, request_id, recipient, reply_to, summary, body, attachments, question)

    @handle("chief")
    def project_history(self, caller: Caller, id: str | None = None) -> list[dict]:
        from .project_messages import history

        return history(self, id)

    @handle("implementer")
    def pending_handin_list(self, caller: Caller) -> list[dict[str, Any]]:
        return _rows(self.store.query(
            f"SELECT id, summary, source_packet FROM {handins.PENDING_AGENT_BRIEFS} ORDER BY created_seq"))

    @handle("implementer")
    def pending_handin_get(self, caller: Caller, id: str) -> dict[str, Any]:
        row = _row(self.store.query_one(
            f"SELECT id, summary, body, source_packet FROM {handins.PENDING_AGENT_BRIEFS} WHERE id=?", (id,)))
        if row is None:
            raise HandleError(f"no pending agent hand-in {id!r}")
        return row

    @handle("implementer", writes=True)
    def handin_submit(self, caller: Caller, summary: str, body: str) -> dict[str, str]:
        """The grant check holds BEGIN IMMEDIATE through retry, limit and append."""
        grant = caller.implementer
        assert grant is not None
        payload = _handin_payload(summary, "Codex hand-off", _nonempty(body, "body").encode(), [], [])
        receipts = self.store.query(handins.PACKET_RECEIPTS, (grant.packet_id,))
        for row in receipts:
            if (row["summary"], row["body"]) == (summary, body):
                return {"id": row["id"]}
        _require(len(receipts) < 3, "This packet has reached its limit of three hand-ins across all runs.")
        payload.update(packet_id=grant.packet_id, run_id=grant.run_id)
        receipt = new_id("hin")
        self.store.append("handin_received", actor=caller.actor, subject=receipt, payload=payload)
        return {"id": receipt}

    @handle("chief", "research")
    def handin_get(self, caller: Caller, id: str) -> dict[str, Any]:
        return self._handin(id)

    def _handin(self, id: str) -> dict[str, Any]:
        row = _row(self.store.query_one(
            f"SELECT * FROM {handins.WITH_SOURCE} WHERE id = ?", (id,)))
        if row is None:
            raise HandleError(f"no hand-in {id!r}")
        row.pop("cleanup_seq")
        row.pop("received_at")
        return self._with_files(row)

    def _with_files(self, row: dict[str, Any]) -> dict[str, Any]:
        row["pinned"] = bool(row["pinned"])
        row["attachments"] = handin_files.describe(self.instance_dir, row["id"], json.loads(row["attachments"] or "[]"))
        return row

    @handle("chief", "research")
    def reference_list(self, caller: Caller) -> list[dict[str, Any]]:
        rows = _rows(self.store.query(f"""
            SELECT id, summary, source, source_packet, project_message, note, pinned, referenced_by, attachment_cleanup_at, attachments
            FROM {handins.WITH_SOURCE} WHERE state = 'reference' ORDER BY created_seq
        """))
        return [self._with_files(row) for row in rows]

    def _pending_handin(self, caller: Caller, id: str) -> dict[str, Any]:
        row = self.handin_get(caller, id)
        if row["state"] != "pending":
            raise HandinReviewed(id, row["state"])
        return row

    @handle("chief", writes=True)
    def handin_accept(self, caller: Caller, id: str, text: str | None = None,
                      place: str | None = None, hands_on: bool | None = None) -> dict[str, Any]:
        with self.store.transaction():
            row = self._pending_handin(caller, id)
            return self._add_item(caller, row["summary"] if text is None else text,
                                  row["refs"], row["labels"], handin_id=id, place=place, hands_on=hands_on)

    @handle("chief", writes=True)
    def handin_dismiss(self, caller: Caller, id: str, reason: str) -> dict[str, Any]:
        if caller.actor != "human:app" or reason != "":
            _nonempty(reason, "reason")
        return self._review_handin(caller, id, "dismissed", {"reason": reason})

    @handle("chief", writes=True)
    def handin_reference(self, caller: Caller, id: str, note: str | None = None) -> dict[str, Any]:
        fields = {} if note is None else {"note": _nonempty(note, "note")}
        return self._review_handin(caller, id, "reference", fields)

    def _review_handin(self, caller: Caller, id: str, state: str, fields: dict) -> dict[str, Any]:
        with self.store.transaction():
            row = self._pending_handin(caller, id)
            now = self.clock()
            if deadline := handin_files.cleanup_deadline(now, state, row["pinned"], row):
                fields["attachment_cleanup_at"] = deadline
            kind = "handin_referenced" if state == "reference" else "handin_dismissed"
            ev = self.store.append(kind, actor=caller.actor, subject=id, ts=utc_iso(now), payload=fields)
        return {"id": id, "seq": ev.seq, "state": state, **fields}

    @handle("chief", writes=True)
    def handin_pin(self, caller: Caller, id: str, pinned: bool) -> dict[str, Any]:
        _require(type(pinned) is bool, "pinned must be a boolean")
        with self.store.transaction():
            row = self._handin(id)
            if row["pinned"] == pinned:
                return {"id": id, "pinned": pinned, "attachment_cleanup_at": row["attachment_cleanup_at"]}
            now = self.clock()
            deadline = handin_files.cleanup_deadline(now, row["state"], pinned, row)
            fields = {"pinned": pinned, "attachment_cleanup_at": deadline}
            ev = self.store.append("handin_pin_changed", actor=caller.actor, subject=id, ts=utc_iso(now),
                                   payload=fields)
        return {"id": id, "seq": ev.seq, **fields}

    @handle("chief", "sync", writes=True)
    def item_label(self, caller: Caller, id: str, add: list[str] | None = None,
                   remove: list[str] | None = None) -> dict[str, Any]:
        add_labels, remove_labels = _labels(add), _labels(remove)
        _require(bool(add_labels or remove_labels), "supply labels to add or remove")
        _require(add_labels.isdisjoint(remove_labels), "a label cannot be both added and removed")
        with self.store.transaction():
            current = self._item(id)["labels"]
            added = sorted(add_labels.difference(current))
            removed = sorted(remove_labels.intersection(current))
            if not added and not removed:
                return {"id": id, "labels": current, "seq": None}
            ev = self.store.append("item_labels_changed", actor=caller.actor, subject=id,
                                   payload={"added": added, "removed": removed})
            return {"id": id, "labels": self._item(id)["labels"], "seq": ev.seq}

    @handle("chief", "sync")
    def candidate_list(self, caller: Caller, include_closed: bool = False, id: str | None = None) -> list[dict]:
        if id is None:
            where = "" if include_closed else " WHERE state = 'open'"
            return _rows(self.store.query("SELECT * FROM context_candidates" + where + " ORDER BY created_seq"))
        with self.store.transaction():
            candidate = _row(self.store.query_one("SELECT * FROM context_candidates WHERE id = ?", (id,)))
            if candidate is None:
                raise HandleError(f"no candidate {id!r}")
            candidate["history"] = [Event.from_row(row).as_dict() for row in self.store.query("""
                SELECT * FROM events WHERE ledger = 'candidate' AND
                    (subject = ? OR (kind = 'candidate_merged' AND json_extract(payload, '$.duplicate_id') = ?))
                ORDER BY seq
            """, (id, id))]
            return [candidate]

    def _open_candidate(self, id: str) -> sqlite3.Row:
        row = self.store.query_one("SELECT target, state FROM context_candidates WHERE id = ?", (id,))
        if row is None:
            raise HandleError(f"no candidate {id!r}")
        _require(row["state"] == "open", f"candidate {id} is already {row['state']}")
        return row

    @handle("chief", "sync", writes=True)
    def candidate_add(self, caller: Caller, target: str, change: str, reason: str, prompted_by: str,
                      refs: list[str] | None = None) -> dict:
        _require(target in ("project", "direction"), "target must be project or direction")
        payload = {"target": target, "change": _nonempty(change, "change"),
                   "evidence": _candidate_evidence(reason, prompted_by, refs)}
        ev = self.store.append("candidate_added", actor=caller.actor, subject=new_id("cand"), payload=payload)
        return {"id": ev.subject, "seq": ev.seq}

    @handle("chief", "sync", writes=True)
    def candidate_edit(self, caller: Caller, id: str, change: str | None = None, target: str | None = None,
                       reason: str | None = None, prompted_by: str | None = None,
                       refs: list[str] | None = None) -> dict:
        payload = {}
        if change is not None:
            payload["change"] = _nonempty(change, "change")
        if target is not None:
            _require(target in ("project", "direction"), "target must be project or direction")
            payload["target"] = target
        if reason is not None or prompted_by is not None or refs is not None:
            payload["evidence"] = _candidate_evidence(reason, prompted_by, refs)
        _require(bool(payload), "supply new wording, target or evidence")
        with self.store.transaction():
            self._open_candidate(id)
            ev = self.store.append("candidate_edited", actor=caller.actor, subject=id, payload=payload)
            return {"id": id, "seq": ev.seq}

    @handle("chief", "sync", writes=True)
    def candidate_review(self, caller: Caller, id: str, outcome: str, note: str | None = None) -> dict:
        _require(outcome in ("kept", "adopted", "dropped"), "outcome must be kept, adopted or dropped")
        if outcome != "kept" or note is not None:
            _nonempty(note, "note")
        with self.store.transaction():
            self._open_candidate(id)
            ev = self.store.append("candidate_reviewed", actor=caller.actor, subject=id,
                                   payload={"outcome": outcome, "note": note})
            return {"id": id, "seq": ev.seq, "state": "open" if outcome == "kept" else outcome}

    @handle("chief", "sync", writes=True)
    def candidate_merge(self, caller: Caller, id: str, duplicate_id: str) -> dict:
        _require(id != duplicate_id, "choose two different candidates")
        with self.store.transaction():
            survivor = self._open_candidate(id)
            duplicate = self._open_candidate(duplicate_id)
            _require(survivor["target"] == duplicate["target"], "candidates must have the same target")
            ev = self.store.append("candidate_merged", actor=caller.actor, subject=id,
                                   payload={"duplicate_id": duplicate_id})
            return {"id": id, "seq": ev.seq, "merged": duplicate_id}

    @handle("chief", writes=True)
    def sync_set_interval(self, caller: Caller, days: int) -> dict[str, int]:
        from . import config

        try:
            config.validate_sync_interval(days)
        except ValueError as exc:
            raise HandleError(str(exc)) from exc
        try:
            with config.edit_config(self.instance_dir / "config.toml") as doc:
                doc.setdefault("policy", {})["sync_interval_days"] = days
        except (OSError, TypeError, ValueError) as exc:
            raise HandleError("Could not update the instance sync interval") from exc
        return {"interval_days": days}

    @handle("chief", "sync", writes=True)
    def sync_schedule(self, caller: Caller, at: str | None = None, outcome: str | None = None,
                      gist: str | None = None) -> dict[str, Any]:
        from . import config

        _require((at is not None) != (outcome is not None), "supply either at or outcome")
        _require(caller.role != "sync" or outcome != "skipped", "only the chief can skip a sync")
        if gist is not None:
            _require(outcome == "held", "a gist belongs only to a held sync")
            _nonempty(gist, "gist")
            _require(len(gist.encode()) <= 8192, "gist exceeds 8 KiB")
        with self.store.transaction():
            now = self.clock().astimezone(UTC)
            if at is not None:
                next_at = _utc_timestamp(at, "at")
                current = sync_status(self.store, now)
                if next_at == current["next_at"]:
                    return current
                kind = "sync_scheduled"
            else:
                _require(outcome in ("held", "skipped"), "outcome must be held or skipped")
                path = self.instance_dir / "config.toml"
                try:
                    policy = config.load(path).policy if path.is_file() else self.policy
                except (OSError, TypeError, ValueError, SystemExit) as exc:
                    raise HandleError("Could not read the instance sync interval") from exc
                try:
                    next_at = utc_iso(now + timedelta(days=policy["sync_interval_days"]))
                except OverflowError as exc:
                    raise HandleError("policy.sync_interval_days is too large") from exc
                kind = f"sync_{outcome}"
            # Preserve an elapsed appointment even if Justin acts between minute checks.
            observe_due_sync(self.store, now)
            event = self.store.append(kind, actor=caller.actor, subject="chief_sync", ts=utc_iso(now),
                                      payload={"next_at": next_at, **({"gist": gist} if gist is not None else {})})
            result = sync_status(self.store, now)
            if gist is not None:
                result["seq"] = event.seq
            return result

    def _status_holds(self, caller: Caller, now: str, peek: bool, compact: bool,
                      since: int) -> tuple[list, list | None]:
        """Current holds and unacknowledged releases share the status transaction."""
        due_holds = None
        pending = []
        if caller.role == "chief":
            pending = holds.observe(self.store, now, peek=peek)
            due_holds = [{"id": row["id"], "text": row["text"], "seq": row["seq"], **json.loads(row["payload"])}
                         for row in self.store.query("""
                SELECT i.id, i.text, e.seq, e.payload
                FROM events e JOIN items i ON i.id = e.subject
                WHERE e.kind = 'item_revisit_due' AND e.seq > ? ORDER BY e.seq
            """, (since,))]
            if peek:
                due_holds.extend(pending)
            for notice in due_holds:
                seq = notice.pop("seq", None) or notice["hold_seq"]
                notice.pop("hold_seq", None)
                if not compact:
                    continue
                _preview(notice, "text", "reason")
                for work in notice.get("release", {}).get("prerequisites", []):
                    for link in [work, *work.get("folded_into", []), *work.get("packets", [])]:
                        _preview(link, "text", "title")
                        if "truncated" in link:
                            notice["notice_seq"] = seq
                if "truncated" in notice:
                    notice["notice_seq"] = seq
        if compact:
            # A peek can see a release before its event exists. Keep it visible alongside
            # recorded releases and legacy undated holds, without expanding each wait graph.
            if caller.role in ("research", "sync"):
                pending = list(holds.pending(self.store, now))
            pending_ids = {item["id"] for item in pending}
            held_items = [
                {"id": i["id"], "labels": i["labels"], "due": True}
                for i in _rows(self.store.query("SELECT id, labels, revisit_at, revisit_due_seq FROM items"
                                                " WHERE state = 'held' ORDER BY created_seq"))
                if i["revisit_due_seq"] or i["revisit_at"] is None or i["id"] in pending_ids
            ]
        else:
            held_items = [
                {"id": i["id"], "text": i["text"], "reason": i["note"], "labels": i["labels"],
                 "revisit_at": i["revisit_at"], **holds.details(self.store, i, now)}
                for i in _rows(self.store.query("SELECT * FROM items WHERE state = 'held' ORDER BY created_seq"))
            ]
        return held_items, due_holds

    def _notice(self, caller: Caller, seq: int) -> dict:
        """Look up immutable prose that can disappear from the current item or packet."""
        _require(type(seq) is int and 0 < seq < 2**63, "expected a notice sequence")
        events = self.store.events(after=seq - 1, through=seq)
        if events:
            event, = events
            if event.kind in ("packet_merged", "completion_recorded"):
                return _completion_notice(event)
            if caller.role == "chief":
                if event.kind == "sync_held" and "gist" in event.payload:
                    return {"seq": seq, "held_at": event.ts, "actor": event.actor, **event.payload}
                if event.kind in ("item_held", "item_revisit_due"):
                    item = self._item(event.subject)
                    return {"id": item["id"], "text": item["text"], **event.payload}
                if event.actor == "human:app" and event.kind == "item_added" and "handin_id" in event.payload:
                    return {"handin_id": event.payload["handin_id"], "note": event.payload["text"]}
                if event.actor == "human:app" and event.kind == "handin_dismissed":
                    return {"handin_id": event.subject, "note": event.payload["reason"]}
                if event.actor == "human:app" and event.kind in APP_ACTION_BY_EVENT:
                    return {"packet_id": event.subject, "note": event.payload.get("note")}
        raise HandleError("no matching status notice")

    @handle("chief", "shaper", "research")
    def status(self, caller: Caller, guidance_version: str | None = None,
               tools_version: str | None = None, peek: bool = False, full: bool = False,
               notice_seq: int | None = None, since_seq: int | None = None) -> dict[str, Any]:
        settings = self._settings()
        if notice_seq is not None:
            _require(since_seq is None, "use notice_seq alone, without since_seq")
            result = self._notice(caller, notice_seq)
        else:
            result = self._digest(caller, settings, peek, full, since_seq)
            if upgrade_pending.is_pending(self.instance_dir):
                result["upgrade_pending"] = True
        if caller.role == "chief" and guidance_version is not None:
            from . import chief_guidance

            guidance = chief_guidance.build(self.project, settings, hosted=caller.hosted)
            if notice := guidance.restart_notice(self.instance_dir.name, tools_version or ""):
                result["chief_guidance_stale"] = notice
            elif guidance_version != guidance.version:
                result["chief_guidance_stale"] = "Call chief_reload now and use the returned guidance version."
        return result

    def _digest(self, caller: Caller, settings: Config, peek: bool, full: bool,
                since_seq: int | None) -> dict[str, Any]:
        compact = not full and caller.role != "shaper"
        summary = partial(self._compact_packet if compact else self._summary, cfg=settings)
        cursor_role = "shaper:status" if caller.role == "shaper" else "chief:status"
        service_status = None

        def start(marker: str) -> int:
            return since_seq if since_seq is not None else self.store.get_cursor(marker)

        acknowledge = since_seq is None and not peek and caller.role not in ("research", "sync")
        with self.store.transaction():
            if since_seq is not None:
                _require(caller.role == "chief", "since_seq is only available to the chief")
                _require(type(since_seq) is int and since_seq >= 0, "since_seq must be a nonnegative integer")
                newest = self.store.max_seq()
                _require(since_seq <= newest, f"since_seq {since_seq} is past the newest event ({newest})")
            last_look = start(cursor_role)
            now = self.clock()
            plan, _ = arcs.read(self.store.conn) if caller.role != "research" else (None, 0)
            arc = arcs.summary(self.store.conn, plan) if plan else None
            attention = arcs.pacing(self.store.conn, settings.policy["max_hands_on"]) if plan else None
            sync = sync_status(self.store, now) if caller.role in ("chief", "sync") else None
            candidates = candidate_status(self.store) if caller.role == "chief" else None
            held_items, due_holds = self._status_holds(caller, utc_iso(now), peek, compact,
                                                        start("chief:revisits"))
            if caller.role == "chief":
                from . import project_messages
                from .research_threads import list_threads

                collections = handins.collection_status(self.store.conn, settings)
                failures = merge_checks.active(self.store.conn)
                threads = list_threads(self.store, settings.name, since=start("chief:research"), peek=peek)
            through = self.store.max_seq()
            # If both events arrived since this reader's checkpoint, deliver
            # just the summary. A reader that saw pending still gets the text.
            merges = [Event.from_row(row) for row in self.store.query("""
                SELECT e.* FROM merge_records r JOIN events e ON e.seq=coalesce(r.completion_seq,r.seq)
                WHERE r.seq>? OR r.completion_seq>? ORDER BY r.seq""", (last_look, last_look))]
            inbox = pending_handins(self.store, last_look, now) if caller.role != "shaper" else None
            sources = reference_sources(self.store) if inbox is not None else None
            app_actions = None
            questions = None
            feedback = None
            if caller.role == "chief":
                if settings.service_runbook:
                    from .service import history

                    service_status = history(self.store)
                app_actions = unseen_app_actions(self.store, compact=compact, since=start("chief:app_actions"))
                feedback = _rows(self.store.query(
                    FEEDBACK_HISTORY + " AND f.seq>? AND json_type(f.payload,'$.outcome') IS NOT NULL ORDER BY f.seq",
                    (start("chief:pr_feedback"),)))
                questions = research_status(self.store, start("chief:research"),
                                            all_answers=peek and since_seq is None)
                exchanges = project_messages.question_status(self.store, start("chief:research"),
                                                             all_answers=peek and since_seq is None)
                if acknowledge:
                    self.store.set_cursor("chief:app_actions", through)
                    self.store.set_cursor("chief:pr_feedback", through)
                    self.store.set_cursor("chief:research", through)
                    self.store.set_cursor("chief:revisits", through)
            if acknowledge:
                self.store.set_cursor(cursor_role, through)
        completions = [
            {"seq": e.seq, "pr_url": e.payload.get("pr_url"), **_completion_notice(e)} for e in merges
        ]

        def count(state: str) -> int:
            return int(self.store.query_one("SELECT COUNT(*) FROM items WHERE state = ?", (state,))[0])  # type: ignore[index]

        blocked = _rows(self.store.query(f"SELECT p.*, {replies.stage_sql()} AS reply_stage FROM packets p"
                                         " WHERE p.state = 'blocked' ORDER BY p.created_seq"))

        def stopped_summary(p: dict) -> dict:
            entry = summary(p)
            if not compact:
                entry.update(question=p["question"], reply_deferred=p["reply_deferred"])
            if issue := replies.ISSUES.get(p["reply_stage"]):
                entry["reply_issue"] = issue
            return entry

        discussions = self._packets(("discuss",))
        dependencies = _rows(self.store.query(
            f"SELECT id, handle, title, state, builds_on, waiting_on, parent_state, dependency_issue FROM {PACKETS_WITH_PARENT}"
            " WHERE waiting_on IS NOT NULL ORDER BY created_seq"
        ))
        in_flight = _rows(ordered_packets(
            self.store.query, "p.*", f"state IN ({_placeholders(IN_FLIGHT_STATES)})", IN_FLIGHT_STATES
        ))

        def flight_summary(p: dict) -> dict:
            entry = summary(p)
            if p["waiting_on"]:
                entry["waiting_on"] = p["waiting_on"]
            if p["urgent"] and can_prioritize(p):
                entry["can_clear_urgent"] = True
            return entry

        result = {
            "waiting_on_parent": dependencies,
            "pr_stacks": pr_stacks(self._packets(("pr_open", "merge_blocked"))),
            "awaiting_decision": [
                summary(p) for p in self._packets(("proposed",)) if not p["go_on_clear"]
            ],
            "deferred": [summary(p) for p in self._packets(("deferred",))],
            "shelved": [summary(p) for p in self._packets(("shelved",))],
            "fast_lane_in_review": [
                summary(p) for p in self._packets(("proposed",)) if p["go_on_clear"]
            ],
            "check_ins": [stopped_summary(p) for p in blocked if p["stop_reason"] == "check_in"],
            "ready_for_you": [summary(p) if compact else {**summary(p), "plan": p["question"]} for p in blocked
                              if p["stop_reason"] == "plan_ready"],
            "with_shaper": [summary(p) for p in discussions if p["discussion_owner"] == "shaper"],
            "in_discussion": [summary(p) for p in discussions if p["discussion_owner"] == "human"],
            "open_tensions": [{k: t[k] for k in ("id", "title", "item_ids", "packet_id")} for t in self._open_tensions()],
            "held_items": held_items,
            "in_flight": [flight_summary(p) for p in in_flight],
            "merge_blocked": [summary(p) for p in self._packets(("merge_blocked",))],
            "failed": [summary(p) for p in self._packets(("failed",))],
            "blocked": [
                stopped_summary(p) for p in blocked
                if p["stop_reason"] not in ("plan_ready", "check_in", "handback") and p["reply_stage"] not in replies.LABELS
            ],
            "awaiting_resume": [
                {**summary(p), "reply_label": replies.LABELS[p["reply_stage"]]}
                for p in blocked if p["reply_stage"] in replies.LABELS
            ] + [{**summary(p), "reply_label": p["question"]} for p in blocked if p["stop_reason"] == "handback"],
            "completions_since_last_look": completions,
            "active_lessons": self.lesson_list(caller),
            "lesson_proposals": lessons.proposals(self.store, settings.policy["lesson_issue_repo"], self.project),
            "recent_steers": _rows(self.store.query(RECENT_STEERS)),
            "items": {"open": count("open"), "held": count("held"), "in_packet": count("in_packet")},
            "wiki_gaps": self._gap_stats(),
            "runs": self._run_stats(),
            "through_seq": through,
        }
        if caller.role == "chief":
            if collections:
                result["collections"] = collections
            result["merge_check_failures"] = failures
            if compact:
                for failure in failures:
                    _preview(failure, "title")
        if compact:
            for entry in completions:
                if "truncated" in _preview(entry, "summary"):
                    entry["notice_seq"] = entry["seq"]
            for entry in result["open_tensions"] + dependencies:
                _preview(entry, "title")
            for entry in result["active_lessons"]:
                _preview(entry, "what_happened", "why_premature")
            for entry in result["lesson_proposals"]:
                _preview(entry, "rationale", "error")
            for entry in result["recent_steers"]:
                _preview(entry, "message", "reason")
            for entry in feedback or []:
                _preview(entry, "message", "reply", "reason", "result")
            for group in (questions or {}).values():
                for entry in group:
                    _preview(entry, "question", "reason")
            if questions is not None:
                for entry in exchanges:
                    _preview(entry, "summary", "question", "answer")
            for entry in (inbox or []) + (sources or []):
                _preview(entry, "summary", "source")
        if plan:
            result["arc"] = arc
            result["hands_on"] = attention
            result["items"]["saved"] = count("saved")
        if sync is not None:
            result["sync"] = sync
        if candidates is not None:
            result["context_candidates"] = candidates
        if inbox is not None:
            result["handin_inbox"] = inbox
            result["reference_sources"] = sources
        if app_actions is not None:
            result["app_actions_since_last_look"] = app_actions
        if feedback is not None:
            result["pr_feedback_since_last_look"] = feedback
        if due_holds is not None:
            result["holds_due_since_last_look"] = due_holds
        if questions is not None:
            result["research"] = questions
            result["research_threads"] = threads
            result["project_questions"] = exchanges
        if service_status is not None:
            result["service"] = service_status
        if caller.role == "chief" and (context := project_context.status(self.store, settings.project or self.project)):
            result["project_context"] = context
        return result

    def _current_packet(self, p: dict) -> dict:
        state = p["state"]
        entry = {key: p[key] for key in CURRENT_PACKET_FIELDS}
        for key in ("settings_wait", "guide_warning"):
            if p.get(key):
                entry[key] = p[key]
        entry.update(self._review(p))
        if p["landing"]:
            entry["landing"] = p["landing"]
        if p["check_fix"]:
            entry["check_fix"] = p["check_fix"]
        if state == "shelved":
            entry.update({k: p[k] for k in (*SHELF_FIELDS, "question", "stop_reason")})
        if state in ("running", "blocked", "failed", "pr_open", "merge_blocked", "shelved") and p["worktree"]:
            entry["worktree"] = p["worktree"]
        if state in ("pr_open", "merge_blocked"):
            entry["pr_conflicting"] = p["pr_conflicting"]
        if state in ("failed", "merge_blocked"):
            entry["failure"] = p["failure"]
        # The projected PR state reflects discovery, even after harvest records closure.
        if state in ("failed", "dismissed") and (p["failure"] or "").startswith("all PRs closed without merging"):
            entry["pr_state"] = "CLOSED"
        if state == "blocked":
            entry.update(question=p["question"], stop_reason=p["stop_reason"], blocked_seq=p["blocked_seq"],
                         reply_queued=p["reply_stage"] in replies.LABELS)
            if label := replies.LABELS.get(p["reply_stage"]):
                entry["reply_label"] = label
            if issue := replies.issue(p):
                entry["reply_issue"] = issue
        if state == "merged":
            # The completion outlives pending wiki deltas and later PR feedback.
            entry["pr_state"] = "MERGED"
            row = self.store.query_one(
                "SELECT e.payload FROM merge_records r LEFT JOIN events e ON e.seq=r.completion_seq"
                " WHERE r.packet_id=? ORDER BY r.seq DESC LIMIT 1",
                (p["id"],))
            if row and row[0] is None:
                entry["completion_pending"] = True
            else:
                record = json.loads(row[0]).get("completion") if row else None
                fields = ("summary", "changes", "decisions", "hand_checks", "follow_ups", "attention_reason", "concerns")
                entry["completion"] = {k: v for k, v in record.items() if k in fields} if isinstance(record, dict) else {}
        entry["more"] = ("Use packet_get(id, full=true) for unshortened text, brief, rationale, source items, "
                         "notes, amendments, guidance, steers and PR feedback.")
        return _preview(entry, "title", "question", "failure", "reply_issue", "shelve_reason")

    @handle(*ALL_ROLES)
    def packet_get(self, caller: Caller, id: str, full: bool = False, view: str = "full") -> dict[str, Any]:
        _require(view in ("full", "current"), "view must be full or current")
        p = self._packet(id, current=view == "current")
        if caller.role == "implementer":
            keys = ("id", "handle", "title", "state", "pr_url")
            if view == "full":
                keys += ("body_md", "item_ids")
            return {k: p[k] for k in keys}
        p.update(self._pending_settings(p))
        if view == "current":
            return self._current_packet(p)
        p.update(self._review(p))
        p["amendments"] = packet_amendments(self.store, p["id"])
        p["pr_feedback"] = _rows(self.store.query(FEEDBACK_HISTORY + " AND f.subject=? ORDER BY f.seq", (p["id"],)))
        p["steers"] = packet_steers(self.store, p["id"])
        p["guidance"] = _rows(self.store.query(PACKET_GUIDANCE, (p["id"],)))
        p["items"] = [
            {**{k: i[k] for k in ("id", "text", "state", "refs", "labels", "packet_id", "split_completed_seq")},
             **_place(i), **({"additions": i["additions"]} if i["additions"] else {})}
            for i in _rows(
                self.store.query(
                    f"SELECT * FROM items WHERE id IN ({_placeholders(p['item_ids'])})", p["item_ids"]
                )
            )
        ]
        self._add_packet_links(p["items"], [p])
        if not full and caller.role in ("chief", "research", "sync"):
            p["items"] = [_item_preview(item) for item in p["items"]]
        return p

    def _page(self, table: str, where: str, params: list, after: int, limit: int) -> tuple[list[dict], dict]:
        _require(type(after) is int and 0 <= after < 2**63, "after must be a nonnegative sequence")
        _require(type(limit) is int and 1 <= limit <= MAX_ROWS, f"limit must be from 1 to {MAX_ROWS}")
        # One creation event per record. Count all matches, including earlier pages.
        sql = f"FROM {table} WHERE {where}"
        total = self.store.query_one(f"SELECT count(*) {sql}", params)[0]
        rows = _rows(self.store.query(f"SELECT * {sql} AND created_seq > ? ORDER BY created_seq LIMIT ?",
                                      [*params, after, limit + 1]))
        more = len(rows) > limit
        rows = rows[:limit]
        return rows, {"total": total, "next_after": rows[-1]["created_seq"] if more else None}

    @handle("chief", "shaper", "compactor", "research", "implementer")
    def packet_list(self, caller: Caller, state: str | None = None, after: int = 0, limit: int = DEFAULT_ROWS,
                    full: bool = False) -> dict[str, Any]:
        where, params = (OPEN_PACKET, []) if state is None else ("state = ?", [state])
        with self.store.transaction():
            rows, page = self._page("packets", where, params, after, limit)
            if state is None:
                counts = dict(self.store.query(
                    f"SELECT state, count(*) FROM packets WHERE NOT ({OPEN_PACKET}) GROUP BY state"
                ))
                page["finished_counts"] = {key: counts.get(key, 0) for key in FINISHED_PACKET_STATES}
        if caller.paged:
            page["_positions"] = [r["created_seq"] for r in rows]
        if caller.role == "implementer":
            return {**page, "packets": [{k: p[k] for k in ("id", "handle", "title", "state", "pr_url")} for p in rows]}
        summary = self._summary if full else self._compact_packet
        settings = self._settings()
        return {**page, "packets": [summary(p, settings) for p in rows]}

    @handle("chief", writes=True)
    def packet_decide(
        self, caller: Caller, id: str, decision: str, note: str | None = None, execution: str | None = None,
        implementer: dict[str, str] | None = None, *, seen_through: int | None = None,
    ) -> dict[str, Any]:
        decision = decision.replace("-", "_").lower() if isinstance(decision, str) else decision
        _require(decision in DECISIONS, f"decision must be one of {sorted(DECISIONS)}")
        _require(execution is None or execution in EXECUTIONS, f"execution must be one of {EXECUTIONS}")
        payload: dict[str, Any] = {"note": note}
        if execution and decision == "go":
            payload["execution"] = execution
        if implementer is not None:
            _require(decision == "go", "only go accepts an implementer override")
            payload["implementer"] = self._override(id, implementer)
        kind, allowed_states = DECISIONS[decision]
        with self.store.transaction():
            p = self._packet(id, seen_through=seen_through)
            _require(p["state"] in allowed_states,
                     f"packet {p['handle']} is {p['state']}. {decision} requires {' or '.join(allowed_states)}")
            ev = self.store.append(kind, actor=caller.actor, subject=p["id"], payload=payload, ts=utc_iso(self.clock()))
            state = self._packet(p["id"])["state"]
        return {"id": p["id"], "handle": p["handle"], "title": p["title"], "state": state, "seq": ev.seq}

    @handle("chief", writes=True)
    def packet_settings(self, caller: Caller, id: str, implementer: dict[str, str]) -> dict[str, Any]:
        choice = self._override(id, implementer)
        with self.store.transaction():
            p = self._packet(id)
            _require(p["state"] in DECISIONS["go"][1], "changing settings requires a proposed, discuss or deferred packet")
            ev = self.store.append("packet_routed", actor=caller.actor, subject=p["id"],
                                   payload={"implementer": choice})
        return {"id": p["id"], "handle": p["handle"], "title": p["title"], "implementer": choice, "seq": ev.seq}

    @handle("chief", writes=True)
    def packet_prioritize(self, caller: Caller, id: str, urgent: bool | None = None, before: str | None = None,
                          *, run_next: bool | None = None, seen_through: int | None = None) -> dict[str, Any]:
        _require(sum(value is not None for value in (urgent, before, run_next)) == 1,
                 "supply exactly one of urgent, before or run_next")
        _require(urgent is None or type(urgent) is bool, "urgent must be true or false")
        _require(run_next is None or run_next is True, "run_next must be true")

        def approved(ref: str) -> dict:
            p = self._packet(ref, seen_through=seen_through)
            _require(can_prioritize(p),
                     f"packet {p['handle']} is {p['state']}. Priority requires an approved packet whose run has not started")
            return p

        with self.store.transaction():
            p = approved(id)
            if before is not None:
                target = approved(before)
                _require(p["id"] != target["id"], "cannot move a packet before itself")
                payload = {"action": "before", "before": target["id"]}
            elif run_next:
                _require(not p["urgent"], "already urgent. Clear urgent to return to the ordinary queue first")
                payload = {"action": "run-next"}
            else:
                payload = {"action": "urgent" if urgent else "not-urgent"}
            ev = self.store.append("packet_reprioritized", actor=caller.actor, subject=p["id"], payload=payload)
            fields = "id, handle, title, urgent, queue_front, waiting_on, route_wait AS settings_wait, builds_on, execution, state"
            rows = ordered_packets(self.store.query, fields, "state = 'approved' AND run_started_at IS NULL")
            queue = [{k: row[k] for k in ("handle", "title", "urgent", "waiting_on", "settings_wait")} for row in rows]
        result = {"id": p["id"], "handle": p["handle"], "title": p["title"], "state": "approved", "seq": ev.seq,
                  "queue": queue}
        if upgrade_pending.is_pending(self.instance_dir):
            result["upgrade_pending"] = True
        return result

    @handle("chief", writes=True)
    def merge_check_dismiss(self, caller: Caller, seq: int) -> dict[str, Any]:
        _require(type(seq) is int and 0 < seq < 2**63, "expected a merge check notice sequence")
        with self.store.transaction():
            failure = next((f for f in merge_checks.active(self.store.conn) if f["seq"] == seq), None)
            _require(failure is not None, "no open merge check failure with that sequence")
            event = self.store.append("merge_check_dismissed", actor=caller.actor, subject=failure["packet_id"],
                                      payload={"notice_seq": seq})
        return {"seq": event.seq, "notice_seq": seq, "state": "dismissed", "name": failure["name"],
                "handle": failure["handle"], "pr_url": failure["pr_url"]}

    @handle("chief", writes=True)
    def packet_retry(self, caller: Caller, id: str) -> dict[str, Any]:
        with self.store.transaction():
            p = self._packet(id)
            # Older dispatchers recorded only the codeline prefix. Never reuse a go
            # for work that reached an agent, even if its error has the same text.
            _require(p["state"] == "failed" and p["approved_seq"] and not p["run_started_at"]
                     and not p["thread_id"] and not p["pr_url"] and (p["failure"] or "").startswith("codeline: ")
                     and not self.store.query_one(
                         "SELECT 1 FROM events WHERE subject=? AND kind IN ('run_started','run_resumed','run_joined')",
                         (p["id"],)),
                     "Retry requires a failed checkout before the agent started")
            ev = self.store.append("packet_retried", actor=caller.actor, subject=p["id"], payload={})
        return {"id": p["id"], "handle": p["handle"], "title": p["title"], "state": "approved", "seq": ev.seq}

    @handle("chief", writes=True)
    def packet_dismiss(self, caller: Caller, id: str, note: str, *, seen_through: int | None = None) -> dict[str, Any]:
        _nonempty(note, "note")
        with self.store.transaction():
            p = self._packet(id, seen_through=seen_through)
            _require(p["state"] == "failed",
                     f"packet {p['handle']} is {p['state']}; only failed packets can be dismissed")
            ev = self.store.append("packet_dismissed", actor=caller.actor, subject=p["id"], ts=utc_iso(self.clock()),
                                   payload={"note": note})
        return {"id": p["id"], "handle": p["handle"], "title": p["title"], "state": "dismissed", "seq": ev.seq}

    @handle("chief", writes=True)
    def handoff_control(self, caller: Caller, id: str, action: str) -> dict:
        """Explicit ownership changes. Neither action resolves questions or grants landing approval."""
        from . import codex_app
        from .dispatch import CommandError

        _require(action in ("step_in", "hand_back"), "Choose step_in or hand_back")
        p = self._packet(id)
        _require(checkins.eligible(p), "Requires a live Codex hand-off")
        cfg = self._settings()
        try:
            if action == "step_in":
                checkins.step_in(cfg, self.store, p, caller.actor)
            else:
                checkins.request(cfg, self.store, p, manual=True)
        except (codex_app.AppServerError, CommandError, LockBusy, OSError, ValueError) as exc:
            raise HandleError(str(exc) or "The thread is busy. Try again in a moment.") from exc
        current = self._packet(id)
        return {"id": p["id"], "state": current["state"], "seq": current["updated_seq"],
                "message": current["question"], **self._review(current)}

    @handle("chief", writes=True)
    def packet_shelve(self, caller: Caller, id: str, reason: str, place: str | None = None) -> dict:
        return self._shelf_decision(caller, id, reason, None, place)

    @handle("chief", writes=True)
    def packet_move_shelved(self, caller: Caller, id: str, place: str | None) -> dict:
        with self.store.transaction() as conn:
            p = self._packet(id)
            _require(p["state"] == "shelved", "Only shelved work can be moved this way")
            dest = arcs.shelf_placement(arcs.read(conn)[0], place)
            ev = self.store.append("shelf_moved", actor=caller.actor, subject=p["id"], payload=dest)
            return {"id": p["id"], "handle": p["handle"], "seq": ev.seq, "state": "shelved", "place": place}

    @handle("chief", writes=True)
    def packet_drop_shelved(self, caller: Caller, id: str, reason: str, ideas: str) -> dict:
        _require(ideas in ("intake", "drop"), "Choose intake or drop for the packet's ideas")
        return self._shelf_decision(caller, id, reason, ideas)

    def _shelf_decision(self, caller: Caller, id: str, reason: str, ideas: str | None,
                        place: str | None = None) -> dict:
        from . import shelving
        from .dispatch import Project, pr_fields

        _nonempty(reason, "reason")
        p = self._packet(id)
        if ideas is None:
            _require(p["execution"] == "attached" or p["joined"],
                     "Cannot shelve an unjoined hand-off. Join it with sm attach first.")
            _require(p["state"] in ("running", "blocked", "pr_open", "merge_blocked") and p["run_started_at"],
                     f"{p['handle']} is {p['state']}. Shelve started work, a waiting plan or an open PR.")
            _require(p["thread_id"] and p["worktree"] and p["harness"] == "codex",
                     "Shelving needs a resumable Codex thread and worktree.")
            # Reject invalid places before external reads. A replacement arc can reuse the same stage ID.
            dest = arcs.shelf_placement(arcs.read(self.store.conn)[0], place) if place is not None else {}
        else:
            _require(p["state"] == "shelved", "Only shelved work can be dropped this way")
        cfg = self._settings()
        try:
            project = Project.from_config(cfg, self.instance_dir)
        except ValueError as exc:
            raise HandleError(str(exc)) from exc
        pid = p["id"]
        with shelving.idle_thread(cfg, self.instance_dir, p) as turn_id:
            opened, warnings = shelving.check_prs(project, p)
            points = shelving.comparison(project, p) if ideas is None else {}
            with self.store.transaction() as conn:
                # Includes intervening joins that leave the packet in the same state.
                p = self._packet(pid, seen_through=p["updated_seq"])
                now = utc_iso(self.clock())
                result = {"id": pid, "handle": p["handle"], "open_prs": [pr["url"] for pr in opened],
                          "warnings": warnings}
                if ideas is None:
                    if dest:
                        _require(dest == arcs.shelf_placement(arcs.read(conn)[0], place),
                                 "The arc was replaced. Check arc_get before shelving.")
                    if opened and not p["pr_url"] and p["state"] == "running":
                        # Remember a PR published since the last pass, even if it closes before attach.
                        self.store.append("pr_opened", actor=caller.actor, subject=pid, ts=now,
                                          payload=pr_fields(opened[0]))
                        p = self._packet(pid)
                    event = self.store.append("packet_shelved", actor=caller.actor, subject=pid, ts=now, payload={
                        "from_state": p["state"], "reason": reason, "turn_id": turn_id, **points, **dest,
                    })
                    return {**result, "state": "shelved", "seq": event.seq, "shelved_from": p["state"],
                            "shelved_at": now, "place": place, "attach_command": cfg.attach_command(p["handle"])}
                warnings.extend(f"PR {pr['url']} remains open." for pr in opened)
                event = self.store.append("packet_abandoned", actor=caller.actor, subject=pid, ts=now,
                                          payload={"reason": reason, "ideas": ideas, "shelved_seq": p["shelved_seq"]})
                # Abandonment reconciles all links and restores any saved homes.
                # Never drop a shared or already completed delivery.
                states = {}
                for item_id in p["item_ids"]:
                    state = self._item(item_id)["state"]
                    if ideas == "drop" and state in ("open", "saved"):
                        self.store.append("item_dropped", actor=caller.actor, subject=item_id, ts=now,
                                          payload={"reason": reason})
                        state = "dropped"
                    states[item_id] = state
                return {**result, "state": "abandoned", "seq": event.seq, "items": states}

    # -- reading intake and tensions ---------------------------------------------
    # Roles are limited on writes, not reads: the chief sees the whole
    # control plane so it can judge new ideas and work through open questions.

    def _add_packet_links(self, items: list[dict], packets: tuple | list = ()) -> None:
        """Read each item's history once, including parts outside the packet list."""
        by_id = {item["id"]: item for item in items}
        partial = set()
        for item in items:
            item["packet_links"] = []
            if not item.get("split_completed_seq"):
                item.pop("split_completed_seq", None)
        if by_id:
            rows = self.store.query("""
                SELECT l.item_id, l.packet_id, l.created_seq, l.partial, l.retired_seq, p.handle, p.title, p.state
                FROM item_packets l JOIN packets p ON p.id = l.packet_id
                WHERE l.item_id IN (SELECT value FROM json_each(?)) ORDER BY l.created_seq
            """, (dumps(list(by_id)),))
            for row in rows:
                link = dict(row)
                item_id = link.pop("item_id")
                link["partial"] = bool(link["partial"])
                if link["partial"]:
                    partial.add((item_id, link["packet_id"]))
                by_id[item_id]["packet_links"].append(link)
        for item in items:
            # Whole-item rejection and abandonment clear the legacy index pointer.
            if not item["packet_id"] and item["packet_links"]:
                item["packet_id"] = item["packet_links"][-1]["packet_id"]
        for p in packets:
            p["partial_item_ids"] = [i for i in p["item_ids"] if (i, p["id"]) in partial]

    def _item_view(self, item: dict[str, Any]) -> dict[str, Any]:
        out = {k: item[k] for k in ("id", "text", "refs", "labels", "state", "packet_id", "subsumed_by", "note", "revisit_at")}
        out.update(_place(item))
        if item["additions"]:
            out["additions"] = item["additions"]
        if item["split_completed_seq"]:
            out["split_completed_seq"] = item["split_completed_seq"]
        if source := item.get("source_packet"):
            out["source_packet"] = source
        if message := item.get("project_message"):
            out["project_message"] = message
        if item["state"] == "held":
            out.update(holds.details(self.store, item, utc_iso(self.clock())))
        out["age_hours"] = self._age_hours(item["created_seq"])
        return out

    def _tensions_for_item(self, item_id: str) -> list[dict[str, Any]]:
        return [
            {k: t[k] for k in ("id", "title", "state")}
            for t in _rows(self.store.query("SELECT * FROM tensions ORDER BY created_seq"))
            if item_id in (t["item_ids"] or [])
        ]

    def _follow_ups(self, ref: str) -> list[dict[str, Any]]:
        return [
            self._item_view(i)
            for i in _rows(self.store.query("SELECT * FROM items ORDER BY created_seq"))
            if ref in (i["refs"] or [])
        ]

    @handle("chief", "shaper", "research", "implementer")
    def item_list(self, caller: Caller, state: str | None = None, label: str | None = None,
                  after: int = 0, limit: int = DEFAULT_ROWS, full: bool = False,
                  place: str | None = None) -> dict[str, Any]:
        if state is None:
            states: tuple[str, ...] = ("open", "held") if place is None else ITEM_STATES
        else:
            _require(state in ITEM_STATES, f"state must be one of {ITEM_STATES}")
            states = (state,)
        sql = f"state IN ({_placeholders(states)})"
        params = list(states)
        if label is not None:
            sql += " AND EXISTS (SELECT 1 FROM json_each(items.labels) WHERE value = ?)"
            params.append(_label(label))
        with self.store.transaction() as conn:
            if place is not None:
                plan, _ = arcs.read(conn)
                _require(plan is not None, "No active arc")
                keys = [s["id"] for s in plan["stages"]]
                _require(place in ("current", "later", "side", "after", *keys), "Unknown place. Check arc_get.")
                places = arcs.later(plan) if place == "later" else [plan["current"] if place == "current" else place]
                sql += " AND arc_id=? AND place IN (SELECT value FROM json_each(?))"
                params.extend([plan["id"], dumps(places)])
            rows, page = self._page("items", sql, params, after, limit)
        out = []
        detailed = caller.role != "implementer" and (full or (
            caller.role == "shaper" and state != "saved" and place is None))
        if caller.paged:
            page["_positions"] = [r["created_seq"] for r in rows]
        for item in rows:
            if detailed:
                view = self._item_view(item)
                view["tensions"] = [t["id"] for t in self._tensions_for_item(item["id"]) if t["state"] == "open"]
            else:
                view = _item_preview(item)
                if item["state"] == "held" and caller.role != "implementer":
                    details = holds.details(self.store, item, utc_iso(self.clock()))
                    view.update(revisit_at=item["revisit_at"], due=details["due"])
            out.append(view)
        if detailed:
            self._add_packet_links(out)
        return {**page, "items": out}

    @handle("chief", "shaper", "research", "implementer")
    def item_get(self, caller: Caller, id: str) -> dict[str, Any]:
        row = self._item(id)
        if caller.role == "implementer":
            return {k: row[k] for k in ("id", "text", "labels", "state", "packet_id", "body")}
        item = self._item_view(row)
        self._add_packet_links([item])
        if row["handin_id"]:
            item.update(handin_id=row["handin_id"], body=row["body"],
                        attachments=self._handin(row["handin_id"])["attachments"])
        if item["packet_id"]:
            item["packet"] = self._summary(self._packet(item["packet_id"]))
        if item["subsumed_by"]:
            item["subsumed_by_item"] = self._item_view(self._item(item["subsumed_by"]))
        item["tensions"] = self._tensions_for_item(id)
        item["follow_ups"] = self._follow_ups(id)
        return item

    @handle("chief", "shaper", "research", "implementer")
    def tension_list(self, caller: Caller, state: str | None = "open") -> list[dict[str, Any]]:
        _require(caller.role != "implementer" or state == "open", "Only open questions are available")
        _require(state in (None, "open", "resolved", "shelved", "withdrawn"),
                 "state must be open, resolved, shelved, withdrawn or omitted for all")
        sql, params = "SELECT * FROM tensions", []
        if state is not None:
            sql += " WHERE state = ?"
            params.append(state)
        return [
            {k: t[k] for k in TENSION_FIELDS}
            for t in _rows(self.store.query(sql + " ORDER BY created_seq", params))
        ]

    @handle("chief", "shaper", "research", "implementer")
    def tension_get(self, caller: Caller, id: str) -> dict[str, Any]:
        t = self._tension(id)
        if caller.role == "implementer":
            _require(t["state"] == "open", "Only open questions are available")
            return {k: t[k] for k in TENSION_FIELDS}
        out = {k: t[k] for k in TENSION_FIELDS}
        out["items"] = [self._item_view(self._item(i)) for i in t["item_ids"] or []]
        out["follow_ups"] = self._follow_ups(id)
        return out

    @handle("chief", "shaper", writes=True)
    def tension_resolve(
        self, caller: Caller, id: str, resolution: str, follow_ups: list[str] | None = None
    ) -> dict[str, Any]:
        """Record Justin's answer. From the chief, new ideas that came out of the
        discussion are added as intake linked to the tension, and a shaper run is requested,
        all in one transaction so the shaper sees the answer and its follow-ups together."""
        _nonempty(resolution, "resolution")
        follow_ups = follow_ups or []
        _require(
            isinstance(follow_ups, list) and all(isinstance(f, str) and f.strip() for f in follow_ups),
            "follow_ups must be a list of non-empty strings",
        )
        _require(caller.role == "chief" or not follow_ups, "only the chief adds follow-up intake")
        item_ids = []
        with self.store.transaction():
            t = self._tension(id)
            _require(t["state"] not in ("shelved", "withdrawn"), f"tension {id} is {t['state']}")
            _require(t["state"] == "open", f"tension {id} is already resolved")
            if t["packet_id"] and caller.role != "chief":
                raise RoleError("only the chief can record Justin's answer to a blocked run")
            for text in follow_ups:
                item_ids.append(self._add_item(caller, text, [id], None)["id"])
            ev = self.store.append(
                "tension_resolved", actor=caller.actor, subject=id, payload={"resolution": resolution}
            )
        return {"id": id, "state": "resolved", "follow_up_ids": item_ids, "seq": ev.seq}

    @handle("chief", "research")
    def followup_list(self, caller: Caller, limit: int = MAX_ROWS) -> list[dict[str, Any]]:
        """Missed requirements and historical follow-ups as recorded, newest first."""
        _require(isinstance(limit, int) and limit > 0, "limit must be a positive integer")
        out: list[dict[str, Any]] = []
        for row in self.store.query("""
                SELECT m.ts,r.packet_id,p.handle,p.title,e.payload FROM merge_records r
                JOIN events m ON m.seq=r.seq JOIN events e ON e.seq=r.completion_seq
                LEFT JOIN packets p ON p.id=r.packet_id ORDER BY r.seq DESC"""):
            payload = json.loads(row["payload"])
            completion = payload.get("completion") if isinstance(payload.get("completion"), dict) else {}
            follow_ups = [f for f in completion.get("follow_ups") or [] if isinstance(f, str)]
            if not follow_ups:
                continue
            out.append({"packet": row["packet_id"], "handle": row["handle"], "title": row["title"],
                        "merged_at": row["ts"], "prs": completion.get("prs") or [payload.get("pr_url")],
                        "follow_ups": follow_ups})
            if not caller.paged and len(out) >= limit:
                break
        return out

    @handle("chief", writes=True)
    def intervention_log(
        self, caller: Caller, packet_id: str, what_happened: str, why_premature: str
    ) -> dict[str, Any]:
        _nonempty(what_happened, "what_happened")
        _nonempty(why_premature, "why_premature")
        packet_id = self._packet(packet_id)["id"]
        ev = self.store.append(
            "premature_delegation", actor=caller.actor, subject=packet_id,
            payload={"what_happened": what_happened, "why_premature": why_premature},
        )
        return {"id": ev.seq, "state": "active", "seq": ev.seq}

    @handle("chief", "shaper", "research")
    def lesson_list(self, caller: Caller, state: str = "active") -> list[dict[str, Any]]:
        _require(state in ("active", *LESSON_OUTCOMES), "state must be active, integrated or dropped")
        return _rows(self.store.query(LESSONS_BY_STATE, (state,)))

    def _lesson_on_trial(self, id: int) -> sqlite3.Row:
        _require(type(id) is int and 0 < id < 2**63, "id must be an intervention event sequence")
        lesson = self.store.query_one("SELECT * FROM interventions WHERE seq = ?", (id,))
        if lesson is None:
            raise HandleError(f"no lesson with id {id}")
        _require(lesson["state"] == "active", f"lesson {id} is already {lesson['state']}")
        approved = self.store.query_one("SELECT 1 FROM lesson_proposals WHERE lesson_id = ? AND state = 'approved'", (id,))
        _require(approved is None, "this lesson is awaiting its approved issue or completion of its local item")
        return lesson

    @handle("chief", writes=True)
    def lesson_edit(self, caller: Caller, id: int, what_happened: str | None = None,
                    why_premature: str | None = None) -> dict[str, Any]:
        fields = {"what_happened": what_happened, "why_premature": why_premature}
        supplied = {k: _nonempty(v, k) for k, v in fields.items() if v is not None}
        _require(bool(supplied), "supply what_happened or why_premature")
        with self.store.transaction():
            lesson = self._lesson_on_trial(id)
            changes = {k: v for k, v in supplied.items() if v != lesson[k]}
            if not changes:
                return {"id": id, "state": "active", "seq": None}
            ev = self.store.append("lesson_edited", actor=caller.actor, subject=lesson["packet_id"],
                                   payload={"lesson_id": id, **changes})
        return {"id": id, "state": "active", "seq": ev.seq}

    @handle("chief", writes=True)
    def lesson_close(self, caller: Caller, id: int, outcome: str, note: str) -> dict[str, Any]:
        _require(outcome in LESSON_OUTCOMES, "outcome must be integrated or dropped")
        _nonempty(note, "note")
        with self.store.transaction():
            lesson = self._lesson_on_trial(id)
            ev = self.store.append(f"lesson_{outcome}", actor=caller.actor, subject=lesson["packet_id"],
                                   payload={"lesson_id": id, "note": note})
        return {"id": id, "state": outcome, "seq": ev.seq}

    @handle("reviewer")
    def review_context(self, caller: Caller) -> dict[str, Any]:
        return lessons.review_context(self.store)

    @handle("reviewer")
    def review_history(self, caller: Caller, after: int, through: int) -> dict[str, Any]:
        _require(type(after) is int and type(through) is int and 0 <= after <= through < 2**63,
                 "expected an event sequence range from after to through")
        return lessons.review_history(self.store, after, through)

    @handle("reviewer")
    def review_guidance(self, caller: Caller, filename: str) -> str:
        path = next((p for p in lessons.GUIDANCE.iterdir() if p.name == filename and p.name.endswith(".md")), None)
        _require(path is not None, "choose a guidance file from review_context")
        return path.read_text()

    @handle("reviewer", writes=True)
    def lesson_propose(self, caller: Caller, id: int, outcome: str, rationale: str, draft: str,
                       issue_title: str | None = None) -> dict[str, Any]:
        _require(type(id) is int and 0 < id < 2**63, "id must be a lesson ID")
        _require(outcome in lessons.OUTCOMES, f"outcome must be one of {lessons.OUTCOMES}")
        _nonempty(rationale, "rationale")
        _nonempty(draft, "draft")
        if outcome == lessons.SM:
            _nonempty(issue_title, "issue_title")
        else:
            _require(issue_title is None, "only integrate-into-sm takes an issue_title")
        with self.store.transaction():
            lesson = self.store.query_one(f"SELECT i.packet_id {lessons.REVIEWABLE} AND i.seq = ?", (id,))
            _require(lesson is not None, f"lesson #{id} is missing, closed, or already has a proposal")
            ev = self.store.append("lesson_proposed", actor=caller.actor, subject=lesson["packet_id"],
                                   payload={"lesson_id": id, "outcome": outcome, "rationale": rationale,
                                            "draft": draft, "issue_title": issue_title})
        return {"proposal_id": ev.seq, "lesson_id": id}

    @handle("chief", "research")
    def lesson_proposal_list(self, caller: Caller) -> list[dict[str, Any]]:
        return lessons.proposals(self.store, self._settings().policy["lesson_issue_repo"], self.project, drafts=True)

    @handle("chief", writes=True)
    def lesson_decide(self, caller: Caller, proposal_id: int, decision: str, note: str | None = None) -> dict[str, Any]:
        _require(type(proposal_id) is int and 0 < proposal_id < 2**63, "expected a proposal ID")
        _require(decision in ("approve", "decline"), "decision must be approve or decline")
        if note is not None:
            _nonempty(note, "note")
        try:
            return lessons.decide(self.store, caller.actor, proposal_id, decision, note,
                                  self._settings().policy["lesson_issue_repo"], self.project, self.instance_dir)
        except (ValueError, LockBusy) as exc:
            raise HandleError(str(exc)) from exc

    @handle("chief", writes=True)
    def request_shape(self, caller: Caller) -> dict[str, Any]:
        return {"seq": self.store.append("shape_requested", actor=caller.actor, subject="").seq}

    @handle("chief", writes=True)
    def request_compact(self, caller: Caller) -> dict[str, Any]:
        return {"seq": self.store.append("compact_requested", actor=caller.actor, subject="").seq}

    # -- shaper ---------------------------------------------------------------

    def _awaiting_count(self) -> int:
        return len(self._packets(AWAITING_DECISION_STATES))

    def _measure_shaper_input(self, caller: Caller, page: dict | None, **counts: int) -> None:
        if caller.role == "shaper" and caller.actor not in ("shaper:manual", "shaper:cli"):
            content = page["content"] if page else ""
            self.store.append("shaper_input_measured", actor=caller.actor, subject=caller.actor.removeprefix("shaper:"),
                              payload={**counts, "wiki_bytes": len(content.encode("utf-8"))})

    @handle("shaper")
    def shaper_context(self, caller: Caller) -> dict[str, Any]:
        settings = self._settings()
        policy = settings.policy
        with self.store.transaction() as conn:
            as_of = self.clock()
            now = utc_iso(as_of)
            holds.observe(self.store, now)
            cursor = self.store.get_cursor("shaper")
            through = self.store.max_seq()
            hold_review = holds.review_candidates(self.store, cursor, now)
            explicit = self.store.query_one(f"SELECT 1 FROM events WHERE {EXPLICIT_SHAPE_REQUEST} AND seq > ? LIMIT 1",
                                            (cursor,))
            items = _rows(self.store.query(f"SELECT i.*, e.ts AS created_at FROM {ITEMS_WITH_BRIEFS} i"
                                           " JOIN events e ON e.seq = i.created_seq WHERE state IN ('open', 'held')"
                                           " AND (revisit_at IS NULL OR revisit_due_seq IS NOT NULL) ORDER BY created_seq"))
            for item in items:
                if item["state"] == "held":
                    item.update(holds.details(self.store, item, now))
                else:
                    item.pop("revisit_kind")
            packets = self._packets(LIVE_PACKET_STATES)
            # Include blocked hand-offs even when their bodies stay out of the pass.
            linked_ids = {i for p in packets for i in p["item_ids"]}
            linked_items = _rows(self.store.query(
                "SELECT id, packet_id, split_completed_seq FROM items WHERE state = 'in_packet'"
                " AND id IN (SELECT value FROM json_each(?)) ORDER BY created_seq",
                (dumps(sorted(linked_ids)),)))
            self._add_packet_links(items + linked_items, packets)
            if explicit:
                cutoff = max((item["created_at"] for item in items), default=now)
            else:
                cutoff = intake_created_cutoff(as_of, policy)
            conn.execute("INSERT OR IGNORE INTO shaper_intake_reads (actor, through_seq, created_cutoff)"
                         " VALUES (?, ?, ?)", (caller.actor, through, cutoff))
            held_not_due = self.store.query_one("SELECT COUNT(*) FROM items WHERE revisit_at IS NOT NULL"
                                                " AND revisit_due_seq IS NULL")[0]
            background = project_context.overview(self.store)
            plan, _ = arcs.read(conn)
            arc = arcs.shaping(self.store, plan) if plan else None
            attention = arcs.pacing(conn, policy["max_hands_on"]) if plan else None
            event_rows = self.store.query(f"""SELECT e.* FROM events e WHERE e.seq > ? AND e.seq <= ?
                AND {EXTERNAL_WORK}
                AND e.kind NOT IN ('shaper_input_measured', 'hold_review_requested')
                AND {VISIBLE_TO_SHAPER} ORDER BY e.seq""", (cursor, through, now))
        for item in items:
            item.pop("revisit_due_seq")
            created_at = item.pop("created_at")
            delivered = item.pop("last_partial_merge_seq") is not None
            activated = item.pop("activated_seq")
            if item["state"] == "open":
                item["eligible"] = bool(activated) or delivered or created_at <= cutoff
            item.update(_place(item))
            item.pop("save_on_return")
            if not item["start_now"]:
                item.pop("start_now")
            if item["hands_on"] is None:
                item.pop("hands_on")
            for key in ("place", "arc_id", "additions"):
                if not item[key]:
                    del item[key]
            item["age_hours"] = round((as_of - datetime.fromisoformat(created_at)).total_seconds() / 3600, 2)
            item["idle_hours"] = self._age_hours(item["updated_seq"])
        awaiting = self._awaiting_count()
        events = []
        for row in event_rows:
            event = Event.from_row(row)
            entry = event.as_dict()
            if event.kind == "premature_delegation":
                entry["payload"] = {"lesson_id": event.seq}  # The full text lives in active_lessons.
            elif event.kind == "lesson_edited":
                entry["payload"] = {"lesson_id": event.payload.get("lesson_id")}
            elif event.ledger == "context":
                entry["payload"] = {}  # Only the current digest and index belong in the pass.
            elif event.kind == "wiki_compacted":
                entry["payload"] = {"changed_pages": [p["path"] for p in event.payload.get("pages", [])]}
            elif event.kind == "rebuild_diffed":
                entry["payload"] = {"compared_pages": sorted(event.payload.get("changes", {}))}
            elif event.kind == "packet_merged" and "completion_input" in event.payload:
                entry["payload"] = {"pr_url": event.payload["pr_url"], "completion_pending": True}
            elif event.kind == "run_recorded":
                entry["payload"] = {k: v for k, v in event.payload.items() if k != "receipts"}
            events.append(entry)
        project = settings.packet_choice({})
        for p in packets:
            p.update(self._pending_settings(p, settings))
        context = {
            "implementer_model": project["model"],
            "effort_guide": project.get("guide_warning") or EFFORT_GUIDES[project["model"]],
            "cursor": cursor,
            "through_seq": through,
            "new_events": events,
            "open_items": items,
            "linked_items": linked_items,
            "held_not_due": held_not_due,
            "packets": [p for p in packets
                        if p["state"] != "blocked" or p["stop_reason"] in ("plan_ready", "check_in", "handback")],
            "open_tensions": self._open_tensions(),
            "newly_blocked": blocked_without_tension(self.store),
            "newly_resolved": [
                {**{k: t[k] for k in TENSION_FIELDS},
                 "follow_up_ids": [i["id"] for i in self._follow_ups(t["id"]) if i["state"] not in ("dropped", "saved")]}
                for t in _rows(self.store.query(
                    "SELECT * FROM tensions WHERE state = 'resolved' AND updated_seq > ? AND updated_seq <= ?"
                    " ORDER BY updated_seq", (cursor, through),
                ))
            ],
            "wiki_index": self._wiki_page("index.md"),
            "active_lessons": self.lesson_list(caller),
            "recently_rejected": [
                {k: p[k] for k in ("id", "title", "item_ids", "decision_note")}
                for p in _rows(self.store.query(
                    "SELECT * FROM packets WHERE state = 'rejected' ORDER BY updated_seq DESC LIMIT 10"
                ))
            ],
            "urgent_to_review": [
                self._summary(p, settings) for p in self._packets(("proposed",)) if p["go_on_clear"]
            ],
            "policy": {
                "build_bias_hours": policy["build_bias_hours"],
                "hold_revisit_days": policy["hold_revisit_days"],
                "hold_safety_net_days": policy["hold_safety_net_days"],
                "max_pending_proposals": policy["max_pending_proposals"],
                "pending_proposals": awaiting,
                "may_propose": settings.may_propose(awaiting),
            },
        }
        if arc:
            context["arc"] = arc
            context["hands_on"] = attention
        if hold_review:
            context["hold_review"] = hold_review
        if background is not None:
            context["project_context"] = background
        self._measure_shaper_input(caller, context["wiki_index"], items=len(items), events=len(events),
                                   packets=len(context["packets"]), tensions=len(context["open_tensions"]))
        return context

    def _override(self, id: str, change: dict[str, str]) -> dict[str, str]:
        from . import config

        try:
            config.validate_packet_implementer(change)
            if "model" in change:
                config.require_guide(change["model"])
        except ValueError as exc:
            raise HandleError(str(exc)) from exc
        if not change:
            return {}
        choice = {**self._packet(id)["implementer"], **change}
        self._check_implementer(choice)
        return choice

    def _check_implementer(self, choice: dict[str, str]) -> None:
        from . import config, implementer

        try:
            cfg = self._settings()
            cwd = Path(cfg.project.get("repo_path") or self.instance_dir).expanduser()
            implementer.packet_settings(cfg, cwd, config.ImplementerSettings(cfg.implementer).values, choice)
        except (OSError, ValueError) as exc:
            raise HandleError(str(exc)) from exc

    def _check_attention(self, members: list[dict], *, attached: bool = False, early: bool = False) -> bool:
        """Recheck new demands on Justin even when the shaping snapshot is stale."""
        if not attached and not any(i["hands_on"] or "attached" in i["labels"] for i in members):
            return False
        if arcs.read(self.store.conn)[0] is None:
            return False
        _require(not early, "Only hands-off work can be proposed early. Wait for Justin to start it.")
        if not all(i["start_now"] for i in members):
            limit = self._settings().policy["max_hands_on"]
            _require(arcs.pacing(self.store.conn, limit)["may_propose"],
                     "Hands-on work is full. Use item_attention(hands_on=true) to save open ideas quietly.")
        return True

    @handle("shaper", writes=True)
    def packet_propose(
        self,
        caller: Caller,
        title: str,
        size: str,
        body_md: str,
        item_ids: list[str],
        rationale: str,
        wiki_refs: list[str] | None = None,
        execution: str = "handoff",
        supersedes: str | None = None,
        builds_on: str | None = None,
        effort: str = DEFAULT_EFFORT,
        partial_item_ids: list[str] | None = None,
        early_reason: str | None = None,
    ) -> dict[str, Any]:
        _require(execution in EXECUTIONS, f"execution must be one of {EXECUTIONS}")
        _nonempty(title, "title")
        _brief_body(body_md)
        _nonempty(rationale, "rationale")
        _require(size in PACKET_SIZES, f"size must be one of {PACKET_SIZES}")
        cfg = self._settings()
        if effort != DEFAULT_EFFORT:
            self._check_implementer({"reasoning_effort": effort})
        packet_id = new_id("pkt")
        with self.store.transaction():
            members = self._check_packet_items(item_ids, execution, partial_item_ids, early_reason=early_reason)
            paced = self._check_attention(members, attached=execution == "attached", early=bool(early_reason))
            if early_reason:
                _require(builds_on is None or self._packet(builds_on)["state"] == "merged",
                         "An early proposal cannot depend on unfinished work")
                rationale += f"\n\nWhy now: {early_reason}"
            holds.observe(self.store, utc_iso(self.clock()))
            awaiting = self._awaiting_count()
            limit = cfg.policy["max_pending_proposals"]
            _require(
                cfg.may_propose(awaiting),
                f"{awaiting} packets already await a decision (max_pending_proposals={limit}); "
                "revise a fitting pending packet, open a tension, hold or subsume",
            )
            if supersedes is not None:
                previous = self._packet(supersedes)
                _require(previous["state"] == "abandoned", "supersedes must name an abandoned packet")
                supersedes = previous["id"]
            handle = self._new_handle(packet_id)
            ev = self.store.append(
                "packet_proposed",
                actor=caller.actor,
                subject=packet_id,
                payload={
                    "handle": handle,
                    "title": title,
                    "size": size,
                    "body_md": body_md,
                    "item_ids": item_ids,
                    **({"partial_item_ids": partial_item_ids} if partial_item_ids else {}),
                    "rationale": rationale,
                    "wiki_refs": wiki_refs or [],
                    "execution": execution,
                    **({"hands_on": True} if paced and execution == "handoff" else {}),
                    "implementer": {"reasoning_effort": effort},
                    "supersedes": supersedes,
                    "builds_on": self._parent_id(builds_on, packet_id) if builds_on is not None else None,
                },
            )
        return {"id": packet_id, "handle": handle, "seq": ev.seq}

    @handle("shaper", writes=True)
    def packet_abandon(self, caller: Caller, id: str, reason: str) -> dict[str, Any]:
        _nonempty(reason, "reason")
        with self.store.transaction():
            p = self._packet(id)
            _require(p["state"] in ("blocked", "failed"),
                     f"packet {p['handle']} is {p['state']}; only blocked or failed packets can be abandoned")
            ev = self.store.append("packet_abandoned", actor=caller.actor, subject=p["id"], ts=utc_iso(self.clock()),
                                   payload={"reason": reason})
        return {"id": p["id"], "handle": p["handle"], "state": "abandoned", "seq": ev.seq}

    @handle("shaper", writes=True)
    def packet_revise(
        self, caller: Caller, id: str, body_md: str, rationale: str, item_ids: list[str] | None = None,
        minor: bool | None = None, builds_on: str | None = None, effort: str | None = None,
        partial_item_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        _brief_body(body_md)
        _nonempty(rationale, "rationale")
        _require(item_ids is None or isinstance(item_ids, list), "item_ids must be a list")
        if effort is not None:
            choice = {**self._packet(id)["implementer"], "reasoning_effort": effort}
            self._check_implementer(choice)
        with self.store.transaction():
            p = self._packet(id)
            _require(not (p["state"] == "proposed" and p["go_on_clear"]),
                     f"fast-lane packet {p['handle']} awaits review. Use packet_review")
            if p["state"] == "running" or p["run_started_at"] is not None:
                raise HandleError(f"packet {p['handle']} has already started ({p['state']}). "
                                  "Use run_steer for an active dispatcher-owned Codex hand-off")
            if p["state"] in ("approved", "queued"):
                _require(type(minor) is bool, "set minor to true if the change fits the approved goal "
                         "and acceptance, or false to request a fresh decision")
                kind = "packet_revised_after_go" if minor else "packet_reproposed_after_go"
            else:
                _require(p["state"] in AWAITING_DECISION_STATES,
                         f"packet {p['handle']} is {p['state']} and cannot be revised")
                _require(minor is None, f"packet {p['handle']} is {p['state']}. Omit minor for a pending proposal")
                kind = "packet_revised"
            held_lane = holds_handoff_lane(self.store, p["id"])
            members = self._check_packet_items(item_ids or [], p["execution"], partial_item_ids, existing=p["item_ids"])
            added = [i["id"] for i in members]
            if added:
                holds.observe(self.store, utc_iso(self.clock()))
            payload = {"body_md": body_md, "rationale": rationale, "added_item_ids": added}
            if p["execution"] == "handoff" and not p.get("hands_on") and self._check_attention(members):
                payload["hands_on"] = True
            if partial_item_ids:
                payload["partial_item_ids"] = partial_item_ids
            if effort is not None:
                _require(not minor or p["implementer"].get("reasoning_effort", DEFAULT_EFFORT) == effort,
                         "changing approved effort requires a fresh go")
                payload["implementer"] = choice
            if builds_on is not None:
                payload["builds_on"] = None if builds_on == "" else self._parent_id(builds_on, p["id"])
            ev = self.store.append(kind, actor=caller.actor, subject=p["id"], payload=payload)
        if held_lane and self.on_lane_freed:
            self.on_lane_freed()
        return {"id": p["id"], "handle": p["handle"], "state": "approved" if minor else "proposed", "seq": ev.seq}

    @handle("shaper", writes=True)
    def tension_open(self, caller: Caller, title: str, body: str | None = None, item_ids: list[str] | None = None,
                     packet_id: str | None = None, suggested_reply: str | None = None) -> dict[str, Any]:
        _nonempty(title, "title")
        with self.store.transaction():
            if item_ids:
                members = self._check_items(item_ids)
                for item in members:
                    _require(item["state"] != "saved", "Saved ideas cannot open tensions")
                if packet_id is None:
                    self._check_attention([i for i in members if i["state"] == "open"])
            payload = {"title": title, "body": body, "item_ids": item_ids or []}
            if suggested_reply is not None:
                payload["suggested_reply"] = _nonempty(suggested_reply, "suggested_reply")
            if packet_id is not None:
                p = self._blocked_thread(packet_id)
                _require(body is None or body == p["question"], "the body must match the blocked run's current question")
                existing = self.store.query_one("SELECT id, created_seq FROM tensions WHERE blocked_seq = ?",
                                                (p["blocked_seq"],))
                if existing:
                    return {"id": existing["id"], "seq": existing["created_seq"]}
                payload.update(packet_id=p["id"], blocked_seq=p["blocked_seq"], body=p["question"])
            _nonempty(payload["body"], "body")
            tension_id = new_id("ten")
            ev = self.store.append("tension_opened", actor=caller.actor, subject=tension_id, payload=payload)
            return {"id": tension_id, "seq": ev.seq}

    def _blocked_thread(self, packet_id: str) -> dict[str, Any]:
        p = self._packet(packet_id)
        _require(p["state"] == "blocked" and not p["joined"] and p["execution"] == "handoff" and (p["stop_reason"] == "parent_closed" or
                 (p["thread_id"] and p["worktree"])),
                 "reply requires a blocked hand-off packet with a Codex thread and worktree")
        return p

    def _reply_target(self, tension_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        t = self._tension(tension_id)
        _require(t["state"] == "resolved" and t["packet_id"], "reply requires a resolved packet-linked tension")
        p = self._blocked_thread(t["packet_id"])
        _require(t["blocked_seq"] == p["blocked_seq"], "this tension belongs to an earlier stop")
        return t, p

    @handle("shaper", writes=True)
    def run_steer(self, caller: Caller, packet_id: str, message: str) -> dict[str, Any]:
        _check_guidance(message)
        with self.store.transaction():
            p = self._packet(packet_id)
            _require(p["state"] == "running", f"steering requires a running packet ({p['handle']} is {p['state']})")
            _require(not p["joined"], "Justin has joined this thread")
            event = self._queue_steer(caller, p, message)
            return {"id": event.subject, "seq": event.seq, "status": "pending"}

    @handle("chief", writes=True)
    def guidance_add(self, caller: Caller, packet_id: str, message: str) -> dict[str, Any]:
        _check_guidance(message)
        with self.store.transaction():
            p = self._packet(packet_id)
            _require(not p["joined"], "Justin has joined this thread")
            if p["state"] in ("approved", "queued") and p["run_started_at"] is None:
                event = self.store.append("guidance_added", actor=caller.actor, subject=p["id"],
                                          payload={"message": message})
                delivery = "kickoff"
            else:
                if p["execution"] == "attached" and p["run_started_at"]:
                    raise HandleError("attached packets cannot be steered after start. Join the thread instead")
                if p["state"] == "blocked":
                    if p["stop_reason"] == "parent_closed":
                        raise HandleError("packet is blocked by a closed parent. Answer its tension with tension_resolve")
                    if not p["thread_id"]:
                        raise HandleError("packet is blocked without a resumable thread. Reply to the implementer manually")
                    raise HandleError("packet is blocked. Answer its tension with tension_resolve for the shaper's run_reply")
                if p["state"] in ("pr_open", "merge_blocked"):
                    raise HandleError("packet has an open PR. Use pr_feedback for an unjoined Codex hand-off")
                _require(p["state"] == "running",
                         f"guidance requires an approved, queued or running packet ({p['handle']} is {p['state']})")
                event = self._queue_steer(caller, p, message)
                delivery = "steer"
            return {"id": p["id"], "seq": event.seq, "delivery": delivery, "status": "waiting"}

    def _queue_steer(self, caller: Caller, p: dict, message: str) -> Event:
        _require(p["execution"] == "handoff", "attached packets cannot be steered through the hand-off dispatcher")
        _require(p["harness"] == "codex", f"steering requires a Codex app-server hand-off (harness: {p['harness']})")
        _require(p["thread_id"] and p["run_id"], "the packet has no recorded thread for a Codex app-server hand-off")
        _require(p["steer_turn_id"] or (caller.role == "chief" and p["awaiting_turn"]),
                 "the dispatcher has no active Codex app-server turn for this packet")
        return self.store.append("run_steer_requested", actor=caller.actor, subject=p["id"], payload={
            "run_id": p["run_id"], "thread_id": p["thread_id"], "turn_id": p["steer_turn_id"], "message": message,
        })

    @handle("chief", writes=True)
    def guidance_edit(self, caller: Caller, packet_id: str, seq: int, message: str) -> dict[str, Any]:
        _check_guidance(message)
        return self._change_guidance(caller, packet_id, seq, message)

    @handle("chief", writes=True)
    def guidance_withdraw(self, caller: Caller, packet_id: str, seq: int) -> dict[str, Any]:
        return self._change_guidance(caller, packet_id, seq, None)

    def _change_guidance(self, caller: Caller, packet_id: str, seq: int, message: str | None) -> dict[str, Any]:
        _require(type(seq) is int and 0 < seq < 2**63, "seq must be a guidance request sequence")
        with self.store.transaction():
            p = self._packet(packet_id)
            entry = self.store.query_one(f"SELECT * FROM {GUIDANCE} WHERE packet_id=? AND seq=?", (p["id"], seq))
            _require(entry, f"no guidance entry {seq} on {p['handle']}")
            _require(entry["actor"] == caller.actor, "the chief can only change Justin's own guidance")
            delivery, status = entry["delivery"], entry["status"]
            if status != "waiting":
                if delivery == "kickoff" and status == "sending":
                    raise HandleError(f"cannot change guidance {seq} because the kickoff is locked at run start")
                raise HandleError(f"cannot change guidance {seq} with status '{status}'")
            if message is None:
                self.store.append("guidance_withdrawn", actor=caller.actor, subject=p["id"], payload={"seq": seq})
                status = "withdrawn"
            else:
                self.store.append("guidance_edited", actor=caller.actor, subject=p["id"],
                                  payload={"seq": seq, "message": message})
            return {"id": p["id"], "seq": seq, "delivery": delivery, "status": status}

    @handle("shaper", writes=True)
    def restack_onto_base(self, caller: Caller, tension_id: str) -> dict[str, Any]:
        """Carry out Justin's decision to keep a child whose parent closed unmerged."""
        with self.store.transaction():
            _, packet = self._reply_target(tension_id)
            _require(packet["stop_reason"] == "parent_closed", "requires a closed-parent question")
            event = self.store.append("pr_restack_authorized", actor=caller.actor, subject=packet["id"],
                                      payload={"tension_id": tension_id, "before_start": not packet["pr_url"]})
        return {"id": packet["id"], "seq": event.seq}

    @handle("shaper", writes=True)
    def run_reply(self, caller: Caller, tension_id: str, context: str = "") -> dict[str, Any]:
        """Queue the chief's recorded answer and the shaper's supporting context for dispatch."""
        _require(isinstance(context, str), "context must be a string")
        _require(not SM_ID.search(context), "reply context must not cite sm ids")
        with self.store.transaction():
            t, p = self._reply_target(tension_id)
            _require(p["stop_reason"] != "parent_closed", "use restack_onto_base or packet_abandon for this answer")
            _require(not p["reply_deferred"], "this answer changes the approved brief")
            existing = self.store.query_one("SELECT seq FROM packet_amendments WHERE blocked_seq = ?", (p["blocked_seq"],))
            if existing:
                return {"id": p["id"], "seq": existing["seq"]}
            answer = t["resolution"]
            ev = self.store.append("packet_amended", actor=caller.actor, subject=p["id"], payload={
                "blocked_seq": p["blocked_seq"], "tension_id": tension_id, "run_id": new_id("run"),
                "answer": answer, "reply": answer + ("\n\n" + context if context else ""),
            })
        if self.on_reply_queued:
            self.on_reply_queued()
        return {"id": p["id"], "seq": ev.seq}

    @handle("shaper", writes=True)
    def run_reply_defer(self, caller: Caller, tension_id: str, reason: str) -> dict[str, Any]:
        """Explain to the chief why a scope-changing answer leaves the packet blocked."""
        _nonempty(reason, "reason")
        with self.store.transaction():
            t, p = self._reply_target(tension_id)
            if not p["reply_deferred"]:
                queued = self.store.query_one("SELECT 1 FROM packet_amendments WHERE blocked_seq = ?", (p["blocked_seq"],))
                _require(not queued, "a reply has already been queued")
                self.store.append("run_reply_deferred", actor=caller.actor, subject=p["id"],
                                  payload={"tension_id": t["id"], "reason": reason})
            return {"id": p["id"], "state": "blocked", "reason": p["reply_deferred"] or reason}

    def _hold_links(self, item_id: str, refs: list[str] | None) -> list[dict]:
        _require(refs is None or isinstance(refs, list), "prerequisites must be a list of packet handles or IDs")
        links = []
        for ref in refs or []:
            _nonempty(ref, "prerequisite")
            if self.store.query_one("SELECT 1 FROM items WHERE id = ?", (ref,)):
                links.append({"kind": "item", "id": ref})
            else:
                packet = self.store.query_one("SELECT id FROM packets WHERE id = ? OR handle = ?", (ref, ref.lower()))
                _require(packet is not None, f"unknown prerequisite {ref!r}")
                links.append({"kind": "packet", "id": packet["id"]})
        targets = [link["id"] for link in links]
        _require(len(set(targets)) == len(targets), "prerequisites has duplicates")
        if loop := holds.wait_loop(self.store, item_id, targets):
            raise HandleError(f"circular wait: {loop}")
        return links

    @handle("chief", "sync", "shaper", writes=True)
    def item_hold(self, caller: Caller, id: str, reason: str, revisit_after_days: int | None = None,
                  prerequisites: list[str] | None = None, revisit_at: str | None = None,
                  review_hold_seq: int | None = None) -> dict[str, Any]:
        _nonempty(reason, "reason")
        policy = self._settings().policy
        kind = "safety_net" if prerequisites else "interval"
        days = policy["hold_safety_net_days" if prerequisites else "hold_revisit_days"]
        if revisit_at is not None:
            _require(caller.role in ("chief", "sync"), "only the chief or sync can set Justin's explicit revisit_at")
            _require(revisit_after_days is None, "supply either revisit_at or revisit_after_days")
            revisit_at = _utc_timestamp(revisit_at, "revisit_at")
            kind = "explicit"
        elif revisit_after_days is not None:
            days = revisit_after_days
            if caller.role in ("chief", "sync"):
                kind = "explicit"
        with self.store.transaction():
            item = self._item(id)
            _require(item["state"] in ("open", "held"), f"item {id} is {item['state']}; only open or held items can be held")
            now = self.clock()
            _require(revisit_at is None or revisit_at > utc_iso(now), "revisit_at must be in the future")
            holds.observe(self.store, utc_iso(now))
            links = self._hold_links(id, prerequisites)
            if review_hold_seq is not None:
                _require(caller.role == "shaper" and type(review_hold_seq) is int,
                         "only the shaper can convert holds during the upgrade review")
                _require(links and revisit_after_days is None and reason == item["note"],
                         "supply prerequisites and the unchanged reason, with no new date")
                review = holds.review_candidates(self.store, self.store.get_cursor("shaper"), utc_iso(now))
                _require(any(r["id"] == id and r["hold_seq"] == review_hold_seq for r in review),
                         "hold is no longer pending upgrade review")
                revisit_at = item["revisit_at"]
            ev = record_hold(self.store, caller.actor, id, reason, now, days, prerequisites=links,
                             revisit_kind=kind, revisit_at=revisit_at)
            if links:
                holds.observe(self.store, utc_iso(now))
            current = self._item(id)
            return {"id": id, "state": "held", "revisit_at": ev.payload["revisit_at"], "seq": ev.seq,
                    **holds.details(self.store, current, utc_iso(now))}

    @handle("chief", "shaper", writes=True)
    def item_complete(self, caller: Caller, id: str, reason: str) -> dict[str, Any]:
        """Finish a split once its merged work covers the original request."""
        _nonempty(reason, "reason")
        with self.store.transaction():
            item = self._item(id)
            _require(not item["split_completed_seq"], f"item {id} is already complete")
            # Live links, including recovered retired ones, keep the item in_packet.
            _require(item["state"] in ("open", "saved", "held"),
                     f"item {id} is {item['state']}. Completion requires open, saved or held intake with no live parts.")
            merge_seq = item["last_partial_merge_seq"]
            _require(merge_seq is not None, "completion requires at least one merged partial packet")
            # The last merge can differ from the latest link or the most recently updated PR.
            packet_id, pr_url = self.store.query_one(
                "SELECT subject, json_extract(payload, '$.pr_url') FROM events WHERE seq = ?", (merge_seq,))
            now = utc_iso(self.clock())
            holds.observe(self.store, now)
            ev = self.store.append("item_completed", actor=caller.actor, subject=id, ts=now,
                                   payload={"reason": reason, "merge_seq": merge_seq})
            lessons.close_merged_lessons(self.store, packet_id, pr_url, caller.actor, item_id=id)
        return {"id": id, "state": "in_packet", "seq": ev.seq, "pr_url": pr_url}

    @handle("chief", "sync", writes=True)
    def item_drop(self, caller: Caller, id: str, reason: str) -> dict[str, Any]:
        _nonempty(reason, "reason")
        with self.store.transaction():
            item = self._item(id)
            _require(caller.role != "sync" or item["state"] in ("held", "saved"),
                     "a sync can only drop held or saved ideas")
            _require(item["state"] in ("open", "saved", "held"),
                     f"item {id} is {item['state']}. Only open, held or saved ideas can be dropped")
            now = utc_iso(self.clock())
            holds.observe(self.store, now)
            ev = self.store.append("item_dropped", actor=caller.actor, subject=id, ts=now, payload={"reason": reason})
        return {"id": id, "state": "dropped", "seq": ev.seq}

    @handle("shaper", writes=True)
    def item_subsume(self, caller: Caller, id: str, by: str, rationale: str) -> dict[str, Any]:
        _nonempty(rationale, "rationale")
        _require(id != by, "an item cannot subsume itself")
        with self.store.transaction():
            item, newer = self._item(id), self._item(by)
            _require(item["state"] in ("open", "held"), f"item {id} is {item['state']}; only open or held items can be subsumed")
            _require(newer["state"] not in ("subsumed", "dropped", "saved"), f"item {by} is itself {newer['state']}")
            now = utc_iso(self.clock())
            holds.observe(self.store, now)
            ev = self.store.append("item_subsumed", actor=caller.actor, subject=id, ts=now, payload={"by": by, "rationale": rationale})
        return {"id": id, "state": "subsumed", "seq": ev.seq}

    @handle("shaper", "compactor", writes=True)
    def run_complete(self, caller: Caller, role: str, through_seq: int) -> dict[str, Any]:
        if caller.role == "compactor":
            self._manual_wiki_call(caller)
        _require(role == caller.role, f"a {caller.role} run can only complete its own cursor, not {role!r}")
        _require(isinstance(through_seq, int) and through_seq >= 0, "through_seq must be a non-negative int")
        _require(through_seq <= self.store.max_seq(), f"through_seq {through_seq} is past the end of the log")
        with self.store.transaction():
            current = self.store.get_cursor(role)
            _require(through_seq >= current, f"cursor is already at {current}; cursors only move forward")
            self.store.set_cursor(role, through_seq)
            if role == "shaper":
                self.store.complete_intake_read(caller.actor, through_seq)
        return {"role": role, "last_seq": through_seq}

    # -- fast lane (experimental) -----------------------------------------------
    # Justin says "do this now". The chief drafts the packet; it is proposed
    # as urgent with his go conditional on the shaper's review. The shaper only
    # reviews it (risk, conflicts, contradictions): clear -> approved, flag -> discuss.

    @handle("chief", writes=True)
    def fast_track(
        self,
        caller: Caller,
        text: str,
        title: str,
        size: str,
        body_md: str,
        execution: str = "handoff",
    ) -> dict[str, Any]:
        _nonempty(text, "text")
        _nonempty(title, "title")
        _brief_body(body_md)
        _require(size in PACKET_SIZES, f"size must be one of {PACKET_SIZES}")
        _require(execution in EXECUTIONS, f"execution must be one of {EXECUTIONS}")
        item_id, packet_id = new_id("itm"), new_id("pkt")
        with self.store.transaction():
            handle = self._new_handle(packet_id)
            self.store.append(
                "item_added", actor=caller.actor, subject=item_id,
                payload={"text": text, "refs": [], "fast_track": True, **arcs.capture(self.store.conn)}
            )
            ev = self.store.append(
                "packet_proposed",
                actor=caller.actor,
                subject=packet_id,
                payload={
                    "handle": handle,
                    "title": title,
                    "size": size,
                    "body_md": body_md,
                    "item_ids": [item_id],
                    "rationale": "Fast lane: Justin asked for this now. Go is conditional on the shaper's review.",
                    "wiki_refs": [],
                    "execution": execution,
                    "urgent": True,
                    "go_on_clear": True,
                },
            )
        return {"item_id": item_id, "packet_id": packet_id, "handle": handle, "seq": ev.seq, "state": "awaiting shaper review"}

    @handle("shaper", writes=True)
    def packet_review(self, caller: Caller, id: str, verdict: str, note: str) -> dict[str, Any]:
        _require(verdict in ("clear", "flag"), "verdict must be clear or flag")
        _nonempty(note, "note")
        with self.store.transaction():
            p = self._packet(id)
            _require(p["state"] == "proposed" and p["go_on_clear"],
                     f"packet {p['handle']} is {p['state']} and has no pending fast-lane review")
            kind = "packet_cleared" if verdict == "clear" else "packet_flagged"
            ev = self.store.append(kind, actor=caller.actor, subject=p["id"], payload={"note": note})
            state = self._packet(p["id"])["state"]
        return {"id": p["id"], "handle": p["handle"], "state": state, "seq": ev.seq}

    def _run_stats(self) -> dict[str, Any]:
        recent = _rows(self.store.query("SELECT * FROM runs ORDER BY recorded_seq DESC LIMIT 5"))
        totals = _rows(self.store.query(
            "SELECT role, COUNT(*) AS runs, ROUND(SUM(COALESCE(cost_usd, 0)), 4) AS cost_usd,"
            " SUM(COALESCE(input_tokens, 0) + COALESCE(cache_read_tokens, 0) + COALESCE(cache_write_tokens, 0))"
            " AS input_tokens, SUM(COALESCE(output_tokens, 0)) AS output_tokens, SUM(code_reads) AS code_reads"
            " FROM runs GROUP BY role"
        ))
        return {"recent": recent, "totals_by_role": totals}

    # -- project context ------------------------------------------------------

    @handle("chief", writes=True)
    def context_bind(self, caller: Caller, enabled: bool = True) -> dict[str, Any]:
        _require(type(enabled) is bool, "enabled must be a boolean")
        try:
            project_context.sync(self.store, self.instance_dir, self.project, "bind" if enabled else "unbind")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            raise HandleError(str(exc)) from exc
        return {"bound": enabled}

    @handle(*ROLES, "research")
    def context_read(self, caller: Caller, path: str | None = None, history: bool = False) -> dict[str, Any]:
        _require(type(history) is bool, "history must be a boolean")
        try:
            return project_context.read(self.store, project_context.INDEX if path is None else path, history)
        except ValueError as exc:
            raise HandleError(str(exc)) from exc

    @publish_context
    @handle("chief", "sync", writes=True)
    def context_write(self, caller: Caller, path: str, content: str, description: str | None = None,
                      provenance: str | None = None, source_ids: list[str] | None = None) -> dict[str, Any]:
        return self._change_context(caller, path, _nonempty(content, "content"), description, provenance, source_ids)

    @publish_context
    @handle("chief", "sync", writes=True)
    def context_delete(self, caller: Caller, path: str, provenance: str | None = None,
                       source_ids: list[str] | None = None) -> dict[str, Any]:
        return self._change_context(caller, path, None, None, provenance, source_ids)

    def _change_context(self, caller: Caller, path: str, content: str | None, description: str | None,
                        provenance: str | None, source_ids: list[str] | None) -> dict[str, Any]:
        try:
            project_context.validate_path(path)
        except ValueError as exc:
            raise HandleError(str(exc)) from exc
        payload: dict[str, Any] = {}
        if provenance is not None:
            payload["provenance"] = _nonempty(provenance, "provenance")
        if source_ids is not None:
            _require(isinstance(source_ids, list) and all(isinstance(s, str) for s in source_ids),
                     "source_ids must be a list of reference source IDs")
            payload["source_ids"] = list(dict.fromkeys(source_ids))
        with self.store.transaction():
            for source_id in payload.get("source_ids", []):
                source = self.store.query_one("SELECT 1 FROM handins WHERE id=? AND state='reference'", (source_id,))
                _require(source is not None, f"unknown reference source {source_id!r}")
            docs = project_context.documents(self.store)
            if content is None:
                _require(path in docs, "No such context document")
                kind = "context_deleted"
            else:
                _require(all(p == path or p.lower() != path.lower() for p in docs),
                         "A context document already uses that path with different capitalization")
                if description is None:
                    description = docs.get(path, {}).get("description")
                    if path == project_context.DIGEST and description is None:
                        description = project_context.DIGEST_DESCRIPTION
                description = _nonempty(description, "description (what it covers and when to read it)")
                _require(description.isprintable(), "description must fit on one line")
                payload.update(content=content, description=description)
                kind = "context_written"
            event = self.store.append(kind, actor=caller.actor, subject=path, payload=payload)
        return {"path": path, "version": event.seq, "seq": event.seq}

    # -- wiki -----------------------------------------------------------------

    def _wiki_page(self, path: str) -> dict[str, Any] | None:
        return _row(self.store.query_one("SELECT * FROM wiki_pages WHERE path = ?", (path,)))

    @handle(*ROLES, "research")
    def wiki_read(self, caller: Caller, path: str | None = None) -> dict[str, Any]:
        path = path or "index.md"
        page = self._wiki_page(path)
        self._measure_shaper_input(caller, page)
        if page is None:
            pages = [r[0] for r in self.store.query("SELECT path FROM wiki_pages ORDER BY path")]
            return {"path": path, "content": None, "exists": False, "pages": pages}
        return {**page, "exists": True}

    @handle("compactor")
    def wiki_pending(self, caller: Caller, through_seq: int | None = None) -> dict[str, Any]:
        cutoff = self.store.max_seq() if through_seq is None else through_seq
        return {
            "deltas": _rows(self.store.query("SELECT * FROM pending_deltas WHERE seq <= ? ORDER BY seq", (cutoff,))),
            "gaps": _rows(self.store.query("SELECT * FROM wiki_gaps WHERE seq <= ? ORDER BY seq", (cutoff,))),
        }

    def _gap_stats(self) -> dict[str, Any]:
        open_count = int(self.store.query_one("SELECT COUNT(*) FROM wiki_gaps")[0])  # type: ignore[index]
        by_day = [
            {"day": r[0], "reported": r[1]}
            for r in self.store.query(
                "SELECT substr(ts, 1, 10) AS day, COUNT(*) FROM events WHERE kind = 'gap_reported'"
                " GROUP BY day ORDER BY day DESC LIMIT 14"
            )
        ]
        return {"open": open_count, "reported_by_day": by_day}

    @handle("chief", "shaper", writes=True)
    def wiki_gap(self, caller: Caller, missing: str, found_at: str, page: str | None = None) -> dict[str, Any]:
        _nonempty(missing, "missing")
        _nonempty(found_at, "found_at")
        ev = self.store.append(
            "gap_reported", actor=caller.actor, subject=page or "",
            payload={"missing": missing, "found_at": found_at},
        )
        return {"seq": ev.seq}

    @handle("compactor", writes=True)
    def wiki_write(self, caller: Caller, path: str, content: str, source_seqs: list[int]) -> dict[str, Any]:
        with self.store.transaction():
            self._manual_wiki_call(caller)
            _validate_page(path, content, source_seqs)
            _check_compactor_paths({path})
            _check_index_link(self.store, path, content)
            return self._write_page(caller, path, content, source_seqs)

    def _write_page(self, caller: Caller, path: str, content: str, source_seqs: list[int]) -> dict[str, Any]:
        ev = self.store.append(
            "page_written", actor=caller.actor, subject=path,
            payload={"content": content, "source_seqs": source_seqs},
        )
        return {"path": path, "seq": ev.seq}

    @handle("chief", "sync", writes=True)
    def direction_write(self, caller: Caller, content: str) -> dict[str, Any]:
        _require(isinstance(content, str), "content must be a string")
        with self.store.transaction():
            index = self._wiki_page("index.md")
            existing = index["content"] if index else ""
            linked = index_with_direction(existing)
            if linked != existing:
                self._write_page(caller, "index.md", linked, index["source_seqs"] if index else [])
            return self._write_page(caller, DIRECTION_PAGE, content, [])

    @handle("compactor", writes=True)
    def wiki_mark_ingested(self, caller: Caller, seqs: list[int]) -> dict[str, Any]:
        self._manual_wiki_call(caller)
        _require(isinstance(seqs, list) and len(seqs) > 0, "seqs must be a non-empty list")
        pending = {r[0] for r in self.store.query("SELECT seq FROM pending_deltas UNION SELECT seq FROM wiki_gaps")}
        missing = [s for s in seqs if s not in pending]
        _require(not missing, f"not pending: {missing}")
        ev = self.store.append("deltas_ingested", actor=caller.actor, subject="", payload={"seqs": seqs})
        return {"seq": ev.seq, "ingested": seqs}

    def _compaction_start(self, caller: Caller) -> sqlite3.Row | None:
        return self.store.query_one("SELECT seq FROM events WHERE kind = 'compaction_started' AND actor = ?"
                                    " ORDER BY seq DESC LIMIT 1", (caller.actor,))

    def _manual_wiki_call(self, caller: Caller) -> None:
        _require(not self._compaction_start(caller), "use wiki_publish to commit this run as one batch")

    @handle("compactor", writes=True)
    def wiki_publish(self, caller: Caller, through_seq: int, pages: list[dict], seqs: list[int],
                     summary: str, delete_paths: list[str] | None = None) -> dict[str, Any]:
        """Publish one compaction with its summary and advance the cursor atomically."""
        with self.store.transaction():
            start = self._compaction_start(caller)
            _require(start is not None and start[0] == through_seq, "use this run's starting sequence")
            paths = set()
            for page in pages:
                _require(isinstance(page, dict), "each page must contain path, content and source_seqs")
                _validate_page(page.get("path"), page.get("content"), page.get("source_seqs"))
                _require(all(0 < s <= through_seq for s in page["source_seqs"]), "source is outside the snapshot")
                _require(page["path"] not in paths, "supply each changed page once")
                paths.add(page["path"])
            if delete_paths is None:
                delete_paths = []
            _require(isinstance(delete_paths, list), "delete_paths must be a list of paths")
            for path in delete_paths:
                validate_wiki_path(path)
                _require(path != "index.md", "index.md cannot be deleted")
                _require(path not in paths, "supply each path only once across writes and deletions")
                paths.add(path)
            prior = self.store.query_one("SELECT seq FROM events WHERE kind = 'wiki_compacted' AND actor = ?",
                                         (caller.actor,))
            if prior:
                _check_compactor_paths(paths)
                return {"seq": prior[0]}
            _nonempty(summary, "summary")
            pending = self.wiki_pending(caller, through_seq)
            expected = {r["seq"] for rows in pending.values() for r in rows}
            _require(isinstance(seqs, list) and all(type(s) is int for s in seqs) and set(seqs) == expected,
                     "acknowledge exactly the pending source sequences for this batch")
            seq = publish_wiki_batch(self.store, caller, through_seq, pages, delete_paths, seqs, summary.strip())
            return {"seq": seq}
