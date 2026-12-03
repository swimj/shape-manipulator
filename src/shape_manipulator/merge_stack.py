"""Explicit, parent-first squash merge of one path of review hand-offs."""

from __future__ import annotations

import time
from pathlib import Path

from . import agents, implementer
from .config import Config
from .core import Core
from .dispatch import Cmd, CommandError, Project, find_prs, run_cmd
from .projector import OPEN_PACKET
from .restack import Restack
from .store import Store


def _path(store: Store, ref: str, base: str) -> list[dict]:
    core = Core(store)
    selected = core._packet(ref)
    path = [selected]
    while path[0]["builds_on"] and path[0]["base_commit"] and path[0]["base_branch"] != base:
        parent = core._packet(path[0]["builds_on"])
        if parent["state"] == "merged":
            break
        path.insert(0, parent)
    while True:
        children = store.query("SELECT id,handle FROM packets WHERE builds_on=? AND base_commit IS NOT NULL AND pr_url IS NOT NULL"
                               f" AND {OPEN_PACKET} ORDER BY created_seq", (path[-1]["id"],))
        if len(children) > 1:
            handles = ", ".join(child["handle"] for child in children)
            raise CommandError(f"Choose a child path through {handles}")
        if not children:
            break
        path.append(core._packet(children[0]["id"]))
    if len(path) == 1 and not selected["base_commit"]:
        raise CommandError(f"{ref} has no open PR stack")
    for p in path:
        if p["execution"] != "handoff" or p["merge_policy"] != "review" or p["state"] not in ("pr_open", "merged"):
            raise CommandError(f"{p['handle']} is not an open review hand-off or a merged parent")
        if p["joined"]:
            raise CommandError(f"You joined {p['handle']}")
    return path


def _ready(pr: dict) -> bool:
    pending = False
    for check in pr["statusCheckRollup"] or []:
        status = check.get("state") or check.get("conclusion") or check.get("status")
        if status in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            continue
        if status in ("PENDING", "EXPECTED", "IN_PROGRESS", "QUEUED", "WAITING", "REQUESTED"):
            pending = True
        else:
            raise CommandError(f"Check {check.get('name') or check.get('context')} reported {status}")
    if pr["mergeable"] == "CONFLICTING" or pr["mergeStateStatus"] == "DIRTY":
        raise CommandError("GitHub reports a merge conflict")
    if pr["isDraft"] or pr.get("reviewDecision") in ("CHANGES_REQUESTED", "REVIEW_REQUIRED"):
        raise CommandError("PR still needs review")
    if pending or pr["mergeable"] == "UNKNOWN" or pr["mergeStateStatus"] == "UNKNOWN":
        return False
    if pr["mergeable"] == "MERGEABLE" and pr["mergeStateStatus"] == "CLEAN":
        return True
    raise CommandError(f"GitHub reports {pr['mergeStateStatus']}")


def _preflight(stack: Restack, p: dict) -> str:
    """Identify the PR and pin the head Justin is asking to merge."""
    pr = stack.view(p)
    if pr["state"] == "MERGED" and pr["baseRefName"] == stack.project.base:
        return pr["headRefOid"]
    if pr["state"] != "OPEN" or pr["baseRefName"] not in (p["base_branch"], stack.project.base):
        raise CommandError(f"{p['handle']} has an unexpected PR state or target")
    if p["base_branch"] != stack.project.base and (not p["owned_branch"] or p["owned_branch"] != p["branch"]):
        raise CommandError(f"{p['handle']} needs a manual restack. Its branch was not created by sm")
    if pr.get("isCrossRepository") is not False or not pr.get("headRefOid"):
        raise CommandError(f"{p['handle']} needs a same-repository PR with a known head")
    prs = find_prs(stack.project, p["id"], p["worktree"], [p["branch"]], stack.cmd, base_commit=p["base_commit"])
    if {other["url"] for other in prs if other["state"] != "CLOSED"} != {p["pr_url"]}:
        raise CommandError(f"{p['handle']} needs one PR per packet")
    return pr["headRefOid"]


def _merge_one(stack: Restack, p: dict, expected: str, since: int, timeout: float, interval: float) -> str:
    base = stack.project.base
    with agents.locked(stack.home, "harvester", wait=True):
        # A scheduled harvest may have restacked this exact head while an ancestor's checks ran.
        for event in stack.store.query(
            "SELECT json_extract(payload,'$.lease'),json_extract(payload,'$.result') FROM events "
            "WHERE kind='pr_restacked' AND subject=? AND seq>? ORDER BY seq", (p["id"], since)
        ):
            if expected == event[0]:
                expected = event[1]
        p = Core(stack.store)._packet(p["id"])
        pr = stack.view(p)
        if pr["headRefOid"] != expected:
            raise CommandError("PR head changed since the stack merge started")
        if pr["state"] == "MERGED" and pr["baseRefName"] == base:
            return f"{p['handle']} already merged"

        old_head, old_target = expected, pr["baseRefName"]
        if p["base_branch"] != base:
            message = stack.sync(p["id"], expected_head=expected)
            p = Core(stack.store)._packet(p["id"])
            if p["base_branch"] != base or p["restack_job"]:
                raise CommandError(message or "Waiting for the parent to merge into the project base")
            expected = stack.store.query_one(
                "SELECT json_extract(payload,'$.result') FROM events WHERE subject=? AND kind='pr_restacked'"
                " ORDER BY seq DESC LIMIT 1", (p["id"],))[0]

        errors = stack.post_comments(p["id"])
        if errors:
            raise CommandError(errors[0])
    deadline = time.monotonic() + timeout
    submitted = False
    while True:
        pr = stack.view(p, ",mergeable,mergeStateStatus,statusCheckRollup,isDraft,reviewDecision")
        if (pr["baseRefName"], pr["headRefOid"]) == (base, expected):
            if pr["state"] == "MERGED":
                return f"Squash-merged {p['handle']} · {pr['url']}"
            if pr["state"] != "OPEN":
                raise CommandError(f"PR is {pr['state']}")
            if _ready(pr) and not submitted:
                with implementer.join_lock(stack.home, p["id"], wait=False):
                    current = Core(stack.store)._packet(p["id"])
                    if (current["restack_job"] or {}).get("kind") == "feedback":
                        raise CommandError("PR feedback is pending on this PR")
                    if current["joined"]:
                        raise CommandError("You joined this packet")
                    stack.gh(p["pr_url"], "merge", "--squash", "--match-head-commit", expected)
                submitted = True
                continue
        elif pr["baseRefName"] not in (old_target, base) or pr["headRefOid"] not in (old_head, expected):
            raise CommandError("PR head or target changed during the stack merge")
        # GitHub may still show the old head or target immediately after publication.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CommandError("Timed out waiting for GitHub checks or the merge")
        time.sleep(min(remaining, interval))


def merge_stack(cfg: Config, store: Store, home: Path, ref: str, *, cmd: Cmd = run_cmd,
                timeout: float = 900, interval: float = 5) -> list[str]:
    stack = Restack(Project.from_config(cfg, home), store, home, cmd, "human:merge-stack")
    notes = []
    with agents.locked(home, "merge-stack"):
        path = _path(store, ref, stack.project.base)
        since = store.query_one("SELECT coalesce(max(seq),0) FROM events")[0]
        heads = [_preflight(stack, p) for p in path]
        for p, expected in zip(path, heads, strict=True):
            try:
                notes.append(_merge_one(stack, p, expected, since, timeout, interval))
            except (CommandError, agents.LockBusy, OSError) as exc:
                raise CommandError("\n".join([*notes, f"Stopped at {p['handle']}: {exc}"])) from exc
    return notes
