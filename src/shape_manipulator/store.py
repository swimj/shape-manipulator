"""The event log: one append-only `events` table in SQLite (WAL), plus role cursors.

One store serves exactly one project (codeline). Project messages name both endpoints.

Every append runs the projector in the same transaction, so the derived index is
always consistent with the log. Rows in `events` are never updated or deleted.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from . import chief_events, holds, projector

LEDGER_KINDS: dict[str, frozenset[str]] = {
    "arc": frozenset({"arc_changed", "arc_progressed", "shelf_moved", "hands_on_started", "hands_on_finished"}),
    "candidate": frozenset({"candidate_added", "candidate_edited", "candidate_reviewed", "candidate_merged"}),
    "sync": frozenset({"sync_scheduled", "sync_held", "sync_skipped", "sync_due"}),
    "research": frozenset({"research_thread_opened", "research_thread_closed", "research_thread_finished",
                           "research_thread_mcp_changed",
                           "research_asked", "research_started", "research_reported", "research_finished"}),
    "inbox": frozenset({"handin_received", "handin_dismissed", "handin_referenced", "handin_pin_changed",
                        "collection_checked", "collection_file_failed", "project_message_created", "project_message_result"}),
    "intake": frozenset({"item_added", "item_moved", "item_appended", "item_labels_changed", "item_dropped"}),
    "shaping": frozenset(
        {
            "packet_proposed",
            "packet_revised",
            "packet_revised_after_go",
            "packet_reproposed_after_go",
            "tension_opened",
            "tension_resolved",
            "item_held",
            "item_completed",
            "item_revisit_due",
            "item_subsumed",
            "packet_cleared",
            "packet_flagged",
            "packet_amended",
            "guidance_added",
            "guidance_edited",
            "guidance_withdrawn",
            "run_reply_deferred",
            "run_steer_requested",
        }
    ),
    "decision": frozenset({"packet_go", "packet_no_go", "packet_discuss", "packet_routed",
                           "packet_deferred", "packet_undeferred", "packet_dismissed", "packet_retried", "packet_reprioritized",
                           "packet_shelved"}),
    "dispatch": frozenset(
        {"packet_route_waiting", "packet_checkout_waiting", "packet_queued", "run_started", "run_resumed", "run_handback_requested", "run_joined",
         "pr_opened", "pr_merge_blocked", "run_failed", "run_blocked",
         "pr_landing_approved", "pr_landing_cancelled", "pr_landing_progress",
         "pr_branch_created", "pr_conflict_changed", "pr_rebase_requested", "pr_restack_pending",
         "pr_restacked", "pr_restack_commented", "pr_restack_authorized",
         "pr_feedback_requested", "pr_feedback_progress", "pr_feedback_delivered", "pr_feedback_finished",
         "pr_checks_changed", "pr_check_fix_requested", "pr_check_fix_progress", "pr_check_fix_sending",
         "pr_check_fix_delivered", "pr_check_fix_cancelled", "pr_check_fix_finished",
         "worktree_snapshot", "worktree_removed", "worktree_restored", "worktree_cleanup_failed",
         "packet_abandoned", "kickoff_guidance_status", "run_steering_opened", "run_steering_closed",
         "run_steer_sending", "run_steer_result"}
    ),
    "completion": frozenset({"packet_merged", "completion_recorded"}),
    "checks": frozenset({"merge_checks_updated", "merge_check_failed", "merge_check_passed", "merge_check_dismissed"}),
    "context": frozenset({"context_written", "context_deleted"}),
    "service": frozenset({"service_deploy_started", "service_deploy_target", "service_restart_started",
                          "service_rollback_started", "service_deploy_succeeded", "service_deploy_failed",
                          "service_rolled_back", "service_rollback_failed", "service_restarted", "service_restart_failed"}),
    "wiki": frozenset({"page_written", "page_deleted", "deltas_ingested", "compaction_started",
                       "wiki_compacted", "rebuild_diffed", "gap_reported"}),
    "intervention": frozenset({"premature_delegation", "lesson_edited", "lesson_integrated", "lesson_dropped",
                               "lesson_proposed", "lesson_proposal_decided", "lesson_issue_failed"}),
    "request": frozenset({"shape_requested", "compact_requested", "hold_review_requested"}),
    "run": frozenset({"run_recorded", "shaper_input_measured", "chief_context_measured", "chief_limit_changed"}),
}

KIND_TO_LEDGER: dict[str, str] = {k: led for led, kinds in LEDGER_KINDS.items() for k in kinds}

EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    ledger  TEXT NOT NULL,
    kind    TEXT NOT NULL,
    actor   TEXT NOT NULL,
    subject TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_subject ON events (subject);
CREATE INDEX IF NOT EXISTS events_kind_seq ON events (kind, seq);
-- Local and historical receipts have a NULL key and remain independent.
CREATE UNIQUE INDEX IF NOT EXISTS research_submissions ON events(json_extract(payload, '$.research_submission'))
    WHERE kind='handin_received';
CREATE UNIQUE INDEX IF NOT EXISTS collected_entries ON events(
    json_extract(payload, '$.collection'), json_extract(payload, '$.entry_id'))
    WHERE kind='handin_received';
CREATE UNIQUE INDEX IF NOT EXISTS project_receipts ON events(subject)
    WHERE kind='handin_received' AND actor='system:project';
CREATE INDEX IF NOT EXISTS collection_retries ON events(subject, json_extract(payload, '$.entry_id'))
    WHERE kind='collection_file_failed';

-- Read positions outside the projection.
CREATE TABLE IF NOT EXISTS cursors (
    role     TEXT PRIMARY KEY,
    last_seq INTEGER NOT NULL
);
-- The event cursor and the creation-time cutoff describe the same shaping snapshot.
CREATE TABLE IF NOT EXISTS shaper_intake_reads (
    actor          TEXT NOT NULL,
    through_seq    INTEGER NOT NULL,
    created_cutoff TEXT NOT NULL,
    completed      INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS shaper_intake_pending ON shaper_intake_reads(actor, through_seq)
    WHERE completed = 0;
CREATE INDEX IF NOT EXISTS shaper_intake_completed ON shaper_intake_reads(through_seq, created_cutoff)
    WHERE completed = 1;
-- Operational read positions, independent of plain status and replay.
CREATE TABLE IF NOT EXISTS chief_catchups (
    session_id   TEXT PRIMARY KEY,
    through_seq  INTEGER NOT NULL DEFAULT 0,
    pending_seq  INTEGER,
    byte_offset  INTEGER,
    context_hash TEXT,
    status_after TEXT,
    timer_hash   TEXT
);
-- Reserve each arc suggestion for one prompt, independently of conversation checkpoints.
CREATE TABLE IF NOT EXISTS chief_arc_notices (
    kind       TEXT PRIMARY KEY,
    seq        INTEGER NOT NULL,
    session_id TEXT
);
-- Status covers project notices but cannot acknowledge another chat's actions.
CREATE TABLE IF NOT EXISTS chief_action_cursors (
    session_id TEXT PRIMARY KEY,
    through_seq INTEGER NOT NULL,
    pending_only INTEGER NOT NULL DEFAULT 0
);
-- Individual results already seen in a targeted check, live stream or write.
-- Keep unrelated events eligible until the next complete checkpoint.
CREATE TABLE IF NOT EXISTS chief_notice_receipts (
    session_id TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    PRIMARY KEY (session_id, seq)
);
CREATE TABLE IF NOT EXISTS chief_transcript_cursors (
    path        TEXT PRIMARY KEY,
    launch_cwd  TEXT,
    byte_offset INTEGER NOT NULL,
    last_ts     TEXT
);

CREATE TABLE IF NOT EXISTS chief_context_cursors (
    transcript_id TEXT PRIMARY KEY,
    byte_offset   INTEGER NOT NULL,
    chief_agent   INTEGER,
    saw_call      INTEGER NOT NULL
);

-- Local boot diagnostics. These survive projection rebuilds and have no activity events.
CREATE TABLE IF NOT EXISTS chief_launches (
    id         INTEGER PRIMARY KEY,
    session_id TEXT,
    record     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chief_launches_session ON chief_launches (session_id, id);

-- Guard against accidental edits of the log.
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
"""


@dataclass(frozen=True)
class Event:
    seq: int
    ts: str
    ledger: str
    kind: str
    actor: str
    subject: str
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Event:
        return cls(
            seq=row["seq"],
            ts=row["ts"],
            ledger=row["ledger"],
            kind=row["kind"],
            actor=row["actor"],
            subject=row["subject"],
            payload=json.loads(row["payload"]),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "ledger": self.ledger,
            "kind": self.kind,
            "actor": self.actor,
            "subject": self.subject,
            "payload": self.payload,
        }


def utc_iso(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def now_iso() -> str:
    return utc_iso(datetime.now(UTC))


def open_reader(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def dumps(value: Any) -> str:
    """Canonical JSON, so replays compare byte-for-byte."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class Store:
    def __init__(self, path: str | Path, *, initialize: bool = True, timeout: float = 5):
        self.path = str(path)
        if initialize and self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # Short-lived chief callbacks must never create, migrate or rebuild a store.
        target = self.path if initialize else Path(path).as_uri() + "?mode=rw"
        self.conn = sqlite3.connect(target, uri=not initialize, timeout=timeout,
                                    isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._depth = 0
        self._wake_chief = False
        self.chief_wake_pipe = None if self.path == ":memory:" else Path(self.path + ".chief-wake")
        if initialize and self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        if initialize:
            self.conn.executescript(EVENTS_SCHEMA)
            self._ensure_index()

    def close(self) -> None:
        self.conn.close()

    # -- transactions -------------------------------------------------------

    @property
    def in_transaction(self) -> bool:
        """Wait for unrelated calls, then check for an enclosing writer on this thread."""
        with self._lock:
            return self.conn.in_transaction

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Nestable write transaction. Only the outermost level commits."""
        with self._lock:
            outer = self._depth == 0
            if outer:
                self.conn.execute("BEGIN IMMEDIATE")
                self._wake_chief = False
            self._depth += 1
            try:
                yield self.conn
            except BaseException:
                self._depth -= 1
                if outer:
                    self.conn.execute("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if outer:
                    self.conn.execute("COMMIT")
                    if self._wake_chief and self.chief_wake_pipe is not None:
                        chief_events.pulse(self.chief_wake_pipe)

    # -- the log ------------------------------------------------------------

    def append(
        self,
        kind: str,
        *,
        actor: str,
        subject: str,
        payload: dict[str, Any] | None = None,
        ts: str | None = None,
    ) -> Event:
        ledger = KIND_TO_LEDGER.get(kind)
        if ledger is None:
            raise ValueError(f"unknown event kind {kind!r}")
        payload = payload or {}
        ts = ts or now_iso()
        with self.transaction() as conn:
            # Version the outcome, not the proposal. Parts already in flight
            # at upgrade use the new rule, while replay never stamps old events.
            if kind in projector.COVERAGE_ENDINGS and conn.execute(
                "SELECT 1 FROM item_packets WHERE packet_id = ? AND partial = 1 LIMIT 1", (subject,)
            ).fetchone():
                payload = {**payload, "split_completion": "explicit"}
            # Every producer uses this path. Freeze elapsed deadlines before the
            # outcome changes its evidence, and newly resolved waits immediately
            # afterwards. Replay only projects the resulting events.
            check_holds = kind in holds.RESOLUTION_EVENTS and conn.execute(
                "SELECT 1 FROM hold_prerequisites LIMIT 1").fetchone() is not None
            if check_holds and conn.execute("SELECT 1 FROM items WHERE revisit_due_seq IS NULL"
                                           " AND revisit_at <= ? LIMIT 1", (ts,)).fetchone():
                holds.observe(self, ts, linked_only=True)
            cur = conn.execute(
                "INSERT INTO events (ts, ledger, kind, actor, subject, payload)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (ts, ledger, kind, actor, subject, dumps(payload)),
            )
            event = Event(
                seq=int(cur.lastrowid or 0),
                ts=ts,
                ledger=ledger,
                kind=kind,
                actor=actor,
                subject=subject,
                payload=json.loads(dumps(payload)),
            )
            projector.apply(conn, event)
            if check_holds:
                holds.observe(self, ts, linked_only=True)
            self._wake_chief |= chief_events.wakes_chief(kind, payload)
        return event

    def events(
        self,
        *,
        after: int = 0,
        through: int | None = None,
        kinds: list[str] | None = None,
        exclude_ledger: str | tuple[str, ...] | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        sql = "SELECT * FROM events WHERE seq > ?"
        params: list[Any] = [after]
        if through is not None:
            sql += " AND seq <= ?"
            params.append(through)
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            params.extend(kinds)
        if exclude_ledger:
            exclude_ledgers = (exclude_ledger,) if isinstance(exclude_ledger, str) else exclude_ledger
            sql += f" AND ledger NOT IN ({','.join('?' * len(exclude_ledgers))})"
            params.extend(exclude_ledgers)
        sql += " ORDER BY seq"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._lock:
            return [Event.from_row(r) for r in self.conn.execute(sql, params)]

    def max_seq(self) -> int:
        with self._lock:
            row = self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return int(row[0])

    # -- reads of the index ---------------------------------------------------

    def query(self, sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self.conn.execute(sql, params))

    def query_one(self, sql: str, params: tuple | list = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    # -- cursors ------------------------------------------------------------

    def get_cursor(self, role: str) -> int:
        row = self.query_one("SELECT last_seq FROM cursors WHERE role = ?", (role,))
        return int(row[0]) if row else 0

    def set_cursor(self, role: str, last_seq: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO cursors (role, last_seq) VALUES (?, ?)"
                " ON CONFLICT (role) DO UPDATE SET last_seq = excluded.last_seq",
                (role, last_seq),
            )

    def complete_intake_read(self, actor: str, through_seq: int) -> None:
        """Acknowledge the initial snapshot. Keep wider windows from earlier explicit requests."""
        with self.transaction() as conn:
            read = conn.execute("UPDATE shaper_intake_reads SET completed = 1"
                                " WHERE actor = ? AND through_seq = ? AND completed = 0"
                                " RETURNING rowid, created_cutoff", (actor, through_seq)).fetchone()
            if read:
                conn.execute("DELETE FROM shaper_intake_reads WHERE completed = 1 AND rowid != ?"
                             " AND through_seq <= ? AND created_cutoff <= ?", (read[0], through_seq, read[1]))
            conn.execute("DELETE FROM shaper_intake_reads WHERE completed = 0 AND through_seq < ?", (through_seq,))

    # -- maintenance ----------------------------------------------------------

    def _ensure_index(self) -> None:
        """Create the index; if its schema version changed, rebuild it from the log.

        The index is derived, so a schema change needs no migration: drop and replay.
        """
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version == projector.INDEX_VERSION:
            self.conn.executescript(projector.INDEX_SCHEMA)
            return
        # The server and timer jobs can open an older store together at login.
        with self.transaction() as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] == projector.INDEX_VERSION:
                return
            # Do not surface historical openings when upgrading an existing instance.
            conn.executemany("INSERT OR IGNORE INTO chief_arc_notices(kind, seq) VALUES (?, ?)",
                             [(kind, self.max_seq()) for kind in ("opening", "side")])
            projector.drop(conn)
            statement = ""
            for line in projector.INDEX_SCHEMA.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    conn.execute(statement)
                    statement = ""
            for row in conn.execute("SELECT * FROM events ORDER BY seq").fetchall():
                projector.apply(conn, Event.from_row(row))
            conn.execute(f"PRAGMA user_version = {projector.INDEX_VERSION}")

    def rebuild_index(self) -> int:
        """Drop the index and replay the whole log. Returns events replayed."""
        with self.transaction() as conn:
            projector.clear(conn)
            events = [Event.from_row(r) for r in conn.execute("SELECT * FROM events ORDER BY seq")]
            for event in events:
                projector.apply(conn, event)
        return len(events)

    def verify(self) -> list[str]:
        """Replay the log into a scratch DB and diff it with the live index."""
        scratch = sqlite3.connect(":memory:")
        scratch.row_factory = sqlite3.Row
        scratch.executescript(projector.INDEX_SCHEMA)
        for event in self.events():
            projector.apply(scratch, event)
        with self._lock:
            live = projector.snapshot(self.conn)
        replayed = projector.snapshot(scratch)
        scratch.close()
        return projector.diff(live, replayed)
