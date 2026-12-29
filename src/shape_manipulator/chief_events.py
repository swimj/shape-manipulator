"""Shared event selection for live chief notices and read-only Inbox catch-up."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import stat
from collections import defaultdict, deque
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING

from . import feedback_reply, handins, merge_checks, replies
from .dependencies import PACKETS_WITH_PARENT
from .ids import is_handle

if TYPE_CHECKING:
    from .config import Config
    from .store import Store


APP_ACTION_BY_EVENT = {
    "packet_go": "go",
    "packet_no_go": "no-go",
    "packet_deferred": "defer",
    "packet_undeferred": "undefer",
    "packet_dismissed": "dismiss",
    "pr_rebase_requested": "rebase",
    "pr_landing_approved": "land",
    "pr_landing_cancelled": "cancel-landing",
}
PACKET_NOTICE_LABELS = {
    "packet_merged": "Packet merged",
    "merge_check_failed": "Check failed after merge",
    "run_blocked": "Hand-off blocked on a question",
}
LEGACY_ADDRESSED = "PR feedback addressed"
SERVICE_OUTCOMES = {
    "service_deploy_succeeded": "deployed",
    "service_deploy_failed": "deploy failed",
    "service_restarted": "restarted",
    "service_restart_failed": "restart failed",
    "service_rolled_back": "rolled back",
    "service_rollback_failed": "rollback failed",
}


def _feedback_notice(payload: dict) -> str | None:
    reason = payload.get("reason")
    if isinstance(reason, str) and reason:
        return feedback_reply.FAILURE_LABEL
    if "outcome" in payload:
        outcome = payload["outcome"]
        if isinstance(outcome, str) and outcome in feedback_reply.LABELS:
            return feedback_reply.LABELS[outcome]
        return feedback_reply.FAILURE_LABEL
    result = payload.get("result")
    if reason in (None, "") and isinstance(result, str) and result:
        return LEGACY_ADDRESSED
    return None


def wakes_chief(kind: str, payload: dict) -> bool:
    if kind == "handin_received":
        origin = payload.get("project_message")
        return isinstance(origin, dict) and "answer" in origin
    if kind == "project_message_result":
        return payload.get("exhausted") is True
    if kind == "collection_checked":
        return payload.get("notify") is True
    if kind == "merge_check_failed":
        return not payload.get("notice_seq") and not payload.get("prior_failure")
    if kind == "pr_feedback_finished":
        return _feedback_notice(payload) is not None
    return (kind in SERVICE_OUTCOMES or kind in ("packet_merged", "run_blocked", "sync_due", "research_thread_finished")
            or (kind == "research_finished" and payload.get("state") == "answered")
            or (kind == "run_recorded" and payload.get("role") == "shaper"))


def pulse(path: Path) -> None:
    # ENOENT/ENXIO: no listener. EAGAIN: the pipe already contains a wake.
    # Never wait for a reader, write a payload, or create anything on the producer path.
    with suppress(OSError):
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                os.write(fd, b"*")
        finally:
            os.close(fd)


def service_outcome(kind: str, payload: dict) -> str:
    target = payload.get("commit") or payload.get("release")
    sha = ""
    if isinstance(target, str) and re.fullmatch(r"[0-9a-fA-F]{4,64}(?:-[0-9]+)?", target):
        sha = target.split("-")[0][:7]
    label = SERVICE_OUTCOMES[kind]
    if kind == "service_rolled_back" and not target:
        prefix = "automatic " if payload.get("automatic") else ""
        return f"{prefix}rollback stopped the app (no prior release)"
    if payload.get("automatic"):
        label = ("automatic " if kind == "service_rollback_failed" else "automatically ") + label
    if kind.endswith("_failed"):
        step = payload.get("step")
        if isinstance(step, str) and re.fullmatch(r"[a-z_]{1,24}(?:\[[0-9]+\])?", step):
            label += f" at {step}"
        return f"{label} ({sha})" if sha else label
    if kind == "service_rolled_back":
        return f"{label} to {sha}" if sha else label
    return f"{label}: {sha}, healthy" if sha else f"{label}, healthy"


def _service_notices(store: Store, after: int, through: int, sent: set[int]) -> list[str]:
    events = deque(store.events(after=after, through=through, kinds=list(SERVICE_OUTCOMES)))
    messages = []
    while events:
        event = events.popleft()
        sent.add(event.seq)
        message = f"sm event. Service {service_outcome(event.kind, event.payload)}."
        if event.kind.endswith("_failed"):
            # Service._failed commits the failure and its recovery in consecutive rows.
            if events and events[0].seq == event.seq + 1 and events[0].payload.get("automatic"):
                recovery = events.popleft()
                sent.add(recovery.seq)
                message += f" {service_outcome(recovery.kind, recovery.payload).capitalize()}."
            message += " See service_status."
        messages.append(message)
    return messages


# Both readers use the same event predicates and fixed labels. The live channel
# announces decisions together at shaper exit. The Inbox addresses each by seq.
DECISION_EVENTS = ("packet_proposed", "packet_reproposed_after_go", "packet_flagged")
FEED_LABELS = {
    "packet_proposed": "Awaiting decision",
    "packet_flagged": "Awaiting decision",
    "packet_reproposed_after_go": "Revised after go · needs a fresh decision",
    "packet_revised": "Revised before go",
    "packet_revised_after_go": "Revised after go",
    "pr_opened": "PR opened",
    "pr_merge_blocked": "PR merge blocked",
    "run_failed": "Run failed",
}
SERVICE_FAILURES = tuple(kind for kind in SERVICE_OUTCOMES if kind.endswith("_failed"))
PROJECT_OUTCOMES = """(e.actor='system:project' AND (
    (e.kind='handin_received' AND json_extract(e.payload,'$.project_message.answer') IS NOT NULL)
    OR (e.kind='project_message_result' AND json_extract(e.payload,'$.exhausted')=1)))"""
RESEARCH_NOTICES = ("research_finished", "research_thread_finished", "handin_received", "project_message_result")


def _selection(after: int, through: int, *, inbox: bool) -> tuple[str, tuple]:
    params = (after, through)
    if inbox:
        kinds = (*FEED_LABELS, *SERVICE_FAILURES)
        extra = f"""OR (e.kind IN ({','.join('?' for _ in kinds)})
                        AND (e.kind!='pr_opened' OR json_extract(e.payload,'$.merged_in_turn') IS NOT 1))"""
        params += kinds
        # Joining a hand-off later must not erase feedback from a missed page.
        unjoined = """(SELECT j.kind FROM events j WHERE j.subject=e.subject AND j.seq<e.seq
            AND (j.kind IN ('run_joined','run_resumed') OR
                 (j.kind='run_started' AND NOT coalesce(json_extract(j.payload,'$.resumed'),0)))
            ORDER BY j.seq DESC LIMIT 1) IS NOT 'run_joined'"""
    else:
        extra = "OR (e.kind='run_recorded' AND json_extract(e.payload,'$.role')='shaper')"
        unjoined = "p.joined=0"
    sql = f"""
        SELECT e.seq, e.ts, e.kind, e.actor, p.handle, p.title, p.execution, e.subject,
               CASE WHEN e.kind IN ('pr_feedback_finished','research_thread_finished','merge_check_failed') OR e.kind LIKE 'service_%'
                    THEN e.payload WHEN e.kind='handin_received' THEN json_extract(e.payload,'$.project_message.answer') END AS detail,
               CASE WHEN e.kind='packet_proposed' THEN json_extract(e.payload,'$.go_on_clear') END AS fast,
               CASE WHEN e.kind='run_blocked' THEN json_extract(e.payload,'$.question') END AS question,
               CASE WHEN e.kind='run_blocked' THEN json_extract(e.payload,'$.stop_reason') END AS stop_reason,
               p.thread_id
        FROM events e
        LEFT JOIN packets p ON p.id=e.subject
        WHERE e.seq>? AND e.seq<=? AND (
            e.kind IN ('packet_merged', 'sync_due', 'research_thread_finished') OR
            {PROJECT_OUTCOMES} OR
            (e.kind='merge_check_failed' AND json_extract(e.payload,'$.notice_seq') IS NULL
             AND json_extract(e.payload,'$.prior_failure') IS NULL) OR
            (e.kind='run_blocked' AND (p.execution='handoff' OR
             (p.execution='attached' AND json_extract(e.payload,'$.stop_reason')='plan_ready'))) OR
            (e.kind='pr_feedback_finished' AND p.execution='handoff' AND {unjoined}) OR
            (e.kind='research_finished' AND json_extract(e.payload,'$.state')='answered')
            {extra})
        ORDER BY e.seq"""
    return sql, params


def notice_label(row: sqlite3.Row) -> str | None:
    kind = row["kind"]
    if kind in ("handin_received", "project_message_result"):
        if not re.fullmatch(r"hin_[0-9A-HJKMNP-TV-Z]{26}", row["subject"]):
            return None
        if kind == "project_message_result":
            return "Project answer delivery stopped"
        return handins.ANSWER_LABELS.get(row["detail"])
    if kind == "sync_due":
        return "Sync due"
    if kind == "research_thread_finished":
        if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", row["subject"]):
            return None
        payload = json.loads(row["detail"])
        if payload.get("purpose") == "sync":
            # A prepared agenda waits in Codex. Only a failure needs attention.
            return "Sync preparation failed" if payload.get("state") == "failed" else None
        if payload.get("state") == "finished":
            return "Research thread first turn finished"
        from .research_turn import FAILURE_REASONS

        reason = payload.get("reason")
        return "Research thread first turn failed" + (f" · {reason}" if reason in FAILURE_REASONS else "")
    if kind == "research_finished":
        if re.fullmatch(r"q-[1-9][0-9]{0,18}", row["subject"]):
            return "Research answered"
        return None
    if kind in SERVICE_FAILURES:
        return "Service " + service_outcome(kind, json.loads(row["detail"]))
    if not row["handle"] or not is_handle(row["handle"]):
        return None
    if kind == "pr_feedback_finished":
        return _feedback_notice(json.loads(row["detail"]))
    if kind == "run_blocked" and row["stop_reason"] == "check_in":
        return "Check-in in Codex"
    if kind == "run_blocked" and row["execution"] == "attached":
        return "Attached plan ready for you"
    return PACKET_NOTICE_LABELS.get(kind) or FEED_LABELS.get(kind)


def _waiting_seqs(db: sqlite3.Connection) -> list[int]:
    """Identify the exact requests still with Justin, even outside the page."""

    # A revision can retain a decision, and a PR can have several feedback
    # turns. Neither the packet's creation nor its last update identifies both.
    rows = db.execute(f"""
        SELECT (SELECT max(seq) FROM events WHERE subject=p.id AND kind IN (?,?,?)) AS seq
        FROM packets p WHERE (state='proposed' AND go_on_clear=0)
                          OR (state='discuss' AND discussion_owner='human')
        UNION ALL
        SELECT blocked_seq FROM packets p
        WHERE state='blocked' AND NOT ({replies.queued_sql(db)})
          AND ((execution='handoff' AND (joined=0 OR stop_reason='check_in') AND trim(question)<>'')
            OR (execution='attached' AND stop_reason='plan_ready'))
        UNION ALL
        SELECT (SELECT max(seq) FROM events WHERE subject=p.id AND kind='pr_feedback_finished')
        FROM packets p WHERE state IN ('pr_open','merge_blocked') AND execution='handoff'
            AND joined=0 AND feedback_question IS NOT NULL
        ORDER BY seq""", DECISION_EVENTS)
    waiting = [seq for (seq,) in rows if seq is not None]
    if db.execute("PRAGMA user_version").fetchone()[0] >= 56:
        waiting.extend(seq for (seq,) in db.execute("""
            SELECT DISTINCT f.notice_seq FROM merge_failures f JOIN events e ON e.seq=f.notice_seq
            WHERE f.cleared_seq IS NULL AND json_extract(e.payload,'$.prior_failure') IS NULL"""))
    return sorted(waiting)


def _attention(db: sqlite3.Connection) -> list[dict]:
    """Current Work problems without a new notice of their own. Never send free-form reasons."""
    rows = db.execute(f"""
        SELECT p.id, handle, title, state, execution, question, stop_reason, blocked_seq,
               dependency_issue, builds_on, {replies.stage_sql(db)} AS reply_stage
        FROM {PACKETS_WITH_PARENT} p
        WHERE dependency_issue IS NOT NULL
           OR (state='blocked' AND joined=0)
           OR (state='pr_open' AND restack_attention=1 AND feedback_question IS NULL
               AND json_extract(restack_job,'$.kind') IS NOT 'feedback')""")
    issues = []
    if db.execute("PRAGMA user_version").fetchone()[0] >= 46:
        for pid, handle, title, seq in db.execute("""
            SELECT id,handle,title,json_extract(check_fix,'$.attention_seq') FROM packets
            WHERE state IN ('pr_open','merge_blocked') AND json_extract(check_fix,'$.attention') IS NOT NULL
        """):
            issues.append({"packet_id": pid, "handle": handle, "title": title, "kind": "checks", "key": str(seq)})
    for row in rows:
        if row["dependency_issue"]:
            kind, key = "parent", row["builds_on"]
        elif row["state"] == "pr_open":
            kind, key = "restack", None
        elif row["reply_stage"] in replies.LABELS:
            continue
        elif row["reply_stage"]:
            kind, key = "reply", row["blocked_seq"]
        elif (row["execution"] == "handoff" and (row["question"] or "").strip()
              or row["execution"] == "attached" and row["stop_reason"] == "plan_ready"):
            continue  # The stop itself has a notice.
        else:
            kind, key = "stop", row["blocked_seq"]
        issues.append({"packet_id": row["id"], "handle": row["handle"], "title": row["title"],
                       "kind": kind, "key": str(key or "")})
    return issues


def _actionable_seqs(db: sqlite3.Connection) -> list[int]:
    """Current updates across all pages, including those already in the Mac archive."""
    rows = db.execute("""
        SELECT (SELECT max(seq) FROM events WHERE subject=p.id AND kind='run_failed') AS seq
        FROM packets p WHERE state='failed'
        UNION ALL
        SELECT (SELECT max(seq) FROM events WHERE subject=p.id AND kind='pr_merge_blocked')
        FROM packets p WHERE state='merge_blocked'
        UNION ALL
        SELECT (SELECT max(seq) FROM events WHERE kind='sync_due') FROM chief_sync WHERE due=1
        ORDER BY seq""")
    return [seq for (seq,) in rows if seq is not None]


def _check_in_fields(row: sqlite3.Row) -> dict:
    if row["stop_reason"] != "check_in":
        return {}
    return {"reference": f"codex://threads/{row['thread_id']}", "detail": (row["question"] or "")[:1200]}


def _banner_fields(db: sqlite3.Connection, row: sqlite3.Row, actionable: set[int]) -> dict:
    kind = row["kind"]
    if kind == "run_blocked":
        return {"execution": row["execution"], **_check_in_fields(row)}
    if kind in ("pr_merge_blocked", "sync_due"):
        return {"actionable": row["seq"] in actionable}
    if kind == "packet_revised":
        # A discussion can start and finish between two reads. The original
        # decision request keeps its Inbox identity throughout.
        previous = db.execute("""
            SELECT kind FROM events WHERE subject=? AND seq<?
              AND kind IN ('packet_discuss','packet_revised','packet_flagged','packet_reproposed_after_go')
            ORDER BY seq DESC LIMIT 1
        """, (row["subject"], row["seq"])).fetchone()
        if previous and previous[0] == "packet_discuss":
            decision = db.execute("SELECT max(seq) FROM events WHERE subject=? AND seq<? AND kind IN (?,?,?)",
                                  (row["subject"], row["seq"], *DECISION_EVENTS)).fetchone()[0]
            return {"decision_seq": decision}
    return {}


def _needs_you(db: sqlite3.Connection, project: str, through: int, waiting: list[int],
               actionable: set[int], attention: list[dict], *, full_questions: bool = False) -> list[dict]:
    """Hydrate current work independently of the arrival cursor and history limit."""
    active = actionable.union(waiting)
    # Match the service board, including a deployment that rolled back automatically.
    service = db.execute("""
        SELECT seq, kind, json_extract(payload, '$.automatic') FROM events
        WHERE ledger='service' AND subject='service' ORDER BY seq DESC LIMIT 1""").fetchone()
    if service and (service[1] in SERVICE_FAILURES or service[2]):
        failure = db.execute("""
            SELECT max(seq) FROM events WHERE ledger='service' AND subject='service'
            AND kind IN (?,?,?)""", SERVICE_FAILURES).fetchone()[0]
        if failure:
            active.add(failure)

    items = []
    if db.execute("PRAGMA user_version").fetchone()[0] >= 57:
        for seq, ts, name, problem in db.execute("""
            SELECT e.seq, e.ts, c.name, c.problem FROM collection_state c JOIN events e ON e.seq=c.notice_seq
        """):
            items.append({"seq": seq, "ts": ts, "kind": "collection_checked", "project": project,
                          "packet_id": None, "handle": None, "title": name, "class": "needs_reply",
                          "line": "App collection problem", "detail": problem})
    if db.execute("PRAGMA user_version").fetchone()[0] >= 56:
        for failure in merge_checks.active(db):
            active.discard(failure["seq"])
            items.append(_merge_notice(project, failure))
    sql, params = _selection(0, through, inbox=True)
    for row in db.execute(f"SELECT * FROM ({sql}) WHERE seq IN (SELECT value FROM json_each(?))",
                          (*params, json.dumps(sorted(active)))):
        if label := notice_label(row):
            items.append({
                "seq": row["seq"], "ts": row["ts"], "kind": row["kind"], "project": project,
                "packet_id": row["subject"] if row["handle"] else None,
                "handle": row["handle"], "title": row["title"], "line": label, "class": "needs_reply",
                **_check_in_fields(row),
            })

    stops = {(item["packet_id"], item["seq"]) for item in items if item["kind"] == "run_blocked"}
    stops.update((issue["packet_id"], int(issue["key"])) for issue in attention
                 if issue["kind"] in ("reply", "stop") and issue["key"])
    for row in db.execute(f"""
            SELECT e.seq, e.ts, e.kind, t.id, t.title, CASE WHEN ? THEN t.body ELSE substr(t.body, 1, 1200) END AS detail,
                   t.packet_id, t.blocked_seq, NULL AS source_packet, NULL AS project_message, NULL AS problem
            FROM tensions t JOIN events e ON e.seq=t.created_seq WHERE t.state='open'
            UNION ALL
            SELECT pending_seq, received_at, 'handin_received', id, summary, source, NULL, NULL, source_packet, project_message, problem
            FROM {handins.pending(db)}
            ORDER BY seq""", (full_questions,)):
        if (row["packet_id"], row["blocked_seq"]) in stops:
            continue
        question = row["kind"] == "tension_opened"
        origin = {} if question else handins.origin({"source": row["detail"], "project_message": row["project_message"]})
        message = origin.get("project_message")
        items.append({
            "seq": row["seq"], "ts": row["ts"], "kind": row["kind"], "project": project,
            "packet_id": None, "handle": None, "title": row["title"], "class": "needs_reply",
            "line": row["problem"] or ("Shaper question" if question else f"Message from {message['sender']}" if message else "Hand-in"),
            "detail": origin.get("source", row["detail"]), "reference": row["id"],
            **({"project_message": message} if message else {}),
            **({} if question else {"can_review": True}),
            **({"source_packet": json.loads(row["source_packet"])} if row["source_packet"] else {}),
        })
    return items


def _merge_notice(project: str, failure: dict) -> dict:
    # Each check expands in Inbox. The merged packet no longer needs a Work decision.
    return {"seq": failure["seq"], "ts": failure["ts"], "kind": "merge_check_failed", "project": project,
            "packet_id": None, "handle": failure["handle"], "title": failure["title"], "class": "needs_reply",
            "line": merge_checks.label(failure), "reference": failure["link"],
            "detail": f"{merge_checks.explanation(failure)} {failure['sha'][:10]} · {failure['pr_url']}"}


def current_inbox(db: sqlite3.Connection, project: str, through: int) -> dict:
    """The final Inbox page's live sets, without paging through historical arrivals."""
    attention = _attention(db)
    current = _needs_you(db, project, through, _waiting_seqs(db), set(_actionable_seqs(db)),
                         attention, full_questions=True)
    return {"needs_you": current, "attention": attention}


def returned_decisions(db: sqlite3.Connection, after: int, through: int) -> set[str]:
    """A proposal can leave and return between samples with its original Inbox seq."""
    returned = set()
    for row in db.execute("""
            SELECT kind, subject, seq FROM events WHERE seq>? AND seq<=?
            AND kind IN ('packet_revised','packet_undeferred')""", (after, through)):
        if row["kind"] == "packet_undeferred" or _banner_fields(db, row, set()).get("decision_seq"):
            returned.add(row["subject"])
    return returned


def notice_page(cfg: Config, after: int, limit: int, *, waiting_only: bool = False) -> dict:
    from .store import open_reader

    if not 0 <= after < 2**63 or not 1 <= limit <= 500:
        raise ValueError("Expected a nonnegative sequence and a limit from 1 to 500.")
    with closing(open_reader(cfg.db_path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        through = db.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
        items = []
        has_more = False
        waiting = _waiting_seqs(db)
        actionable = set(_actionable_seqs(db))
        sql, params = _selection(after, through, inbox=True)
        if waiting_only:
            # Seek directly to pending requests on first sync, however old.
            sql = f"SELECT * FROM ({sql}) WHERE seq IN (SELECT value FROM json_each(?)) ORDER BY seq"
            params += (json.dumps(waiting),)
        for row in db.execute(sql, params):
            label = notice_label(row)
            kind = row["kind"]
            if kind == "merge_check_failed" and row["seq"] not in waiting:
                continue
            if kind == "project_message_result" and db.execute("""
                    SELECT 1 FROM project_messages a JOIN handins h ON h.id=a.answer_for
                    WHERE a.id=? AND h.state='pending'""", (row["subject"],)).fetchone():
                # Needs You already carries this event. Inbox uses the sequence as its row ID.
                continue
            if not label or row["fast"]:
                continue
            if kind == "run_blocked" and row["execution"] == "handoff":
                question = row["question"]
                if not isinstance(question, str) or not question.strip():
                    continue
            if len(items) == limit:
                has_more = True
                through = row["seq"] - 1
                break
            if kind == "merge_check_failed":
                items.append(_merge_notice(cfg.name, {**dict(row), **json.loads(row["detail"])}))
                continue
            reply = (kind in DECISION_EVENTS or kind == "run_blocked" or
                     label in (feedback_reply.LABELS["needs_decision"], feedback_reply.FAILURE_LABEL))
            if kind in RESEARCH_NOTICES:
                label += f" · {row['subject']}"
                # Use the existing Inbox update type for a remote research result.
                if kind in ("handin_received", "project_message_result"):
                    kind = "research_finished"
            items.append({
                "seq": row["seq"], "ts": row["ts"], "kind": kind, "project": cfg.name,
                "packet_id": row["subject"] if row["handle"] else None,
                "handle": row["handle"], "title": row["title"], "line": label,
                "class": "needs_reply" if reply else "update",
                **_banner_fields(db, row, actionable),
            })
        attention = _attention(db)
        page = {"through_seq": through, "has_more": has_more, "notices": items,
                "waiting_seqs": waiting, "actionable_seqs": sorted(actionable), "attention": attention}
        if not has_more:
            page["needs_you"] = _needs_you(db, cfg.name, through, waiting, actionable, attention)
        return page


def notices(store: Store, after: int, through: int, sent: set[int] | None = None, *,
            connected_at: int = 0) -> list[str]:
    if sent is None:
        sent = set()
    rows = store.query(*_selection(after, through, inbox=False))
    groups = defaultdict(list)
    messages = _service_notices(store, after, through, sent)
    for seq, name in store.query("SELECT notice_seq, name FROM collection_state WHERE notice_seq>? AND notice_seq<=?",
                                 (after, through)):
        if re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}", name):
            sent.add(seq)
            messages.append(f"sm event. App collection problem · {name}. See status.")
    for row in rows:
        kind = row["kind"]
        if kind == "run_recorded":
            # A pass can span batches or a switch from prompt delivery. Only
            # announce decisions made while this channel was connected.
            pending = store.query("""
                SELECT p.handle, e.seq FROM packets p JOIN events e ON e.subject=p.id
                WHERE p.state IN ('proposed','discuss') AND e.actor=?
                AND e.seq>? AND e.seq<=? AND e.kind IN (?,?,?)
                ORDER BY p.created_seq""", (row["actor"], connected_at, through, *DECISION_EVENTS))
            for handle, seq in pending:
                if is_handle(handle):
                    groups["Awaiting decision"].append(handle)
                    sent.add(seq)
        elif label := notice_label(row):
            if kind == "merge_check_failed" and not store.query_one(
                    "SELECT 1 FROM merge_failures WHERE notice_seq=? AND cleared_seq IS NULL", (row["seq"],)):
                continue
            sent.add(row["seq"])
            if kind == "sync_due":
                messages.append(f"sm event. {label}.")
            elif kind in ("research_thread_finished", "handin_received", "project_message_result"):
                messages.append(f"sm event. {label} · {row['subject']}. See status.")
            else:
                groups[label].append(row["subject"] if kind == "research_finished" else row["handle"])

    merged = set(groups.get("Packet merged", ()))
    for label, ids in groups.items():
        if label == LEGACY_ADDRESSED:
            ids = [handle for handle in ids if handle not in merged]
        handles = list(dict.fromkeys(ids))
        if handles:
            extra = f" and {len(handles) - 8} more (see status)" if len(handles) > 8 else ""
            messages.append(f"sm event. {label}: {', '.join(handles[:8])}{extra}.")
    return messages


def remember(db: sqlite3.Connection, session: str, seqs: set[int]) -> None:
    """A read or write can cover one result without consuming the rest of the gap."""
    db.executemany("""INSERT OR IGNORE INTO chief_notice_receipts(session_id, seq)
                      SELECT ?, ? WHERE ? > coalesce((
                          SELECT min(c.through_seq,coalesce(a.through_seq,c.through_seq))
                          FROM chief_catchups c LEFT JOIN chief_action_cursors a USING(session_id)
                          WHERE session_id=?), 0)""",
                   ((session, seq, seq, session) for seq in seqs if type(seq) is int and seq > 0))


class ChiefEvents:
    def __init__(self, store: Store):
        self.store = store
        self.waiters: set[asyncio.Event] = set()

    @contextmanager
    def listening(self):
        # One pipe per store, shared by every connected chief. Empty pipes carry
        # no history. A leftover FIFO after a crash is safe to open again.
        loop = asyncio.get_running_loop()
        if not self.waiters:
            path = self.store.chief_wake_pipe
            assert path is not None
            with suppress(FileExistsError):
                os.mkfifo(path, 0o600)
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                if not stat.S_ISFIFO(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise PermissionError("expected a private chief wake FIFO")
                loop.add_reader(fd, self._wake, fd)
            except BaseException:
                os.close(fd)
                raise
            self.fd = fd
        waiter = asyncio.Event()
        self.waiters.add(waiter)
        try:
            yield waiter
        finally:
            self.waiters.remove(waiter)
            if not self.waiters:
                loop.remove_reader(self.fd)
                os.close(self.fd)

    def _wake(self, fd: int) -> None:
        os.read(fd, 65536)
        for waiter in self.waiters:
            waiter.set()

    def _remember(self, session: str, sent: set[int]) -> None:
        with self.store.transaction() as db:
            remember(db, session, sent)

    async def stream(self, session: str | None = None):
        with self.listening() as changed:
            after = connected_at = await asyncio.to_thread(self.store.max_seq)
            # Flush headers and establish the live boundary, even on an idle instance.
            yield {"comment": "sm chief connected"}
            while True:
                await changed.wait()
                await asyncio.sleep(0.25)  # collect nearby commits into the same read
                changed.clear()
                through = await asyncio.to_thread(self.store.max_seq)
                sent = set()
                messages = await asyncio.to_thread(notices, self.store, after, through, sent, connected_at=connected_at)
                for message in messages:
                    yield {"event": "message", "data": json.dumps({
                        "jsonrpc": "2.0", "method": "notifications/claude/channel",
                        "params": {"content": message},
                    })}
                # Only a completed batch can suppress notices if this UUID
                # resumes in the app or switches back to prompt delivery.
                if session and sent:
                    await asyncio.to_thread(self._remember, session, sent)
                after = through
