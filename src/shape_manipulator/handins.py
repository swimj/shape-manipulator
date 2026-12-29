"""Read a hand-in's origin from its receipt, with the packet's current PR."""

import json
import sqlite3
from contextlib import closing

from .config import Config

# Keep this separate from an accepted item's own packet assignment. Historical
# receipts and local or research submissions have no source_packet.
SOURCE_PACKET = """(
    SELECT json_object('id', p.id, 'handle', p.handle, 'title', p.title, 'pr_url', p.pr_url,
                       'run_id', json_extract(e.payload, '$.run_id'))
    FROM packets p WHERE p.id=json_extract(e.payload, '$.packet_id')
) AS source_packet"""

# Only a server receipt can identify a project or provide a reply address.
PROJECT_MESSAGE = """CASE WHEN e.actor='system:project'
    THEN json_extract(e.payload, '$.project_message') END AS project_message"""
PROJECT_LABEL = "sm project · "
ANSWER_LABELS = {
    "answered": "Project question answered",
    "failed": "Project research failed",
    "waiting": "Project question waiting for Justin",
}


def origin(row: dict) -> dict:
    if message := row.pop("project_message", None):
        row["project_message"] = json.loads(message)
    elif row.get("source", "").strip().casefold().startswith(PROJECT_LABEL):
        # Even clients displaying only the source string must distinguish a
        # self-described label from sm's reserved project attribution.
        row["source"] = "Outside label · " + row["source"]
    return row


# An acceptance event names the new item as its subject. A dismissal names the receipt.
APP_ACTIONS = {"item_added": "accepted hand-in", "handin_dismissed": "dismissed hand-in"}
APP_REVIEW_JOIN = """LEFT JOIN handins h ON h.id=CASE
    WHEN e.kind='item_added' THEN json_extract(e.payload, '$.handin_id')
    WHEN e.kind='handin_dismissed' THEN e.subject END
    LEFT JOIN events receipt ON receipt.seq=h.created_seq AND receipt.actor='system:project'"""
REVIEW_SENDER = "json_extract(receipt.payload, '$.project_message.sender') AS sender"


# Only implementer receipts count toward the quota or qualify as matches, even after review.
PACKET_RECEIPTS = """
    SELECT h.id, h.summary, h.body FROM handins h JOIN events e ON e.seq=h.created_seq
    WHERE e.actor GLOB 'implementer:*' AND json_extract(e.payload, '$.packet_id')=? ORDER BY h.created_seq
"""

# Both duplicate checks use the receipt actor. Outside submitters choose their own source text.
PENDING_AGENT_BRIEFS = """(
    SELECT h.id, h.summary, h.body, h.created_seq,
           json_object('id', p.id, 'handle', p.handle) AS source_packet
    FROM handins h JOIN events e ON e.seq=h.created_seq
    JOIN packets p ON p.id=json_extract(e.payload, '$.packet_id')
    WHERE h.state='pending' AND (e.actor GLOB 'implementer:*' OR e.actor GLOB 'harvester:*')
)"""

WITH_SOURCE = f"""(
    SELECT h.*, e.ts AS received_at, json_extract(e.payload, '$.attachments') AS attachments,
           {SOURCE_PACKET}, {PROJECT_MESSAGE}
    FROM handins h JOIN events e ON e.seq=h.created_seq
)"""


def pending(db: sqlite3.Connection) -> str:
    """A question first needs review when automation stops, possibly long after receipt."""
    if db.execute("PRAGMA user_version").fetchone()[0] < 60:
        return f"(SELECT *, created_seq AS pending_seq, NULL AS problem FROM {WITH_SOURCE} WHERE state='pending')"
    return f"""(
        SELECT h.*, coalesce(a.exhausted_seq, r.updated_seq, h.created_seq) AS pending_seq,
               CASE WHEN a.exhausted_seq IS NOT NULL THEN 'Project answer delivery stopped'
                    WHEN r.state IN ('failed','capped') THEN 'Project research failed' END AS problem
        FROM {WITH_SOURCE} h
        LEFT JOIN project_messages a ON a.answer_for=h.id
        LEFT JOIN research_questions r ON r.message_id=h.id
        WHERE h.state='pending'
    )"""


def caption(packet: dict) -> str:
    # Keep both references even when the chief's digest clips a long title.
    parts = [packet["handle"], packet["pr_url"], packet["title"]]
    return " · ".join(part for part in parts if part)


def collected(db: sqlite3.Connection, name: str, entry_id: str) -> str | None:
    receipt = db.execute("""
        SELECT subject FROM events WHERE kind='handin_received'
        AND json_extract(payload, '$.collection')=? AND json_extract(payload, '$.entry_id')=?
    """, (name, entry_id)).fetchone()
    return receipt[0] if receipt else None


def collection_status(db: sqlite3.Connection, cfg: Config) -> list[dict]:
    names = (cfg.diagnostics or {}).get("collections")
    if not names:
        return []
    rows = db.execute("""
        SELECT n.value AS name, c.last_success, c.problem, c.notice_seq, e.subject AS handin_id,
               json_extract(e.payload, '$.entry_id') AS last_entry, json_extract(e.payload, '$.entry_at') AS entry_at
        FROM json_each(?) n LEFT JOIN collection_state c ON c.name=n.value
        LEFT JOIN events e ON e.seq=c.last_receipt ORDER BY n.key
    """, (json.dumps(names),))
    return [dict(row) for row in rows]


def app_detail(cfg: Config, handin_id: str) -> dict | None:
    """One read transaction, including the brief for packets no longer in Work."""
    from .store import open_reader

    with closing(open_reader(cfg.db_path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        row = db.execute(f"""
            SELECT id, state, summary, source, body, refs, labels, attachments, source_packet, project_message
            FROM {WITH_SOURCE} WHERE id=?
        """, (handin_id,)).fetchone()
        if row is None:
            return None
        detail = origin(dict(row))
        for key in ("refs", "labels"):
            detail[key] = json.loads(detail[key])
        if source := detail.pop("source_packet"):
            packet = json.loads(source)
            extra = db.execute("SELECT state, execution, size, body_md, go_on_clear FROM packets WHERE id=?",
                               (packet["id"],)).fetchone()
            detail["source_packet"] = {**packet, **dict(extra)}
        detail["attachments"] = [{k: f[k] for k in ("name", "type", "size")}
                                 for f in json.loads(detail["attachments"] or "[]")]
        return detail
