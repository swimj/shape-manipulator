"""Event -> index projection.

`apply` is a pure function of (index state, event): it reads nothing but the
event and the index, and never looks at the clock. That is what makes
`rebuild_index` and `verify` meaningful. Validation of whether an event *should*
be written lives in core.py; the projector applies whatever the log says, and
tolerates events about unknown subjects (their updates simply touch no rows).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from difflib import unified_diff
from typing import TYPE_CHECKING, Any, Callable

from . import arcs, release_visions
from .config import valid_route_name
from .feedback_reply import CHECK_LIMIT, LIMIT_REASON
from .ids import is_handle, short_handle

if TYPE_CHECKING:
    from .store import Event

FINISHED_PACKET_STATES = ("merged", "rejected", "abandoned", "dismissed")
OPEN_PACKET = f"state NOT IN {FINISHED_PACKET_STATES}"
# Failed runs still need attention on the board, but no longer cover a live part.
LIVE_PACKET_STATES = ("proposed", "discuss", "deferred", "approved", "queued", "running",
                      "blocked", "pr_open", "merge_blocked", "shelved")
# Even a failure can end live coverage by a recovered, retired attempt.
COVERAGE_ENDINGS = {"packet_merged", "packet_no_go", "packet_abandoned", "packet_dismissed", "run_failed"}
QUEUE_KEY = "COALESCE(queue_seq, approved_seq, created_seq)"
PACKET_ORDER = f"""state = 'approved', state = 'queued' DESC, CASE WHEN state = 'queued' THEN updated_seq END,
    urgent DESC, CASE WHEN state = 'approved' THEN queue_front END DESC,
    CASE WHEN state = 'approved' THEN {QUEUE_KEY} ELSE created_seq END, created_seq"""

# Index a packet's own reasons for appearing in Needs you. Dependency reasons use packets_parent.
NEEDS_YOU = """(state = 'proposed' AND go_on_clear = 0)
    OR (state = 'discuss' AND discussion_owner = 'human')
    OR state IN ('blocked', 'merge_blocked', 'failed')"""

INDEX_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS project_arc (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    plan        TEXT NOT NULL,           -- current snapshot with ordered, stable stage keys
    seq         INTEGER NOT NULL,        -- plan or inventory changed
    vision_seq  INTEGER NOT NULL DEFAULT 0,  -- latest linked section edit
    opening_seq INTEGER NOT NULL DEFAULT 0,
    side_since  INTEGER NOT NULL DEFAULT 0,
    side_count  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS hands_on_sessions (
    seq         INTEGER PRIMARY KEY,
    title       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS context_candidates (
    id          TEXT PRIMARY KEY,
    target      TEXT NOT NULL,
    change      TEXT NOT NULL,
    evidence    TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'open',
    reviewed_at TEXT,
    note        TEXT,
    merged_into TEXT,
    created_seq INTEGER NOT NULL,
    updated_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS chief_sync (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    next_at      TEXT NOT NULL,
    due          INTEGER NOT NULL DEFAULT 0,
    last_held_at TEXT
);
CREATE TABLE IF NOT EXISTS collection_state (
    name          TEXT PRIMARY KEY,
    last_success  TEXT,
    last_receipt  INTEGER,
    failures      INTEGER NOT NULL DEFAULT 0,
    problem       TEXT,
    notice_seq    INTEGER
);
CREATE TABLE IF NOT EXISTS research_questions (
    id          TEXT PRIMARY KEY,
    message_id  TEXT UNIQUE,             -- authenticated incoming project question
    question    TEXT NOT NULL,
    refs        TEXT NOT NULL,
    agent       TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'queued',
    created_seq INTEGER NOT NULL,
    updated_seq INTEGER NOT NULL,
    run_id      TEXT,
    token_hash  TEXT,
    expires_at  REAL,
    report      TEXT,
    reason      TEXT
);
CREATE INDEX IF NOT EXISTS research_by_state ON research_questions(state, created_seq);
CREATE TABLE IF NOT EXISTS handins (
    id          TEXT PRIMARY KEY,
    summary     TEXT NOT NULL,
    source      TEXT NOT NULL,
    body        TEXT NOT NULL,
    refs        TEXT NOT NULL,
    labels      TEXT NOT NULL,
    created_seq INTEGER NOT NULL,
    state       TEXT NOT NULL DEFAULT 'pending',
    item_id     TEXT UNIQUE,
    reason      TEXT,
    note        TEXT,
    pinned      INTEGER NOT NULL DEFAULT 0,
    referenced_by TEXT NOT NULL DEFAULT '[]',
    attachment_cleanup_at TEXT,
    cleanup_seq INTEGER
);
CREATE INDEX IF NOT EXISTS handins_cleanup ON handins(cleanup_seq) WHERE cleanup_seq IS NOT NULL;
CREATE INDEX IF NOT EXISTS handins_by_state ON handins(state, created_seq);

-- Both ends use the receipt ID. Only outgoing messages have a local retry key.
CREATE TABLE IF NOT EXISTS project_messages (
    id          TEXT PRIMARY KEY,
    thread_id   TEXT NOT NULL,
    request_id  TEXT UNIQUE,
    created_seq INTEGER NOT NULL,
    delivered   INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    question_state TEXT,                 -- non-null only on a question
    answer_for  TEXT UNIQUE,             -- one automatic result, including failure or opt-out
    exhausted_seq INTEGER
);
CREATE INDEX IF NOT EXISTS project_thread ON project_messages(thread_id, created_seq);
CREATE INDEX IF NOT EXISTS pending_answers ON project_messages(created_seq)
    WHERE answer_for IS NOT NULL AND delivered=0 AND exhausted_seq IS NULL;
CREATE TABLE IF NOT EXISTS items (
    id          TEXT PRIMARY KEY,
    text        TEXT NOT NULL,
    refs        TEXT NOT NULL,           -- JSON list
    labels      TEXT NOT NULL,           -- sorted JSON list
    state       TEXT NOT NULL,           -- open | saved | held | in_packet | subsumed | dropped
    arc_id      TEXT,
    place       TEXT,                    -- stable stage key, after or side
    hands_on    INTEGER,
    start_now   INTEGER NOT NULL DEFAULT 0,
    save_on_return INTEGER NOT NULL DEFAULT 0,
    activated_seq INTEGER,               -- explicit early start or release, independent of capture age
    additions   TEXT NOT NULL DEFAULT '[]',
    packet_id   TEXT,
    subsumed_by TEXT,
    note        TEXT,                    -- hold, drop, completion or subsumption reason
    last_partial_merge_seq INTEGER,      -- delivered work survives retirement of the link
    split_completed_seq INTEGER,         -- item_completed or the outcome that finished a legacy split
    revisit_at  TEXT,                    -- UTC deadline of the current hold
    revisit_kind TEXT,                   -- interval | safety_net | explicit
    revisit_due_seq INTEGER,             -- item_revisit_due for this hold
    created_seq INTEGER NOT NULL,
    updated_seq INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS items_pending_revisit ON items(revisit_at)
    WHERE revisit_at IS NOT NULL AND revisit_due_seq IS NULL;
CREATE INDEX IF NOT EXISTS items_due_seq ON items(revisit_due_seq) WHERE revisit_due_seq IS NOT NULL;
CREATE INDEX IF NOT EXISTS items_saved ON items(created_seq) WHERE save_on_return = 1;
CREATE INDEX IF NOT EXISTS items_open_created ON items(created_seq) WHERE state = 'open';
CREATE TABLE IF NOT EXISTS hold_prerequisites (
    item_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    PRIMARY KEY (item_id, position)
);
CREATE TABLE IF NOT EXISTS packets (
    id            TEXT PRIMARY KEY,
    handle        TEXT NOT NULL UNIQUE,  -- short name for people, never reused (ids.short_handle)
    title         TEXT NOT NULL,
    size          TEXT NOT NULL,         -- S | M | L
    body_md       TEXT NOT NULL,
    item_ids      TEXT NOT NULL,         -- JSON list
    wiki_refs     TEXT NOT NULL,         -- JSON list
    rationale     TEXT NOT NULL,
    supersedes    TEXT,                  -- packet this proposal replaces
    replaced_by   TEXT,                  -- current replacement of an undecided proposal
    replaced_from TEXT,                  -- restorable state until the replacement gets a go
    moved_item_ids TEXT,
    builds_on     TEXT,                  -- parent packet id
    owned_branch  TEXT,                  -- remote PR branch created by dispatch
    owned_remote  TEXT,                  -- fingerprint of the single origin push URL
    landing       TEXT,                  -- JSON, reviewed path member and durable merge progress
    restack_job   TEXT,                  -- JSON, pinned lease, target and progress
    restack_note  TEXT,
    feedback_outcome TEXT,               -- answered | fixed | needs_decision | gap
    feedback_reply TEXT,                 -- latest reply, including on verification failure
    feedback_question TEXT,              -- decision or failure, actionable on an open PR
    check_fix     TEXT,                  -- JSON, current failures, consecutive sends and last diagnosis
    restack_attention INTEGER NOT NULL DEFAULT 0,
    base_branch   TEXT,                  -- current PR target
    base_commit   TEXT,                  -- inherited history of a stacked checkout
    start_commit  TEXT,                  -- original checkout, including unstacked runs
    context_version INTEGER,             -- context at run start, independent of later restacks
    state         TEXT NOT NULL,         -- see packet lifecycle in docs/spec.md
    shelved_seq   INTEGER,               -- packet_shelved carries the Git comparison points
    shelved_from  TEXT,
    shelved_at    TEXT,
    shelve_reason TEXT,
    shelf_place   TEXT,
    shelf_due_seq INTEGER,               -- arrival event, claimed separately by a Chief prompt
    hands_on      INTEGER NOT NULL DEFAULT 0,
    execution     TEXT NOT NULL,         -- handoff | attached
    merge_policy  TEXT,                  -- policy delivered at hand-off kickoff
    urgent        INTEGER NOT NULL,
    go_on_clear   INTEGER NOT NULL,      -- fast lane: Justin's go, pending the shaper's review
    review_note   TEXT,                  -- the shaper's review of an urgent packet
    worktree      TEXT,
    thread_id     TEXT,                  -- the implementer's agent thread or session
    awaiting_turn INTEGER NOT NULL DEFAULT 0, -- accepts held guidance until the first steering window
    steer_turn_id TEXT,                  -- turn currently owned by a hand-off dispatcher
    harness       TEXT NOT NULL DEFAULT 'codex',
    joined        INTEGER NOT NULL DEFAULT 0,
    route_wait    TEXT,                  -- approved, awaiting settings or checkout
    stop_reason   TEXT,
    handback      TEXT,                  -- JSON: review owner and continuation receipt
    question      TEXT,                  -- what a blocked run asks Justin
    blocked_seq   INTEGER,               -- identifies this particular stop, even after a restart
    blocked_turn_id TEXT,
    reply_deferred TEXT,                 -- why the resolved question still needs Justin
    decision_note TEXT,
    discussion_owner TEXT,               -- shaper after Justin's discuss, human after a fast-lane flag
    run_id        TEXT,
    run_started_at TEXT,
    route         TEXT DEFAULT 'default',  -- NULL for a legacy shaper pair
    implementer   TEXT NOT NULL DEFAULT '{{}}',  -- requested model and/or effort for packet kickoff
    model         TEXT,
    reasoning_effort TEXT,
    service_tier  TEXT,
    branch        TEXT,
    pr_url        TEXT,
    pr_head       TEXT,                  -- observed head of this PR at discovery or rebase
    pr_state      TEXT,                  -- observed GitHub state while awaiting harvest
    pr_conflicting INTEGER NOT NULL DEFAULT 0,  -- harvest observed DIRTY or CONFLICTING
    failure       TEXT,
    created_seq   INTEGER NOT NULL,
    revised_seq   INTEGER,               -- most recent revision to the brief
    revision_kept_go INTEGER NOT NULL DEFAULT 0,
    approved_seq  INTEGER,
    queue_front   INTEGER NOT NULL DEFAULT 0, -- ahead of dependency chains, still needs a lane
    queue_seq     INTEGER,               -- overrides the approval sequence for dispatch order
    updated_seq   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS packets_needing_you ON packets(id, state) WHERE {NEEDS_YOU};
CREATE INDEX IF NOT EXISTS packets_parent ON packets(builds_on) WHERE builds_on IS NOT NULL;
CREATE INDEX IF NOT EXISTS packets_state_review ON packets(state, go_on_clear);
CREATE TABLE IF NOT EXISTS item_packets (
    item_id     TEXT NOT NULL,
    packet_id   TEXT NOT NULL,
    created_seq INTEGER NOT NULL,        -- proposal or revision that added the item
    partial     INTEGER NOT NULL,
    retired_seq INTEGER,                 -- reshaped after reopening, or explicitly superseded
    PRIMARY KEY (item_id, packet_id)
);
CREATE INDEX IF NOT EXISTS item_packets_by_packet ON item_packets(packet_id);
CREATE TABLE IF NOT EXISTS restack_comments (
    seq       INTEGER PRIMARY KEY,
    packet_id TEXT NOT NULL,
    pr_url    TEXT NOT NULL,
    body      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kickoff_guidance (
    seq         INTEGER PRIMARY KEY,
    packet_id   TEXT NOT NULL,
    message     TEXT NOT NULL,
    run_id      TEXT,
    thread_id   TEXT,
    status      TEXT NOT NULL,
    reason      TEXT
);
CREATE INDEX IF NOT EXISTS kickoff_by_packet ON kickoff_guidance(packet_id, seq);
CREATE TABLE IF NOT EXISTS run_steers (
    seq         INTEGER PRIMARY KEY,
    packet_id   TEXT NOT NULL,
    run_id      TEXT NOT NULL,
    thread_id   TEXT NOT NULL,
    turn_id     TEXT,                    -- bound when the dispatcher opens the turn
    message     TEXT NOT NULL,
    status      TEXT NOT NULL,
    reason      TEXT,
    updated_seq INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS run_steers_pending ON run_steers(status, run_id, seq);
CREATE INDEX IF NOT EXISTS run_steers_recent ON run_steers(updated_seq);
CREATE INDEX IF NOT EXISTS steers_by_packet ON run_steers(packet_id, seq);
CREATE TABLE IF NOT EXISTS tensions (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    body        TEXT NOT NULL,
    item_ids    TEXT NOT NULL,           -- JSON list
    packet_id   TEXT,
    blocked_seq INTEGER UNIQUE,
    suggested_reply TEXT,
    state       TEXT NOT NULL,           -- open | resolved | shelved | withdrawn
    resolution  TEXT,
    created_seq INTEGER NOT NULL,
    updated_seq INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS tensions_by_state ON tensions(state);
CREATE TABLE IF NOT EXISTS packet_amendments (
    seq         INTEGER PRIMARY KEY,
    packet_id   TEXT NOT NULL,
    blocked_seq INTEGER UNIQUE,
    tension_id  TEXT NOT NULL,
    run_id      TEXT NOT NULL,
    answer      TEXT NOT NULL,
    reply       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS release_visions (
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    body TEXT NOT NULL,                 -- empty for duplicate headings
    PRIMARY KEY (path, name)
);
CREATE TABLE IF NOT EXISTS context_documents (
    path        TEXT PRIMARY KEY,
    content     TEXT,                    -- null after deletion, retaining the version
    description TEXT,
    updated_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS wiki_pages (
    path        TEXT PRIMARY KEY,
    content     TEXT NOT NULL,
    source_seqs TEXT NOT NULL,           -- JSON list
    updated_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS merge_watches (
    id          INTEGER PRIMARY KEY,
    packet_id   TEXT NOT NULL,
    pr_url      TEXT NOT NULL UNIQUE,
    started     TEXT NOT NULL,
    targets     TEXT NOT NULL,          -- immutable commits and the project branch
    pending     TEXT NOT NULL           -- unfinished sides and outstanding check identities
);
CREATE TABLE IF NOT EXISTS merge_failures (
    seq         INTEGER PRIMARY KEY,
    notice_seq  INTEGER NOT NULL,       -- one incident can span multiple landings
    pr_url      TEXT NOT NULL,
    sha         TEXT NOT NULL,
    check_key   TEXT NOT NULL,
    cleared_seq INTEGER,
    UNIQUE(sha, check_key)
);
CREATE INDEX IF NOT EXISTS open_merge_failures ON merge_failures(pr_url) WHERE cleared_seq IS NULL;
CREATE TABLE IF NOT EXISTS merge_records (
    seq            INTEGER PRIMARY KEY,  -- packet_merged, also the stable feed identity
    packet_id      TEXT NOT NULL,
    completion_seq INTEGER UNIQUE        -- NULL while pending, seq for inline records
);
CREATE INDEX IF NOT EXISTS packet_merges ON merge_records(packet_id, seq);
CREATE TABLE IF NOT EXISTS pending_deltas (
    seq        INTEGER PRIMARY KEY,      -- event supplying the completion
    packet_id  TEXT NOT NULL,
    pr_url     TEXT,
    completion TEXT NOT NULL,            -- JSON: the completion record for a merged packet
    wiki_delta TEXT NOT NULL             -- JSON list of page/change pairs
);
CREATE TABLE IF NOT EXISTS wiki_diffs (
    seq         INTEGER PRIMARY KEY,
    actor       TEXT NOT NULL,
    before_seq  INTEGER NOT NULL,
    changes     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wiki_gaps (
    seq       INTEGER PRIMARY KEY,       -- the gap_reported event
    page      TEXT NOT NULL,             -- the page that should have had it ('' if unsure)
    missing   TEXT NOT NULL,
    found_at  TEXT NOT NULL,             -- where the agent found it (file path, doc section)
    actor     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    role          TEXT NOT NULL,
    agent         TEXT,
    model         TEXT,
    effort        TEXT,
    subject       TEXT NOT NULL,         -- packet, question, or other role-specific subject
    base_commit   TEXT,
    context_version INTEGER,
    exit_code     INTEGER,
    duration_s    REAL,
    cost_usd      REAL,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    cache_read_tokens  INTEGER,
    cache_write_tokens INTEGER,
    num_turns     INTEGER,
    code_reads    INTEGER,
    recorded_seq  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_role_seq ON runs(role, recorded_seq);
CREATE TABLE IF NOT EXISTS chief_usage_receipts (
    id      TEXT PRIMARY KEY,
    counts  TEXT NOT NULL                -- JSON token counts for a response, empty object for a tool call
);
CREATE TABLE IF NOT EXISTS interventions (
    seq           INTEGER PRIMARY KEY,
    packet_id     TEXT NOT NULL,
    what_happened TEXT NOT NULL,
    why_premature TEXT NOT NULL,
    state         TEXT NOT NULL,
    note          TEXT,
    closed_by     TEXT
);
"""

# Table -> primary key columns, in the order used for snapshots and clearing.
# Bump when INDEX_SCHEMA or any handler changes what the index holds; stores
# with an older version rebuild their index from the log on open.
INDEX_VERSION = 64

INDEX_TABLES: dict[str, str] = {
    "project_arc": "id",
    "hands_on_sessions": "seq",
    "chief_sync": "id",
    "collection_state": "name",
    "context_candidates": "id",
    "research_questions": "id",
    "handins": "id",
    "project_messages": "id",
    "items": "id",
    "hold_prerequisites": "item_id, position",
    "packets": "id",
    "item_packets": "item_id, packet_id",
    "restack_comments": "seq",
    "tensions": "id",
    "packet_amendments": "seq",
    "kickoff_guidance": "seq",
    "run_steers": "seq",
    "context_documents": "path",
    "release_visions": "path, name",
    "wiki_pages": "path",
    "wiki_diffs": "seq",
    "merge_watches": "id",
    "merge_failures": "seq",
    "merge_records": "seq",
    "pending_deltas": "seq",
    "wiki_gaps": "seq",
    "runs": "run_id",
    "chief_usage_receipts": "id",
    "interventions": "seq",
}


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _list(value: Any) -> list:
    return list(value) if isinstance(value, (list, tuple)) else []


def _str(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _seq(value: Any) -> int | None:
    return value if type(value) is int and 0 < value < 2**63 else None


EXECUTIONS = ("handoff", "attached")


def _execution(value: Any) -> str:
    return value if value in EXECUTIONS else "handoff"


# -- handlers, one per event kind -------------------------------------------

Handler = Callable[[sqlite3.Connection, "Event"], None]
_HANDLERS: dict[str, Handler] = {}


def _on(*kinds: str) -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        for kind in kinds:
            _HANDLERS[kind] = fn
        return fn

    return register


def _set_packet(conn: sqlite3.Connection, e: Event, **cols: Any) -> None:
    if "state" in cols and cols["state"] != "approved":
        cols["route_wait"] = None
    if cols.get("state") in (*FINISHED_PACKET_STATES, "failed", "deferred", "shelved"):
        # A failure releases immediately. Later cleanup of that failure cannot release twice.
        conn.execute(f"""UPDATE project_arc SET opening_seq=? WHERE EXISTS (
            SELECT 1 FROM packets WHERE id=? AND {arcs.PACED_PACKET})""", (e.seq, e.subject))
    if "state" in cols and cols["state"] != "pr_open":
        cols["landing"] = None
    if cols.get("state") in ("merged", "abandoned", "dismissed", "shelved"):
        cols["handback"] = None
    elif cols.get("state") in ("pr_open", "merge_blocked"):
        # Ordinary terminal joins can discover a PR while Justin is still working.
        conn.execute("UPDATE packets SET handback=NULL WHERE id=? AND joined=0", (e.subject,))
    elif cols.get("state") in ("blocked", "failed"):
        # A later PR discovery must pass the same checks as the continuation.
        conn.execute("""UPDATE packets SET handback=?
                        WHERE id=? AND json_extract(handback,'$.stage') IN ('running','verify')""",
                     (_json({"stage": "verify", "asked": bool(e.payload.get("asked"))}), e.subject))
    terminal = cols.get("state") in ("failed", "merged", "abandoned", "dismissed")
    if "check_fix" not in cols and (terminal or cols.get("pr_head")):
        # Findings describe one open head. Keep the diagnosis across later
        # pushes and closure without displaying stale failures or requests.
        checks = _checks(conn, e)
        if terminal or checks["head"] != cols["pr_head"]:
            checks.update(head=cols.get("pr_head") or checks["head"], pending=not terminal, failed=[])
            if terminal:
                for key in ("attention", "attention_seq", "limited"):
                    checks.pop(key, None)
            cols["check_fix"] = _check_summary(checks)
    if cols.get("state") in ("blocked", "failed", "pr_open", "merge_blocked", "merged",
                             "rejected", "abandoned", "dismissed"):
        cols.update(awaiting_turn=0, steer_turn_id=None)
        reason = _str(e.payload.get("reason")) or f"packet became {cols['state']} before delivery"
        _end_pending_steers(conn, e, reason)
        # A closed parent can block a child before its kickoff. It can still be approved again.
        if e.payload.get("stop_reason") != "parent_closed":
            conn.execute("UPDATE kickoff_guidance SET status='undelivered', reason=? WHERE packet_id=?"
                         " AND status IN ('waiting','committed')", (reason, e.subject))
    sets = ", ".join(f"{c} = ?" for c in cols)
    conn.execute(
        f"UPDATE packets SET {sets}, updated_seq = ? WHERE id = ?",
        (*cols.values(), e.seq, e.subject),
    )
    if "state" in cols:
        _refresh_packet_items(conn, e)


def _end_pending_steers(conn: sqlite3.Connection, e: Event, reason: str) -> None:
    conn.execute("UPDATE run_steers SET status='undeliverable', reason=?, updated_seq=?"
                 " WHERE packet_id=? AND status='pending'", (reason, e.seq, e.subject))


def _set_item(conn: sqlite3.Connection, e: Event, item_id: str, *, revisit_at: str | None = None,
              revisit_kind: str | None = None, **cols: Any) -> None:
    if conn.execute("SELECT 1 FROM items WHERE id=? AND save_on_return=1", (item_id,)).fetchone():
        conn.execute("UPDATE project_arc SET seq=?", (e.seq,))
        if cols.get("state") in ("subsumed", "dropped") or cols.get("split_completed_seq"):
            cols["save_on_return"] = 0
        elif cols.get("state") == "open":
            cols.update(state="saved", activated_seq=None)
    # Every disposition replaces the previous hold, including a re-hold.
    conn.execute("DELETE FROM hold_prerequisites WHERE item_id = ?", (item_id,))
    sets = ", ".join(f"{c} = ?" for c in cols)
    conn.execute(
        f"UPDATE items SET {sets}, revisit_at = ?, revisit_kind = ?, revisit_due_seq = NULL, updated_seq = ? WHERE id = ?",
        (*cols.values(), revisit_at, revisit_kind, e.seq, item_id),
    )


def _string_set(value: Any) -> set[str]:
    return {s for s in _list(value) if isinstance(s, str)}


def _link_items(conn: sqlite3.Connection, e: Event, added: list[str]) -> None:
    partial = _string_set(e.payload.get("partial_item_ids"))
    for item_id in added:
        # Reshaping open intake starts a new attempt. While siblings are live,
        # only an explicit replacement retires an earlier part.
        conn.execute("""
            UPDATE item_packets SET retired_seq = ?
            WHERE item_id = ? AND retired_seq IS NULL AND (
                packet_id = (SELECT supersedes FROM packets WHERE id = ?)
                OR EXISTS (SELECT 1 FROM items WHERE id = ? AND state IN ('open', 'saved', 'held')))
        """, (e.seq, item_id, e.subject, item_id))
        conn.execute("""
            INSERT OR IGNORE INTO item_packets (item_id, packet_id, created_seq, partial)
            SELECT id, ?, ?, ? FROM items WHERE id = ?
        """, (e.subject, e.seq, item_id in partial, item_id))
        _set_item(conn, e, item_id, state="in_packet", packet_id=e.subject, split_completed_seq=None, start_now=0)
    # A revision can also split an existing member. Keep the original link sequence.
    for item_id in partial.difference(added):
        conn.execute("UPDATE item_packets SET partial = 1 WHERE item_id = ? AND packet_id = ?",
                     (item_id, e.subject))


def _refresh_packet_items(conn: sqlite3.Connection, e: Event) -> None:
    """Reconcile coverage on both stops and recoveries, including a late PR or join."""
    members = conn.execute("""
        SELECT i.id, i.state, i.packet_id, i.split_completed_seq
        FROM item_packets l JOIN items i ON i.id = l.item_id
        WHERE l.packet_id = ? AND i.state NOT IN ('subsumed', 'dropped')
    """, (e.subject,)).fetchall()
    for item_id, state, packet_id, completed_seq in members:
        links = conn.execute("""
            SELECT l.packet_id, p.state, l.partial, l.retired_seq FROM item_packets l JOIN packets p ON p.id = l.packet_id
            WHERE l.item_id = ? ORDER BY l.retired_seq IS NULL DESC, l.created_seq DESC
        """, (item_id,)).fetchall()
        latest, status, partial, _ = links[0]
        # Even a past attempt can become live again if Justin recovers a failed run.
        live = next((pid for pid, s, _, _ in links if s in LIVE_PACKET_STATES), None)
        if live:
            new_state, latest = "in_packet", live
        elif state == "held":
            continue
        elif partial:
            # Only historical outcomes could finish a split implicitly. Remember
            # that decision across later joins, PRs and stops just like an explicit one.
            if (not completed_seq and e.kind in COVERAGE_ENDINGS and "split_completion" not in e.payload
                    and all(s == "merged" for _, s, _, retired in links if retired is None)):
                completed_seq = e.seq
                conn.execute("UPDATE items SET split_completed_seq = ? WHERE id = ?", (e.seq, item_id))
            new_state = "in_packet" if completed_seq else "open"
        elif status in ("rejected", "abandoned"):
            # Keep the original projection for whole-item events, including the null pointer.
            new_state, latest = "open", None
        else:
            new_state = "in_packet"  # Whole-item failures and dismissals stay with the packet.
        if not live and not partial and status in ("merged", "dismissed"):
            if conn.execute("UPDATE items SET save_on_return=0 WHERE id=? AND save_on_return=1", (item_id,)).rowcount:
                conn.execute("UPDATE project_arc SET seq=?", (e.seq,))
        if (new_state, latest) != (state, packet_id):
            _set_item(conn, e, item_id, state=new_state, packet_id=latest)


@_on("candidate_added")
def _candidate_added(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute("""
        INSERT OR IGNORE INTO context_candidates (id, target, change, evidence, created_seq, updated_seq)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (e.subject, _str(p.get("target")), _str(p.get("change")), _json([p.get("evidence")]), e.seq, e.seq))


@_on("candidate_edited")
def _candidate_edited(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute("""
        UPDATE context_candidates SET target = COALESCE(?, target), change = COALESCE(?, change),
            evidence = CASE WHEN ? THEN json_insert(evidence, '$[#]', json(?)) ELSE evidence END,
            updated_seq = ? WHERE id = ?
    """, (_str(p.get("target")) or None, _str(p.get("change")) or None,
          "evidence" in p, _json(p.get("evidence")), e.seq, e.subject))


@_on("candidate_reviewed")
def _candidate_reviewed(conn: sqlite3.Connection, e: Event) -> None:
    outcome = _str(e.payload.get("outcome"))
    conn.execute("""
        UPDATE context_candidates SET state = ?, reviewed_at = ?, note = ?, updated_seq = ? WHERE id = ?
    """, ("open" if outcome == "kept" else outcome, e.ts, _str(e.payload.get("note")) or None, e.seq, e.subject))


@_on("candidate_merged")
def _candidate_merged(conn: sqlite3.Connection, e: Event) -> None:
    # Preserve each reason together with its trigger and refs, even across successive merges.
    duplicate = _str(e.payload.get("duplicate_id"))
    rows = dict(conn.execute("SELECT id, evidence FROM context_candidates WHERE id IN (?, ?)",
                             (e.subject, duplicate)))
    if len(rows) != 2:
        return
    combined = json.loads(rows[e.subject]) + json.loads(rows[duplicate])
    conn.execute("UPDATE context_candidates SET evidence = ?, updated_seq = ? WHERE id = ?",
                 (_json(combined), e.seq, e.subject))
    conn.execute("UPDATE context_candidates SET state = 'merged', merged_into = ?, updated_seq = ? WHERE id = ?",
                 (e.subject, e.seq, duplicate))


@_on("sync_scheduled", "sync_held", "sync_skipped")
def _sync_scheduled(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("""
        INSERT INTO chief_sync (id, next_at, last_held_at) VALUES (1, ?, ?)
        ON CONFLICT(id) DO UPDATE SET next_at = excluded.next_at, due = 0,
            last_held_at = COALESCE(excluded.last_held_at, chief_sync.last_held_at)
    """, (_str(e.payload.get("next_at")), e.ts if e.kind == "sync_held" else None))


@_on("sync_due")
def _sync_due(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("UPDATE chief_sync SET due = 1 WHERE next_at = ?", (_str(e.payload.get("next_at")),))


@_on("research_asked")
def _research_asked(conn: sqlite3.Connection, e: Event) -> None:
    message_id = _str(e.payload.get("message_id")) if e.actor == "system:project" else None
    if message_id:
        conn.execute("UPDATE handins SET state='researching' WHERE id=? AND state='pending'", (message_id,))
    conn.execute("INSERT OR IGNORE INTO research_questions (id, message_id, question, refs, agent, created_seq, updated_seq)"
                 " VALUES (?, ?, ?, ?, ?, ?, ?)", (e.subject, message_id, _str(e.payload.get("question")),
                 _json(_list(e.payload.get("refs"))), _str(e.payload.get("agent", "claude")), e.seq, e.seq))


@_on("research_started")
def _research_started(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute("UPDATE research_questions SET state='running', run_id=?, token_hash=?, expires_at=?, updated_seq=?"
                 " WHERE id=? AND state='queued'", (_str(p.get("run_id")), _str(p.get("token_hash")),
                 p.get("expires_at") if isinstance(p.get("expires_at"), (float, int)) else None, e.seq, e.subject))


@_on("research_reported")
def _research_reported(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("UPDATE research_questions SET report=?, updated_seq=? WHERE id=? AND state='running'"
                 " AND report IS NULL", (_json(e.payload), e.seq, e.subject))


@_on("research_finished")
def _research_finished(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("UPDATE research_questions SET state=?, reason=?, token_hash=NULL, expires_at=NULL, updated_seq=?"
                 " WHERE id=? AND state='running'", (_str(e.payload.get("state")), _str(e.payload.get("reason")) or None,
                 e.seq, e.subject))


@_on("collection_checked")
def _collection_checked(conn: sqlite3.Connection, e: Event) -> None:
    problem = _str(e.payload.get("problem")) or None
    success = None if problem or e.payload.get("disabled") else e.ts
    notice = e.seq if problem and e.payload.get("notify") else None
    conn.execute("""
        INSERT INTO collection_state(name, last_success, failures, problem, notice_seq)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(name) DO UPDATE SET
            last_success=coalesce(excluded.last_success, last_success),
            failures=CASE WHEN excluded.problem IS NULL THEN 0 ELSE failures+1 END,
            problem=excluded.problem,
            notice_seq=CASE WHEN excluded.problem IS NOT NULL THEN coalesce(notice_seq, excluded.notice_seq) END
    """, (e.subject, success, int(bool(problem)), problem, notice))


@_on("project_message_created")
def _project_message(conn: sqlite3.Connection, e: Event) -> None:
    origin = e.payload.get("project_message")
    if not isinstance(origin, dict):
        return
    incoming = e.kind == "handin_received"
    question = origin.get("question") is True and origin.get("reply_to") is None
    answer = origin.get("answer") if e.actor == "system:project" else None
    parent = _str(origin.get("reply_to")) if answer in ("answered", "failed", "waiting") else None
    inserted = conn.execute("""
        INSERT OR IGNORE INTO project_messages
            (id, thread_id, request_id, created_seq, delivered, question_state, answer_for)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (e.subject, _str(origin.get("thread_id")), _str(e.payload.get("request_id")) or None,
          e.seq, int(incoming), "waiting" if question else None, parent))
    if not parent or not inserted.rowcount:
        return
    # A return receipt also proves delivery if the sender lost its confirmation.
    conn.execute("UPDATE project_messages SET question_state=?, delivered=1, error=NULL"
                 " WHERE id=? AND question_state IS NOT NULL", (answer, parent))
    if incoming:
        conn.execute("UPDATE handins SET state='update' WHERE id=?", (e.subject,))
    else:
        deadline = _str(e.payload.get("attachment_cleanup_at")) or None
        conn.execute("UPDATE handins SET state=?, attachment_cleanup_at=?, cleanup_seq=?"
                     " WHERE id=? AND state='researching'",
                     ("answered" if answer == "answered" else "pending", deadline, e.seq if deadline else None, parent))
        if answer == "waiting":
            conn.execute("UPDATE research_questions SET state='skipped', updated_seq=?"
                         " WHERE message_id=? AND state='queued'", (e.seq, parent))


@_on("project_message_result")
def _project_message_result(conn: sqlite3.Connection, e: Event) -> None:
    exhausted = e.seq if e.payload.get("exhausted") is True else None
    conn.execute("""UPDATE project_messages SET delivered=?, error=?, exhausted_seq=?
                    WHERE id=? AND request_id IS NOT NULL AND delivered=0""",
                 (int(e.payload.get("delivered") is True), _str(e.payload.get("error")) or None, exhausted, e.subject))
    if exhausted:
        conn.execute("""UPDATE handins SET state='pending', attachment_cleanup_at=NULL, cleanup_seq=NULL
                        WHERE state='answered' AND id=(SELECT answer_for FROM project_messages WHERE exhausted_seq=?)""",
                     (e.seq,))


@_on("handin_received")
def _handin_received(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute("INSERT OR IGNORE INTO handins (id, summary, source, body, refs, labels, created_seq)"
                 " VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (e.subject, _str(p.get("summary")), _str(p.get("source")), _str(p.get("body")),
                  _json(_list(p.get("refs"))), _json(sorted(_string_set(p.get("labels")))), e.seq))
    if e.actor == "system:project":
        _project_message(conn, e)
    if collection := _str(p.get("collection")):
        conn.execute("""INSERT INTO collection_state(name, last_receipt) VALUES (?, ?)
                        ON CONFLICT(name) DO UPDATE SET last_receipt=excluded.last_receipt""",
                     (collection, e.seq))


@_on("handin_dismissed", "handin_referenced")
def _handin_reviewed(conn: sqlite3.Connection, e: Event) -> None:
    state = "reference" if e.kind == "handin_referenced" else "dismissed"
    deadline = _str(e.payload.get("attachment_cleanup_at")) or None
    conn.execute("""
        UPDATE handins SET state=?, reason=?, note=?, attachment_cleanup_at=?, cleanup_seq=?
        WHERE id=? AND state='pending'
    """, (state, _str(e.payload.get("reason")) or None, _str(e.payload.get("note")) or None,
          deadline, e.seq if deadline else None, e.subject))


@_on("handin_pin_changed")
def _handin_pin_changed(conn: sqlite3.Connection, e: Event) -> None:
    pinned = e.payload.get("pinned")
    if type(pinned) is not bool:
        return
    deadline = _str(e.payload.get("attachment_cleanup_at")) or None
    conn.execute("UPDATE handins SET pinned=?, attachment_cleanup_at=?, cleanup_seq=? WHERE id=?",
                 (pinned, deadline, e.seq if deadline else None, e.subject))


@_on("arc_progressed")
def _arc_progressed(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("""UPDATE project_arc SET plan=json_set(plan, '$.progress', ?, '$.unknowns', ?), seq=?
                    WHERE json_extract(plan, '$.id')=?""",
                 (_str(e.payload.get("progress")), _str(e.payload.get("unknowns")), e.seq, e.subject))


@_on("arc_changed")
def _arc(conn: sqlite3.Connection, e: Event) -> None:
    if e.payload.get("action") == "finish":
        conn.execute("DELETE FROM hands_on_sessions")
        conn.execute("DELETE FROM project_arc")
    elif isinstance(plan := e.payload.get("plan"), dict):
        old, _ = arcs.read(conn)
        if (not old or old.get("id") != plan.get("id") or old.get("vision") != plan.get("vision")
                or old.get("vision_path") != plan.get("vision_path")):
            conn.execute("UPDATE project_arc SET vision_seq=0")
        conn.execute("""
            INSERT INTO project_arc(id, plan, seq) VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET plan=excluded.plan, seq=excluded.seq
        """, (_json(plan), e.seq))
        conn.execute("UPDATE project_arc SET side_since=0, side_count=0")
        if e.payload.get("action") == "replace":
            conn.execute("UPDATE project_arc SET opening_seq=0")


@_on("hands_on_started")
def _hands_on_started(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("INSERT INTO hands_on_sessions VALUES (?, ?)", (e.seq, _str(e.payload.get("title"))))


@_on("hands_on_finished")
def _hands_on_finished(conn: sqlite3.Connection, e: Event) -> None:
    if conn.execute("DELETE FROM hands_on_sessions WHERE seq=?", (_seq(e.payload.get("start_seq")),)).rowcount:
        conn.execute("UPDATE project_arc SET opening_seq=?", (e.seq,))


@_on("item_moved")
def _item_moved(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    saved = p.get("saved") is True
    start = p.get("start") is True
    active = not saved or start
    # A move can also redirect the fallback of an active delivery. Never
    # disturb a packet, hold sequence, release snapshot or deadline here.
    conn.execute("""
        UPDATE items SET arc_id=?, place=?, save_on_return=?,
            state=CASE WHEN state IN ('open','saved') THEN ? ELSE state END,
            activated_seq=CASE WHEN NOT ? THEN NULL WHEN state='saved' OR (state='open' AND start_now=0 AND ?)
                               THEN ? ELSE activated_seq END,
            updated_seq=CASE WHEN state IN ('open','saved') THEN ? ELSE updated_seq END
        WHERE id=?
    """, (_str(p.get("arc_id")) or None, _str(p.get("place")) or None, saved,
          "open" if active else "saved", active, start, e.seq, e.seq, e.subject))
    if type(p.get("hands_on")) is bool:
        conn.execute("UPDATE items SET hands_on=? WHERE id=?", (p["hands_on"], e.subject))
    if not p.get("plan_change"):
        conn.execute("UPDATE items SET start_now=? WHERE id=?", (start, e.subject))
    conn.execute("UPDATE project_arc SET seq=?", (e.seq,))


@_on("item_appended")
def _item_appended(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("UPDATE items SET additions=json_insert(additions, '$[#]', ?), updated_seq=? WHERE id=?",
                 (_str(e.payload.get("text")), e.seq, e.subject))
    conn.execute("UPDATE project_arc SET seq=?", (e.seq,))


@_on("item_added")
def _item_added(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    labels = sorted(_string_set(p.get("labels")))
    inserted = conn.execute(
        "INSERT OR IGNORE INTO items (id, text, refs, labels, state, arc_id, place, save_on_return, created_seq, updated_seq)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (e.subject, _str(p.get("text")), _json(_list(p.get("refs"))), _json(labels),
         "saved" if p.get("saved") is True else "open", _str(p.get("arc_id")) or None,
         _str(p.get("place")) or None, p.get("saved") is True, e.seq, e.seq),
    )
    if inserted.rowcount and type(p.get("hands_on")) is bool:
        conn.execute("UPDATE items SET hands_on=? WHERE id=?", (p["hands_on"], e.subject))
    if inserted.rowcount and p.get("saved") is True:
        conn.execute("UPDATE project_arc SET seq=?", (e.seq,))
    if inserted.rowcount and isinstance(p.get("handin_id"), str):
        conn.execute("UPDATE handins SET state='accepted', item_id=? WHERE id=? AND state='pending'",
                     (e.subject, p["handin_id"]))


@_on("item_labels_changed")
def _item_labels_changed(conn: sqlite3.Connection, e: Event) -> None:
    row = conn.execute("SELECT labels FROM items WHERE id = ?", (e.subject,)).fetchone()
    if row is None:
        return
    labels = set(json.loads(row[0]))
    labels.update(_string_set(e.payload.get("added")))
    labels.difference_update(_string_set(e.payload.get("removed")))
    # updated_seq drives the shaper's idle clock. A label edit is metadata only.
    conn.execute("UPDATE items SET labels = ? WHERE id = ?", (_json(sorted(labels)), e.subject))


@_on("packet_routed")
def _packet_route(conn: sqlite3.Connection, e: Event) -> None:
    choice = e.payload.get("implementer")
    route = e.payload.get("route")
    if route == "default" or valid_route_name(route):
        _set_packet(conn, e, route=route, implementer="{}")
    elif isinstance(choice, dict):
        # Only a chief decision or packet_route can pin settings explicitly.
        route = "pinned" if e.kind in ("packet_routed", "packet_go") else None
        _set_packet(conn, e, route=route if choice else "default", implementer=_json(choice))


@_on("packet_proposed")
def _packet_proposed(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    item_ids = [i for i in _list(p.get("item_ids")) if isinstance(i, str)]
    if conn.execute("SELECT 1 FROM packets WHERE id = ?", (e.subject,)).fetchone():
        return
    # The handle is chosen when the packet is proposed and recorded in the event;
    # packets proposed before handles existed get one derived in log order.
    taken = {r[0] for r in conn.execute("SELECT handle FROM packets")}
    handle = _str(p.get("handle"))
    if not is_handle(handle) or handle in taken:
        handle = short_handle(e.subject, taken)
    conn.execute(
        "INSERT INTO packets (id, handle, title, size, body_md, item_ids, wiki_refs,"
        " rationale, supersedes, builds_on, state, execution, urgent, go_on_clear, created_seq, updated_seq)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?, ?, ?, ?)",
        (
            e.subject,
            handle,
            _str(p.get("title")),
            _str(p.get("size"), "M"),
            _str(p.get("body_md")),
            _json(item_ids),
            _json(_list(p.get("wiki_refs"))),
            _str(p.get("rationale")),
            _str(p.get("supersedes")) or None,
            _str(p.get("builds_on")) or None,
            _execution(p.get("execution")),
            1 if p.get("urgent") is True and p.get("go_on_clear") is True else 0,
            1 if p.get("go_on_clear") is True else 0,
            e.seq,
            e.seq,
        ),
    )
    if p.get("hands_on") is True:
        conn.execute("UPDATE packets SET hands_on=1 WHERE id=?", (e.subject,))
    _packet_route(conn, e)
    _link_items(conn, e, item_ids)
    # Only new events with an explicit prior state retire an undecided packet.
    # Preserve notes, discussion ownership and guidance for a possible no-go.
    if p.get("replaces_state") in ("proposed", "discuss", "deferred"):
        old = replace(e, subject=_str(p.get("supersedes")))
        _set_packet(conn, old, state="abandoned", replaced_by=e.subject, replaced_from=p["replaces_state"])


@_on("packet_revised", "packet_revised_after_go", "packet_reproposed_after_go")
def _packet_revised(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    row = conn.execute("SELECT item_ids, approved_seq, go_on_clear FROM packets WHERE id = ?", (e.subject,)).fetchone()
    if row is None:
        return
    items, approved_seq, go_on_clear = row
    added = [i for i in _list(p.get("added_item_ids")) if isinstance(i, str)]
    kept_go = e.kind == "packet_revised_after_go"
    _set_packet(
        conn, e, state="approved" if kept_go else "proposed", revision_kept_go=int(kept_go),
        body_md=_str(p.get("body_md")), rationale=_str(p.get("rationale")),
        item_ids=_json(json.loads(items) + added), revised_seq=e.seq, discussion_owner=None,
        approved_seq=None if e.kind == "packet_reproposed_after_go" else approved_seq,
        go_on_clear=go_on_clear if kept_go else 0,
        **({"hands_on": 1} if p.get("hands_on") is True else {}),
        **({"builds_on": _str(p["builds_on"]) or None} if "builds_on" in p else {}),
    )
    _packet_route(conn, e)
    _link_items(conn, e, added)


@_on("tension_opened")
def _tension_opened(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute(
        "INSERT OR IGNORE INTO tensions (id, title, body, item_ids, packet_id, blocked_seq,"
        " suggested_reply, state, created_seq, updated_seq) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
        (
            e.subject,
            _str(p.get("title")),
            _str(p.get("body")),
            _json(_list(p.get("item_ids"))),
            _str(p.get("packet_id")) or None,
            _seq(p.get("blocked_seq")),
            _str(p.get("suggested_reply")) or None,
            e.seq,
            e.seq,
        ),
    )


@_on("tension_resolved")
def _tension_resolved(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute(
        "UPDATE tensions SET state = 'resolved', resolution = ?, updated_seq = ? WHERE id = ?",
        (_str(e.payload.get("resolution")), e.seq, e.subject),
    )


@_on("packet_amended")
def _packet_amended(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute(
        "INSERT OR IGNORE INTO packet_amendments (seq, packet_id, blocked_seq, tension_id, run_id, answer, reply)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (e.seq, e.subject, _seq(p.get("blocked_seq")), _str(p.get("tension_id")),
         _str(p.get("run_id")), _str(p.get("answer")), _str(p.get("reply"))),
    )
    conn.execute("UPDATE packets SET updated_seq = ? WHERE id = ?", (e.seq, e.subject))


@_on("check_in_reply")
def _check_in_reply(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("""UPDATE packets SET updated_seq=?, handback=json_set(handback,'$.reply',json(?),
                        '$.after_turn',?)
                    WHERE id=? AND joined=1 AND state='blocked' AND stop_reason='check_in'""",
                 (e.seq, _json(e.payload), e.payload.get("previous_turn"), e.subject))


@_on("run_handback_requested")
def _handback_requested(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="blocked", joined=1, blocked_seq=e.seq, reply_deferred=None,
                stop_reason="handback", blocked_turn_id=_str(e.payload.get("turn_id")),
                question="Review complete · waiting for Codex and any terminal to release the thread and a free lane",
                handback=_json({"stage": "queued", "seq": e.seq, "run_id": _str(e.payload.get("run_id"))}))


@_on("run_resumed")
def _run_resumed(conn: sqlite3.Connection, e: Event) -> None:
    if e.payload.get("handback"):
        conn.execute("""UPDATE packets SET handback=json_set(handback,'$.stage','running'),
                          pr_url=coalesce(?,pr_url), branch=coalesce(?,branch), failure=NULL
                        WHERE id=?""", (e.payload.get("pr_url"), e.payload.get("branch"), e.subject))
    _set_packet(conn, e, state="running", run_id=_str(e.payload.get("run_id")), run_started_at=e.ts,
                joined=0, awaiting_turn=1, steer_turn_id=None, stop_reason=None, question=None,
                model=None, reasoning_effort=None, service_tier=None)


@_on("guidance_added")
def _guidance_added(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("INSERT INTO kickoff_guidance(seq,packet_id,message,status) VALUES (?,?,?,'waiting')",
                 (e.seq, e.subject, _str(e.payload.get("message"))))


@_on("guidance_edited", "guidance_withdrawn")
def _guidance_changed(conn: sqlite3.Connection, e: Event) -> None:
    # A request sequence belongs to exactly one queue. Never touch the packet's dispatch claim.
    seq = _seq(e.payload.get("seq"))
    field, value = ("message", _str(e.payload.get("message"))) if e.kind == "guidance_edited" else ("status", "withdrawn")
    conn.execute(f"UPDATE kickoff_guidance SET {field}=? WHERE seq=? AND packet_id=? AND status='waiting'",
                 (value, seq, e.subject))
    conn.execute(f"UPDATE run_steers SET {field}=?, updated_seq=? WHERE seq=? AND packet_id=? AND status='pending'",
                 (value, e.seq, seq, e.subject))


@_on("kickoff_guidance_status")
def _kickoff_status(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("UPDATE kickoff_guidance SET status=?, reason=? WHERE packet_id=? AND run_id=?"
                 " AND status IN ('committed','sending','unconfirmed')",
                 (_str(e.payload.get("status")), _str(e.payload.get("reason")) or None,
                  e.subject, _str(e.payload.get("run_id"))))


@_on("run_steering_opened", "run_steering_closed")
def _steering_window(conn: sqlite3.Connection, e: Event) -> None:
    turn = _str(e.payload.get("turn_id")) if e.kind == "run_steering_opened" else None
    run = _str(e.payload.get("run_id"))
    conn.execute("UPDATE packets SET awaiting_turn=0, steer_turn_id=? WHERE id=? AND run_id=?",
                 (turn, e.subject, run))
    if turn:
        conn.execute("UPDATE run_steers SET turn_id=? WHERE packet_id=? AND run_id=?"
                     " AND turn_id IS NULL AND status='pending'", (turn, e.subject, run))


@_on("run_steer_requested")
def _steer_requested(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute("INSERT INTO run_steers(seq,packet_id,run_id,thread_id,turn_id,message,status,updated_seq)"
                 " VALUES (?,?,?,?,?,?,'pending',?)",
                 (e.seq, e.subject, _str(p.get("run_id")), _str(p.get("thread_id")), _str(p.get("turn_id")) or None,
                  _str(p.get("message")), e.seq))


@_on("run_steer_sending", "run_steer_result")
def _steer_status(conn: sqlite3.Connection, e: Event) -> None:
    status = "sending" if e.kind == "run_steer_sending" else _str(e.payload.get("status"))
    conn.execute("UPDATE run_steers SET status=?, reason=?, updated_seq=? WHERE seq=? AND packet_id=?",
                 (status, _str(e.payload.get("reason")) or None, e.seq, _seq(e.payload.get("steer_seq")), e.subject))


@_on("packet_shelved")
def _packet_shelved(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="shelved", shelved_from=_str(e.payload.get("from_state")),
                shelved_seq=e.seq, shelved_at=e.ts, shelve_reason=_str(e.payload.get("reason")),
                shelf_place=_str(e.payload.get("place")) or None, shelf_due_seq=None)
    conn.execute("UPDATE project_arc SET seq=?", (e.seq,))
    # A hand-off can already have a shaper question in the Inbox when Justin joins it.
    conn.execute("UPDATE tensions SET state='shelved', updated_seq=? WHERE packet_id=? AND state='open'",
                 (e.seq, e.subject))


@_on("shelf_moved")
def _shelf_moved(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, shelf_place=_str(e.payload.get("place")) or None,
                shelf_due_seq=e.seq if e.payload.get("arrived") else None)
    conn.execute("UPDATE project_arc SET seq=?", (e.seq,))


@_on("run_joined")
def _run_joined(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("UPDATE packets SET restack_job=NULL WHERE id=? AND json_extract(restack_job,'$.kind')='check_fix'"
                 " AND json_extract(restack_job,'$.sending') IS NULL", (e.subject,))
    # Joining withdraws the unsubmitted part of this approval, including
    # other members of the same stack. An outstanding submission still needs reconciliation.
    conn.execute("""UPDATE packets SET landing=NULL, updated_seq=?
        WHERE json_extract(landing,'$.seq')=(SELECT json_extract(landing,'$.seq') FROM packets WHERE id=?)
          AND json_extract(landing,'$.stage') NOT IN ('submitted','confirmed')""", (e.seq, e.subject))
    at_stop = conn.execute("SELECT 1 FROM packets WHERE id=? AND state='blocked' AND stop_reason='check_in'",
                           (e.subject,)).fetchone()
    review = ({"stage": "user", "after_turn": e.payload.get("after_turn")}
              if at_stop or e.payload.get("after_turn") else None)
    _set_packet(conn, e, joined=1, awaiting_turn=0, handback=_json(review) if review else None)
    _end_pending_steers(conn, e, "Justin joined the thread before delivery")
    # A return starts with a recap. Keep even the exact waiting stop until
    # Justin continues it. A joined hand-off now counts as hands-on too.
    if shelf := _seq(e.payload.get("shelved_seq")):
        conn.execute("""UPDATE packets SET state=shelved_from, shelved_from=NULL, shelved_seq=NULL,
                            shelved_at=NULL, shelve_reason=NULL, shelf_place=NULL, shelf_due_seq=NULL,
                            hands_on=(execution='handoff' OR hands_on)
                        WHERE id=? AND state='shelved' AND shelved_seq=?""", (e.subject, shelf))
        conn.execute("UPDATE tensions SET state='open', updated_seq=? WHERE packet_id=? AND state='shelved'",
                     (e.seq, e.subject))
        conn.execute("UPDATE project_arc SET seq=?", (e.seq,))
        return  # Live coverage on both sides.
    if at_stop:
        return
    # A terminal or PR thread can be reopened without changing the packet's outcome.
    conn.execute("""UPDATE packets SET state='running', question=NULL, failure=NULL, blocked_seq=NULL,
                        blocked_turn_id=NULL, reply_deferred=NULL, stop_reason=NULL
                    WHERE id=? AND state IN ('running','blocked','failed')""", (e.subject,))
    _refresh_packet_items(conn, e)


@_on("run_reply_deferred")
def _run_reply_deferred(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, reply_deferred=_str(e.payload.get("reason")))


@_on("item_held")
def _item_held(conn: sqlite3.Connection, e: Event) -> None:
    deadline = _str(e.payload.get("revisit_at")) or None
    _set_item(conn, e, e.subject, state="held", note=_str(e.payload.get("reason")),
              revisit_at=deadline, revisit_kind=_str(e.payload.get("revisit_kind"), "interval") if deadline else None)
    for position, link in enumerate(_list(e.payload.get("prerequisites"))):
        if isinstance(link, dict) and link.get("kind") in ("item", "packet") and _str(link.get("id")):
            conn.execute("INSERT INTO hold_prerequisites (item_id, position, kind, target_id)"
                         " SELECT id, ?, ?, ? FROM items WHERE id = ?",
                         (position, link["kind"], link["id"], e.subject))


@_on("item_revisit_due")
def _item_revisit_due(conn: sqlite3.Connection, e: Event) -> None:
    hold_seq = e.payload.get("hold_seq")
    if type(hold_seq) is not int or not 0 < hold_seq < e.seq:
        return
    conn.execute("UPDATE items SET revisit_due_seq = ? WHERE id = ? AND updated_seq = ?"
                 " AND state = 'held' AND revisit_at IS NOT NULL AND revisit_due_seq IS NULL",
                 (e.seq, e.subject, hold_seq))


@_on("hold_review_requested")
def _hold_review_requested(conn: sqlite3.Connection, e: Event) -> None:
    # Classifying an existing deadline must not restart its clock or clear a due notice.
    for seq in _list(e.payload.get("explicit_seqs")):
        conn.execute("UPDATE items SET revisit_kind = 'explicit' WHERE state = 'held' AND updated_seq = ?",
                     (_seq(seq),))


@_on("item_dropped")
def _item_dropped(conn: sqlite3.Connection, e: Event) -> None:
    _set_item(conn, e, e.subject, state="dropped", note=_str(e.payload.get("reason")))


@_on("item_completed")
def _item_completed(conn: sqlite3.Connection, e: Event) -> None:
    _set_item(conn, e, e.subject, state="in_packet", split_completed_seq=e.seq, note=_str(e.payload.get("reason")))


@_on("item_subsumed")
def _item_subsumed(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    _set_item(
        conn,
        e,
        e.subject,
        state="subsumed",
        subsumed_by=_str(p.get("by")),
        note=_str(p.get("rationale")),
    )


@_on("packet_go")
def _packet_go(conn: sqlite3.Connection, e: Event) -> None:
    _packet_route(conn, e)
    conn.execute("""UPDATE packets SET replaced_from=NULL
                    WHERE id=(SELECT supersedes FROM packets WHERE id=?) AND replaced_by=?""", (e.subject, e.subject))
    _set_packet(conn, e, state="approved", approved_seq=e.seq, queue_seq=None, queue_front=0,
                decision_note=_str(e.payload.get("note")) or None)
    if e.payload.get("execution") in EXECUTIONS:
        _set_packet(conn, e, execution=e.payload["execution"], hands_on=0)


@_on("packet_cleared")
def _packet_cleared(conn: sqlite3.Connection, e: Event) -> None:
    """The shaper cleared an urgent packet. Justin's conditional go now stands."""
    conn.execute(
        "UPDATE packets SET state = 'approved', approved_seq = ?, queue_seq = NULL"
        " WHERE id = ? AND go_on_clear = 1 AND state = 'proposed'",
        (e.seq, e.subject),
    )
    _set_packet(conn, e, review_note=_str(e.payload.get("note")) or None)


@_on("packet_reprioritized")
def _packet_reprioritized(conn: sqlite3.Connection, e: Event) -> None:
    action = e.payload.get("action")
    if action in ("urgent", "not-urgent"):
        _set_packet(conn, e, urgent=int(action == "urgent"))
    elif action == "run-next":
        # Each new front slot precedes even earlier Run next decisions.
        _set_packet(conn, e, queue_front=1, queue_seq=-e.seq)
    elif "before" in e.payload:
        target = conn.execute(f"SELECT {QUEUE_KEY}, queue_front, urgent FROM packets WHERE id = ?"
                              " AND EXISTS (SELECT 1 FROM packets WHERE id = ?)",
                              (_str(e.payload["before"]), e.subject)).fetchone()
        if target is None:
            return
        position, front, urgent = target
        # Make an integer slot. A move advances existing keys by at most one,
        # so the next approval event always sorts after the current keys.
        # Include startup claims since a minor revision can return one to approved.
        conn.execute(f"UPDATE packets SET queue_seq = {QUEUE_KEY} + 1"
                     f" WHERE state IN ('approved', 'queued') AND {QUEUE_KEY} >= ?", (position,))
        if action == "before":
            _set_packet(conn, e, queue_seq=position, queue_front=front)
        else:
            # Old moves copied the target's priority, including an implicit clear.
            _legacy_priority(conn, e, bool(front or urgent), queue_seq=position)
    elif type(e.payload.get("urgent")) is bool:
        _legacy_priority(conn, e, e.payload["urgent"])


def _legacy_priority(conn: sqlite3.Connection, e: Event, front: bool, **position: int) -> None:
    # A bare urgent flag could mean Run next. Keep that group's original
    # queue keys, but only a fast-lane proposal can already own an extra lane.
    if not front:
        position["urgent"] = 0
    _set_packet(conn, e, queue_front=int(front), **position)


@_on("packet_flagged")
def _packet_flagged(conn: sqlite3.Connection, e: Event) -> None:
    """The shaper flagged an urgent packet: it goes back to Justin as discuss."""
    conn.execute(
        "UPDATE packets SET state='discuss', discussion_owner='human' WHERE id=? AND state='proposed'",
        (e.subject,),
    )
    _set_packet(conn, e, go_on_clear=0, review_note=_str(e.payload.get("note")) or None)


@_on("packet_discuss")
def _packet_discuss(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="discuss", discussion_owner="shaper", decision_note=_str(e.payload.get("note")) or None)


@_on("packet_deferred", "packet_undeferred")
def _packet_deferral(conn: sqlite3.Connection, e: Event) -> None:
    state = "deferred" if e.kind == "packet_deferred" else "proposed"
    _set_packet(conn, e, state=state, decision_note=_str(e.payload.get("note")) or None,
                discussion_owner=None, go_on_clear=0)


@_on("packet_no_go")
def _packet_no_go(conn: sqlite3.Connection, e: Event) -> None:
    old = conn.execute("""SELECT p.id, p.item_ids, p.replaced_from, n.created_seq
        FROM packets n JOIN packets p ON p.id=n.supersedes
        WHERE n.id=? AND p.replaced_by=n.id AND p.replaced_from IS NOT NULL""", (e.subject,)).fetchone()
    if old:
        pid, members, state, since = old
        # Keep existing split siblings. A later delivery or final disposition
        # takes precedence over bringing the original membership back.
        moved = [r[0] for r in conn.execute(f"""
            SELECT i.id FROM items i JOIN item_packets l ON i.id=l.item_id
            WHERE l.packet_id=? AND (i.state IN ('subsumed','dropped') OR i.split_completed_seq IS NOT NULL
              OR EXISTS (SELECT 1 FROM item_packets x JOIN packets p ON p.id=x.packet_id
                         WHERE x.item_id=i.id AND x.packet_id!=? AND x.created_seq>?
                         AND (p.state IN {LIVE_PACKET_STATES} OR p.state='merged')))
            ORDER BY i.created_seq""", (pid, e.subject, since))]
        for item in moved:
            conn.execute("DELETE FROM item_packets WHERE packet_id=? AND item_id=?", (pid, item))
        conn.execute("UPDATE item_packets SET retired_seq=NULL WHERE packet_id=?", (pid,))
        conn.execute("""UPDATE item_packets SET retired_seq=? WHERE packet_id=? AND item_id IN
                        (SELECT item_id FROM item_packets WHERE packet_id=?)""", (e.seq, e.subject, pid))
        restored = replace(e, subject=pid)
        _set_packet(conn, restored, state=state, replaced_by=None, replaced_from=None,
                    item_ids=_json([i for i in json.loads(members) if i not in moved]), moved_item_ids=_json(moved))
        _restore_guidance(conn, restored)
    _set_packet(conn, e, state="rejected", decision_note=_str(e.payload.get("note")) or None)


@_on("packet_dismissed")
def _packet_dismissed(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="dismissed", decision_note=_str(e.payload.get("note")) or None)


@_on("packet_retried")
def _packet_retried(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="approved", failure=None)
    _restore_guidance(conn, e)


@_on("packet_route_waiting", "packet_checkout_waiting")
def _packet_waiting(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="approved", route_wait=_str(e.payload.get("reason")))


@_on("packet_queued")
def _packet_queued(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    _set_packet(conn, e, state="queued")
    _restore_guidance(conn, e)
    if p.get("worktree"):
        _set_packet(conn, e, worktree=_str(p.get("worktree")))
    if p.get("branch"):
        _set_packet(conn, e, branch=_str(p.get("branch")))


def _restore_guidance(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("UPDATE kickoff_guidance SET status='waiting', reason=NULL, run_id=NULL, thread_id=NULL"
                 " WHERE packet_id=? AND status='undelivered'", (e.subject,))


@_on("run_recorded")
def _run_recorded(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload

    def num(key: str, kind: type) -> Any:
        v = p.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        if kind is int:
            return int(v) if isinstance(v, int) and -(2**63) < v < 2**63 else None
        return float(v)

    conn.execute(
        "INSERT OR REPLACE INTO runs (run_id, role, subject, exit_code, duration_s, cost_usd,"
        " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, num_turns, code_reads,"
        " base_commit, context_version, recorded_seq, agent, model, effort)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            _str(p.get("run_id")) or f"seq{e.seq}",
            _str(p.get("role")),
            e.subject,
            num("exit_code", int),
            num("duration_s", float),
            num("cost_usd", float),
            num("input_tokens", int),
            num("output_tokens", int),
            num("cache_read_tokens", int),
            num("cache_write_tokens", int),
            num("num_turns", int),
            num("code_reads", int),
            _str(p.get("base_commit")) or None,
            num("context_version", int),
            e.seq,
            _str(p.get("agent", "claude" if p.get("role") == "research" else "")) or None,
            _str(p.get("model")) or None,
            _str(p.get("effort")) or None,
        ),
    )
    receipts = p.get("receipts")
    if p.get("role") == "chief" and isinstance(receipts, dict):
        conn.executemany("INSERT OR REPLACE INTO chief_usage_receipts (id, counts) VALUES (?, ?)",
                         ((key, _json(counts)) for key, counts in receipts.items() if isinstance(counts, dict)))


@_on("run_started")
def _run_started(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    settings = {k: _str(p.get(k)) or None for k in ("model", "reasoning_effort", "service_tier")}
    if p.get("resumed"):
        # run_resumed already claimed this run. A human may have joined it since.
        _set_packet(conn, e, **settings)
        return
    run = _str(p.get("run_id")) or None
    thread = _str(p.get("thread_id")) or None
    conn.executemany("UPDATE kickoff_guidance SET status='committed', run_id=?, thread_id=?"
                     " WHERE seq=? AND packet_id=? AND status='waiting'",
                     ((run, thread, _seq(seq), e.subject) for seq in _list(p.get("guidance_seqs"))))
    _set_packet(
        conn, e, state="running", run_id=run, run_started_at=e.ts, steer_turn_id=None,
        awaiting_turn=0,
        merge_policy=_str(p.get("merge_policy")) or None,
        base_branch=_str(p.get("base_branch")) or None,
        base_commit=None if p.get("stacked") is False else _str(p.get("base_commit")) or None,
        start_commit=_str(p.get("base_commit")) or None,
        context_version=0 if p.get("context_version") == 0 else _seq(p.get("context_version")),
        branch=_str(p.get("branch")) or None, harness=_str(p.get("harness")) or "codex", joined=0, **settings,
    )
    if thread and run and p.get("harness", "codex") == "codex":
        conn.execute("UPDATE packets SET awaiting_turn=1 WHERE id=? AND execution='handoff'", (e.subject,))
    for col in ("thread_id", "worktree"):
        if p.get(col):
            _set_packet(conn, e, **{col: _str(p[col])})


@_on("pr_branch_created")
def _pr_branch_created(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, owned_branch=_str(e.payload.get("branch")), owned_remote=_str(e.payload.get("destination")))


def _checks(conn: sqlite3.Connection, e: Event) -> dict:
    row = conn.execute("SELECT check_fix FROM packets WHERE id=?", (e.subject,)).fetchone()
    return json.loads(row[0]) if row and row[0] else {"head": "", "failed": [], "pending": False, "attempts": 0}


def _check_summary(state: dict) -> str | None:
    if state["failed"] or state["attempts"] or state.get("diagnosis") or state.get("attention"):
        return _json(state)
    return None


@_on("pr_checks_changed")
def _checks_changed(conn: sqlite3.Connection, e: Event) -> None:
    head = _str(e.payload.get("head"))
    if not head:
        return
    state = _checks(conn, e)
    failed = [name for name in _list(e.payload.get("failed")) if isinstance(name, str)]
    state.update(head=head, failed=failed, pending=e.payload.get("pending") is True)
    if e.payload.get("passed") is True:
        state["attempts"] = 0
        if state.pop("limited", False):
            state.pop("attention")
            state.pop("attention_seq")
    if state["failed"] and not state["pending"] and state["attempts"] >= CHECK_LIMIT and not state.get("attention"):
        state.update(attention=LIMIT_REASON, attention_seq=e.seq, limited=True)
    _set_packet(conn, e, check_fix=_check_summary(state))


@_on("pr_check_fix_requested", "pr_check_fix_progress", "pr_check_fix_sending", "pr_check_fix_cancelled")
def _check_job(conn: sqlite3.Connection, e: Event) -> None:
    if e.kind == "pr_check_fix_cancelled":
        conn.execute("UPDATE packets SET restack_job=NULL,updated_seq=?"
                     " WHERE id=? AND json_extract(restack_job,'$.kind')='check_fix'"
                     " AND json_extract(restack_job,'$.request_seq')=?",
                     (e.seq, e.subject, _seq(e.payload.get("request_seq"))))
        return
    job = e.payload.get("job")
    if not isinstance(job, dict):
        return
    if e.kind == "pr_check_fix_requested":
        job = {**job, "request_seq": e.seq}
    if e.kind == "pr_check_fix_sending":
        # Charge even an ambiguous send. Receipt recovery never spends another turn.
        state = _checks(conn, e)
        state["attempts"] += 1
        _set_packet(conn, e, check_fix=_json(state))
    _set_packet(conn, e, restack_job=_json(job))


@_on("pr_feedback_requested")
def _feedback_requested(conn: sqlite3.Connection, e: Event) -> None:
    job = e.payload.get("job")
    if isinstance(job, dict):
        if job.get("merged"):
            _set_packet(conn, e, restack_job=_json({**job, "request_seq": e.seq}),
                        feedback_question=None, feedback_outcome=None, feedback_reply=None)
            return
        # Justin's message supersedes an unsent check fix and resets the streak.
        conn.execute("UPDATE packets SET check_fix=json_remove(json_set(check_fix,'$.attempts',0),"
                     " '$.attention','$.attention_seq','$.limited')"
                     " WHERE id=? AND check_fix IS NOT NULL", (e.subject,))
        _set_packet(conn, e, restack_job=_json({**job, "request_seq": e.seq}),
                    restack_note="PR feedback · queued", restack_attention=0,
                    feedback_question=None, feedback_outcome=None, feedback_reply=None)


@_on("pr_feedback_delivered", "pr_check_fix_delivered")
def _feedback_delivered(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("UPDATE packets SET restack_job=json_set(restack_job,'$.turn_id',?), updated_seq=?"
                 " WHERE id=? AND json_extract(restack_job,'$.request_seq')=?",
                 (_str(e.payload.get("turn_id")), e.seq, e.subject, _seq(e.payload.get("request_seq"))))


@_on("pr_feedback_finished", "pr_check_fix_finished")
def _feedback_finished(conn: sqlite3.Connection, e: Event) -> None:
    head = _str(e.payload.get("result"))
    reply = _str(e.payload.get("reply")) or None
    outcome = _str(e.payload.get("outcome")) or None
    if e.payload.get("merged"):
        _set_packet(conn, e, restack_job=None, feedback_outcome=outcome, feedback_reply=reply,
                    feedback_question=_str(e.payload.get("reason")) or None)
        return
    question = _str(e.payload.get("reason")) or (reply if outcome == "needs_decision" else None)
    push = {"pr_head": head, "pr_conflicting": 0} if head else {}
    if head:
        _follow_push(conn, e)
    branch, commit = _str(e.payload.get("base_branch")), _str(e.payload.get("base_commit"))
    if head and branch and commit:
        push.update(base_branch=branch, base_commit=commit)
    if e.kind == "pr_check_fix_finished":
        state = _checks(conn, e)
        state.update(diagnosed_head=_str(e.payload.get("head")), outcome=outcome, diagnosis=reply)
        if head:
            state.update(head=head, failed=[], pending=True)
        elif question:
            state.update(attention=question, attention_seq=e.seq)
        elif state["attempts"] >= CHECK_LIMIT:
            state.update(attention=LIMIT_REASON, attention_seq=e.seq, limited=True)
        _set_packet(conn, e, restack_job=None, check_fix=_json(state), **push)
        return
    _set_packet(conn, e, restack_job=None, restack_note=None, restack_attention=0,
                feedback_question=question, feedback_outcome=outcome, feedback_reply=reply, **push)


@_on("pr_landing_approved")
def _landing_approved(conn: sqlite3.Connection, e: Event) -> None:
    prs = _list(e.payload.get("prs"))
    base = _str(e.payload.get("base"))
    # Never project part of a malformed approval as a runnable path.
    fields = ("id", "pr_url", "branch", "head")
    if not prs or not base or any(not isinstance(pr, dict) or not all(_str(pr.get(k)) for k in fields) for pr in prs):
        return
    if prs[-1]["id"] != e.subject or len({pr["id"] for pr in prs}) != len(prs):
        return
    if any(not conn.execute("SELECT 1 FROM packets WHERE id=?", (pr["id"],)).fetchone() for pr in prs):
        return
    for position, pr in enumerate(prs):
        landing = {"seq": e.seq, "position": position, "selected": e.subject, "base": base,
                   "pr_url": pr["pr_url"], "branch": pr["branch"], "head": pr["head"],
                   "stage": "waiting", "reason": _str(pr.get("reason"))}
        if parent_seq := _seq(pr.get("parent_seq")):
            landing["parent_seq"] = parent_seq
        if reviewed := _str(pr.get("reviewed_head")):
            landing["reviewed_head"] = reviewed
        if checked := _str(pr.get("checked_head")):
            landing["checked_head"] = checked
        if pr.get("allow_missing") is True:
            landing["allow_missing"] = True
        conn.execute("UPDATE packets SET landing=?,updated_seq=? WHERE id=?", (_json(landing), e.seq, pr["id"]))


@_on("pr_landing_cancelled")
def _landing_cancelled(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("""UPDATE packets SET landing=NULL, updated_seq=?
        WHERE json_extract(landing,'$.seq')=? AND json_extract(landing,'$.stage') NOT IN ('submitted','confirmed')""",
                 (e.seq, _seq(e.payload.get("approval_seq"))))


@_on("pr_landing_progress")
def _landing_progress(conn: sqlite3.Connection, e: Event) -> None:
    stage = _str(e.payload.get("stage"))
    if stage not in ("waiting", "landing", "resolving", "fixing", "submitted", "confirmed", "needs_you"):
        return
    row = conn.execute("SELECT landing FROM packets WHERE id=? AND json_extract(landing,'$.seq')=?",
                       (e.subject, _seq(e.payload.get("approval_seq")))).fetchone()
    if not row:
        return
    approval = json.loads(row[0])
    approval.update(stage=stage, reason=_str(e.payload.get("reason")), progress_seq=e.seq)
    if e.payload.get("blocked") is True:
        approval.setdefault("blocked_since", e.ts)
    elif e.payload.get("blocked") is False:
        approval.pop("blocked_since", None)
    if e.payload.get("missing") is True:
        approval.setdefault("missing_since", e.ts)
    elif e.payload.get("missing") is False:
        approval.pop("missing_since", None)
    if stage == "needs_you" and e.payload.get("missing_timeout") is True and approval.get("missing_since"):
        approval["missing_timeout"] = True
    if stage == "submitted" and e.payload.get("accepted") is True:
        approval["accepted"] = True
    _set_packet(conn, e, landing=_json(approval))


@_on("pr_rebase_requested", "pr_restack_pending", "pr_feedback_progress")
def _restack_pending(conn: sqlite3.Connection, e: Event) -> None:
    job = e.payload.get("job")
    if isinstance(job, dict) and job.get("merged"):
        _set_packet(conn, e, restack_job=_json(job))
        return
    _set_packet(conn, e, restack_job=_json(job) if isinstance(job, dict) else None,
                restack_note=_str(e.payload.get("note")), restack_attention=int(bool(e.payload.get("attention"))))


def landing_head(approval: dict, e: Event) -> str:
    """Advance only an exact lease on this same PR. Never adopt a recognized outside rebase."""
    push = e.payload
    head = approval["head"]
    result = _str(push.get("result"))
    if not result or push.get("pr_url") != approval["pr_url"] or push.get("branch") != approval["branch"]:
        return head
    if e.kind == "pr_restacked":
        if push.get("method") not in ("mechanical", "agent"):
            return head
        # Mechanical and historical verified restacks pin a single lease.
        if "push_path" not in push:
            return result if push.get("lease") == head else head
    elif (e.kind not in ("pr_feedback_finished", "pr_check_fix_finished")
          or push.get("outcome") != "fixed" or push.get("reason") or push.get("merged")):
        return head
    path = _list(push.get("push_path"))
    if path and path[0] == push.get("lease") and path[-1] == result and head in path:
        return result
    return head


def _follow_push(conn: sqlite3.Connection, e: Event) -> None:
    row = conn.execute("SELECT landing FROM packets WHERE id=? AND landing IS NOT NULL", (e.subject,)).fetchone()
    if row:
        approval = json.loads(row[0])
        head = landing_head(approval, e)
        if head != approval["head"]:
            conn.execute("UPDATE packets SET landing=json_remove(json_set(landing,'$.head',?), '$.blocked_since',"
                         " '$.missing_since', '$.missing_timeout', '$.allow_missing')"
                         " WHERE id=?", (head, e.subject))


@_on("pr_restacked")
def _restacked(conn: sqlite3.Connection, e: Event) -> None:
    boundary = {} if e.payload.get("stacked") is False else {"base_commit": _str(e.payload.get("base_commit"))}
    _set_packet(conn, e, **boundary, pr_head=_str(e.payload.get("result")) or None, pr_conflicting=0,
                base_branch=_str(e.payload.get("base_branch")), restack_job=None, restack_note=_str(e.payload.get("note")), restack_attention=0, stop_reason=None)
    _follow_push(conn, e)
    if _str(e.payload.get("comment")):
        conn.execute("INSERT INTO restack_comments(seq,packet_id,pr_url,body) VALUES (?,?,?,?)",
                     (e.seq, e.subject, _str(e.payload.get("pr_url")), e.payload["comment"]))


@_on("pr_restack_commented")
def _restack_commented(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("DELETE FROM restack_comments WHERE seq=? AND packet_id=?", (_seq(e.payload.get("restack_seq")), e.subject))


@_on("pr_restack_authorized")
def _restack_authorized(conn: sqlite3.Connection, e: Event) -> None:
    if e.payload.get("before_start") is True:
        _set_packet(conn, e, state="approved", builds_on=None, stop_reason=None, question=None,
                    blocked_seq=None, restack_job=None, restack_note=None, restack_attention=0)
        return
    _set_packet(conn, e, state="pr_open", stop_reason="restack_onto_base", question=None, blocked_seq=None,
                restack_job=None, restack_note="Waiting to restack onto the project base", restack_attention=0)


@_on("pr_opened", "pr_merge_blocked")
def _pr_opened(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute("UPDATE packets SET check_fix=NULL WHERE id=? AND pr_url IS NOT ?", (e.subject, _str(p.get("pr_url"))))
    fields = {"state": "pr_open", "pr_url": _str(p.get("pr_url")) or None, "pr_head": _str(p.get("pr_head")) or None,
              "pr_state": _str(p.get("pr_state")) or None, "pr_conflicting": p.get("pr_conflicting") is True}
    if p.get("ends_check_in"):
        fields.update(handback=None, stop_reason=None, question=None, blocked_seq=None, blocked_turn_id=None)
    if e.kind == "pr_merge_blocked":
        fields.update(state="merge_blocked", failure=_str(p.get("reason")), question=None)
    for col in ("branch", "worktree", "thread_id"):
        if p.get(col):
            fields[col] = _str(p[col])
    _set_packet(conn, e, **fields)


@_on("pr_conflict_changed")
def _pr_conflict_changed(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("UPDATE packets SET pr_conflicting=?, updated_seq=? WHERE id=? AND pr_url=?",
                 (e.payload.get("pr_conflicting") is True, e.seq, e.subject, _str(e.payload.get("pr_url"))))


@_on("run_failed")
def _run_failed(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="failed", failure=_str(e.payload.get("reason")) or None)
    for col in ("worktree", "thread_id", "base_branch", "base_commit"):
        if e.payload.get(col):
            _set_packet(conn, e, **{col: _str(e.payload[col])})


@_on("run_blocked")
def _run_blocked(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    _set_packet(conn, e, state="blocked", question=_str(p.get("question")) or None,
                blocked_seq=e.seq, blocked_turn_id=_str(p.get("turn_id")) or None, reply_deferred=None,
                stop_reason=_str(p.get("stop_reason")) or None)
    if p.get("stop_reason") == "check_in":
        _set_packet(conn, e, joined=1, handback=_json({"stage": "user", "after_turn": p.get("turn_id")}))
        if branch := _str(p.get("review_branch")):
            conn.execute("UPDATE packets SET branch=? WHERE id=? AND branch IS NULL", (branch, e.subject))
    for col in ("thread_id", "worktree"):
        if p.get(col):
            _set_packet(conn, e, **{col: _str(p.get(col))})


@_on("packet_abandoned")
def _packet_abandoned(conn: sqlite3.Connection, e: Event) -> None:
    if _seq(e.payload.get("shelved_seq")):
        conn.execute("UPDATE project_arc SET seq=?", (e.seq,))
        conn.execute("DELETE FROM restack_comments WHERE packet_id=?", (e.subject,))
        conn.execute("UPDATE tensions SET state='withdrawn', updated_seq=? WHERE packet_id=? AND state='shelved'",
                     (e.seq, e.subject))
    _set_packet(conn, e, state="abandoned", failure=_str(e.payload.get("reason")) or None,
                shelved_from=None, shelved_seq=None, shelved_at=None, shelve_reason=None,
                shelf_place=None, shelf_due_seq=None)


@_on("packet_merged")
def _packet_merged(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    pr_url = _str(p.get("pr_url")) or None
    for target in _list(p.get("check_targets")):
        if isinstance(target, dict) and (url := _str(target.get("pr_url"))):
            conn.execute("INSERT OR IGNORE INTO merge_watches(packet_id,pr_url,started,targets,pending)"
                         " VALUES (?,?,?,?,?)", (e.subject, url, e.ts, _json(target), _json({"head": [], "base": []})))
    conn.execute("""
        UPDATE items SET last_partial_merge_seq = ? WHERE id IN (
            SELECT item_id FROM item_packets WHERE packet_id = ? AND partial = 1)
    """, (e.seq, e.subject))
    _set_packet(conn, e, state="merged")
    # Count only wholly side deliveries in the current arc. Mixed work breaks the streak.
    side = conn.execute("""
        SELECT min(i.place IS 'side' AND i.arc_id IS json_extract(a.plan,'$.id'))
        FROM project_arc a JOIN item_packets l ON l.packet_id=? JOIN items i ON i.id=l.item_id
    """, (e.subject,)).fetchone()[0]
    if side:
        conn.execute("UPDATE project_arc SET side_since=CASE WHEN side_count=0 THEN ? ELSE side_since END,"
                     " side_count=side_count+1", (e.seq,))
    else:
        conn.execute("UPDATE project_arc SET side_since=0, side_count=0")
    if pr_url:
        _set_packet(conn, e, pr_url=pr_url)
    # An explicit job distinguishes a pending merge from historical merges
    # with partial or absent records. Never enqueue old work on upgrade.
    pending = isinstance(p.get("completion_input"), dict)
    conn.execute("INSERT INTO merge_records VALUES (?, ?, ?)", (e.seq, e.subject, None if pending else e.seq))
    if not pending:
        _wiki_delta(conn, e)


@_on("completion_recorded")
def _completion_recorded(conn: sqlite3.Connection, e: Event) -> None:
    merge = _seq(e.payload.get("merge_seq"))
    if merge and conn.execute(
        "UPDATE merge_records SET completion_seq=? WHERE seq=? AND packet_id=? AND completion_seq IS NULL",
        (e.seq, merge, e.subject),
    ).rowcount:
        _wiki_delta(conn, e)


def _wiki_delta(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute(
        "INSERT OR IGNORE INTO pending_deltas (seq, packet_id, pr_url, completion, wiki_delta)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            e.seq,
            e.subject,
            _str(p.get("pr_url")) or None,
            _json(p.get("completion") if isinstance(p.get("completion"), dict) else {}),
            _json(_list(p.get("wiki_delta"))),
        ),
    )


@_on("merge_checks_updated")
def _merge_checks_updated(conn: sqlite3.Connection, e: Event) -> None:
    targets, pending = e.payload.get("targets"), e.payload.get("pending")
    if isinstance(targets, dict) and isinstance(pending, dict):
        conn.execute("UPDATE merge_watches SET targets=?, pending=? WHERE packet_id=? AND pr_url=?",
                     (_json(targets), _json(pending), e.subject, _str(targets.get("pr_url"))))


@_on("merge_check_failed")
def _merge_check_failed(conn: sqlite3.Connection, e: Event) -> None:
    url, sha, key = (_str(e.payload.get(k)) for k in ("pr_url", "sha", "key"))
    if url and sha and key:
        if replaces := _seq(e.payload.get("replaces")):
            conn.execute("UPDATE merge_failures SET notice_seq=? WHERE notice_seq=? AND cleared_seq IS NULL",
                         (e.seq, replaces))
        conn.execute("INSERT OR IGNORE INTO merge_failures(seq,notice_seq,pr_url,sha,check_key) VALUES (?,?,?,?,?)",
                     (e.seq, _seq(e.payload.get("notice_seq")) or e.seq, url, sha, key))


@_on("merge_check_passed")
def _merge_check_passed(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("UPDATE merge_failures SET cleared_seq=? WHERE seq=? AND cleared_seq IS NULL",
                 (e.seq, _seq(e.payload.get("failure_seq"))))


@_on("merge_check_dismissed")
def _merge_check_dismissed(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("UPDATE merge_failures SET cleared_seq=? WHERE notice_seq=? AND cleared_seq IS NULL",
                 (e.seq, _seq(e.payload.get("notice_seq"))))


@_on("context_written", "context_deleted")
def _context_document(conn: sqlite3.Connection, e: Event) -> None:
    # Each citation belongs to a historical revision, even after replacement or deletion.
    for source_id in _string_set(e.payload.get("source_ids")):
        conn.execute("""
            UPDATE handins SET referenced_by=json_insert(referenced_by, '$[#]',
                json_object('version', ?, 'path', ?, 'kind', ?)),
                attachment_cleanup_at=NULL, cleanup_seq=NULL WHERE id=?
        """, (e.seq, e.subject, e.kind, source_id))
    written = e.kind == "context_written"
    content = _str(e.payload.get("content")) if written else None
    sections = release_visions.sections(content or "")
    plan, _ = arcs.read(conn)
    if plan and plan.get("vision_path") == e.subject:
        body = sections.get(plan["vision"])
        if body != release_visions.body(conn, plan):
            conn.execute("UPDATE project_arc SET vision_seq=?", (e.seq if body else 0,))
    conn.execute("DELETE FROM release_visions WHERE path=?", (e.subject,))
    conn.executemany("INSERT INTO release_visions VALUES (?, ?, ?)",
                     [(e.subject, name, body) for name, body in sections.items()])
    conn.execute(
        "INSERT OR REPLACE INTO context_documents (path, content, description, updated_seq) VALUES (?, ?, ?, ?)",
        (e.subject, content,
         _str(e.payload.get("description")) if written else None, e.seq),
    )


@_on("page_written")
def _page_written(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute(
        "INSERT INTO wiki_pages (path, content, source_seqs, updated_seq) VALUES (?, ?, ?, ?)"
        " ON CONFLICT (path) DO UPDATE SET content = excluded.content,"
        " source_seqs = excluded.source_seqs, updated_seq = excluded.updated_seq",
        (e.subject, _str(p.get("content")), _json(_list(p.get("source_seqs"))), e.seq),
    )


@_on("page_deleted")
def _page_deleted(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute("DELETE FROM wiki_pages WHERE path = ? AND path != 'index.md'", (e.subject,))


def wiki_changes(before: dict[str, str], after: dict[str, str]) -> dict[str, str]:
    """Unified patches by page. Preserve final-newline changes and empty page creation."""
    patches = {}
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        left = "/dev/null" if old is None else f"a/{path}"
        right = "/dev/null" if new is None else f"b/{path}"
        lines = unified_diff((old or "").splitlines(keepends=True), (new or "").splitlines(keepends=True),
                             fromfile=left, tofile=right)
        patch = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)
        patches[path] = patch or f"--- {left}\n+++ {right}\n"
    return patches


@_on("wiki_compacted")
def _wiki_compacted(conn: sqlite3.Connection, e: Event) -> None:
    def snapshot_pages() -> dict[str, str]:
        return dict(conn.execute("SELECT path, content FROM wiki_pages").fetchall())

    before = snapshot_pages()
    for page in _list(e.payload.get("pages")):
        if isinstance(page, dict) and isinstance(page.get("path"), str):
            _page_written(conn, replace(e, subject=page["path"], payload=page))
    _deltas_ingested(conn, e)
    # The page_deleted events follow this publication in the same transaction.
    after = snapshot_pages()
    for path in _list(e.payload.get("delete_paths")):
        if isinstance(path, str) and path != "index.md":
            after.pop(path, None)
    changes = wiki_changes(before, after)
    conn.execute("INSERT INTO wiki_diffs VALUES (?, ?, ?, ?)",
                 (e.seq, e.actor, e.payload.get("through_seq", 0), _json(changes)))
    conn.execute("DELETE FROM wiki_diffs WHERE seq NOT IN (SELECT seq FROM wiki_diffs ORDER BY seq DESC LIMIT 5)")


@_on("deltas_ingested")
def _deltas_ingested(conn: sqlite3.Connection, e: Event) -> None:
    seqs = [
        s for s in _list(e.payload.get("seqs"))
        if isinstance(s, int) and not isinstance(s, bool) and 0 < s < 2**63  # SQLite INTEGER range
    ]
    conn.executemany("DELETE FROM pending_deltas WHERE seq = ?", [(s,) for s in seqs])
    conn.executemany("DELETE FROM wiki_gaps WHERE seq = ?", [(s,) for s in seqs])


@_on("gap_reported")
def _gap_reported(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute(
        "INSERT OR IGNORE INTO wiki_gaps (seq, page, missing, found_at, actor) VALUES (?, ?, ?, ?, ?)",
        (e.seq, e.subject, _str(p.get("missing")), _str(p.get("found_at")), e.actor),
    )


@_on("premature_delegation")
def _premature_delegation(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute(
        "INSERT OR IGNORE INTO interventions (seq, packet_id, what_happened, why_premature, state)"
        " VALUES (?, ?, ?, ?, 'active')",
        (e.seq, e.subject, _str(p.get("what_happened")), _str(p.get("why_premature"))),
    )


@_on("lesson_edited")
def _lesson_edited(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute(
        "UPDATE interventions SET what_happened = coalesce(?, what_happened),"
        " why_premature = coalesce(?, why_premature) WHERE seq = ? AND packet_id = ? AND state = 'active'",
        (_str(p.get("what_happened")) or None, _str(p.get("why_premature")) or None,
         _seq(p.get("lesson_id")), e.subject),
    )


@_on("lesson_integrated", "lesson_dropped")
def _lesson_closed(conn: sqlite3.Connection, e: Event) -> None:
    conn.execute(
        "UPDATE interventions SET state = ?, note = ?, closed_by = ?"
        " WHERE seq = ? AND packet_id = ? AND state = 'active'",
        (e.kind.removeprefix("lesson_"), _str(e.payload.get("note")), e.actor,
         _seq(e.payload.get("lesson_id")), e.subject),
    )


# Kinds that are recorded in the log but change no index table.
for _kind in ("research_thread_opened", "research_thread_closed", "research_thread_finished", "research_thread_mcp_changed",
              "worktree_snapshot", "worktree_removed", "worktree_restored", "worktree_cleanup_failed",
              "compaction_started", "rebuild_diffed", "collection_file_failed",
              "service_deploy_started", "service_deploy_target", "service_restart_started", "service_rollback_started",
              "service_deploy_succeeded", "service_deploy_failed",
              "service_rolled_back", "service_rollback_failed", "service_restarted", "service_restart_failed",
              "lesson_proposed", "lesson_proposal_decided", "lesson_issue_failed",
              "shape_requested", "compact_requested", "shaper_input_measured", "chief_context_measured", "chief_limit_changed"):
    _HANDLERS[_kind] = lambda conn, e: None


# -- public API ---------------------------------------------------------------


def apply(conn: sqlite3.Connection, event: Event) -> None:
    handler = _HANDLERS.get(event.kind)
    if handler is None:
        raise ValueError(f"projector has no handler for event kind {event.kind!r}")
    handler(conn, event)


def drop(conn: sqlite3.Connection) -> None:
    for table in (*INDEX_TABLES, "lesson_proposals", "chief_context"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")


def clear(conn: sqlite3.Connection) -> None:
    for table in INDEX_TABLES:
        conn.execute(f"DELETE FROM {table}")


def snapshot(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
    return {
        table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY {pk}")]
        for table, pk in INDEX_TABLES.items()
    }


def diff(live: dict[str, list[tuple]], replayed: dict[str, list[tuple]]) -> list[str]:
    problems: list[str] = []
    for table in INDEX_TABLES:
        a, b = set(live.get(table, [])), set(replayed.get(table, []))
        for row in sorted(a - b, key=repr):
            problems.append(f"{table}: live has {row!r} not produced by replay")
        for row in sorted(b - a, key=repr):
            problems.append(f"{table}: replay produces {row!r} missing from live index")
    return problems
