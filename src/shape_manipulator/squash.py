"""Head-matched squash and fetched-base confirmation for background landing."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from . import implementer, pr_checks
from .config import Config
from .core import Core
from .dispatch import CommandError, find_prs
from .restack import MergePending, Restack, RetryLater

MERGEABILITY = "waiting for mergeability"
MERGE_FIELDS = ",mergeable,mergeStateStatus,statusCheckRollup,isDraft,reviewDecision"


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


def _submit(stack: Restack, p: dict, pr: dict, before_submit: Callable[[], None]) -> str | None:
    with implementer.exclusive_thread(stack.home, p["id"]):
        current = Core(stack.store)._packet(p["id"])
        if current["state"] != "pr_open":
            raise CommandError(f"Packet is {current['state']}")
        _check_packet(current)
        # At approval a running turn may have left the checkout transiently
        # detached. Check the full set of branches once the checkout is ours.
        preflight(stack, current, pr)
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
            # accepted this squash. Only observe it on subsequent passes.
            raise RetryLater(str(exc)) from exc
    return None


def preflight(stack: Restack, p: dict, pr: dict, *, busy: bool = False) -> str:
    """Identify the PR and pin the head Justin is asking to merge."""
    if pr["state"] != "OPEN" or pr["baseRefName"] not in (p["base_branch"], stack.project.base):
        raise CommandError(f"{p['handle']} has an unexpected PR state or target")
    if p["base_branch"] != stack.project.base and (not p["owned_branch"] or p["owned_branch"] != p["branch"]):
        raise CommandError(f"{p['handle']} needs a manual restack. Its branch was not created by sm")
    if pr.get("isCrossRepository") is not False or not pr.get("headRefOid"):
        raise CommandError(f"{p['handle']} needs a same-repository PR with a known head")
    prs = find_prs(stack.project, p["id"], None if busy else p["worktree"], [p["branch"]], stack.cmd,
                   base_commit=p["base_commit"])
    if {other["url"] for other in prs if other["state"] != "CLOSED"} != {p["pr_url"]}:
        raise CommandError(f"{p['handle']} needs one PR per packet")
    return pr["headRefOid"]


@dataclass
class Merge:
    """One pollable, head-matched squash. The owner decides when to poll again."""

    head: str
    before_submit: Callable[[], None]
    submitted: bool = False
    waited_for_checks: bool = False

    def step(self, cfg: Config, stack: Restack, p: dict, pr: dict) -> str | None:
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
        # A full rollup requires a paged read. If it fails, retry on a later
        # pass. Optional check results themselves never block the squash.
        pr_checks.observation(cfg, pr)
        wait = _wait_reason(stack, pr, waited_for_checks=self.waited_for_checks)
        if not wait:
            wait = _submit(stack, p, pr, self.before_submit)
        if wait:
            return wait
        self.submitted = True
        return "confirming merge"
