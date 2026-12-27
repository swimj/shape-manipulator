"""Explicit, parent-first squash merge of one path of review hand-offs."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path

from . import agents, implementer, launchd
from .config import Config
from .core import Core
from .dispatch import Cmd, CommandError, Project, find_prs, run_cmd
from .projector import OPEN_PACKET
from .restack import MergePending, Restack
from .store import Store


COMMAND_TIMEOUT = 180
HARVEST_LOCK_TIMEOUT = 120


@contextmanager
def _progress(handle: str) -> Iterator[Callable[[str], None]]:
    step = ""

    def report(action: str) -> None:
        nonlocal step
        if step != action:
            step = action
            print(f"{handle}: {step}…", flush=True)

    try:
        yield report
    except subprocess.TimeoutExpired as exc:
        raise CommandError(f"Stopped at {handle}: timed out {step} ({exc.cmd[0]}, {exc.timeout:g}s)") from exc
    except (CommandError, agents.LockBusy, OSError) as exc:
        raise CommandError(f"Stopped at {handle}: {exc}") from exc


@contextmanager
def _harvest_lock(home: Path, report: Callable[[str], None]) -> Iterator[None]:
    deadline = time.monotonic() + HARVEST_LOCK_TIMEOUT
    with ExitStack() as locks:
        while True:
            try:
                locks.enter_context(agents.locked(home, "harvester"))
                break
            except agents.LockBusy:
                report("waiting for harvest")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CommandError(f"Timed out waiting for harvest after {HARVEST_LOCK_TIMEOUT:g}s") from None
                time.sleep(min(1, remaining))
        yield


def _path(store: Store, selected: dict, base: str) -> list[dict]:
    core = Core(store)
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
    for p in path:
        if p["execution"] != "handoff" or p["merge_policy"] != "review" or p["state"] not in ("pr_open", "merged"):
            raise CommandError(f"{p['handle']} is not an open review hand-off or a merged parent")
    return path


def _already_merged(p: dict) -> str:
    message = f"{p['handle']}: already merged"
    return f"{message} · {p['pr_url']}" if p["pr_url"] else message


def _single_status(stack: Restack, p: dict, pr: dict) -> str | None:
    base = stack.project.base
    if (p["builds_on"] and (not p["base_commit"] or p["base_branch"] == base)
            and pr["state"] == "OPEN" and pr["baseRefName"] == base):
        parent = Core(stack.store)._packet(p["builds_on"])
        if parent["pr_url"] and (parent_pr := stack.view(parent))["state"] == "MERGED":
            stack.landing(parent_pr)
            return f"{parent['handle']} is merged and {p['handle']} now targets {base}. Merge it normally · {pr['url']}"
    if not p["base_commit"]:
        raise CommandError("No open PR stack")
    return None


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


def _preflight(stack: Restack, p: dict, pr: dict) -> str:
    """Identify the PR and pin the head Justin is asking to merge."""
    if pr["state"] == "MERGED":
        stack.landing(pr)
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


def _check_conflict(stack: Restack, p: dict, after_unlock: ExitStack) -> None:
    job = p["restack_job"] or {}
    if job.get("kind") == "check_fix":
        raise CommandError("A check fix is pending on this PR")
    if p["joined"] or job.get("kind") == "feedback" or job.get("stage") not in ("conflict", "agent"):
        return
    if job["stage"] == "conflict":
        after_unlock.callback(launchd.kick_dispatcher, stack.home)
    wait = "once the conflict is resolved" if job.get("problem", "Git conflict") == "Git conflict" else "after the rebase"
    raise CommandError(f"{p['restack_note']}. Rerun sm merge-stack {p['handle']} {wait}.")


def _merge_one(stack: Restack, p: dict, expected: str, since: int, timeout: float, interval: float,
               report: Callable[[str], None], after_unlock: ExitStack) -> str:
    base = stack.project.base
    with _harvest_lock(stack.home, report):
        report("verifying PR head")
        # A scheduled harvest may have restacked this exact head while an ancestor's checks ran.
        for event in stack.store.query(
            "SELECT json_extract(payload,'$.lease'),json_extract(payload,'$.result') FROM events "
            "WHERE kind='pr_restacked' AND subject=? AND seq>? ORDER BY seq", (p["id"], since)
        ):
            if expected == event[0]:
                expected = event[1]
        p = Core(stack.store)._packet(p["id"])
        if p["state"] not in ("pr_open", "merged"):
            raise CommandError(f"Packet is {p['state']}")
        _check_conflict(stack, p, after_unlock)
        pr = stack.view(p)
        if pr["headRefOid"] != expected:
            raise CommandError("PR head changed since the stack merge started")
        if pr["state"] == "MERGED":
            stack.landing(pr)
            return _already_merged(p)

        old_head, old_target = expected, pr["baseRefName"]
        if p["base_branch"] != base:
            if (p["restack_job"] or {}).get("kind") == "feedback":
                raise CommandError("PR feedback is pending on this PR")
            report(f"rebasing onto {base}")
            message = stack.sync(p["id"], expected_head=expected)
            p = Core(stack.store)._packet(p["id"])
            _check_conflict(stack, p, after_unlock)
            if p["base_branch"] != base or p["restack_job"]:
                raise CommandError(message or "Waiting for the parent to merge into the project base")
            expected = stack.store.query_one(
                "SELECT json_extract(payload,'$.result') FROM events WHERE subject=? AND kind='pr_restacked'"
                " ORDER BY seq DESC LIMIT 1", (p["id"],))[0]

        report("checking restack comments")
        errors = stack.post_comments(p["id"])
        if errors:
            raise CommandError(errors[0])
    deadline = time.monotonic() + timeout
    submitted = False
    while True:
        step = "confirming merge" if submitted else "waiting on checks and mergeability"
        report(step)
        pr = stack.view(p, ",mergeable,mergeStateStatus,statusCheckRollup,isDraft,reviewDecision")
        if pr["state"] == "MERGED" and pr["headRefOid"] == expected:
            try:
                stack.landing(pr)
            except MergePending as exc:
                submitted = True  # Keep polling even if a stale read shows the PR open again.
                step = f"confirming merge ({exc})"
            else:
                return f"{p['handle']}: merged · {pr['url']}"
        elif (pr["baseRefName"], pr["headRefOid"]) == (base, expected):
            if pr["state"] != "OPEN":
                raise CommandError(f"PR is {pr['state']}")
            if _ready(pr) and not submitted:
                report("merging")
                with implementer.join_lock(stack.home, p["id"], wait=False):
                    current = Core(stack.store)._packet(p["id"])
                    if current["state"] != "pr_open":
                        raise CommandError(f"Packet is {current['state']}")
                    if (current["restack_job"] or {}).get("kind") == "check_fix":
                        raise CommandError("A check fix is pending on this PR")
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
            raise CommandError(f"Timed out {step} after {timeout:g}s")
        time.sleep(min(remaining, interval))


def merge_stack(cfg: Config, store: Store, home: Path, ref: str, *, cmd: Cmd | None = None,
                timeout: float = 900, interval: float = 5) -> str:
    if cmd is None:
        cmd = partial(run_cmd, timeout=COMMAND_TIMEOUT)
    stack = Restack(Project.from_config(cfg, home), store, home, cmd, "human:merge-stack")
    with ExitStack() as after_unlock, agents.locked(home, "merge-stack"):
        selected = Core(store)._packet(ref)
        path = [selected] if selected["state"] == "merged" else _path(store, selected, stack.project.base)
        since = store.query_one("SELECT coalesce(max(seq),0) FROM events")[0]
        heads = []
        for p in path:
            with _progress(p["handle"]) as report:
                report("checking PR")
                pr = stack.view(p)
                if p["id"] == selected["id"] and (p["state"] == "merged" or pr["state"] == "MERGED"):
                    stack.landing(pr)
                    return _already_merged(p)
                if len(path) == 1 and (status := _single_status(stack, p, pr)):
                    return status
                if p["joined"]:
                    raise CommandError(f"You joined {p['handle']}")
                if (p["restack_job"] or {}).get("kind") == "check_fix":
                    raise CommandError("A check fix is pending on this PR")
                head = _preflight(stack, p, pr)
                heads.append(head)
                if pr["state"] == "OPEN" and stack.stacked(p) and p["pr_head"] and p["pr_head"] != head:
                    with _harvest_lock(home, report):
                        if note := stack.sync(p["id"], expected_head=head, observe_only=True):
                            _check_conflict(stack, Core(stack.store)._packet(p["id"]), after_unlock)
                            raise CommandError(note)
        for p, expected in zip(path, heads, strict=True):
            with _progress(p["handle"]) as report:
                print(_merge_one(stack, p, expected, since, timeout, interval, report, after_unlock), flush=True)
    return "Stack complete · " + ", ".join(p["handle"] for p in path)
