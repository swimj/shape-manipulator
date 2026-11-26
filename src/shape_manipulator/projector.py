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
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .store import Event

INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id          TEXT PRIMARY KEY,
    text        TEXT NOT NULL,
    refs        TEXT NOT NULL,           -- JSON list
    state       TEXT NOT NULL,           -- open | held | in_packet | subsumed
    packet_id   TEXT,
    subsumed_by TEXT,
    note        TEXT,                    -- hold reason or subsume rationale
    created_seq INTEGER NOT NULL,
    updated_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS packets (
    id            TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    size          TEXT NOT NULL,         -- S | M | L
    body_md       TEXT NOT NULL,
    item_ids      TEXT NOT NULL,         -- JSON list
    wiki_refs     TEXT NOT NULL,         -- JSON list
    rationale     TEXT NOT NULL,
    state         TEXT NOT NULL,         -- see packet lifecycle in docs/spec.md
    decision_note TEXT,
    run_id        TEXT,
    branch        TEXT,
    pr_url        TEXT,
    failure       TEXT,
    created_seq   INTEGER NOT NULL,
    updated_seq   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tensions (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    body        TEXT NOT NULL,
    item_ids    TEXT NOT NULL,           -- JSON list
    state       TEXT NOT NULL,           -- open | resolved
    resolution  TEXT,
    created_seq INTEGER NOT NULL,
    updated_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS wiki_pages (
    path        TEXT PRIMARY KEY,
    content     TEXT NOT NULL,
    source_seqs TEXT NOT NULL,           -- JSON list
    updated_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_deltas (
    seq        INTEGER PRIMARY KEY,      -- the packet_merged event
    packet_id  TEXT NOT NULL,
    pr_url     TEXT,
    completion TEXT NOT NULL,            -- JSON: parsed completion packet
    wiki_delta TEXT NOT NULL             -- JSON list of {page, change}
);
CREATE TABLE IF NOT EXISTS wiki_gaps (
    seq       INTEGER PRIMARY KEY,       -- the gap_reported event
    page      TEXT NOT NULL,             -- the page that should have had it ('' if unsure)
    missing   TEXT NOT NULL,
    found_at  TEXT NOT NULL,             -- where the agent found it (file path, doc section)
    actor     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS interventions (
    seq           INTEGER PRIMARY KEY,
    packet_id     TEXT NOT NULL,
    what_happened TEXT NOT NULL,
    why_premature TEXT NOT NULL
);
"""

# Table -> primary key column, in the order used for snapshots and clearing.
INDEX_TABLES: dict[str, str] = {
    "items": "id",
    "packets": "id",
    "tensions": "id",
    "wiki_pages": "path",
    "pending_deltas": "seq",
    "wiki_gaps": "seq",
    "interventions": "seq",
}


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _list(value: Any) -> list:
    return list(value) if isinstance(value, (list, tuple)) else []


def _str(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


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
    sets = ", ".join(f"{c} = ?" for c in cols)
    conn.execute(
        f"UPDATE packets SET {sets}, updated_seq = ? WHERE id = ?",
        (*cols.values(), e.seq, e.subject),
    )


def _set_item(conn: sqlite3.Connection, e: Event, item_id: str, **cols: Any) -> None:
    sets = ", ".join(f"{c} = ?" for c in cols)
    conn.execute(
        f"UPDATE items SET {sets}, updated_seq = ? WHERE id = ?",
        (*cols.values(), e.seq, item_id),
    )


@_on("item_added")
def _item_added(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute(
        "INSERT OR IGNORE INTO items (id, text, refs, state, created_seq, updated_seq)"
        " VALUES (?, ?, ?, 'open', ?, ?)",
        (e.subject, _str(p.get("text")), _json(_list(p.get("refs"))), e.seq, e.seq),
    )


@_on("packet_proposed")
def _packet_proposed(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    item_ids = [i for i in _list(p.get("item_ids")) if isinstance(i, str)]
    conn.execute(
        "INSERT OR IGNORE INTO packets (id, title, size, body_md, item_ids, wiki_refs,"
        " rationale, state, created_seq, updated_seq)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?)",
        (
            e.subject,
            _str(p.get("title")),
            _str(p.get("size"), "M"),
            _str(p.get("body_md")),
            _json(item_ids),
            _json(_list(p.get("wiki_refs"))),
            _str(p.get("rationale")),
            e.seq,
            e.seq,
        ),
    )
    for item_id in item_ids:
        _set_item(conn, e, item_id, state="in_packet", packet_id=e.subject)


@_on("packet_revised")
def _packet_revised(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    _set_packet(
        conn, e, state="proposed", body_md=_str(p.get("body_md")), rationale=_str(p.get("rationale"))
    )


@_on("tension_opened")
def _tension_opened(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    conn.execute(
        "INSERT OR IGNORE INTO tensions (id, title, body, item_ids, state,"
        " created_seq, updated_seq) VALUES (?, ?, ?, ?, 'open', ?, ?)",
        (
            e.subject,
            _str(p.get("title")),
            _str(p.get("body")),
            _json(_list(p.get("item_ids"))),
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


@_on("item_held")
def _item_held(conn: sqlite3.Connection, e: Event) -> None:
    _set_item(conn, e, e.subject, state="held", note=_str(e.payload.get("reason")))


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
    _set_packet(conn, e, state="approved", decision_note=_str(e.payload.get("note")) or None)


@_on("packet_discuss")
def _packet_discuss(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="discuss", decision_note=_str(e.payload.get("note")) or None)


@_on("packet_no_go")
def _packet_no_go(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="rejected", decision_note=_str(e.payload.get("note")) or None)
    # Vision: "no-go: back to intake". The packet's items return to open.
    conn.execute(
        "UPDATE items SET state = 'open', packet_id = NULL, updated_seq = ?"
        " WHERE packet_id = ? AND state = 'in_packet'",
        (e.seq, e.subject),
    )


@_on("packet_queued")
def _packet_queued(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="queued")


@_on("run_started")
def _run_started(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    _set_packet(
        conn, e, state="running", run_id=_str(p.get("run_id")) or None, branch=_str(p.get("branch")) or None
    )


@_on("pr_opened")
def _pr_opened(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    _set_packet(conn, e, state="pr_open", pr_url=_str(p.get("pr_url")) or None)
    if p.get("branch"):
        _set_packet(conn, e, branch=_str(p.get("branch")))


@_on("run_failed")
def _run_failed(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="failed", failure=_str(e.payload.get("reason")) or None)


@_on("packet_abandoned")
def _packet_abandoned(conn: sqlite3.Connection, e: Event) -> None:
    _set_packet(conn, e, state="abandoned", failure=_str(e.payload.get("reason")) or None)


@_on("packet_merged")
def _packet_merged(conn: sqlite3.Connection, e: Event) -> None:
    p = e.payload
    pr_url = _str(p.get("pr_url")) or None
    _set_packet(conn, e, state="merged")
    if pr_url:
        _set_packet(conn, e, pr_url=pr_url)
    conn.execute(
        "INSERT OR IGNORE INTO pending_deltas (seq, packet_id, pr_url, completion, wiki_delta)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            e.seq,
            e.subject,
            pr_url,
            _json(p.get("completion") if isinstance(p.get("completion"), dict) else {}),
            _json(_list(p.get("wiki_delta"))),
        ),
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
        "INSERT OR IGNORE INTO interventions (seq, packet_id, what_happened, why_premature)"
        " VALUES (?, ?, ?, ?)",
        (e.seq, e.subject, _str(p.get("what_happened")), _str(p.get("why_premature"))),
    )


# Kinds that are recorded in the log but change no index table.
for _kind in ("rebuild_diffed", "shape_requested", "compact_requested"):
    _HANDLERS[_kind] = lambda conn, e: None


# -- public API ---------------------------------------------------------------


def apply(conn: sqlite3.Connection, event: Event) -> None:
    handler = _HANDLERS.get(event.kind)
    if handler is None:
        raise ValueError(f"projector has no handler for event kind {event.kind!r}")
    handler(conn, event)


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
