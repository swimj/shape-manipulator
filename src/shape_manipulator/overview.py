"""A consistent, read-only snapshot for the Mac app and SSH clients."""

import hashlib
import json
import sqlite3
from contextlib import closing
from math import inf
from typing import Literal

from . import conflicts, landing, replies, upgrade_pending
from .activity import recent_activity
from .config import PACKET_IMPLEMENTER_KEYS, Config, packet_route_name
from .core import DECISIONS, LESSONS_BY_STATE, PacketChanged, _rows, can_prioritize, feedback_stage
from .dependencies import BEFORE_START, PACKETS_WITH_PARENT, STOPPED_PARENT, ordered_packets, pr_stacks, queue_front_field
from .projector import NEEDS_YOU, OPEN_PACKET
from .restack import rebase_advice, rebase_refusal, stopped_rebase
from .steering import PACKET_GUIDANCE, RECENT_STEERS
from .store import open_reader


RUN_LABELS = {
    "chief": "Chief usage",
    "shaper": "Shaper run",
    "implementer": "Implementer run",
    "completion": "Completion run",
    "compactor": "Compactor run",
    "reviewer": "Reviewer run",
    "research": "Research run",
}


def _run_detail(payload: dict) -> str:
    role = payload.get("role")
    label = RUN_LABELS.get(role) if isinstance(role, str) else None
    if label is None:
        return "Run recorded"
    if payload.get("agent") in ("claude", "codex", "custom"):
        label += f" · {payload['agent'].title()}"

        for key in ("model", "effort"):
            if isinstance(payload.get(key), str) and payload[key] != "custom":
                label += f" · {payload[key]}"
    duration = payload.get("duration_s")
    if type(duration) not in (int, float) or not 0 <= duration < inf:
        return label
    seconds = round(duration)
    if seconds < 60:
        return f"{label} · {seconds} s"
    return f"{label} · {round(duration / 60)} min"


def _packet_source(index_version: int) -> str:
    if index_version >= 14:
        return "packets"
    # A read-only client can arrive before the first writer replays the new projection.
    return """(SELECT CASE WHEN p.state='discuss' THEN (
                   SELECT CASE kind WHEN 'packet_flagged' THEN 'human' ELSE 'shaper' END
                   FROM events WHERE subject=p.id AND kind IN ('packet_flagged','packet_discuss')
                   ORDER BY seq DESC LIMIT 1
               ) END AS discussion_owner, p.* FROM packets p)"""


def heartbeat(cfg: Config) -> dict:
    with closing(open_reader(cfg.db_path)) as db:
        db.execute("BEGIN")
        seq, tensions = db.execute("""
            SELECT coalesce(max(seq), 0), (SELECT count(*) FROM tensions WHERE state = 'open') FROM events
        """).fetchone()
        version = db.execute("PRAGMA user_version").fetchone()[0]
        needing_you = f"SELECT id, state FROM {_packet_source(version)} p WHERE ({NEEDS_YOU})"
        if version >= 7:  # packet amendments identify the stop they answer
            needing_you += f" AND NOT ({replies.queued_sql(db)})"
        if version >= 62:
            needing_you += " AND stop_reason IS NOT 'handback'"
        if version >= 25:
            needing_you += """ AND NOT (state='merge_blocked' AND joined=0 AND restack_job IS NOT NULL
                                AND restack_attention=0 AND json_extract(restack_job,'$.stage') IS NOT 'manual')"""
            needing_you += " UNION SELECT id,state FROM packets WHERE state='pr_open' AND feedback_question IS NOT NULL"
        if version >= 46:
            needing_you += """ UNION SELECT id,state FROM packets
                               WHERE state='pr_open' AND json_extract(check_fix,'$.attention') IS NOT NULL"""
        if version >= 20:
            needing_you += f""" UNION SELECT p.id, p.state FROM packets parent
                JOIN packets p ON p.builds_on = parent.id WHERE {STOPPED_PARENT} AND {BEFORE_START}"""
        if version >= 23:
            needing_you += " UNION SELECT id,state FROM packets WHERE state='pr_open' AND restack_attention=1"
        if version >= 54:
            needing_you += " UNION SELECT id,state FROM packets WHERE json_extract(landing,'$.stage')='needs_you'"
        packets = db.execute(needing_you + " ORDER BY 1").fetchall()
        digest = hashlib.blake2s(json.dumps(packets).encode(), digest_size=12).hexdigest()
        return {"seq": seq, "needs_you": digest, "open_tensions": tensions}


def _strings(record: dict, key: str) -> list[str]:
    entries = record.get(key)
    return [s for s in entries if isinstance(s, str) and s.strip()] if isinstance(entries, list) else []


def _merge_records(version: int) -> str:
    # Both read-only endpoints can precede the first writer after an upgrade.
    return ("merge_records" if version >= 61 else
            "(SELECT seq,subject AS packet_id,seq AS completion_seq FROM events WHERE kind='packet_merged')")


def merge_page(cfg: Config, after: int, before: int | None, limit: int) -> dict:
    """Read committed merge events without opening a writer or moving role cursors."""
    if not 0 <= after < 2**63 or (before is not None and not 0 < before < 2**63) or not 1 <= limit <= 500:
        raise ValueError("Expected valid event sequences and a limit from 1 to 500.")
    with closing(open_reader(cfg.db_path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        through = db.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
        upper = through if before is None else min(through, before - 1)
        records = _merge_records(db.execute("PRAGMA user_version").fetchone()[0])
        select = f"""
            SELECT m.seq,m.ts,m.kind,r.packet_id,p.handle,p.title,c.payload,
                   json_extract(m.payload,'$.pr_url') AS pr_url
            FROM {records} r JOIN events m ON m.seq=r.seq JOIN packets p ON p.id=r.packet_id
            LEFT JOIN events c ON c.seq=r.completion_seq"""
        rows = db.execute(select + " WHERE r.seq>? AND r.seq<=? ORDER BY r.seq DESC LIMIT ?",
                          (after, upper, limit + 1)).fetchall()
        # A summary can arrive after the client saved the merge's sequence.
        # Send replacements separately so paging and New still use merge time.
        updates = db.execute(select + " WHERE r.seq<=? AND r.completion_seq>? ORDER BY r.seq DESC",
                             (after, after)).fetchall() if after and before is None else []
        page = rows[:limit]
        entries = []
        for row in page + updates:
            entry = dict(row)
            data = entry.pop("payload")
            if data is None:
                entries.append({**entry, "completion_pending": True, "summary": "Summary pending"})
                continue
            payload = json.loads(data)
            record = payload.get("completion")
            if not isinstance(record, dict):
                record = {}
            entry["summary"] = record.get("summary") or ""
            for key in ("blurb", "attention_reason"):
                if isinstance(record.get(key), str):
                    entry[key] = record[key]
            if "hand_checks" in record:
                entry["hand_checks"] = _strings(record, "hand_checks")
            if links := record.get("concerns"):
                entry["concerns"] = links
            idea = payload.get("idea")
            if isinstance(idea, dict) and isinstance(idea.get("text"), str) and idea["text"].strip():
                entry["idea"] = idea
            entries.append(entry)
        links = [link for entry in entries for link in entry.get("concerns", [])]
        if links:
            ids = [link["handin_id"] for link in links]
            states = dict(db.execute("SELECT id, state FROM handins WHERE id IN (SELECT value FROM json_each(?))",
                                     (json.dumps(ids),)))
            for link in links:
                link["state"] = states[link["handin_id"]]
        result = {"through_seq": through, "entries": entries[:len(page)], "has_more": len(rows) > limit}
        if updates:
            result["completion_updates"] = entries[len(page):]
        if after and before is None:
            # The app keeps previously read merges. Send later reviews even
            # when no new merge landed, using the same snapshot and cursor.
            reviews = db.execute("""
                SELECT h.id, h.state FROM events e
                JOIN handins h ON h.id=CASE WHEN e.kind='item_added'
                    THEN json_extract(e.payload,'$.handin_id') ELSE e.subject END
                JOIN events receipt ON receipt.seq=h.created_seq
                WHERE e.seq>? AND e.kind IN ('item_added','handin_dismissed','handin_referenced')
                    AND json_extract(receipt.payload,'$.packet_id') IS NOT NULL
            """, (after,))
            result["handin_reviews"] = dict(reviews)
        return result


def _completion(merge: dict, harvested_at: str, wiki_pending: bool) -> dict:
    record = merge.get("completion")
    if not isinstance(record, dict):
        record = {}
    result: dict = {"harvested_at": harvested_at, "wiki_pending": wiki_pending}
    summary = record.get("summary")
    result["summary"] = summary.strip() if isinstance(summary, str) else ""
    for key in ("changes", "decisions", "follow_ups", "prs"):
        result[key] = _strings(record, key)
    # Absence preserves the historical, mixed meaning of follow_ups.
    if "hand_checks" in record:
        result["hand_checks"] = _strings(record, "hand_checks")
    delta = merge.get("wiki_delta")
    result["wiki_delta"] = [
        d for d in delta if isinstance(d, dict)
        and all(isinstance(d.get(key), str) and d[key].strip() for key in ("page", "change"))
    ] if isinstance(delta, list) else []
    return result


def _app_actions(packet: dict, *, is_queue_front: bool) -> list[str]:
    state = packet["state"]
    if can_prioritize(packet):
        if packet["urgent"]:
            return ["not-urgent"]
        # Keep the v1 action name for Run next on released Macs (see app_actions).
        return [] if is_queue_front else ["urgent"]
    if state == "deferred":
        return ["undefer"]
    if state == "failed":
        return ["dismiss"]
    return [action.replace("_", "-") for action in ("go", "no_go", "defer") if state in DECISIONS[action][1]]


def _wiki_seq(db: sqlite3.Connection) -> int:
    # One seek to the end of each kind in events_kind_seq, including direct page edits.
    return max(db.execute("SELECT coalesce(max(seq),0) FROM events WHERE kind=?", (kind,)).fetchone()[0]
               for kind in ("page_written", "page_deleted", "wiki_compacted", "rebuild_diffed"))


def _wiki_data(db: sqlite3.Connection) -> dict:
    diffs = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='wiki_diffs'").fetchone():
        diffs = [dict(row) for row in db.execute("""
            SELECT d.seq,e.ts,d.actor,d.before_seq,d.changes,json_extract(e.payload,'$.summary') AS summary
            FROM wiki_diffs d JOIN events e ON e.seq=d.seq ORDER BY d.seq DESC
        """)]
        for diff in diffs:
            diff["changes"] = json.loads(diff["changes"])
    audit = db.execute("SELECT seq,ts,subject,payload FROM events WHERE kind='rebuild_diffed' "
                       "ORDER BY seq DESC LIMIT 1").fetchone()
    comparison = None
    if audit:
        payload = json.loads(audit["payload"])
        comparison = {"seq": audit["seq"], "ts": audit["ts"], "revision": audit["subject"],
                      "before_seq": payload.get("through_seq", 0), "changes": payload.get("changes", {})}
    pages = db.execute("SELECT path,content FROM wiki_pages ORDER BY path != 'index.md',path")
    return {"wiki": [dict(page) for page in pages], "diffs": diffs, "rebuild": comparison}


def snapshot(cfg: Config, *, revisions_after: int | None = None, selected_packet: str | None = None,
             view: Literal["full", "live", "wiki"] = "full") -> dict:
    db = open_reader(cfg.db_path)
    db.row_factory = sqlite3.Row

    def rows(sql: str, params: tuple = ()) -> list[dict]:
        return [dict(row) for row in db.execute(sql, params)]

    try:
        db.execute("BEGIN")
        if view == "wiki":
            return {"wiki_seq": _wiki_seq(db), **_wiki_data(db)}
        backlog = rows("""
            SELECT i.id, i.text, i.state, CASE WHEN i.state='held' THEN i.note END AS hold_reason,
                   round((julianday('now') - julianday(e.ts)) * 24, 2) AS age_hours
            FROM items i JOIN events e ON e.seq=i.created_seq
            WHERE i.state IN ('open','held') ORDER BY i.created_seq DESC
        """)
        tensions = rows("SELECT id,title,body,item_ids FROM tensions WHERE state='open' ORDER BY created_seq")
        tensions_by_item: dict[str, list[dict]] = {}
        for tension in tensions:
            for item_id in json.loads(tension.pop("item_ids")):
                tensions_by_item.setdefault(item_id, []).append(tension)
        for item in backlog:
            item["tensions"] = tensions_by_item.get(item["id"], [])
        # Snapshot can be the first read after an upgrade, before a writer rebuilds the index.
        index_version = db.execute("PRAGMA user_version").fetchone()[0]
        if index_version >= 17:
            active_lessons = rows(LESSONS_BY_STATE, ("active",))
        else:
            active_lessons = rows("""
                SELECT i.seq AS id, i.packet_id, p.handle, i.what_happened, i.why_premature,
                       'active' AS state, NULL AS note, NULL AS closed_by
                FROM interventions i LEFT JOIN packets p ON p.id = i.packet_id ORDER BY i.seq
            """)
        run_fields = ("stop_reason,joined,harness" if index_version >= 12
                      else "NULL AS stop_reason,0 AS joined,'codex' AS harness")
        if index_version >= 7:
            run_fields += f",blocked_seq,reply_deferred,{replies.stage_sql(db)} AS reply_stage"
        # Packet pages keep these details when the packet moves to Recently merged.
        detail_fields = "p.decision_note,p.updated_seq"
        if index_version >= 15:
            detail_fields += ",p.model,p.reasoning_effort,p.service_tier"
        revision_flag = "revision_kept_go" if index_version >= 16 else "0 AS revision_kept_go"
        source = _packet_source(index_version)
        if index_version >= 20:
            source = PACKETS_WITH_PARENT
            run_fields += ",waiting_on,dependency_issue,pr_state"
            # The parent may have left Work (rejected or outside the ten latest merges).
            detail_fields += """,p.builds_on,
                (SELECT handle FROM packets WHERE id=p.builds_on) AS parent_handle,
                (SELECT state FROM packets WHERE id=p.builds_on) AS parent_state"""
        if index_version >= 23:
            detail_fields += ",p.restack_note"
            run_fields += ",restack_attention,restack_job"
        if index_version >= 25:
            detail_fields += ",p.feedback_question"
        if index_version >= 31:
            run_fields += ",pr_conflicting"
        if index_version >= 33:
            run_fields += ",implementer"
        if index_version >= 34:
            detail_fields += ",p.route"
        elif index_version == 33:
            # A chief pin can equal the light entry even before replay adds its route column.
            run_fields += """,CASE WHEN implementer != '{}' THEN (
                SELECT CASE WHEN kind IN ('packet_go','packet_routed') THEN 'pinned' END FROM events
                WHERE subject=p.id AND kind IN ('packet_proposed','packet_revised','packet_revised_after_go',
                    'packet_reproposed_after_go','packet_go','packet_routed') AND json_type(payload,'$.implementer')='object'
                ORDER BY seq DESC LIMIT 1) END AS route"""
        if index_version >= 42:
            detail_fields += ",p.feedback_outcome,p.feedback_reply"
        if index_version >= 46:
            detail_fields += ",p.check_fix"
        if index_version >= 51:
            run_fields += ",shelved_at,shelve_reason,shelved_from"
        if index_version >= 54:
            run_fields += ",landing,merge_policy,pr_head"
        detail_fields += ",p.route_wait" if index_version >= 50 else ",NULL AS route_wait"
        fields = (f"id,handle,title,size,execution,state,urgent,go_on_clear,body_md,{detail_fields},discussion_owner,"
                  f"question,pr_url,failure,thread_id,run_id,run_started_at,worktree,revised_seq,{revision_flag},{run_fields}")
        if index_version >= 30:
            packets = _rows(ordered_packets(db.execute, fields + "," + queue_front_field(index_version), OPEN_PACKET))
        else:
            packets = _rows(db.execute(f"SELECT {fields} FROM {source} p WHERE {OPEN_PACKET} ORDER BY urgent DESC, created_seq"))
        # A waiting chain can take the next lane when its parent merges.
        # Keep Run next available on the ready approval behind it.
        front = next((p for p in packets if can_prioritize(p) and not p["urgent"]), None)
        queue_front_id = front["id"] if front and not (front.get("waiting_on") or front.get("route_wait")) else None
        home = cfg.instance_dir or cfg.db_path.parent
        paused = upgrade_pending.is_pending(home)
        runs_dir = home / "runs"
        routes = cfg.route_settings
        through = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
        for packet in packets:
            if index_version >= 7:
                if issue := replies.issue(packet):
                    packet["reply_issue"] = issue
                label = replies.LABELS.get(packet.pop("reply_stage"))
                packet.pop("reply_deferred")
                packet["reply_queued"] = int(label is not None)
                if label:
                    packet["reply_label"] = label
            route = packet["route"] = packet_route_name(packet, routes)
            pin = packet.pop("implementer", None)
            choice = pin if route == "pinned" else routes.get(route)
            if route != "default" and choice and packet["state"] in ("proposed", "discuss", "deferred", "approved", "queued"):
                packet.update({k: choice[k] for k in PACKET_IMPLEMENTER_KEYS if isinstance(choice.get(k), str)})
            packet["app_actions"] = _app_actions(packet, is_queue_front=packet["id"] == queue_front_id)
            if index_version >= 54:
                if not packet["pr_head"]:
                    packet.pop("pr_head")
                can_land = cfg.merge_policy == "review" and landing.approval_refusal(packet) is None
                approval = packet.pop("landing")
                packet.pop("merge_policy")
                if approval:
                    packet["landing"] = {key: approval[key] for key in ("stage", "reason")}
                    packet["landing"]["prs"] = [
                        row[0] for row in db.execute("""SELECT pr_url FROM packets
                        WHERE json_extract(landing,'$.seq')=? AND json_extract(landing,'$.stage')!='confirmed'
                        ORDER BY json_extract(landing,'$.position')""", (approval["seq"],))]
                    if approval["stage"] not in ("confirmed", "submitted"):
                        packet["app_actions"].append("cancel-landing")
                if can_land and (not approval or approval["stage"] == "needs_you"):
                    packet["app_actions"].append("land")
                    try:
                        packet["landing_preview"] = landing.recorded(cfg, db, packet["id"], through)
                    except PacketChanged:
                        pass  # Require a live lookup for an incomplete or ineligible path.
                if stopped_rebase(packet) and rebase_refusal(packet) is None:
                    # Include a next step even for stops saved before the app upgrade.
                    note = packet["restack_note"] or "Rebase needs attention."
                    packet["restack_note"] = rebase_advice(note, can_land=can_land)
                elif packet["state"] == "merge_blocked" and not packet["restack_job"] and rebase_refusal(packet) is None:
                    reason = packet["failure"] or "The hand-off PR is still open."
                    packet["failure"] = f"{reason} Ask Chief for a rebase if needed."
            if packet["thread_id"] and packet["worktree"]:
                packet["attach_command"] = cfg.attach_command(packet["handle"])
            if packet["state"] == "shelved":
                # Released v1 clients route unknown states to Needs you. Carry
                # this in their parked group without any decision actions.
                packet["state"] = "deferred"
                packet.pop("restack_job", None)
                continue
            stage = feedback_stage(packet)
            if "restack_note" in packet:
                packet["restack_note"] = conflicts.restack_note(db.execute, packet)
            if rebase := conflicts.rebase_stage(packet):
                packet["rebase_stage"] = rebase
            job = packet.pop("restack_job", None)
            if stage:
                packet["feedback_stage"] = stage
            elif packet.get("check_fix"):
                stage = packet["check_fix"].get("stage")
            if paused and (packet["state"] in ("approved", "queued") or packet.get("reply_queued") or stage == "queued"):
                packet["dispatch_wait"] = upgrade_pending.PAUSED
            if stage == "agent":
                packet.update(run_id=job["run_id"], run_started_at=job["started_at"])
            running = packet["state"] == "running" or stage == "agent"
            if running and not packet["joined"] and packet["run_id"] != "attached":
                packet["activity"] = recent_activity(runs_dir, packet["run_id"])
        completed = rows(f"""
            SELECT p.id,p.handle,p.title,p.size,p.execution,p.state,p.go_on_clear,p.body_md,p.question,{revision_flag},
                   p.pr_url,p.failure,p.thread_id,{detail_fields},c.payload,e.ts AS harvested_at,d.seq AS pending_seq,
                   CASE WHEN c.seq IS NULL THEN json_extract(e.payload,'$.check_targets') END AS targets
            FROM packets p JOIN {_merge_records(index_version)} r ON r.seq = (
                SELECT seq FROM {_merge_records(index_version)} WHERE packet_id=p.id ORDER BY seq DESC LIMIT 1
            )
            JOIN events e ON e.seq=r.seq LEFT JOIN events c ON c.seq=r.completion_seq
            LEFT JOIN pending_deltas d ON d.seq=r.completion_seq
            WHERE p.state='merged' ORDER BY r.seq DESC LIMIT 10
        """)
        for packet in completed:
            if packet.get("check_fix"):
                packet["check_fix"] = json.loads(packet["check_fix"])
            payload, targets = packet.pop("payload"), packet.pop("targets")
            ts, pending = packet.pop("harvested_at"), packet.pop("pending_seq")
            if payload is None:
                packet["completion_pending"] = True
                packet["merged_prs"] = [t["pr_url"] for t in json.loads(targets or "[]")]
            else:
                packet["completion"] = _completion(json.loads(payload), ts, pending is not None)
        if index_version >= 41:
            for packet in packets + completed:
                if not packet.get("check_fix"):
                    packet.pop("check_fix", None)
                if not packet.get("feedback_reply"):
                    packet.pop("feedback_outcome", None)
                    packet.pop("feedback_reply", None)
                if guidance := rows(PACKET_GUIDANCE, (packet["id"],)):
                    packet["guidance"] = guidance
        events = rows("""
            SELECT e.seq,e.ts,e.kind,e.subject,e.actor,p.handle,
                   CASE WHEN e.kind='pr_feedback_requested' THEN 'Justin via chief · PR feedback requested'
                        WHEN e.kind='handin_received' AND e.actor='system:project' THEN json_extract(e.payload,'$.source')
                        WHEN e.kind='pr_restacked' THEN json_extract(e.payload,'$.note') END AS detail,
                   CASE WHEN e.kind='run_recorded' THEN e.payload END AS run_payload
            FROM events e LEFT JOIN packets p ON p.id=e.subject
            WHERE e.kind NOT IN ('run_steering_opened','run_steering_closed','collection_checked','collection_file_failed')
            ORDER BY e.seq DESC LIMIT 40
        """)
        for event in events:
            payload = event.pop("run_payload")
            if payload is not None:
                event["detail"] = _run_detail(json.loads(payload))
        result = {
            "version": 1, "project": cfg.name, "through_seq": through,
            "implementer_routes": routes,
            "packets": packets + completed, "pr_stacks": pr_stacks(packets),
            "backlog": backlog, "tensions": tensions,
            "active_lessons": active_lessons,
            "recent_steers": rows(RECENT_STEERS) if index_version >= 13 else [],
            "events": events,
            "runs": rows("SELECT run_id,role,exit_code,cost_usd,duration_s,"
                         + ("code_reads" if index_version >= 18 else "NULL AS code_reads")
                         + (",agent" if index_version >= 38 else "")
                         + (",model,effort" if index_version >= 40 else "")
                         + " FROM runs ORDER BY recorded_seq DESC LIMIT 25"),
        }
        if view == "live":
            result["wiki_seq"] = _wiki_seq(db)
            # No-go removes a proposal from Work. Keep the open page readable
            # without returning the rejected backlog to every client.
            if selected_packet:
                rejected = db.execute("""
                    SELECT id,handle,title,size,execution,state,go_on_clear,body_md,decision_note
                    FROM packets WHERE id=? AND state='rejected'
                """, (selected_packet,)).fetchone()
                if rejected:
                    result["selected_rejection"] = dict(rejected)
        else:
            result.update(_wiki_data(db))
        if revisions_after is not None:
            result["packet_revisions"] = rows("""
                SELECT e.seq,e.ts,e.kind,e.subject,p.handle,p.title FROM events e
                JOIN packets p ON p.id=e.subject
                WHERE e.seq > ? AND e.kind IN ('packet_revised','packet_revised_after_go','packet_reproposed_after_go')
                ORDER BY e.seq
            """, (revisions_after,))
        return result
    finally:
        db.close()
