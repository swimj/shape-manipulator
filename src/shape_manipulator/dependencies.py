"""Resolve a packet's dispatch target and describe open PR stacks from the packet index."""

import json
import sqlite3
from math import inf

from .projector import PACKET_ORDER, QUEUE_KEY

# Read the parent's recorded kickoff policy. A PR without a recorded policy is human-reviewed.
STACKABLE = """parent.state = 'pr_open' AND parent.merge_policy IS NOT 'auto'
    AND coalesce(parent.pr_state, 'OPEN') = 'OPEN' AND parent.branch IS NOT NULL"""
STOPPED_PARENT = "parent.state IN ('failed', 'rejected', 'abandoned', 'dismissed')"
BEFORE_START = "p.state IN ('approved', 'queued', 'proposed', 'discuss')"
PACKETS_WITH_PARENT = f"""(
    SELECT p.*, parent.state AS parent_state,
        CASE WHEN {STACKABLE} THEN parent.branch END AS parent_pr_branch,
        CASE WHEN {BEFORE_START} AND parent.state != 'merged' AND NOT ({STACKABLE})
             THEN parent.handle END AS waiting_on,
        CASE WHEN {BEFORE_START} AND {STOPPED_PARENT}
             THEN parent.state END AS dependency_issue
    FROM packets p LEFT JOIN packets parent ON parent.id = p.builds_on
)"""


def replacement_notes(db: sqlite3.Connection, packets: list[dict]) -> None:
    """Add plain-text context to packet pages without changing briefs or decision notes."""
    if not packets or db.execute("PRAGMA user_version").fetchone()[0] < 64:
        return
    by_id = {p["id"]: p for p in packets}
    for pid, prior, successor, moved in db.execute("""
        SELECT p.id, a.handle || ' · ' || a.title, b.handle || ' · ' || b.title,
               (SELECT group_concat(substr(text,1,120), ', ') FROM items
                WHERE id IN (SELECT value FROM json_each(p.moved_item_ids)))
        FROM packets p LEFT JOIN packets a ON a.id=p.supersedes
                       LEFT JOIN packets b ON b.id=p.replaced_by
        WHERE p.id IN (SELECT value FROM json_each(?))
          AND (p.supersedes IS NOT NULL OR p.replaced_by IS NOT NULL OR p.moved_item_ids IS NOT NULL)
    """, (json.dumps(list(by_id)),)):
        notes = []
        if prior:
            notes.append(("Proposed to replace " if by_id[pid]["state"] == "rejected" else "Replaces ") + prior)
        if successor:
            notes.append("Replaced by " + successor)
        if moved:
            notes.append("Restored without ideas that moved on: " + moved)
        if notes:
            by_id[pid]["replacement_note"] = "\n".join(notes)


def _handoff_order(query, handoffs: dict[str, sqlite3.Row]) -> list[str]:
    """Promote ordinary hand-offs by parent rank, preserving sibling order."""
    parents = {p["builds_on"] for p in handoffs.values() if p["builds_on"]}
    if not parents:
        return list(handoffs)

    # The parent's queue key survives kickoff. Its updated_seq, on the other
    # hand, changes on every PR update. Use the first start even across resumes.
    started = {pid: (rank, seq) for pid, rank, seq in query(f"""
        SELECT id, {QUEUE_KEY}, (SELECT MIN(seq) FROM events WHERE subject=packets.id
            AND kind IN ('run_started','run_resumed','pr_opened','pr_merge_blocked','packet_merged'))
        FROM packets WHERE id IN (SELECT value FROM json_each(?))
          AND (run_started_at IS NOT NULL OR state IN ('pr_open','merge_blocked','merged'))
        """, (json.dumps(list(parents)),))}
    if not started:
        return list(handoffs)
    chains = {pid: started[p["builds_on"]] for pid, p in handoffs.items() if p["builds_on"] in started}
    order = sorted(handoffs, key=lambda pid: chains[pid][0] if pid in chains else inf)

    # queue_seq alone cannot distinguish a deliberate interruption from a
    # move before kickoff. Only replay moves affecting a promoted position.
    affected = set(chains)
    first = min(seq for _, seq in chains.values())
    for seq, pid, target in query("""
        SELECT e.seq, e.subject, t.id FROM events e JOIN packets p ON p.id=e.subject
        JOIN packets t ON t.id=json_extract(e.payload,'$.before')
        WHERE e.kind='packet_reprioritized' AND e.seq > ?
          AND e.seq > p.approved_seq AND e.seq > t.approved_seq ORDER BY e.seq
    """, (first,)):
        if pid not in handoffs or target not in handoffs or pid == target:
            continue
        if pid not in affected and target not in affected:
            continue
        if any(key in chains and chains[key][1] >= seq for key in (pid, target)):
            continue
        order.remove(pid)
        order.insert(order.index(target), pid)
        affected.add(pid)
    return order


def queue_front_field(index_version: int) -> str:
    """Read-only clients can arrive before the first writer replays the index."""
    return "queue_front" if index_version >= 55 else "0 AS queue_front"


def ordered_packets(query, fields: str, where: str, params: tuple = ()) -> list[sqlite3.Row]:
    """Order approvals before filtering out waiting packets, so reads and claims agree."""
    rows = list(query(f"SELECT {fields} FROM {PACKETS_WITH_PARENT} p WHERE {where}"
                      f" ORDER BY {PACKET_ORDER}", params))
    approvals = {p["id"]: p for p in rows if p["state"] == "approved"}
    if not any(p["builds_on"] for p in approvals.values()):
        return rows

    # Run next precedes even a promoted child. Keep attached and urgent slots too.
    handoffs = {pid: p for pid, p in approvals.items()
                if p["execution"] == "handoff" and not p["urgent"] and not p["queue_front"]}
    ranked = iter(_handoff_order(query, handoffs))
    order = [next(ranked) if pid in handoffs else pid for pid in approvals]

    # An unstarted parent determines its waiting children's displayed place.
    # Walk the tree in queue order, including grandchildren and urgent children.
    children: dict[str, list[str]] = {}
    roots = []
    for pid in order:
        p = approvals[pid]
        if p["waiting_on"] and p["builds_on"] in approvals:
            children.setdefault(p["builds_on"], []).append(pid)
        else:
            roots.append(pid)
    result = [p for p in rows if p["state"] != "approved"]
    pending = roots[::-1]
    while pending:
        pid = pending.pop()
        result.append(approvals[pid])
        pending.extend(reversed(children.get(pid, [])))
    return result


def pr_stacks(packets: list[dict]) -> list[dict]:
    """Group connected open PRs, keeping siblings on separate paths in the label."""
    opened = {p["id"]: p for p in packets if p["state"] in ("pr_open", "merge_blocked")
              and p.get("pr_state") in (None, "OPEN")}
    children: dict[str, list[str]] = {}
    for pid, packet in opened.items():
        parent = packet.get("builds_on")
        if parent in opened:
            children.setdefault(parent, []).append(pid)

    stacks = []
    for root in children:
        if opened[root].get("builds_on") in opened:
            continue
        members, paths = [], []
        pending = [(root, opened[root]["handle"])]
        while pending:
            pid, path = pending.pop()
            members.append(pid)
            if pid not in children:
                paths.append(path)
            for child in reversed(children.get(pid, [])):
                pending.append((child, f"{path} → {opened[child]['handle']}"))
        stacks.append({"label": " · ".join(paths), "packet_ids": members})
    return stacks
