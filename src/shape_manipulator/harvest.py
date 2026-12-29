"""The harvester: pull request state -> completion records.

Harvest asks GitHub for PRs on the branches made in the packet's worktree.
An open auto hand-off PR needs Justin after the worker stops. Once none is open and at least one merged, sm writes the
completion record itself from the brief and the merged PRs (see completion.py),
and records packet_merged with any new hand-ins. Hand checks and missed requirements stay
on the merge. If all closed without merging, it records run_failed.
"""

from __future__ import annotations

import json
import re
import subprocess
import tarfile
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryFile

from .config import Config
from .agents import LockBusy, locked
from .core import Core, _rows, holds_handoff_lane, packet_amendments, packet_steers
from . import check_fix, chief_copy, completion as completion_mod, handins, implementer, launchd, pr_feedback
from .dispatch import (CommandError, Cmd, Project, dispatch_waiting, find_prs, notify_merge_blocked,
                       open_pr_outcome, pr_fields, run_cmd)
from .feedback_reply import REWORK_DELIVERIES
from .ids import new_id
from .lessons import close_merged_lessons
from .restack import PRIdentityChanged, Restack, pending
from .steering import PACKET_GUIDANCE
from .store import Store


WAITING_REVIEW_CHILDREN = """
    SELECT p.* FROM packets p JOIN packets parent ON parent.id=p.builds_on WHERE p.execution='handoff'
    AND p.state IN ('approved','queued') AND parent.state IN ('failed','abandoned','dismissed')
    AND parent.merge_policy IS NOT 'auto' AND parent.execution='handoff' AND parent.pr_url IS NOT NULL
"""


def _link_concerns(store: Store, packet: dict, actor: str, record: dict) -> bool:
    """Replace writer drafts with receipt links under the merge write lock."""
    receipts = _rows(store.query(handins.PACKET_RECEIPTS, (packet["id"],)))
    if receipts != packet["handins"]:
        # A still-running implementer submitted during assessment. Let the
        # next harvest match against the complete set before filing anything.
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


def _record_pr_outcome(store: Store, packet: dict, kind: str, actor: str, payload: dict, lanes: int) -> tuple[bool, bool]:
    """Return whether we recorded the PR outcome and whether this change can wake waiting work."""
    with store.transaction():
        # An approval may have arrived while ordinary harvest was reading
        # GitHub. Let its worker reconcile the head and merge first.
        current = store.query_one("""SELECT 1 FROM packets WHERE id = ? AND state = ?
                                  AND (landing IS NULL OR json_extract(landing,'$.stage') IN ('needs_you','confirmed'))""",
                                  (packet["id"], packet["state"]))
        if current is None:
            return False, False  # abandoned, joined or otherwise moved on during lookup
        held_lane = holds_handoff_lane(store, packet["id"])
        if kind == "packet_merged" and payload.get("completion", {}).get("concerns"):
            payload = {**payload, "completion": dict(payload["completion"])}
            if not _link_concerns(store, packet, actor, payload["completion"]):
                return False, False
        event = store.append(kind, actor=actor, subject=packet["id"], payload=payload)
        if kind == "packet_merged":
            store.set_cursor("rebase-scan", event.seq)
            close_merged_lessons(store, packet["id"], payload["pr_url"], actor)
        return True, dispatch_waiting(store, lane_freed=held_lane, parent=packet["id"], lanes=lanes)


def link_pr(cfg: Config, store: Store, instance_dir: Path, packet_ref: str, pr_ref: str,
            *, cmd: Cmd = run_cmd) -> str:
    """Record a missed PR in the instance's codeline for normal harvest."""
    # The dispatcher also takes this lock before resuming a blocked packet.
    with locked(instance_dir, "harvester"), ExitStack() as locks:
        packet = Core(store)._packet(packet_ref)
        if packet["state"] == "running":
            if packet["execution"] != "attached" and not packet["joined"]:
                raise ValueError(f"packet {packet['handle']} is an unjoined running hand-off")
            pid = packet["id"]
            try:
                locks.enter_context(locked(instance_dir, f"attach-{pid}"))
                locks.enter_context(implementer.join_lock(instance_dir, pid, wait=False))
                locks.enter_context(locked(instance_dir, f"implementer-{pid}"))
            except LockBusy as exc:
                raise ValueError(f"packet {packet['handle']}'s thread is in use. Retry after the dispatcher "
                                 "or PR turn finishes and any sm attach session closes.") from exc
        elif packet["state"] == "failed":
            try:
                locks.enter_context(implementer.thread_lock(instance_dir, packet["id"], wait=False))
            except LockBusy:
                raise ValueError("Packet worktree busy. Retry linking after cleanup.") from None
        elif packet["state"] != "blocked":
            raise ValueError(f"packet {packet['handle']} is {packet['state']} (link requires a blocked, failed, "
                             "or idle running attached or joined packet)")
        proj = Project.from_config(cfg, instance_dir)
        ref = pr_ref.partition("#")[0].partition("?")[0].rstrip("/")
        number = ref.rsplit("/", 1)[-1]
        if not re.fullmatch(r"[1-9][0-9]*", number):
            raise ValueError("expected a PR number or pull request URL")
        # A URL passed directly to gh can select a different repository. Resolve the
        # number in the same repository harvest uses and check the URL against it.
        repo_args = ["--repo", proj.github] if proj.github else []
        pr = json.loads(cmd(["gh", "pr", "view", number, *repo_args, "--json", "url,headRefName,headRefOid,state"], cwd=proj.repo))
        url, branch = pr.get("url"), pr.get("headRefName")
        if not url or not branch:
            raise ValueError(f"GitHub returned no URL or head branch for PR {number}")
        if ref != number and ref.casefold() != url.casefold():
            raise ValueError(f"{pr_ref} does not match the project's PR {url}")
        recorded, wake = _record_pr_outcome(store, packet, "pr_opened", "human:link", pr_fields(pr), cfg.handoff_lanes)
        if not recorded:
            raise ValueError(f"packet {packet['handle']} changed state during PR lookup")
    if wake:
        launchd.kick_dispatcher(instance_dir)
    if packet["state"] == "blocked":  # a failed run already had its archive attempt
        implementer.archive_finished_thread(cfg, store, instance_dir, packet["id"])
    return f"{packet['handle']} linked to {url} ({branch})"


def export_merged_source(cfg: Config, instance_dir: Path, destination: Path) -> str:
    """Harvest a pinned base revision for a read-only rebuild, excluding local working files."""
    proj = Project.from_config(cfg, instance_dir)
    git = ["git", "-C", str(proj.repo)]
    revision = proj.fetch_base()
    with TemporaryFile() as archive:
        subprocess.run([*git, "archive", "--format=tar", revision], stdout=archive, check=True)
        archive.seek(0)
        with tarfile.open(fileobj=archive) as source:
            for member in source:
                if member.isfile():
                    source.extract(member, destination, filter="data")
    return revision


def harvest_once(cfg: Config, store: Store, instance_dir: Path, *, cmd: Cmd = run_cmd,
                 write_completion: completion_mod.Write | None = None) -> list[str]:
    # A short landing pass runs outside the harvest lock.
    from . import landing

    landing.run_once(cfg, store, instance_dir, cmd=None if cmd is run_cmd else cmd)
    with locked(instance_dir, "harvester"):
        notes, wake_dispatcher, finished = _harvest_locked(cfg, store, instance_dir, cmd, write_completion)
        if cfg.project.get("repo_path"):
            # Retry on the next tick even if the merge was recorded before a crash or a failed fetch.
            merged_seq = store.query_one("SELECT COALESCE(MAX(seq), 0) FROM events WHERE kind = 'packet_merged'")[0]
            if merged_seq > store.get_cursor("chief-copy") or not chief_copy.current(instance_dir).is_dir():
                try:
                    result = chief_copy.refresh(cfg, instance_dir)
                    store.set_cursor("chief-copy", merged_seq)
                    notes.append(f"Chief copy at {result['commit']}")
                except (OSError, ValueError, CommandError) as exc:
                    notes.append(f"Could not refresh chief copy (will retry): {exc}")
    # A dispatcher delivering a pending reply will need the harvester lock.
    if wake_dispatcher:
        launchd.kick_dispatcher(instance_dir)
    for packet_id in finished:
        implementer.archive_finished_thread(cfg, store, instance_dir, packet_id)
    return notes


def _pr_conflicts(pr: dict) -> bool:
    return pr.get("mergeable") == "CONFLICTING" or pr.get("mergeStateStatus") == "DIRTY"


def _check_conflicts(stack: Restack, joined_conflicts: set[str]) -> list[str]:
    """Consume the merge batch once. Only inconclusive PR lookups carry over to the next pass."""
    store = stack.store
    sweep = store.get_cursor("rebase-scan")
    notes = []
    candidates = _rows(store.query(
        "SELECT p.*, coalesce(c.last_seq,0) AS deferred FROM packets p"
        " LEFT JOIN cursors c ON c.role = 'rebase-check:' || p.id"
        " WHERE p.state IN ('pr_open','merge_blocked') AND p.execution='handoff' AND p.restack_job IS NULL"
        " AND p.feedback_question IS NULL AND p.landing IS NULL"
        " AND (? OR c.last_seq > 0) ORDER BY p.created_seq", (sweep,)))
    for p in candidates:
        cursor = f"rebase-check:{p['id']}"
        retry = False
        if p["joined"]:
            if p["id"] in joined_conflicts:
                pending(store, p, stack.actor, None, "PR conflicts with its base · you joined this packet", attention=True)
        elif not p["pr_url"] or p["pr_state"] not in (None, "OPEN"):
            pending(store, p, stack.actor, None, "This packet has no open PR", attention=True)
        else:
            try:
                pr = stack.view(p, ",mergeable,mergeStateStatus")
                if pr["state"] != "OPEN":
                    pending(store, p, stack.actor, None, "This packet has no open PR", attention=True)
                elif _pr_conflicts(pr):
                    with store.transaction():
                        current = Core(store)._packet(p["id"])
                        if not current["landing"] and not current["restack_job"]:
                            stack.request(current, pr.get("headRefOid"))
                elif pr.get("mergeable") != "MERGEABLE" or pr.get("mergeStateStatus") == "UNKNOWN":
                    retry = True
            except PRIdentityChanged as exc:
                pending(store, p, stack.actor, None, str(exc), attention=True)
            except (CommandError, OSError, ValueError) as exc:
                notes.append(f"{p['handle']}: could not check PR conflicts (will retry): {exc}")
                retry = True
        if retry and not p["deferred"]:
            store.set_cursor(cursor, sweep)
        elif not retry and p["deferred"]:
            store.set_cursor(cursor, 0)
    if sweep:
        store.set_cursor("rebase-scan", 0)
    return notes


def _harvest_locked(cfg: Config, store: Store, instance_dir: Path, cmd: Cmd,
                    write_completion: completion_mod.Write | None) -> tuple[list[str], bool, list[str]]:
    actor = f"harvester:{new_id('run')}"
    notes: list[str] = []
    finished: list[str] = []
    wake_dispatcher = False
    # A failed run Justin continues in its thread or worktree still delivers its PRs.
    # An auto worker gets its full turn to merge, even if Justin joins during the turn.
    eligible = ("state IN ('blocked', 'pr_open', 'merge_blocked', 'failed') OR "
                "(state='running' AND (joined=1 OR run_id='attached') AND (merge_policy IS NOT 'auto' OR "
                "EXISTS (SELECT 1 FROM runs WHERE runs.run_id=packets.run_id)))")
    # Human sessions (including legacy attached work) can publish during another
    # dispatch. A dispatcher-owned turn normally records its own outcome.
    select = f"SELECT * FROM packets WHERE {eligible}"
    try:
        with locked(instance_dir, "dispatcher"):
            candidates = _rows(store.query(f"{select} OR state = 'running' ORDER BY created_seq"))
    except LockBusy:
        candidates = _rows(store.query(f"{select} ORDER BY created_seq"))
    if (not candidates and not store.query_one("SELECT 1 FROM restack_comments LIMIT 1")
            and (cfg.merge_policy != "review" or not store.query_one(WAITING_REVIEW_CHILDREN))):
        if store.get_cursor("rebase-scan"):
            store.set_cursor("rebase-scan", 0)  # An interrupted merge batch has no remaining candidates.
        return notes, wake_dispatcher, finished
    proj = Project.from_config(cfg, instance_dir)
    if write_completion is None:
        repo_args = ["--repo", proj.github] if proj.github else []
        write_completion = completion_mod.writer(
            cfg, store, instance_dir, lambda pr: cmd(["gh", "pr", "diff", str(pr["number"]), *repo_args], cwd=proj.repo))
    stacks = Restack(proj, store, instance_dir, cmd, actor)
    joined_conflicts = set()
    checks = {}
    for packet in candidates:
        pid = packet["id"]
        job = packet["restack_job"] or {}
        stage = job.get("stage")
        feedback = job.get("kind") == "feedback"
        structured = feedback or job.get("kind") == "check_fix"
        if packet["landing"] and packet["landing"]["stage"] not in ("needs_you", "confirmed"):
            # The worker owns the approval until it has verified the merge on
            # the fetched base, including a restart during push verification.
            continue
        if stage == "agent" and not packet["joined"]:
            continue  # The turn can merge its own PR. Verify its push before harvesting the merge.
        if (stage == "verify" and not packet["joined"]) or (structured and packet["joined"]):
            note = stacks.sync(pid)
            if note:
                notes.append(f"{pid}: {note}")
            packet = Core(store)._packet(pid)
            if packet["restack_job"] and (structured or packet["restack_job"]["stage"] == "verify"):
                continue  # Retry a busy worktree, delayed PR head or unavailable GitHub next pass.
        if (packet["execution"] == "handoff" and packet["state"] == "running"
                and packet["thread_id"] and not packet["joined"]):
            # A surviving app-server inherits this lock if its dispatcher exits.
            try:
                with locked(instance_dir, f"implementer-{pid}"):
                    pass
            except LockBusy:
                continue
        if packet["state"] == "failed" and not packet.get("worktree"):
            continue
        try:
            target = replace(proj, base=packet["base_branch"] or proj.base)
            worktree = None if packet["restack_job"] else packet.get("worktree")
            known = [packet["branch"]] if packet.get("branch") else []
            # A restored thread may have switched to unrelated history.
            # Keep earlier branch discoveries across both removal and attach.
            if worktree:
                snapshot = store.query_one("SELECT payload FROM events WHERE subject=? AND kind='worktree_snapshot'"
                                           " ORDER BY seq DESC LIMIT 1", (pid,))
                if snapshot:
                    known.extend(json.loads(snapshot[0])["branches"])
            prs = find_prs(target, pid, worktree, known, cmd, base_commit=packet["base_commit"], checks=True)
        except CommandError as exc:
            notes.append(f"{pid}: could not read PRs: {exc}")
            continue
        if not prs:
            continue
        states = [(pr.get("state") or "").upper() for pr in prs]
        if job.get("kind") == "check_fix" and stage == "queued" and not any(
                pr["url"] == job["pr_url"] and pr["headRefName"] == job["branch"] and st == "OPEN"
                and pr.get("headRefOid") == job["lease"] for pr, st in zip(prs, states)):
            check_fix.cancel(stacks, packet, "The PR closed or changed before delivery")
        merged = [pr for pr, st in zip(prs, states) if st == "MERGED"]
        if "OPEN" in states:
            if packet["stop_reason"] == "parent_closed" and packet["state"] == "blocked":
                continue  # the existing open PR cannot answer the shaper's question
            open_prs = [pr for pr, state in zip(prs, states) if state == "OPEN"]
            first = next((pr for pr in open_prs if pr["url"] == packet["pr_url"]), open_prs[0])
            if packet["joined"] and first.get("mergeStateStatus") == "DIRTY":
                joined_conflicts.add(pid)
            if first.get("statusCheckRollup") or packet["check_fix"]:
                checks[pid] = first
            if feedback and stage == "queued" and first["url"] == packet["pr_url"]:
                continue  # Keep its original head until the queued turn validates it.
            same_pr = first["url"] == packet["pr_url"] and first["headRefName"] == packet["branch"]
            if (not same_pr and packet["state"] == "pr_open" and packet["pr_url"] and not packet["joined"]
                    and packet["execution"] == "handoff" and (job or packet["landing"] or packet["restack_attention"]
                    or (packet["merge_policy"] == "review" and stacks.stacked(packet)))):
                # A branch listing must not replace the identity or head that
                # the stack pass below verifies against the recorded PR.
                continue
            conflicting = _pr_conflicts(first)
            if packet["state"] == "merge_blocked" or (
                    packet["state"] == "pr_open" and packet["merge_policy"] != "auto"
                    and packet["pr_state"] in (None, "OPEN") and same_pr):
                if same_pr and conflicting != packet["pr_conflicting"]:
                    store.append("pr_conflict_changed", actor=actor, subject=pid,
                                 payload={"pr_url": first["url"], "pr_conflicting": conflicting})
                continue
            kind, payload = open_pr_outcome(first, packet["merge_policy"])
            payload["pr_conflicting"] = conflicting
            note = f"{pid}: {payload.get('reason', 'PR open')} {first['url']}"
        elif merged:
            packet["amendments"] = packet_amendments(store, pid)
            packet["steers"] = packet_steers(store, pid)
            packet["guidance"] = _rows(store.query(PACKET_GUIDANCE, (pid,)))
            packet["pr_feedback"] = _rows(store.query(
                "SELECT e.seq,json_extract(e.payload,'$.message') AS message FROM events e"
                f" JOIN {REWORK_DELIVERIES} d ON d.subject=e.subject AND d.request_seq=e.seq"
                " WHERE e.subject=? AND e.kind='pr_feedback_requested' ORDER BY e.seq",
                (pid,)))
            packet["handins"] = _rows(store.query(handins.PACKET_RECEIPTS, (pid,)))
            c = write_completion(packet, merged)
            record = {
                "summary": c["summary"], "changes": c["changes"], "decisions": c["decisions"],
                "hand_checks": c.get("hand_checks", []), "follow_ups": [],
                "prs": [pr["url"] for pr in merged],
                "closed_unmerged": [pr["url"] for pr, st in zip(prs, states) if st == "CLOSED"],
            }
            if store.query_one("""SELECT 1 FROM events WHERE subject=? AND kind='pr_restacked'
                    AND json_extract(payload,'$.method')='agent'
                    AND coalesce(json_extract(payload,'$.problem'),'Git conflict')='Git conflict'
                    AND json_extract(payload,'$.pr_url')=?""", (pid, packet["pr_url"])):
                record["summary"] += " The original agent resolved a rebase conflict and sm verified the push."
            fix = store.query_one("""
                SELECT json_extract(r.payload,'$.job.required'), json_extract(f.payload,'$.reply')
                FROM events f JOIN events r ON r.seq=json_extract(f.payload,'$.request_seq')
                WHERE f.kind='pr_check_fix_finished' AND f.subject=? AND r.subject=f.subject
                  AND r.kind='pr_check_fix_requested' AND json_extract(r.payload,'$.job.required') IS NOT NULL
                  AND json_extract(f.payload,'$.pr_url')=? AND json_extract(f.payload,'$.outcome')='fixed'
                ORDER BY f.seq DESC LIMIT 1""", (pid, packet["pr_url"]))
            if fix:
                from .landing import display

                names = ", ".join(json.loads(fix[0]))[:250]
                record["summary"] += display(cfg, f" The original agent fixed failing required checks ({names}). {fix[1][:500]}")
            if "concerns" in c:
                record["concerns"] = c["concerns"]
                record["attention_reason"] = " ".join(item["summary"] for item in c["concerns"])
                record["follow_ups"] = [item["summary"] for item in c["concerns"] if item["missed_requirement"]]
            if "blurb" in c:
                record["blurb"] = c["blurb"]
            kind = "packet_merged"
            payload = {"pr_url": merged[-1]["url"], "completion": record, "wiki_delta": c["wiki_delta"]}
            # Capture every final head, even if the branch later moves or disappears.
            # The independent check job can fill gaps without delaying completion.
            payload["check_targets"] = [
                {"pr_url": pr["url"], "branch": proj.base, "target": pr.get("baseRefName"),
                 "head": pr.get("headRefOid"), "base": (pr.get("mergeCommit") or {}).get("oid"),
                 "before": pr.get("baseRefOid")}
                for pr in merged
            ]
            for key in ("completion_thread", "idea"):
                if key in c:
                    payload[key] = c[key]
            note = f"{pid}: merged {len(merged)} PR(s)"
            if missed := len(record["follow_ups"]):
                note += f" ({missed} missed requirement{'s' if missed != 1 else ''})"
        elif packet["state"] in ("pr_open", "blocked", "merge_blocked"):
            kind = "run_failed"
            payload = {"reason": "all PRs closed without merging: " + ", ".join(pr["url"] for pr in prs)}
            note = f"{pid}: PRs closed without merging"
        else:
            continue
        if feedback and stage == "queued" and not packet["joined"] and kind in ("packet_merged", "run_failed"):
            pr_feedback.finish(stacks, packet, job, reason="The PR closed before dispatch delivered the feedback")
        # A later PR can recover a failed hand-off. Serialize that transition
        # with worktree retirement without waiting on cleanup or another packet.
        try:
            with (implementer.thread_lock(instance_dir, pid, wait=False)
                  if packet["state"] == "failed" else nullcontext()):
                recorded, wake = _record_pr_outcome(store, packet, kind, actor, payload, cfg.handoff_lanes)
        except LockBusy:
            continue
        if recorded:
            notes.append(note)
            if packet["state"] in ("blocked", "running"):
                finished.append(pid)
            if kind == "pr_merge_blocked":
                notify_merge_blocked(cfg, packet, payload)
            wake_dispatcher |= wake
    for pid, pr in checks.items():
        try:
            check_fix.observe(cfg, stacks, pid, pr)
        except (KeyError, TypeError, ValueError, OSError):
            notes.append(f"{pid}: could not read current PR checks (will retry)")
    notes.extend(_check_conflicts(stacks, joined_conflicts))
    if cfg.merge_policy == "review":
        # Include parents whose closure was recorded in this pass.
        waiting = _rows(store.query(WAITING_REVIEW_CHILDREN))
        for p in waiting:
            parent = Core(store)._packet(p["builds_on"])
            try:
                if stacks.view(parent)["state"] == "CLOSED":
                    stacks.parent_closed(p, parent)
            except CommandError as exc:
                notes.append(f"{p['handle']}: could not check closed parent: {exc}")
    jobs = store.query(
        "SELECT id,builds_on FROM packets WHERE state IN ('pr_open','merge_blocked') AND execution='handoff'"
        " AND (landing IS NULL OR (json_extract(landing,'$.stage')='needs_you' AND restack_job IS NOT NULL))"
        " AND coalesce(json_extract(restack_job,'$.kind'),'') != 'feedback'"
        " AND (joined=1 OR coalesce(json_extract(restack_job,'$.stage'),'') != 'verify')"
        " AND (restack_job IS NOT NULL OR (joined=0 AND restack_attention=1) OR (merge_policy='review' AND builds_on IS NOT NULL"
        " AND base_commit IS NOT NULL AND base_branch != ?)) ORDER BY created_seq", (proj.base,))
    # Check children before a restack can change their parent's head.
    scheduled = {row["id"] for row in jobs}
    deferred = set()
    for row in jobs:
        if row["builds_on"] in scheduled and (note := stacks.sync(row["id"], observe_only=True)):
            notes.append(f"{row['id']}: {note}")
            deferred.add(row["id"])
    for row in jobs:
        if row["id"] in deferred:
            continue
        note = stacks.sync(row["id"])
        if note:
            notes.append(f"{row['id']}: {note}")
    notes.extend(stacks.post_comments())
    wake_dispatcher |= bool(store.query_one("SELECT 1 FROM packets WHERE state IN ('pr_open','merge_blocked') AND joined=0"
                                            " AND json_extract(restack_job,'$.stage') IN ('conflict','queued') LIMIT 1"))
    return notes, wake_dispatcher, finished
