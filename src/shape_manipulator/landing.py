"""Review PR approvals and their durable queue. GitHub reads never hold the project writer."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from . import agents, check_fix, implementer, inspection, launchd, pr_checks, projector, squash
from .config import Config
from .core import Core, HandleError, PacketChanged, _row, _rows
from .dispatch import Cmd, CommandError, Project, run_cmd
from .restack import Restack, RetryLater, stopped_rebase
from .store import Store, dumps

COMMAND_TIMEOUT = 180
RETRY_AFTER = timedelta(minutes=2)
CHECK_GRACE = timedelta(minutes=10)
ACTOR = "system:landing"
LABELS = {"waiting": "Waiting to land", "landing": "Landing", "resolving": "Resolving a conflict",
          "fixing": "Fixing required checks",
          "needs_you": "Needs you", "submitted": "Landing", "confirmed": "Merged"}
CHANGED = ("PR head changed after approval. sm couldn't verify a push by the packet's agent or an sm rebase. "
           "Review the outside push and approve again.")
STALE = "The PRs or landing decisions changed. Refresh and review the landing again."
BUSY = "Waiting for the busy checkout"
SHA = r"(?:[0-9a-f]{40}|[0-9a-f]{64})"
REVIEW = re.compile(rf"v2\.([0-9]{{1,19}})\.[0-9a-f]{{64}}((?:\.{SHA})+)")


def display(cfg: Config, text: str) -> str:
    clean = inspection.redact_pr(inspection.pr_secrets(cfg), text.encode()).decode()
    return "".join(c if c.isprintable() else " " for c in clean)


def resolve(core: Core, ref: str | int) -> dict:
    """Resolve only recorded PRs. Never pass a caller-supplied URL to gh."""
    if isinstance(ref, str):
        ref = ref.strip()
        if ref.startswith("https://"):
            url = re.split(r"[?#]", ref, 1)[0].rstrip("/")
            rows = core.store.query("SELECT id FROM packets WHERE pr_url=? COLLATE NOCASE", (url,))
        elif not re.fullmatch(r"#?[0-9]+", ref):
            return core._packet(ref)
        else:
            number = ref.removeprefix("#")
            rows = core.store.query("SELECT id FROM packets WHERE pr_url LIKE ?", ("%/pull/" + number,))
            if not ref.startswith("#"):
                packet = core.store.query_one("SELECT id FROM packets WHERE handle=?", (ref,))
                if packet and not rows:
                    return core._packet(ref)
                if packet and packet["id"] not in {row["id"] for row in rows}:
                    raise HandleError(f"Ambiguous {ref}. Use #{ref} for the PR or the full packet ID for the handle.")
    elif type(ref) is int:
        return resolve(core, f"#{ref}")
    else:
        raise HandleError("Expected a packet handle, PR number or PR link")
    if not rows:
        raise HandleError(f"No packet has PR {ref} in this project")
    if len(rows) != 1:
        raise HandleError(f"Several packets match PR {ref}. Specify a packet handle.")
    return core._packet(rows[0]["id"])


def _question(p: dict, *, retry_rebase: bool = False) -> str | None:
    if p["feedback_question"]:
        return "PR feedback · " + p["feedback_question"]
    checks = p["check_fix"] or {}
    if checks.get("attention") and not checks.get("limited"):
        reason = checks["attention"]
        if checks.get("diagnosis") and checks["diagnosis"] != reason:
            reason += " · " + checks["diagnosis"]
        return "Check fix · " + reason + " Send feedback or check the original thread before landing again."
    stopped = stopped_rebase(p)
    if retry_rebase and stopped:
        return None
    if p["restack_attention"] or stopped:
        return p["restack_note"] or "Rebase needs attention"
    return None


def approval_refusal(p: dict) -> str | None:
    """Packet eligibility shared by Work, preview and confirmation."""
    name = p["handle"]
    if p["state"] == "merged" or (p["landing"] or {}).get("stage") == "confirmed":
        return f"{name} already merged · {p['pr_url']}"
    if (p["execution"] != "handoff" or p["merge_policy"] != "review" or p["joined"]
            or p["state"] != "pr_open" or not p["pr_url"] or p["pr_state"] not in ("OPEN", None)):
        return f"{name} needs an open, unjoined review hand-off PR"
    if question := _question(p, retry_rebase=True):
        return f"{name} needs you · {question}"
    return None


def _busy(home: Path, pid: str) -> bool:
    try:
        with implementer.exclusive_thread(home, pid):
            return False
    except agents.LockBusy:
        return True


def _wait(home: Path | None, p: dict) -> str:
    if stopped_rebase(p):
        return "Will retry the stopped rebase"
    job = p["restack_job"]
    if job:
        if job.get("kind") == "feedback":
            return "Waiting for PR feedback"
        if job.get("kind") != "check_fix":
            return "Waiting for the rebase"
        if job["stage"] != "queued":
            return "Waiting for the check fix"
    return BUSY if home is not None and _busy(home, p["id"]) else ""


def _ancestors(packet: Callable, selected: dict, base: str) -> list[dict]:
    path = [selected]
    while path[0]["builds_on"] and path[0]["base_commit"] and path[0]["base_branch"] != base:
        parent = packet(path[0]["builds_on"])
        if parent["state"] == "merged":
            break
        path.insert(0, parent)
    return path


def _decision_seq(query_one: Callable, p: dict) -> int:
    # A cancellation can name a different member of the same stack. Even
    # after it clears the projection an offline confirmation must stay stale.
    return query_one("""
        SELECT coalesce(max(seq),0) FROM events WHERE
          (subject=? AND (kind IN ('pr_opened','pr_feedback_requested','run_joined')
             OR (kind='pr_restack_pending' AND (json_extract(payload,'$.attention')=1
                                                OR json_extract(payload,'$.job.stage')='manual'))
             OR (kind='pr_landing_progress' AND json_extract(payload,'$.stage')='needs_you')))
          OR (kind='pr_landing_approved' AND EXISTS (
              SELECT 1 FROM json_each(payload,'$.prs') WHERE json_extract(value,'$.id')=?))
          OR (kind='pr_landing_cancelled' AND EXISTS (
              SELECT 1 FROM json_each(payload,'$.prs') WHERE value=?))
    """, (p["id"], p["id"], p["pr_url"]))[0]


def _retry_missing(p: dict, head: str | None) -> bool:
    prior = p["landing"] or {}
    return (prior.get("stage") == "needs_you" and prior.get("missing_timeout") is True
            and prior["head"] == head and prior["pr_url"] == p["pr_url"] and prior["branch"] == p["branch"])


def _reason(p: dict, head: str | None, checked: str | None, wait: str) -> str:
    retry = _retry_missing(p, head)
    if head and checked != head and (checked or retry):
        warning = squash.RETRY_CHECKS if retry else squash.WAIT_CHECKS
        return " · ".join(filter(None, (wait, warning)))
    return wait


def _member(p: dict, decision: int, head: str | None, failed: list[str], reason: str, checked: str | None) -> dict:
    result = {"id": p["id"], "handle": p["handle"], "pr_url": p["pr_url"], "branch": p["branch"],
              "head": head, "failed": failed, "reason": _reason(p, head, checked, reason), "decision_seq": decision}
    if checked:
        result["checked_head"] = checked
    if p["landing"] and p["landing"]["stage"] != "needs_you":
        result.update(existing=p["landing"]["seq"], reason=p["landing"]["reason"] or "Already queued")
    return result


def _revision(base: str, prs: list[dict]) -> str:
    # A join on another stack member can withdraw an existing parent
    # without a cancellation event on this path. Never silently reapprove it.
    identities = [[pr["id"], pr["pr_url"], pr["branch"], pr["decision_seq"], pr.get("existing")] for pr in prs]
    return hashlib.sha256(dumps([base, identities]).encode()).hexdigest()


def _review_revision(base: str, prs: list[dict], through: int) -> str | None:
    # Carry the actual reviewed leases, including heads only known from a
    # live lookup. Rebuild every other input from the store at admission.
    heads = [pr["head"] for pr in prs]
    if not all(re.fullmatch(SHA, head or "") for head in heads):
        return None
    digest = hashlib.sha256(dumps([_revision(base, prs), through, heads]).encode()).hexdigest()
    return ".".join(["v2", str(through), digest, *heads])


def recorded(cfg: Config, db: sqlite3.Connection, pid: str, through: int) -> dict:
    """Use the caller's snapshot or write transaction. Never probe a checkout or GitHub."""
    def one(sql: str, params: tuple) -> sqlite3.Row | None:
        return db.execute(sql, params).fetchone()

    def packet(key: str) -> dict:
        p = _row(one("SELECT * FROM packets WHERE id=?", (key,)))
        if not p:
            raise PacketChanged(STALE)
        return p

    if cfg.merge_policy != "review" or not cfg.project.get("repo_path"):
        raise PacketChanged(STALE)
    base = cfg.base_branch
    prs = []
    for p in _ancestors(packet, packet(pid), base):
        if (p["landing"] or {}).get("stage") == "confirmed" and p["id"] != pid:
            continue
        if approval_refusal(p) or not p["branch"]:
            raise PacketChanged(STALE)
        checks = p["check_fix"] or {}
        pr = _member(p, _decision_seq(one, p), p["pr_head"], checks.get("failed", []), _wait(None, p),
                     pr_checks.recorded_head(one, p))
        if pr.get("existing"):
            if p["id"] == pid:
                raise PacketChanged(STALE)
            pr["head"] = p["landing"]["head"]
        prs.append(pr)
    return {"base": base, "prs": prs, "revision": _review_revision(base, prs, through), "through_seq": through}


def _inspect(cfg: Config, stack: Restack, p: dict) -> dict | None:
    if reason := approval_refusal(p):
        raise HandleError(reason)
    pr = stack.view(p, ",statusCheckRollup")
    if pr["state"] == "MERGED":
        return None
    reason = _wait(stack.home, p)
    head = squash.preflight(stack, p, pr, busy=bool(reason))
    if not re.fullmatch(SHA, head):
        raise HandleError("Cannot pin this PR without a full head SHA")
    observed = pr_checks.observation(cfg, pr)
    failed = [display(cfg, name) for name in observed["failed"]]
    checked = head if observed["present"] else pr_checks.earlier_head(stack, p, pr, preview=True)
    return _member(p, _decision_seq(stack.store.query_one, p), head, failed, reason, checked)


def preview(cfg: Config, store: Store, home: Path, ref: str | int, *, cmd: Cmd | None = None,
            cache: dict | None = None) -> dict:
    """Live details for Work and synchronous previews for released Macs, Chief and CLI."""
    if cfg.merge_policy != "review":
        raise HandleError("Landing is only available under the review policy")
    project = Project.from_config(cfg, home)
    stack = Restack(project, store, home, cmd or partial(run_cmd, timeout=COMMAND_TIMEOUT), ACTOR)
    through = store.max_seq()
    core = Core(store)
    path = _ancestors(core._packet, resolve(core, ref), project.base)
    prs = []
    for p in path:
        if (p["landing"] or {}).get("stage") == "confirmed" and p != path[-1]:
            continue
        pid = p["id"]
        if cache is not None and pid in cache:
            member = cache[pid]
        else:
            member = _inspect(cfg, stack, p)
            if cache is not None:
                cache[pid] = member
        if member is None:
            if p == path[-1]:
                raise HandleError(f"{p['handle']} already merged · {p['pr_url']}")
            continue
        if member.get("existing") and p == path[-1] and cache is None:
            raise HandleError(f"{p['handle']} already has a landing · {p['pr_url']}")
        prs.append(member)
    return {"base": project.base, "prs": prs, "revision": _revision(project.base, prs), "through_seq": through,
            "review_revision": _review_revision(project.base, prs, through)}


def prepare(cfg: Config, store: Store, home: Path, refs: list[str | int], *,
            cmd: Cmd | None = None) -> tuple[list[dict], list[dict]]:
    """Collect each live PR once, isolating failures to the requested paths that need it."""
    if not refs:
        raise HandleError("Specify at least one packet or PR")
    through = store.max_seq()
    plans, rejected, cache = {}, [], {}
    for ref in refs:
        try:
            plan = preview(cfg, store, home, ref, cmd=cmd, cache=cache)
            plan["through_seq"] = through
            plans[plan["prs"][-1]["id"]] = plan
        except (HandleError, CommandError) as exc:
            rejected.append({"ref": str(ref), "reason": display(cfg, str(exc))})
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            rejected.append({"ref": str(ref), "reason": "Could not read the project or GitHub response"})
    return list(plans.values()), rejected


def _validate(core: Core, plan: dict, revision: str, seen_through: int | None) -> list[dict]:
    if plan["revision"] != revision or (seen_through is not None and seen_through > core.store.max_seq()):
        raise PacketChanged(STALE)
    through = plan["through_seq"]
    seen = min(through, seen_through) if seen_through is not None else through
    result = []
    for member in plan["prs"]:
        pr = member.copy()
        p = core._packet(pr["id"])
        if reason := approval_refusal(p):
            raise HandleError(reason)
        decision = _decision_seq(core.store.query_one, p)
        if (decision > seen or decision != pr["decision_seq"]
                or p["pr_url"] != pr["pr_url"] or p["branch"] != pr["branch"]):
            raise PacketChanged(STALE)
        del pr["decision_seq"]
        # Verification can race either a live read or delivery of a saved
        # review. Follow only the same lease chain as event replay.
        if p["updated_seq"] > through:
            pushes = ["pr_restacked", "pr_feedback_finished", "pr_check_fix_finished"]
            for e in core.store.events(after=through, kinds=pushes):
                if e.subject == p["id"]:
                    pr["head"] = projector.landing_head(pr, e)
        if pr.get("existing"):
            if ((p["landing"] or {}).get("seq") != pr["existing"] or p["landing"]["stage"] == "needs_you"
                    or ("reviewed_head" in pr and pr["head"] != p["landing"]["head"])):
                raise PacketChanged(STALE)
            if result and not result[-1].get("existing"):
                # The prior parent approval ended before this dependent
                # landing observed the stop. Never splice in a replacement.
                raise PacketChanged(STALE)
        elif p["landing"] and p["landing"]["stage"] != "needs_you":
            raise PacketChanged(STALE)
        else:
            if (_retry_missing(p, pr["head"]) and member["head"] == pr["head"]
                    and p["landing"]["base"] == plan["base"]):
                pr["allow_missing"] = True
            pr["reason"] = _reason(p, pr["head"], pr.get("checked_head"), _wait(core.instance_dir, p))
        result.append(pr)
    return result


def _record(core: Core, actor: str, base: str, paths: list[list[dict]]) -> dict:
    """Keep a single stack cancellable together. Split at shared or explicitly named parents."""
    store = core.store
    ends = {path[-1]["id"] for path in paths}
    children = {}
    for path in paths:
        for parent, child in zip(path, path[1:]):
            if children.setdefault(parent["id"], child["id"]) != child["id"]:
                ends.add(parent["id"])

    queued, existing = {}, {}
    last_seq = None
    for path in paths:
        group = []
        for index, pr in enumerate(path):
            pid = pr["id"]
            if pr.get("existing"):
                existing[pid] = pr
                continue
            if pid in queued:
                continue
            if not group and index:
                parent = path[index - 1]
                parent_seq = parent.get("existing") or queued[parent["id"]]["seq"]
                pr = {**pr, "parent_seq": parent_seq,
                      "reason": pr["reason"] or f"Waiting for parent {parent['handle']} to land"}
            job = core._packet(pid)["restack_job"]
            if job and job.get("kind") == "check_fix" and job["stage"] == "queued":
                store.append("pr_check_fix_cancelled", actor=actor, subject=pid,
                             payload={"request_seq": job["request_seq"], "reason": "Landing approved"})
            group.append(pr)
            if pid in ends:
                event = store.append("pr_landing_approved", actor=actor, subject=pid,
                                     payload={"base": base, "prs": group})
                last_seq = event.seq
                queued.update((item["id"], {**item, "seq": event.seq}) for item in group)
                group = []
    return {"seq": last_seq, "state": "waiting" if queued else "already queued",
            "prs": list(queued.values()), "existing": list(existing.values())}


def approve(core: Core, actor: str, plan: dict, revision: str, seen_through: int | None = None) -> dict:
    with core.store.transaction():
        path = _validate(core, plan, revision, seen_through)
        return _record(core, actor, plan["base"], [path])


def approve_review(cfg: Config, core: Core, actor: str, pid: str, revision: str, seen_through: int | None) -> dict:
    """Accept the displayed path without a second live read, also for SSH."""
    match = REVIEW.fullmatch(revision)
    if not match or seen_through is None:
        raise PacketChanged(STALE)
    through = int(match[1])
    heads = match[2][1:].split(".")
    with core.store.transaction() as db:
        if through > core.store.max_seq():
            raise PacketChanged(STALE)
        plan = recorded(cfg, db, pid, through)
        if len(heads) != len(plan["prs"]):
            raise PacketChanged(STALE)
        for pr, head in zip(plan["prs"], heads):
            pr["head"] = pr["reviewed_head"] = head
        plan["revision"] = _review_revision(plan["base"], plan["prs"], through)
        return approve(core, actor, plan, revision, seen_through)


def queue(cfg: Config, core: Core, actor: str, refs: list[str | int], *, confirmed: list[dict] | None = None,
          cmd: Cmd | None = None) -> dict:
    plans, rejected = prepare(cfg, core.store, core.instance_dir, refs, cmd=cmd)
    confirmations = {plan["prs"][-1]["id"]: plan for plan in confirmed or []}
    with core.store.transaction():
        paths = []
        for plan in plans:
            selected = plan["prs"][-1]
            try:
                prior = confirmations.get(selected["id"]) if confirmed is not None else plan
                if prior is None:
                    raise PacketChanged(STALE)
                paths.append(_validate(core, plan, prior["revision"], prior["through_seq"]))
            except HandleError as exc:
                rejected.append({"ref": selected["pr_url"], "reason": display(cfg, str(exc))})
        result = _record(core, actor, plans[0]["base"], paths) if paths else {
            "state": "not queued", "prs": [], "existing": []}
    return {**result, "rejected": rejected}


def _members(store: Store, seq: int) -> list[dict]:
    return _rows(store.query("""SELECT id,handle,pr_url,landing FROM packets
        WHERE json_extract(landing,'$.seq')=? ORDER BY json_extract(landing,'$.position')""", (seq,)))


def cancel(core: Core, actor: str, ref: str, seen_through: int | None = None, *, reason: str = "Cancelled") -> dict:
    with core.store.transaction():
        p = resolve(core, ref)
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
        if urls or sent:
            for m in members:
                job = core._packet(m["id"])["restack_job"] or {}
                if job.get("approval_seq") == landing["seq"] and job["stage"] == "queued":
                    core.store.append("pr_check_fix_cancelled", actor=actor, subject=m["id"],
                                      payload={"request_seq": job["request_seq"], "reason": reason})
            event = core.store.append("pr_landing_cancelled", actor=actor, subject=p["id"],
                                      payload={"approval_seq": landing["seq"], "reason": reason, "prs": urls,
                                               "submitted": sent})
            result["seq"] = event.seq
        return result


class Withdrawn(Exception):
    """Another transaction cancelled or replaced this approval."""


def _active(store: Store, pid: str, seq: int) -> dict:
    p = Core(store)._packet(pid)
    if (p["landing"] or {}).get("seq") != seq:
        raise Withdrawn
    return p


def _progress(store: Store, pid: str, seq: int, stage: str, reason: str = "", *, head: str | None = None,
              blocked: bool | None = None, missing: bool | None = None, missing_timeout: bool = False,
              accepted: bool = False) -> None:
    with store.transaction():
        p = _active(store, pid, seq)
        current = p["landing"]
        if head is not None and (head != current["head"] or p["joined"] or p["restack_job"] or p["state"] != "pr_open"
                                 or p["pr_url"] != current["pr_url"] or p["branch"] != current["branch"]
                                 or current["stage"] not in ("waiting", "landing", "resolving", "fixing")):
            raise Withdrawn
        if ((current["stage"], current["reason"]) != (stage, reason)
                or (accepted and not current.get("accepted"))
                or (missing is not None and missing != bool(current.get("missing_since")))
                or (blocked is not None and blocked != bool(current.get("blocked_since")))):
            store.append("pr_landing_progress", actor=ACTOR, subject=pid,
                         payload={"approval_seq": seq, "stage": stage, "reason": reason,
                                  **({"blocked": blocked} if blocked is not None else {}),
                                  **({"missing": missing} if missing is not None else {}),
                                  **({"missing_timeout": True} if missing_timeout else {}),
                                  **({"accepted": True} if accepted else {})})


def _stop(store: Store, seq: int, handle: str, reason: str, *, missing_timeout: str | None = None) -> None:
    with store.transaction():
        for m in _members(store, seq):
            if m["landing"]["stage"] != "confirmed":
                _progress(store, m["id"], seq, "needs_you", f"{handle} · {reason}",
                          missing_timeout=m["id"] == missing_timeout)


def _settled(stack: Restack, p: dict, seq: int, *, rebase: bool = False) -> bool:
    """A landing owns verification while ordinary harvest skips this packet."""
    pid = p["id"]
    if stopped_rebase(p):
        # Only the stop Justin approved can be retried. A later stop, even
        # across a worker restart, belongs to this attempt and ends the path.
        with stack.store.transaction():
            p = _active(stack.store, pid, seq)
            if stopped_rebase(p) and _decision_seq(stack.store.query_one, p) == seq:
                if reason := approval_refusal(p):
                    raise CommandError(reason)
                stack.request(p, p["landing"]["head"])
                p = _active(stack.store, pid, seq)
    job = p["restack_job"] or {}
    if question := _question(p):
        raise CommandError(question)
    note = None
    if rebase or (job and job["stage"] not in ("agent", "conflict", "queued")):
        note = stack.sync(pid, expected_head=p["landing"]["head"])
        p = _active(stack.store, pid, seq)
        if question := _question(p):
            raise CommandError(question)
        job = p["restack_job"] or {}
    if job.get("approval_seq") == seq and job.get("kind") == "check_fix":
        _progress(stack.store, pid, seq, "fixing", p["landing"]["reason"])
        if job["stage"] == "queued":
            launchd.kick_dispatcher(stack.home)
        return False
    checks = p["check_fix"] or {}
    if (checks.get("outcome") in ("unrelated", "undetermined") and stack.store.query_one(
            "SELECT 1 FROM events WHERE subject=? AND kind='pr_check_fix_finished' AND seq>?", (pid, seq))):
        raise CommandError(f"Check failure {checks['outcome']}. Decide whether to rerun it or request changes. "
                           + (checks.get("diagnosis") or ""))
    if not job.get("kind") and job.get("stage") in ("agent", "conflict", "verify"):
        _progress(stack.store, pid, seq, "resolving", p["restack_note"] or "Verifying the agent's push")
        if job["stage"] == "conflict":
            launchd.kick_dispatcher(stack.home)
        return False
    reason = _wait(stack.home, p)
    if reason or (rebase and stack.stacked(p)):
        _progress(stack.store, pid, seq, "waiting", reason or note or "Waiting for the parent to land")
        return False
    return True


def _resume_open(store: Store, pid: str, seq: int) -> None:
    """A cancellation can't recall a PUT, but it rules out any future PUT."""
    with store.transaction():
        item = _active(store, pid, seq)["landing"]
        _progress(store, pid, seq, "waiting", "GitHub did not merge the PR. Rechecking the approval.")
        if store.query_one("""
            SELECT 1 FROM events WHERE seq>? AND (
                (kind='pr_landing_cancelled' AND json_extract(payload,'$.approval_seq')=?)
                OR (kind='run_joined' AND subject IN (
                    SELECT json_extract(member.value,'$.id') FROM events a,json_each(a.payload,'$.prs') member
                    WHERE a.seq=?)))
        """, (item["progress_seq"], seq, seq)):
            cancel(Core(store), ACTOR, pid, reason="Cancelled before merge retry")
    _active(store, pid, seq)  # Raise Withdrawn only after the cancellation commits.


def _reconcile(stack: Restack, member: dict, seq: int) -> None:
    """Reopen an uncertain submission only on positive evidence of the same open PR."""
    store, pid, item = stack.store, member["id"], member["landing"]
    if item["stage"] != "submitted" or item.get("accepted"):
        return
    ts, = store.query_one("SELECT ts FROM events WHERE seq=?", (item["progress_seq"],))
    if datetime.now(UTC) - datetime.fromisoformat(ts) < RETRY_AFTER:
        return
    p = _active(store, pid, seq)
    pr = stack.view(p, ",autoMergeRequest,mergedAt")
    if pr["headRefOid"] != item["head"] or pr["isCrossRepository"] is not False:
        raise CommandError(CHANGED)
    if pr["state"] == "MERGED":
        _progress(store, pid, seq, "submitted", "Confirming merge on the project base", accepted=True)
        return
    if pr["state"] != "OPEN" or pr.get("mergedAt") or pr.get("mergeCommit") or pr.get("autoMergeRequest"):
        return
    if pr["baseRefName"] != item["base"]:
        raise CommandError("PR target changed during submission. Check the PR before approving again.")
    # Re-enter the ordinary path so children and busy checkouts are checked
    # afresh. A crash here resumes the same approval.
    _resume_open(store, pid, seq)
    member["landing"] = _active(store, pid, seq)["landing"]


def _check_approval(cfg: Config, stack: Restack, p: dict) -> None:
    item = p["landing"]
    if cfg.merge_policy != "review" or item["base"] != stack.project.base:
        raise CommandError("The project merge policy or base changed. Review again.")
    if (p["joined"] or p["state"] != "pr_open" or p["execution"] != "handoff" or p["merge_policy"] != "review"
            or p["pr_url"] != item["pr_url"] or p["branch"] != item["branch"]):
        raise CommandError("This PR no longer matches the approved review hand-off. Review its branch and ownership.")


def _preflight(cfg: Config, stack: Restack, p: dict, reviewed: dict[str, dict]) -> dict:
    """Check a Mac approval before even retrying a stopped rebase. Parents come first."""
    _check_approval(cfg, stack, p)
    pr = stack.view(p)
    if pr["state"] == "CLOSED" or pr.get("isCrossRepository") is not False:
        raise CommandError("PR closed or changed repository. Review the PR before approving again.")
    if pr["state"] != "MERGED":
        targets = {stack.project.base}
        if stack.stacked(p):
            parent = reviewed.get(p["builds_on"])
            if not parent:
                # The recorded parent may have left Work. Never restack
                # onto an open PR that wasn't in the approved path.
                parent = stack.view(Core(stack.store)._packet(p["builds_on"]))
                if parent["state"] != "MERGED":
                    raise CommandError("The parent PR was not approved and has not merged. Review the stack again.")
            if parent["headRefName"] != p["base_branch"] or parent.get("isCrossRepository") is not False:
                raise CommandError("Parent PR changed branch or repository. Review the stack again.")
            if parent["state"] == "OPEN":
                targets.clear()
            targets.add(p["base_branch"])
        if pr["baseRefName"] not in targets:
            raise CommandError("PR target changed. Review the target and any open parent before approving again.")
        # A stopped rebase still has a checkout to inspect. Never skip its
        # other branches just because there's a recorded wait reason.
        if _busy(stack.home, p["id"]):
            raise agents.LockBusy
        squash.preflight(stack, p, pr, submitting=True)
    if pr["headRefOid"] != p["landing"]["head"]:
        job = p["restack_job"] or {}
        if job.get("stage") == "agent":
            raise agents.LockBusy  # The worker has yet to freeze this turn's result.
        # A push can reach GitHub before its verification event. Let the
        # existing verifier finish, never advance the approval from this read.
        if (job.get("stage") not in ("verify", "ready") or job.get("result") != pr["headRefOid"]
                or (job["stage"] == "ready" and job.get("lease") != p["landing"]["head"])):
            raise CommandError(CHANGED)
    return pr


def _advance(cfg: Config, stack: Restack, pid: str, seq: int) -> bool:
    """Take one runnable step. Never sleep for mergeability, checks or a turn."""
    store = stack.store
    p = _active(store, pid, seq)
    _check_approval(cfg, stack, p)
    item = p["landing"]
    sent = item["stage"] == "submitted"
    retried = stopped_rebase(p) or (p["restack_job"] or {}).get("stage") in ("ready", "verify")
    if not sent:
        if not _settled(stack, p, seq):
            return False
        p = _active(store, pid, seq)
        item = p["landing"]
        if item["stage"] == "waiting" and not item["reason"]:
            _progress(store, pid, seq, "landing")

    pr = stack.view(p, squash.MERGE_FIELDS)
    if pr["headRefOid"] != item["head"]:
        # The combined rollup can lag behind a just-verified agent push.
        # Never use the stale response to merge or advance the lease.
        if not sent and stack.view(p)["headRefOid"] == item["head"]:
            _progress(store, pid, seq, "waiting", squash.MERGEABILITY)
            return False
        raise CommandError(CHANGED)
    if pr["state"] == "MERGED" and pr["isCrossRepository"] is False and not item.get("accepted"):
        _progress(store, pid, seq, "submitted", "Confirming merge on the project base", accepted=True)
    if sent and pr["state"] == "OPEN" and pr["baseRefName"] == item["base"] and pr["isCrossRepository"] is False:
        return False  # Preserve the original submission time across polls.
    if not sent and pr["state"] == "OPEN":
        if pr.get("isCrossRepository") is not False or pr["baseRefName"] not in (p["base_branch"], item["base"]):
            raise CommandError("PR target or repository changed. Check the PR before approving again.")
        # Restack a child after the parent's verified squash. A conflict
        # observation can lag the retry we just verified in _settled.
        conflict = squash.conflicts(pr) or pr["mergeStateStatus"] == "BEHIND"
        if stack.stacked(p) or (conflict and not retried):
            _progress(store, pid, seq, "landing", "Rebasing onto " + stack.project.base)
            if not stack.stacked(p):
                with store.transaction():
                    stack.request(_active(store, pid, seq), item["head"])
            if not _settled(stack, p, seq, rebase=True):
                return False
            p = _active(store, pid, seq)
            item = p["landing"]
            pr = stack.view(p, squash.MERGE_FIELDS)
            if (pr["headRefOid"] != item["head"] or pr["baseRefName"] != stack.project.base
                    or squash.conflicts(pr)):
                # A combined mergeability/checks query can lag behind the
                # verified push. The next pass checks the pinned head afresh.
                _progress(store, pid, seq, "waiting", squash.MERGEABILITY)
                return False

    def mark_submission() -> None:
        # Linearize each attempt against cancellation and feedback under the join lock.
        _progress(store, pid, seq, "submitted", "Confirming merge on GitHub", head=item["head"], missing=False)

    merge = squash.Merge(item["head"], before_submit=mark_submission,
                         on_rejection=partial(_resume_open, store, pid, seq), submitted=sent)
    wait = merge.step(cfg, stack, p, pr)
    if merge.submitted and wait and not sent and pr["state"] == "OPEN":
        _progress(store, pid, seq, "submitted", wait, accepted=True)
        wait = merge.step(cfg, stack, p, stack.view(p, squash.MERGE_FIELDS))
    if wait:
        if merge.failed:
            with store.transaction():
                current = _active(store, pid, seq)
                if current["restack_job"] or current["joined"] or current["landing"]["head"] != item["head"]:
                    raise Withdrawn
                check_fix.for_landing(stack, current, pr, merge.failed)
                _progress(store, pid, seq, "fixing", display(cfg, ", ".join(merge.failed))[:500],
                          blocked=False, missing=False)
            launchd.kick_dispatcher(stack.home)
            return False
        if (merge.missing and item.get("missing_since")
                and datetime.now(UTC) - datetime.fromisoformat(item["missing_since"]) >= CHECK_GRACE):
            reason = (f"{squash.MISSING} No checks appeared in 10 minutes. Check the workflow or land "
                      f"{item['head'][:12]} again to proceed without checks if GitHub permits.")
            _stop(store, seq, p["handle"], reason, missing_timeout=pid)
            return False
        if (merge.blocked and item.get("blocked_since")
                and datetime.now(UTC) - datetime.fromisoformat(item["blocked_since"]) >= CHECK_GRACE):
            raise CommandError("GitHub still blocks the merge after 10 minutes without listing a pending or failed "
                               "required check. Check for a missing workflow or another PR rule before approving again.")
        _progress(store, pid, seq, "submitted" if merge.submitted else "waiting", display(cfg, wait)[:1000],
                  blocked=merge.blocked, missing=merge.missing, accepted=merge.submitted)
        return False
    _progress(store, pid, seq, "confirmed", "Awaiting harvest")
    return True


def _advance_path(cfg: Config, stack: Restack, seq: int) -> None:
    """Respect dependencies inside this path. Every other path gets its own pass."""
    store = stack.store
    members = [m for m in _members(store, seq) if m["landing"]["stage"] != "confirmed"]
    checked = False
    for index, m in enumerate(members):
        pid = m["id"]
        handle = m["handle"]
        try:
            _reconcile(stack, m, seq)
            # Before changing a parent, check the rest of the reviewed path.
            # Preserve an existing child boundary while its parent still has
            # the reviewed head. Re-check each member again at its own turn.
            if not checked and m["landing"]["stage"] != "submitted":
                if parent_seq := m["landing"].get("parent_seq"):
                    parent = Core(store)._packet(_active(store, pid, seq)["builds_on"])
                    approval = parent["landing"] or {}
                    if parent["state"] != "merged" and approval.get("stage") != "confirmed":
                        if approval.get("seq") != parent_seq or approval["stage"] == "needs_you":
                            raise CommandError(f"Parent {parent['handle']}'s landing stopped. Review and approve again.")
                        _progress(store, pid, seq, "waiting", f"Waiting for parent {parent['handle']} to land")
                        return
                if "reviewed_head" in m["landing"]:
                    reviewed = {}
                    for member in members[index:]:
                        handle = member["handle"]
                        current = _active(store, member["id"], seq)
                        reviewed[member["id"]] = _preflight(cfg, stack, current, reviewed)
                for child in reversed(members[index + 1:]):
                    handle = child["handle"]
                    p = _active(store, child["id"], seq)
                    _check_approval(cfg, stack, p)
                    if not _settled(stack, p, seq):
                        _progress(store, pid, seq, "waiting", f"Waiting for {p['handle']}'s PR work")
                        return
                    p = _active(store, child["id"], seq)
                    head = p["landing"]["head"]
                    pr = stack.view(p)
                    if (pr["state"] != "OPEN" or pr["isCrossRepository"] is not False
                            or pr["baseRefName"] not in (p["base_branch"], stack.project.base)):
                        _stop(store, seq, p["handle"], "PR closed or retargeted. Check the stack before approving again.")
                        return
                    if pr["headRefOid"] != head:
                        _stop(store, seq, p["handle"], CHANGED)
                        return
                    if stack.stacked(p) and p["pr_head"] and p["pr_head"] != head:
                        if note := stack.sync(p["id"], expected_head=head, observe_only=True):
                            if _active(store, p["id"], seq)["restack_attention"]:
                                _stop(store, seq, p["handle"], note)
                                return
                            _progress(store, pid, seq, "waiting", note)
                            return
                checked = True
            handle = m["handle"]
            if _advance(cfg, stack, pid, seq):
                continue
        except agents.LockBusy:
            if _active(store, pid, seq)["landing"]["stage"] != "submitted":
                _progress(store, pid, seq, "waiting", BUSY)
        except (RetryLater, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            current = _active(store, pid, seq)["landing"]
            if current["stage"] != "submitted":
                _progress(store, pid, seq, "waiting", "Waiting for GitHub or the checkout. Will retry.")
                if "reviewed_head" in current and current["selected"] != pid:
                    _progress(store, current["selected"], seq, "waiting", f"Waiting for GitHub or the checkout for {handle}")
        except CommandError as exc:
            _stop(store, seq, handle, display(cfg, str(exc))[:1000])
        return


def run_once(cfg: Config, store: Store, home: Path, *, cmd: Cmd | None = None) -> None:
    """One per-project worker, scheduled independently of hand-off lanes."""
    if not store.query_one("SELECT 1 FROM packets WHERE landing IS NOT NULL"):
        return
    stack = Restack(Project.from_config(cfg, home), store, home,
                    cmd or partial(run_cmd, timeout=COMMAND_TIMEOUT), ACTOR)
    with agents.locked(home, "landing"):
        queue = store.query("""SELECT DISTINCT json_extract(landing,'$.seq') FROM packets
            WHERE json_extract(landing,'$.stage') NOT IN ('confirmed','needs_you') ORDER BY 1""")
        for (seq,) in queue:
            try:
                _advance_path(cfg, stack, seq)
            except Withdrawn:
                continue
