"""Freeze merge evidence and publish completions in merge order, independently of harvest."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

from . import agents, completion, handins
from .config import Config
from .core import _rows, packet_amendments
from .feedback_reply import REWORK_DELIVERIES
from .ids import new_id
from .lessons import close_merged_lessons
from .steering import STEERS_WITH_ACTOR
from .store import Store

WORKER = "complete-merges"


def record(store: Store, pid: str, actor: str, payload: dict) -> None:
    """Commit all immediate effects together, whichever worker saw the merge."""
    with store.transaction():
        event = store.append("packet_merged", actor=actor, subject=pid, payload=payload)
        store.set_cursor("rebase-scan", event.seq)
        close_merged_lessons(store, pid, payload["pr_url"], actor)


def _repairs(cfg: Config, store: Store, pid: str, url: str) -> str:
    text = ""
    if store.query_one("""SELECT 1 FROM events WHERE subject=? AND kind='pr_restacked'
            AND json_extract(payload,'$.method')='agent'
            AND coalesce(json_extract(payload,'$.problem'),'Git conflict')='Git conflict'
            AND json_extract(payload,'$.pr_url')=?""", (pid, url)):
        text += " The original agent resolved a rebase conflict and sm verified the push."
    fix = store.query_one("""
        SELECT json_extract(r.payload,'$.job.required'), json_extract(f.payload,'$.reply')
        FROM events f JOIN events r ON r.seq=json_extract(f.payload,'$.request_seq')
        WHERE f.kind='pr_check_fix_finished' AND f.subject=? AND r.subject=f.subject
          AND r.kind='pr_check_fix_requested' AND json_extract(r.payload,'$.job.required') IS NOT NULL
          AND json_extract(f.payload,'$.pr_url')=? AND json_extract(f.payload,'$.outcome')='fixed'
        ORDER BY f.seq DESC LIMIT 1""", (pid, url))
    if fix:
        from .landing import display

        names = ", ".join(json.loads(fix[0]))[:250]
        text += display(cfg, f" The original agent fixed failing required checks ({names}). {fix[1][:500]}")
    return text


def capture(cfg: Config, store: Store, pid: str, prs: list[dict]) -> dict:
    """Build packet_merged from the final listing and local evidence under the writer. No I/O to Git or GitHub."""
    merged = [pr for pr in prs if pr["state"].upper() == "MERGED"]
    packet = dict(store.query_one("SELECT id, handle, title, body_md, decision_note, pr_url FROM packets WHERE id=?", (pid,)))
    tracked_pr = packet.pop("pr_url") or merged[-1]["url"]
    packet["amendments"] = packet_amendments(store, pid)
    packet["steers"] = _rows(store.query(
        f"SELECT seq,actor,message,status FROM {STEERS_WITH_ACTOR}"
        " WHERE packet_id=? AND actor='human:chief' AND status='delivered' ORDER BY seq", (pid,)))
    packet["guidance"] = _rows(store.query(
        "SELECT message,status FROM kickoff_guidance WHERE packet_id=? AND status='kickoff' ORDER BY seq", (pid,)))
    packet["pr_feedback"] = _rows(store.query(
        "SELECT e.seq,json_extract(e.payload,'$.message') AS message FROM events e"
        f" JOIN {REWORK_DELIVERIES} d ON d.subject=e.subject AND d.request_seq=e.seq"
        " WHERE e.subject=? AND e.kind='pr_feedback_requested' ORDER BY e.seq", (pid,)))
    packet["wiki_pages"] = [r[0] for r in store.query("SELECT path FROM wiki_pages ORDER BY path")]
    return {
        "pr_url": merged[-1]["url"],
        "check_targets": [
            {"pr_url": pr["url"], "branch": cfg.base_branch, "target": pr.get("baseRefName"),
             "head": pr.get("headRefOid"), "base": (pr.get("mergeCommit") or {}).get("oid"),
             "before": pr.get("baseRefOid")}
            for pr in merged
        ],
        "completion_input": {
            "packet": packet,
            # A merged PR URL pins the repository and PR for the diff. Never
            # rediscover it by branch, worktree or current project settings.
            "prs": [{key: pr.get(key) for key in ("number", "url", "title", "body")} for pr in merged],
            "closed_unmerged": [pr["url"] for pr in prs if pr["state"].upper() == "CLOSED"],
            "repairs": _repairs(cfg, store, pid, tracked_pr),
        },
    }


def _link_concerns(store: Store, packet: dict, actor: str, record: dict) -> bool:
    """Match against the complete receipt set under the completion write lock."""
    receipts = _rows(store.query(handins.PACKET_RECEIPTS, (packet["id"],)))
    if receipts != packet["handins"]:
        # A surviving implementer submitted during assessment. Retry the
        # same merge with all receipts before advancing the conversation.
        return False
    available = {receipt["id"] for receipt in receipts}
    links = []
    for concern in record["concerns"]:
        receipt = concern["handin_id"]
        if receipt in available:
            available.remove(receipt)
        else:
            receipt = new_id("hin")
            store.append("handin_received", actor=actor, subject=receipt, payload={
                "packet_id": packet["id"], "source": "Merge review", "summary": concern["summary"],
                "body": concern["body"], "refs": [packet["id"], *record["prs"]], "labels": [],
            })
        links.append({"summary": concern["summary"], "handin_id": receipt})
    record["concerns"] = links
    return True


def _result(seq: int, evidence: dict, c: dict) -> dict:
    record = {
        "summary": c["summary"] + evidence["repairs"], "changes": c["changes"], "decisions": c["decisions"],
        "hand_checks": c.get("hand_checks", []), "follow_ups": [],
        "prs": [pr["url"] for pr in evidence["prs"]], "closed_unmerged": evidence["closed_unmerged"],
    }
    if "concerns" in c:
        record["concerns"] = c["concerns"]
        record["attention_reason"] = " ".join(item["summary"] for item in c["concerns"])
        record["follow_ups"] = [item["summary"] for item in c["concerns"] if item["missed_requirement"]]
    if "blurb" in c:
        record["blurb"] = c["blurb"]
    payload = {"merge_seq": seq, "pr_url": record["prs"][-1], "completion": record, "wiki_delta": c["wiki_delta"]}
    for key in ("completion_thread", "idea"):
        if key in c:
            payload[key] = c[key]
    return payload


def run_once(cfg: Config, store: Store, home: Path, *, write_completion: completion.Write | None = None) -> None:
    """Drain in order, with no packet, harvest or dispatch locks. A crash leaves the oldest job pending."""
    from .dispatch import run_cmd

    with agents.locked(home, WORKER):
        if write_completion is None:
            write_completion = completion.writer(cfg, store, home, lambda pr: run_cmd(
                ["gh", "pr", "diff", pr["url"]], cwd=home, timeout=60))
        while row := store.query_one("""
            SELECT r.seq, r.packet_id, e.payload FROM merge_records r JOIN events e ON e.seq=r.seq
            WHERE r.completion_seq IS NULL ORDER BY r.seq LIMIT 1"""):
            seq, pid = row["seq"], row["packet_id"]
            evidence = json.loads(row["payload"])["completion_input"]
            packet, prs = evidence["packet"], evidence["prs"]
            packet["handins"] = _rows(store.query(handins.PACKET_RECEIPTS, (pid,)))
            try:
                payload = _result(seq, evidence, write_completion(packet, prs))
            except (sqlite3.Error, AssertionError):
                raise  # Storage or invariant failure. Leave the merge pending.
            except Exception as exc:
                logging.getLogger(__name__).warning("Completion failed for %s (%s)", pid, type(exc).__name__)
                payload = _result(seq, evidence, completion.fallback(prs, "completion run failed"))
            with store.transaction():
                # Only the merge identity matters. Feedback, joining and
                # worktree cleanup can all advance the packet independently.
                if not store.query_one("SELECT 1 FROM merge_records WHERE seq=? AND packet_id=? AND completion_seq IS NULL",
                                       (seq, pid)):
                    continue
                actor = f"harvester:{new_id('run')}"
                record = payload["completion"]
                if record.get("concerns") and not _link_concerns(store, packet, actor, record):
                    continue
                store.append("completion_recorded", actor=actor, subject=pid, payload=payload)
