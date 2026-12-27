"""Explicit, parent-first squash merge of one path of review hand-offs."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from . import agents, implementer, launchd, pr_checks
from .config import Config
from .core import Core
from .dispatch import Cmd, CommandError, Project, find_prs, run_cmd
from .projector import OPEN_PACKET
from .restack import MergePending, Restack, RetryLater
from .store import Store


COMMAND_TIMEOUT = 180
HARVEST_LOCK_TIMEOUT = 120
MERGEABILITY = "waiting for mergeability"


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


def ancestors(store: Store, selected: dict, base: str) -> list[dict]:
    core = Core(store)
    path = [selected]
    while path[0]["builds_on"] and path[0]["base_commit"] and path[0]["base_branch"] != base:
        parent = core._packet(path[0]["builds_on"])
        if parent["state"] == "merged":
            break
        path.insert(0, parent)
    return path


def _path(store: Store, selected: dict, base: str) -> list[dict]:
    core = Core(store)
    path = ancestors(store, selected, base)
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


def _required_wait(stack: Restack, pr: dict) -> str | None:
    """A policy block alone is not evidence of a required check."""
    try:
        checks = json.loads(stack.gh(pr["url"], "checks", "--required", "--json", "name,bucket,state"))
    except CommandError as exc:
        # gh returns a nonzero exit when the required-only list is empty.
        if "no required checks reported" in str(exc) or "no checks reported" in str(exc):
            return None
        if exc.returncode not in (1, 8) or not exc.stdout.strip().startswith("["):
            raise
        # gh can exit 8 for pending checks or 1 for failures while
        # returning the requested JSON. Keep the individual check names.
        checks = json.loads(exc.stdout)
    failed = [c["name"] for c in checks if c["bucket"] in ("fail", "cancel") or c["state"] == "STARTUP_FAILURE"]
    if failed:
        raise CommandError("Required checks failed: " + ", ".join(failed))
    pending = [c["name"] for c in checks if c["bucket"] == "pending"]
    return "waiting for required checks: " + ", ".join(pending) if pending else None


def conflicts(pr: dict) -> bool:
    return pr["mergeable"] == "CONFLICTING" or pr["mergeStateStatus"] == "DIRTY"


def _wait_reason(stack: Restack, pr: dict, *, waited_for_checks: bool) -> str | None:
    """Return the reason to keep polling, or None to submit the pinned merge."""
    state = pr["mergeStateStatus"]
    if conflicts(pr):
        raise CommandError("GitHub reports a merge conflict")
    if pr["isDraft"] or pr.get("reviewDecision") in ("CHANGES_REQUESTED", "REVIEW_REQUIRED"):
        raise CommandError("PR still needs review")
    if pr["mergeable"] == "UNKNOWN" or state == "UNKNOWN":
        return MERGEABILITY
    if state == "BLOCKED":
        if wait := _required_wait(stack, pr):
            return wait
        if waited_for_checks:
            # The last required check finished between the two reads. Give
            # mergeability one refresh before reporting a different policy block.
            return MERGEABILITY
    if pr["mergeable"] == "MERGEABLE" and state in ("CLEAN", "UNSTABLE", "HAS_HOOKS"):
        return None
    raise CommandError(f"GitHub reports {state}")


def _check_packet(p: dict) -> None:
    if p["joined"]:
        raise CommandError(f"You joined {p['handle']}")
    kind = (p["restack_job"] or {}).get("kind")
    if kind == "check_fix":
        raise CommandError("A check fix is pending on this PR")
    if kind == "feedback":
        raise CommandError("PR feedback is pending on this PR")


def _submit(stack: Restack, p: dict, pr: dict, before_submit: Callable[[], None] | None) -> str | None:
    with implementer.join_lock(stack.home, p["id"], wait=False):
        current = Core(stack.store)._packet(p["id"])
        if current["state"] != "pr_open":
            raise CommandError(f"Packet is {current['state']}")
        _check_packet(current)
        if before_submit:
            before_submit()
        try:
            stack.gh(p["pr_url"], "merge", "--squash", "--match-head-commit", pr["headRefOid"])
        except CommandError as exc:
            # Protection may have taken effect between the view and the merge.
            reason = str(exc).lower()
            if any(text in reason for text in ("base branch policy prohibits", "required status check", "required check")):
                if wait := _required_wait(stack, pr):
                    return wait
                raise
            # Without a definite rejection, the server may already have
            # accepted this squash. A durable caller may only observe it.
            raise RetryLater(str(exc)) from exc
    return None


def preflight(stack: Restack, p: dict, pr: dict) -> str:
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
    _check_packet(p)
    if job.get("stage") not in ("conflict", "agent"):
        return
    if job["stage"] == "conflict":
        after_unlock.callback(launchd.kick_dispatcher, stack.home)
    wait = "once the conflict is resolved" if job.get("problem", "Git conflict") == "Git conflict" else "after the rebase"
    raise CommandError(f"{p['restack_note']}. Rerun sm merge-stack {p['handle']} {wait}.")


@dataclass
class Merge:
    """One pollable, head-matched squash. The owner decides when to poll again."""

    head: str
    submitted: bool = False
    waited_for_checks: bool = False
    pending: bool = False

    def step(self, cfg: Config, stack: Restack, p: dict, pr: dict, *,
             before_submit: Callable[[], None] | None = None,
             report: Callable[[str], None] = lambda _: None,
             reported: set[str] | None = None) -> str | None:
        """Return a wait reason, or None once the squash is on the project base."""
        if pr["headRefOid"] != self.head or pr.get("isCrossRepository") is not False:
            raise CommandError("PR head or repository changed. Review the new head and approve again.")
        if pr["state"] == "MERGED":
            self.submitted = True
            try:
                stack.landing(pr)
            except MergePending as exc:
                return f"confirming merge ({exc})"
            return None
        if pr["state"] != "OPEN" or pr["baseRefName"] != stack.project.base:
            raise CommandError(f"Unexpected PR state or target ({pr['state']} on {pr['baseRefName']})")
        if self.submitted:
            return "confirming merge"
        checks = pr_checks.observation(cfg, pr)
        if reported is not None and (failures := set(checks["failed"]) - reported):
            print(f"{p['handle']}: failed checks · {', '.join(sorted(failures))}", flush=True)
            reported.update(failures)
        wait = _wait_reason(stack, pr, waited_for_checks=self.waited_for_checks)
        if not wait:
            report("merging")
            wait = _submit(stack, p, pr, before_submit)
        if wait:
            self.waited_for_checks = wait != MERGEABILITY
            return wait
        self.pending = checks["pending"]
        self.submitted = True
        return "confirming merge"


MERGE_FIELDS = ",mergeable,mergeStateStatus,statusCheckRollup,isDraft,reviewDecision"


def _merge_one(cfg: Config, stack: Restack, p: dict, expected: str, since: int, timeout: float, interval: float,
               report: Callable[[str], None], after_unlock: ExitStack) -> tuple[str, bool]:
    """Return the confirmed landing and whether checks were pending at submission."""
    base = stack.project.base
    report("verifying PR head")
    # A scheduled harvest may have restacked this exact head while an ancestor landed.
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
        return _already_merged(p), False

    old_head, old_target = expected, pr["baseRefName"]
    if p["base_branch"] != base:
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
    merge = Merge(expected)
    reported: set[str] = set()
    step = MERGEABILITY
    while True:
        report(step)
        pr = stack.view(p, MERGE_FIELDS)
        if pr["state"] == "MERGED" or (pr["baseRefName"], pr["headRefOid"]) == (base, expected):
            submitted = merge.submitted
            wait = merge.step(cfg, stack, p, pr, report=report, reported=reported)
            if not wait:
                return f"{p['handle']}: merged · {pr['url']}", merge.pending
            step = wait
            if merge.submitted and not submitted and pr["state"] == "OPEN":
                continue
            report(step)
        elif pr["baseRefName"] not in (old_target, base) or pr["headRefOid"] not in (old_head, expected):
            raise CommandError("PR head or target changed during the stack merge")
        # GitHub may still show the old head or target immediately after publication.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CommandError(f"Timed out {step} after {timeout:g}s")
        time.sleep(min(remaining, interval))


def merge_stack(cfg: Config, store: Store, home: Path, ref: str, *, cmd: Cmd | None = None,
                allow_failed_checks: bool = False, timeout: float = 900, interval: float = 5) -> str:
    if cmd is None:
        cmd = partial(run_cmd, timeout=COMMAND_TIMEOUT)
    stack = Restack(Project.from_config(cfg, home), store, home, cmd, "human:merge-stack")
    with ExitStack() as after_unlock, agents.locked(home, "merge-stack"), ExitStack() as reservations:
        selected = Core(store)._packet(ref)
        path = [selected] if selected["state"] == "merged" else _path(store, selected, stack.project.base)
        with _progress(path[0]["handle"]) as report, _harvest_lock(home, report):
            with store.transaction():
                path = [Core(store)._packet(p["id"]) for p in path]
                for p in path:
                    if p["landing"]:
                        raise CommandError(f"{p['handle']} already has a landing. Cancel it first.")
                    reservations.enter_context(agents.locked(home, f"merge-stack-{p['id']}"))
        since = store.query_one("SELECT coalesce(max(seq),0) FROM events")[0]
        heads = []
        failures = []
        for p in path:
            with _progress(p["handle"]) as report:
                report("checking PR")
                pr = stack.view(p, ",statusCheckRollup")
                if p["id"] == selected["id"] and (p["state"] == "merged" or pr["state"] == "MERGED"):
                    stack.landing(pr)
                    return _already_merged(p)
                if len(path) == 1 and (status := _single_status(stack, p, pr)):
                    return status
                _check_packet(p)
                if pr["state"] == "OPEN" and (failed := pr_checks.observation(cfg, pr)["failed"]):
                    failures.append(f"{p['handle']} · {pr['url']} · {', '.join(failed)}")
                head = preflight(stack, p, pr)
                heads.append(head)
                if pr["state"] == "OPEN" and stack.stacked(p) and p["pr_head"] and p["pr_head"] != head:
                    if note := stack.sync(p["id"], expected_head=head, observe_only=True):
                        _check_conflict(stack, Core(stack.store)._packet(p["id"]), after_unlock)
                        raise CommandError(note)
        if failures:
            message = "Failed checks before landing:\n" + "\n".join(failures)
            if not allow_failed_checks:
                raise CommandError(message + "\nUse --allow-failed-checks to proceed subject to branch protection.")
            print(message, flush=True)
        unfinished = []
        try:
            for p, expected in zip(path, heads, strict=True):
                with _progress(p["handle"]) as report:
                    message, pending = _merge_one(cfg, stack, p, expected, since, timeout, interval, report, after_unlock)
                    print(message, flush=True)
                    if pending:
                        unfinished.append(f"{p['handle']} · {p['pr_url']}")
        finally:
            if unfinished:
                print("Merged with unfinished checks:\n" + "\n".join(unfinished), flush=True)
    return "Stack complete · " + ", ".join(p["handle"] for p in path)
