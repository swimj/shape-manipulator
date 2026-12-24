"""Intake waits. Read current work from the projection and freeze the reason for each revisit."""

from __future__ import annotations

import json
import sqlite3
from collections import deque
from typing import TYPE_CHECKING, Any, Iterator

from .projector import COVERAGE_ENDINGS, LIVE_PACKET_STATES, OPEN_PACKET

if TYPE_CHECKING:
    from .store import Store

RESOLUTION_EVENTS = COVERAGE_ENDINGS | {"item_completed", "item_dropped", "item_subsumed"}

# Use the same links for wait outcomes and cycle detection. Completion keeps
# delivered parts across attempts and sheds failures. A late PR always counts.
_COVERING = f"""
    FROM item_packets l JOIN packets p ON p.id = l.packet_id JOIN items i ON i.id = l.item_id
    WHERE (p.state IN {LIVE_PACKET_STATES}
        OR (i.split_completed_seq IS NULL AND l.retired_seq IS NULL)
        OR (i.split_completed_seq IS NOT NULL AND l.partial = 1 AND p.state = 'merged'))
"""
_PACKET = f"p.id, p.handle, p.title, p.state, p.shelve_reason, (p.{OPEN_PACKET}) AS open"
_ENDINGS = {"merged": "merged", "rejected": "no-go without merge",
            "dismissed": "dismissed without merge", "abandoned": "abandoned without merge"}


def review_candidates(store: Store, cursor: int, now: str) -> list[dict]:
    """The original hold must still be pending. A retry skips any already converted."""
    return [dict(row) for row in store.query("""
        SELECT i.id, i.text, i.note AS reason, i.revisit_at, i.updated_seq AS hold_seq, e.actor, e.ts AS held_at
        FROM events r, json_each(r.payload, '$.hold_seqs') s
        JOIN events e ON e.seq = s.value JOIN items i ON i.id = e.subject AND i.updated_seq = e.seq
        WHERE r.kind = 'hold_review_requested' AND r.seq > ?
        AND i.state = 'held' AND i.revisit_kind = 'interval' AND i.revisit_due_seq IS NULL AND i.revisit_at > ?
        AND NOT EXISTS (SELECT 1 FROM json_each(i.labels) WHERE value = 'experiment')
        ORDER BY i.created_seq
    """, (cursor, now))]


def _packet(row: sqlite3.Row) -> dict[str, Any]:
    result = {"kind": "packet", **dict(row), "open": bool(row["open"])}
    if result["shelve_reason"] is None:
        del result["shelve_reason"]
    if not result["open"]:
        result["outcome"] = _ENDINGS[row["state"]]
    return result


def _item(store: Store, target: str) -> dict[str, Any]:
    """A fold redirects the wait. A return to intake takes priority over the last attempt."""
    chain = []
    seen = set()
    while target not in seen:
        seen.add(target)
        row = store.query_one("SELECT id, text, state, subsumed_by FROM items WHERE id = ?", (target,))
        if not row:
            chain.append({"id": target, "state": "unknown"})
            break
        chain.append({"id": target, "text": row["text"], "state": row["state"]})
        if row["state"] != "subsumed":
            break
        target = row["subsumed_by"]

    result = {"kind": "item", **chain[0], "open": True}
    if len(chain) > 1:
        result["folded_into"] = chain[1:]
    state = chain[-1]["state"]
    if state == "dropped":
        result.update(open=False, outcome="dropped without merge")
    else:
        packets = [_packet(p) for p in store.query(f"""
            SELECT {_PACKET} {_COVERING} AND l.item_id = ? ORDER BY l.created_seq
        """, (target,))]
        if packets:
            result["packets"] = packets
        states = {p["state"] for p in packets}
        if state == "in_packet" and states and states <= {"merged", "dismissed"}:
            outcome = packets[0]["outcome"] if len(states) == 1 else "some merged, others dismissed without merge"
            result.update(open=False, outcome=outcome)
    return result


def prerequisites(store: Store, item_id: str) -> list[dict[str, Any]]:
    result = []
    for kind, target in store.query("SELECT kind, target_id FROM hold_prerequisites"
                                    " WHERE item_id = ? ORDER BY position", (item_id,)):
        if kind == "item":
            result.append(_item(store, target))
        else:
            packet = store.query_one(f"SELECT {_PACKET} FROM packets p WHERE id = ?", (target,))
            result.append(_packet(packet) if packet else
                          {"kind": "packet", "id": target, "state": "unknown", "open": True})
    return result


def _edges(store: Store, node: str) -> Iterator[str]:
    item = store.query_one("SELECT state, subsumed_by, revisit_due_seq FROM items WHERE id = ?", (node,))
    if item:
        if item["state"] == "subsumed":
            yield item["subsumed_by"]
            return
        if item["state"] == "dropped":
            return
        if item["state"] == "held" and item["revisit_due_seq"] is None:
            for row in store.query("SELECT target_id FROM hold_prerequisites WHERE item_id = ?", (node,)):
                yield row[0]
        for row in store.query(f"SELECT p.id {_COVERING} AND l.item_id = ? AND p.{OPEN_PACKET}", (node,)):
            yield row[0]
        return

    packet = store.query_one(f"SELECT builds_on FROM packets WHERE id = ? AND {OPEN_PACKET}", (node,))
    if packet:
        if packet["builds_on"]:
            yield packet["builds_on"]
        for row in store.query(f"SELECT l.item_id {_COVERING} AND l.packet_id = ?", (node,)):
            yield row[0]


def wait_loop(store: Store, item_id: str, targets: list[str]) -> str | None:
    """Find a path back to the new hold, ignoring cycles elsewhere in the graph."""
    queue = deque(targets)
    parent = dict.fromkeys(targets, item_id)
    while queue:
        node = queue.popleft()
        if node == item_id:
            path = [item_id]
            node = parent[node]
            while node != item_id:
                packet = store.query_one("SELECT handle FROM packets WHERE id = ?", (node,))
                path.append(f"{packet[0]} ({node})" if packet else node)
                node = parent[node]
            path.append(item_id)
            return " -> ".join(reversed(path))
        for child in _edges(store, node):
            if child not in parent:
                parent[child] = node
                queue.append(child)
    return None


def _release(item, now: str, work: list[dict]) -> dict | None:
    if item["revisit_at"] and item["revisit_at"] <= now:
        trigger = item["revisit_kind"]
    elif item["revisit_kind"] == "safety_net" and work and not any(p["open"] for p in work):
        trigger = "prerequisites"
    else:
        return None
    return {"trigger": trigger, "prerequisites": work}


def pending(store: Store, now: str, *, linked_only: bool = False) -> Iterator[dict]:
    """Shared by the read-only signal check, peeks and observers under the write lock."""
    for item in store.query("""
        SELECT id, text, note AS reason, revisit_at, revisit_kind, updated_seq AS hold_seq
        FROM items WHERE revisit_at IS NOT NULL AND revisit_due_seq IS NULL
        AND (revisit_at <= ? OR revisit_kind = 'safety_net')
        AND (NOT ? OR EXISTS (SELECT 1 FROM hold_prerequisites WHERE item_id = items.id))
        ORDER BY revisit_at, updated_seq
    """, (now, linked_only)):
        release = _release(item, now, prerequisites(store, item["id"]))
        if release:
            yield {**dict(item), "release": release}


def observe(store: Store, now: str, *, peek: bool = False, linked_only: bool = False) -> list[dict]:
    """Under the caller's write lock, give each release a sequence both roles can acknowledge."""
    notices = []
    for item in pending(store, now, linked_only=linked_only):
        if not peek:
            actor = "system:holds" if item["release"]["trigger"] == "prerequisites" else "system:clock"
            store.append("item_revisit_due", actor=actor, subject=item["id"], ts=now,
                         payload={k: v for k, v in item.items() if k not in ("id", "text")})
        notices.append(item)
    return notices


def details(store: Store, item: dict, now: str) -> dict:
    """Current states can diverge from the ones that brought the item back."""
    work = prerequisites(store, item["id"])
    if seq := item["revisit_due_seq"]:
        payload = store.query_one("SELECT payload FROM events WHERE seq = ?", (seq,))[0]
        release = json.loads(payload).get("release", {"trigger": "interval", "prerequisites": []})
    else:
        release = _release(item, now, work)
    return {"revisit_kind": item["revisit_kind"], "prerequisites": work,
            "due": bool(release) or item["revisit_at"] is None, "release": release}
