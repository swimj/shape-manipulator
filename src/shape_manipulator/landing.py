"""User approvals for a reviewed path. GitHub reads never hold the project writer."""

from __future__ import annotations

import hashlib
import re
import subprocess
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from . import agents, implementer, inspection, launchd, merge_stack, pr_checks
from .config import Config
from .core import Core, HandleError, PacketChanged, _rows
from .dispatch import Cmd, CommandError, Project, run_cmd
from .restack import Restack, RetryLater
from .store import Store, dumps

ACTOR = "system:landing"
LABELS = {"waiting": "Waiting to land", "landing": "Landing", "resolving": "Resolving a conflict",
          "needs_you": "Needs you", "submitted": "Landing", "confirmed": "Merged"}
CHANGED = "PR head changed after approval. Review the new head and approve again."


def display(cfg: Config, text: str) -> str:
    clean = inspection.redact_pr(inspection.pr_secrets(cfg), text.encode()).decode()
    return "".join(c if c.isprintable() else " " for c in clean)


def _available(p: dict) -> None:
    name = p["handle"]
    if p["state"] == "merged" or (p["landing"] or {}).get("stage") == "confirmed":
        raise HandleError(f"{name} already merged · {p['pr_url']}")
    if (p["execution"] != "handoff" or p["merge_policy"] != "review" or p["joined"]
            or p["state"] != "pr_open" or not p["pr_url"] or p["pr_state"] not in ("OPEN", None)):
        raise HandleError(f"{name} needs an open, unjoined review hand-off PR")
    if p["landing"] and p["landing"]["stage"] != "needs_you":
        raise HandleError(f"{name} already has a landing · {p['pr_url']}")
    job = p["restack_job"]
    if job and not (job.get("kind") == "check_fix" and job["stage"] == "queued"):
        raise HandleError(f"{name} has a pending {job.get('kind') or 'rebase'} job")
    if p["feedback_question"] or p["restack_attention"]:
        raise HandleError(f"Resolve the outstanding feedback or rebase on {name} first")


def preview(cfg: Config, store: Store, home: Path, ref: str, *, cmd: Cmd | None = None) -> dict:
    """Bind the confirmation to the whole live path, including observed failures."""
    if cfg.merge_policy != "review":
        raise HandleError("Landing is only available under the review policy")
    project = Project.from_config(cfg, home)
    stack = Restack(project, store, home, cmd or partial(run_cmd, timeout=merge_stack.COMMAND_TIMEOUT), ACTOR)
    through = store.max_seq()
    path = merge_stack.ancestors(store, Core(store)._packet(ref), project.base)
    prs = []
    for p in path:
        if (p["landing"] or {}).get("stage") == "confirmed" and p != path[-1]:
            continue
        _available(p)
        pr = stack.view(p, ",statusCheckRollup")
        if pr["state"] == "MERGED":
            if p == path[-1]:
                raise HandleError(f"{p['handle']} already merged · {p['pr_url']}")
            continue
        head = merge_stack.preflight(stack, p, pr)
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
            raise HandleError("Cannot pin this PR without a full head SHA")
        prs.append({"id": p["id"], "handle": p["handle"], "pr_url": p["pr_url"], "branch": p["branch"],
                    "head": head, "failed": [display(cfg, name) for name in pr_checks.observation(cfg, pr)["failed"]]})
    plan = {"base": project.base, "prs": prs}
    return {**plan, "revision": hashlib.sha256(dumps(plan).encode()).hexdigest(), "through_seq": through}


def approve(core: Core, actor: str, plan: dict, revision: str, seen_through: int | None = None) -> dict:
    if plan["revision"] != revision:
        raise PacketChanged("The PRs, heads or failed checks changed. Review the landing again.")
    seen = plan["through_seq"]
    if seen_through is not None:
        seen = min(seen, seen_through)
    store = core.store
    with store.transaction():
        for pr in plan["prs"]:
            p = core._packet(pr["id"], seen_through=seen)
            _available(p)
            # Foreground reservations and automatic-fix admission also check under the writer.
            try:
                with agents.locked(core.instance_dir, f"merge-stack-{p['id']}"):
                    pass
            except agents.LockBusy:
                raise HandleError(f"sm merge-stack is using {p['handle']}") from None
            try:
                with implementer.join_lock(core.instance_dir, p["id"], wait=False):
                    pass
            except agents.LockBusy:
                raise HandleError(f"{p['handle']} has a busy PR checkout. Retry once it is idle.") from None
            if p["restack_job"]:
                store.append("pr_check_fix_cancelled", actor=actor, subject=p["id"],
                             payload={"request_seq": p["restack_job"]["request_seq"], "reason": "Landing approved"})
        event = store.append("pr_landing_approved", actor=actor, subject=plan["prs"][-1]["id"],
                             payload={"base": plan["base"], "prs": plan["prs"]})
    return {"seq": event.seq, "state": "waiting", "prs": plan["prs"]}


def _members(store: Store, seq: int) -> list[dict]:
    return _rows(store.query("""SELECT id,handle,pr_url,landing FROM packets
        WHERE json_extract(landing,'$.seq')=? ORDER BY json_extract(landing,'$.position')""", (seq,)))


def cancel(core: Core, actor: str, ref: str, seen_through: int | None = None, *, reason: str = "Cancelled") -> dict:
    with core.store.transaction():
        p = core._packet(ref)
        landing = p["landing"]
        if p["state"] == "merged" or (landing or {}).get("stage") == "confirmed":
            return {"state": "already merged", "prs": [p["pr_url"]]}
        if not landing:
            raise HandleError(f"{p['handle']} has no pending landing")
        if seen_through is not None and landing["seq"] > seen_through:
            raise PacketChanged("This is a newer approval. Review it before cancelling.")
        members = _members(core.store, landing["seq"])
        sent = [m["pr_url"] for m in members if m["landing"]["stage"] == "submitted"]
        urls = [m["pr_url"] for m in members if m["landing"]["stage"] not in ("submitted", "confirmed")]
        result = {"state": "already submitted" if p["pr_url"] in sent else "cancelled",
                  "prs": urls, "submitted": sent}
        if urls:
            event = core.store.append("pr_landing_cancelled", actor=actor, subject=p["id"],
                                      payload={"approval_seq": landing["seq"], "reason": reason, "prs": urls})
            result["seq"] = event.seq
        return result


class Withdrawn(Exception):
    """Another transaction cancelled or replaced this approval."""


def _active(store: Store, pid: str, seq: int) -> dict:
    p = Core(store)._packet(pid)
    if (p["landing"] or {}).get("seq") != seq:
        raise Withdrawn
    return p


def _progress(store: Store, pid: str, seq: int, stage: str, reason: str = "", *, head: str | None = None) -> None:
    with store.transaction():
        p = _active(store, pid, seq)
        current = p["landing"]
        if head is not None and (head != current["head"] or p["joined"] or p["restack_job"]
                                 or p["pr_url"] != current["pr_url"] or p["branch"] != current["branch"]
                                 or current["stage"] not in ("waiting", "landing", "resolving")):
            raise Withdrawn
        if (current["stage"], current["reason"]) != (stage, reason):
            store.append("pr_landing_progress", actor=ACTOR, subject=pid,
                         payload={"approval_seq": seq, "stage": stage, "reason": reason})


def _stop(store: Store, seq: int, handle: str, reason: str) -> None:
    with store.transaction():
        for m in _members(store, seq):
            if m["landing"]["stage"] != "confirmed":
                _progress(store, m["id"], seq, "needs_you", f"{handle} · {reason}")


def _sync(stack: Restack, p: dict, seq: int) -> bool:
    """Return true only once the ordinary rebase path has verified its push."""
    pid = p["id"]
    job = p["restack_job"] or {}
    if job.get("stage") not in ("agent", "conflict"):
        note = stack.sync(pid, expected_head=p["landing"]["head"])
        p = _active(stack.store, pid, seq)
        if p["restack_attention"]:
            raise CommandError(p["restack_note"])
        job = p["restack_job"] or {}
        if not job and not stack.stacked(p):
            return True
        if job.get("stage") not in ("agent", "conflict", "verify"):
            _progress(stack.store, pid, seq, "waiting", note or "Waiting for the parent to land")
            return False
    _progress(stack.store, pid, seq, "resolving", p["restack_note"] or "Verifying the agent's push")
    if job["stage"] == "conflict":
        launchd.kick_dispatcher(stack.home)
    return False


def _advance(cfg: Config, stack: Restack, pid: str, seq: int) -> bool:
    """Take one runnable step. Never sleep for mergeability, checks or a turn."""
    store = stack.store
    p = _active(store, pid, seq)
    item = p["landing"]
    if cfg.merge_policy != "review" or item["base"] != stack.project.base:
        raise CommandError("The project merge policy or base changed. Review again.")
    if (p["joined"] or p["state"] != "pr_open" or p["execution"] != "handoff" or p["merge_policy"] != "review"
            or p["pr_url"] != item["pr_url"] or p["branch"] != item["branch"]):
        raise CommandError("This PR no longer matches the approved review hand-off.")
    job = p["restack_job"] or {}
    if job.get("kind") or p["feedback_question"]:
        raise CommandError("PR feedback or a check fix needs attention.")
    if p["restack_attention"]:
        raise CommandError(p["restack_note"])
    if item["stage"] == "waiting" and not item["reason"]:
        _progress(store, pid, seq, "landing")
    if job:
        if job.get("lease") != item["head"]:
            raise CommandError(CHANGED)
        if not _sync(stack, p, seq):
            return False
        p = _active(store, pid, seq)
        item = p["landing"]

    sent = item["stage"] == "submitted"
    pr = stack.view(p, merge_stack.MERGE_FIELDS)
    if pr["headRefOid"] != item["head"]:
        raise CommandError(CHANGED)
    if sent and pr["state"] == "OPEN":
        # An interrupted send can leave no acknowledgement in either direction.
        # Never issue a second request from this approval, even after a timeout.
        ts, = store.query_one("SELECT ts FROM events WHERE seq=?", (item["progress_seq"],))
        if datetime.now(UTC) - datetime.fromisoformat(ts) >= timedelta(minutes=15):
            raise CommandError("Could not confirm the merge. Check GitHub and approve again if the PR is still open.")
        return False
    if not sent and pr["state"] == "OPEN":
        # Restack a child after the parent's verified squash. An independent
        # PR only needs Git work if GitHub requires it or reports a conflict.
        conflict = merge_stack.conflicts(pr) or pr["mergeStateStatus"] == "BEHIND"
        if stack.stacked(p) or conflict:
            _progress(store, pid, seq, "landing", "Rebasing onto " + stack.project.base)
            if not stack.stacked(p):
                with store.transaction():
                    stack.request(_active(store, pid, seq), item["head"])
            if not _sync(stack, p, seq):
                return False
            p = _active(store, pid, seq)
            item = p["landing"]
            pr = stack.view(p, merge_stack.MERGE_FIELDS)
            if (pr["headRefOid"] != item["head"] or pr["baseRefName"] != stack.project.base
                    or merge_stack.conflicts(pr)):
                # A combined mergeability/checks query can lag behind the
                # verified push. The next pass checks the pinned head afresh.
                _progress(store, pid, seq, "waiting", merge_stack.MERGEABILITY)
                return False

    def mark_submission() -> None:
        # Linearize against cancellation and feedback while the join lock is
        # held. A crash after this commit permits observation only.
        _progress(store, pid, seq, "submitted", "Confirming merge on GitHub", head=merge.head)

    merge = merge_stack.Merge(item["head"], submitted=sent,
                              waited_for_checks=item["reason"].startswith("waiting for required checks"))
    wait = merge.step(cfg, stack, p, pr, before_submit=mark_submission)
    if merge.submitted and wait and not sent and pr["state"] == "OPEN":
        wait = merge.step(cfg, stack, p, stack.view(p, merge_stack.MERGE_FIELDS))
    if wait:
        _progress(store, pid, seq, "submitted" if merge.submitted else "waiting", display(cfg, wait)[:1000])
        return False
    _progress(store, pid, seq, "confirmed", "Awaiting harvest")
    return True


def _path_waiting(cfg: Config, stack: Restack, seq: int) -> bool:
    """Preserve FIFO except for paths stopped for Justin or an agent turn."""
    store = stack.store
    members = [m for m in _members(store, seq) if m["landing"]["stage"] != "confirmed"]
    for index, m in enumerate(members):
        pid = m["id"]
        try:
            # Before changing a parent, check the rest of the reviewed path.
            # Preserve an existing child boundary while its parent still has
            # the reviewed head. Re-check each member again at its own turn.
            if index == 0 and m["landing"]["stage"] != "submitted":
                for child in reversed(members[1:]):
                    p = _active(store, child["id"], seq)
                    head = p["landing"]["head"]
                    pr = stack.view(p)
                    if (pr["state"] != "OPEN" or pr["isCrossRepository"] is not False
                            or pr["baseRefName"] not in (p["base_branch"], stack.project.base)):
                        _stop(store, seq, p["handle"], "The approved PR is no longer open on the expected target.")
                        return False
                    if pr["headRefOid"] != head:
                        _stop(store, seq, p["handle"], CHANGED)
                        return False
                    if stack.stacked(p) and p["pr_head"] and p["pr_head"] != head:
                        if note := stack.sync(p["id"], expected_head=head, observe_only=True):
                            if _active(store, p["id"], seq)["restack_attention"]:
                                _stop(store, seq, p["handle"], note)
                                return False
                            _progress(store, pid, seq, "waiting", note)
                            return True
            if _advance(cfg, stack, pid, seq):
                continue
        except (RetryLater, OSError, ValueError, subprocess.TimeoutExpired, agents.LockBusy):
            current = _active(store, pid, seq)["landing"]
            if current["stage"] != "submitted":
                _progress(store, pid, seq, "waiting", "Waiting for GitHub or the checkout. Will retry.")
        except CommandError as exc:
            _stop(store, seq, m["handle"], display(cfg, str(exc))[:1000])
            return False
        return _active(store, pid, seq)["landing"]["stage"] != "resolving"
    return False


def run_once(cfg: Config, store: Store, home: Path, *, cmd: Cmd | None = None) -> None:
    """One per-project worker, scheduled independently of hand-off lanes."""
    if not store.query_one("SELECT 1 FROM packets WHERE landing IS NOT NULL"):
        return
    stack = Restack(Project.from_config(cfg, home), store, home,
                    cmd or partial(run_cmd, timeout=merge_stack.COMMAND_TIMEOUT), ACTOR)
    with agents.locked(home, "landing"):
        queue = store.query("""SELECT DISTINCT json_extract(landing,'$.seq') FROM packets
            WHERE json_extract(landing,'$.stage') NOT IN ('confirmed','needs_you') ORDER BY 1""")
        for (seq,) in queue:
            try:
                if _path_waiting(cfg, stack, seq):
                    break
            except Withdrawn:
                continue
