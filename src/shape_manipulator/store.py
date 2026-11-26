"""The event log: one append-only `events` table in SQLite (WAL), plus role cursors.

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

from . import projector

LEDGER_KINDS: dict[str, frozenset[str]] = {
    "intake": frozenset({"item_added"}),
    "shaping": frozenset(
        {
            "packet_proposed",
            "packet_revised",
            "tension_opened",
            "tension_resolved",
            "item_held",
            "item_subsumed",
        }
    ),
    "decision": frozenset({"packet_go", "packet_no_go", "packet_discuss"}),
    "dispatch": frozenset(
        {"packet_queued", "run_started", "pr_opened", "run_failed", "packet_abandoned"}
    ),
    "completion": frozenset({"packet_merged"}),
    "wiki": frozenset({"page_written", "deltas_ingested", "rebuild_diffed"}),
    "intervention": frozenset({"premature_delegation"}),
    "request": frozenset({"shape_requested", "compact_requested"}),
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
    project TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_project_seq ON events (project, seq);
CREATE INDEX IF NOT EXISTS events_subject ON events (subject);

-- The one mutable table outside the projection. Losing it only means re-reading events.
CREATE TABLE IF NOT EXISTS cursors (
    role     TEXT NOT NULL,
    project  TEXT NOT NULL,
    last_seq INTEGER NOT NULL,
    PRIMARY KEY (role, project)
);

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
    project: str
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
            project=row["project"],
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
            "project": self.project,
            "payload": self.payload,
        }


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def dumps(value: Any) -> str:
    """Canonical JSON, so replays compare byte-for-byte."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._depth = 0
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(EVENTS_SCHEMA)
        self.conn.executescript(projector.INDEX_SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # -- transactions -------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Nestable write transaction. Only the outermost level commits."""
        with self._lock:
            outer = self._depth == 0
            if outer:
                self.conn.execute("BEGIN IMMEDIATE")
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

    # -- the log ------------------------------------------------------------

    def append(
        self,
        kind: str,
        *,
        actor: str,
        subject: str,
        project: str,
        payload: dict[str, Any] | None = None,
        ts: str | None = None,
    ) -> Event:
        ledger = KIND_TO_LEDGER.get(kind)
        if ledger is None:
            raise ValueError(f"unknown event kind {kind!r}")
        payload = payload or {}
        ts = ts or now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO events (ts, ledger, kind, actor, subject, project, payload)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ts, ledger, kind, actor, subject, project, dumps(payload)),
            )
            event = Event(
                seq=int(cur.lastrowid or 0),
                ts=ts,
                ledger=ledger,
                kind=kind,
                actor=actor,
                subject=subject,
                project=project,
                payload=json.loads(dumps(payload)),
            )
            projector.apply(conn, event)
        return event

    def events(
        self,
        *,
        after: int = 0,
        through: int | None = None,
        project: str | None = None,
        kinds: list[str] | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        sql = "SELECT * FROM events WHERE seq > ?"
        params: list[Any] = [after]
        if through is not None:
            sql += " AND seq <= ?"
            params.append(through)
        if project is not None:
            sql += " AND project = ?"
            params.append(project)
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            params.extend(kinds)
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

    def get_cursor(self, role: str, project: str = "") -> int:
        row = self.query_one(
            "SELECT last_seq FROM cursors WHERE role = ? AND project = ?", (role, project)
        )
        return int(row[0]) if row else 0

    def set_cursor(self, role: str, project: str, last_seq: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO cursors (role, project, last_seq) VALUES (?, ?, ?)"
                " ON CONFLICT (role, project) DO UPDATE SET last_seq = excluded.last_seq",
                (role, project, last_seq),
            )

    # -- maintenance ----------------------------------------------------------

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
