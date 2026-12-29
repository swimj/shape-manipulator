"""Head-matched squash and fetched-base confirmation for background landing."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from . import implementer, pr_checks
from .config import Config
from .core import Core
from .dispatch import CommandError, find_prs
from .inspection import parse_pr_url
from .restack import MergePending, Restack, RetryLater

MERGEABILITY = "waiting for mergeability"
MERGE_FIELDS = ",mergeable,mergeStateStatus,statusCheckRollup,isDraft,reviewDecision,autoMergeRequest,mergedAt"
UNEXPLAINED = "GitHub is blocking the merge. Waiting for required checks to appear or protection to clear."
MISSING = "No checks on this commit. An earlier commit of this PR had checks."
WAIT_CHECKS = MISSING + " Waiting up to 10 minutes for checks to appear."
RETRY_CHECKS = MISSING + " Landing again allows this commit without checks if GitHub permits."


def conflicts(pr: dict) -> bool:
    return pr["mergeable"] == "CONFLICTING" or pr["mergeStateStatus"] == "DIRTY"


def preflight(stack: Restack, p: dict, pr: dict, *, busy: bool = False, submitting: bool = False) -> str:
    """Identify the PR and pin the head Justin is asking to merge."""
    if pr["state"] != "OPEN" or pr["baseRefName"] not in (p["base_branch"], stack.project.base):
        raise CommandError(f"{p['handle']} has an unexpected PR state or target")
    if p["base_branch"] != stack.project.base and (not p["owned_branch"] or p["owned_branch"] != p["branch"]):
        raise CommandError(f"{p['handle']} needs a manual restack. Its branch was not created by sm")
    if pr.get("isCrossRepository") is not False or not pr.get("headRefOid"):
        raise CommandError(f"{p['handle']} needs a same-repository PR with a known head")
    try:
        prs = find_prs(stack.project, p["id"], None if busy else p["worktree"], [p["branch"]], stack.cmd,
                       base_commit=p["base_commit"])
    except CommandError as exc:
        raise RetryLater("Could not refresh the packet's PRs") from exc
    active = [other for other in prs if other["state"] != "CLOSED"]
    if not active:
        raise RetryLater("Waiting for GitHub to list the PR")
    if {other["url"] for other in active} != {p["pr_url"]}:
        raise CommandError(f"{p['handle']} needs one PR per packet. Review the branches before approving again.")
    # Approval can race a verified push, which the writer follows from the
    # event log. For a PUT require both live reads to agree on the lease.
    if submitting and any(other["state"] != "OPEN" or other["headRefOid"] != pr["headRefOid"] for other in active):
        raise RetryLater("Waiting for GitHub to agree on the open PR and its head")
    return pr["headRefOid"]


def _put(stack: Restack, pr: dict) -> bool:
    """Use GitHub's synchronous, conditional PUT. False means a definite policy rejection."""
    # Restack.view matched this URL and branch in the project repository.
    host, owner, repo, number = parse_pr_url(pr["url"])
    try:
        data = stack.cmd(["gh", "api", "--method", "PUT", f"repos/{owner}/{repo}/pulls/{number}/merge",
                          "--hostname", host, "--include", "-f", "merge_method=squash", "-f", "sha=" + pr["headRefOid"]],
                         cwd=stack.project.repo)
    except CommandError as exc:
        # Only classify the HTTP status from gh's response headers. Never
        # interpret remote text as authorization, or save a response body.
        match = re.match(r"HTTP/[0-9.]+ (\d{3})\b", exc.stdout)
        status = int(match[1]) if match else None
        if status == 405:
            return False
        if status == 409:
            raise RetryLater("GitHub rejected the PR head. Rechecking the approved commit.") from exc
        if status in (401, 403, 404) and "rate limit" not in str(exc).lower():
            raise CommandError("GitHub denied the merge. Check the server's access and PR rules "
                               "before approving again.") from exc
        if status == 422 and "spam" not in str(exc).lower():
            raise CommandError("GitHub rejected the squash. Check that squash merging is allowed "
                               "before approving again.") from exc
        raise RetryLater("Merge response uncertain") from exc
    # run_cmd normalizes HTTP line endings. A missing or unreadable response
    # leaves the durable submission in place for reconciliation.
    result = json.loads(data.partition("\n\n")[2])
    if not isinstance(result, dict) or result.get("merged") is not True:
        raise RetryLater("Merge response uncertain")
    return True


@dataclass
class Merge:
    """One pollable, head-matched squash. The owner decides when to poll again."""

    head: str
    before_submit: Callable[[], None]
    on_rejection: Callable[[], None]
    submitted: bool = False
    blocked: bool | None = None
    missing: bool | None = None
    failed: list[str] | None = None

    def _checks(self, cfg: Config, stack: Restack, pr: dict, *, blocked: bool) -> str | None:
        checks = pr_checks.required(cfg, stack, pr)
        self.blocked = False
        if checks.cancelled:
            raise CommandError("Required checks cancelled: " + ", ".join(checks.cancelled)
                               + ". Rerun them on GitHub before approving again.")
        if checks.pending:
            return "waiting for required checks: " + ", ".join(checks.pending)
        if checks.failed:
            self.failed = checks.failed
            return "Required checks failed: " + ", ".join(checks.failed)
        if blocked:
            self.blocked = True
            return UNEXPLAINED
        return None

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
            raise CommandError(f"PR is {pr['state']} on {pr['baseRefName']}. Check the target before approving again.")
        if self.submitted:
            return "confirming merge on the project base"
        if pr.get("mergedAt") or pr.get("mergeCommit"):
            return "Waiting for GitHub to confirm the PR state"
        state = pr["mergeStateStatus"]
        if pr["isDraft"] or state == "DRAFT":
            raise CommandError("Draft PR still needs review. Mark it ready on GitHub before approving again.")
        if pr.get("reviewDecision") == "CHANGES_REQUESTED":
            raise CommandError("PR still needs review. Resolve the requested changes before approving again.")
        if pr.get("reviewDecision") == "REVIEW_REQUIRED":
            raise CommandError("PR still needs review. Get the required GitHub approval, then land again.")
        if pr.get("autoMergeRequest"):
            return "Waiting for GitHub's existing auto-merge"
        # A clean merge can race workflow startup even without protection.
        # Only an explicit retry of this timed-out head may skip this wait.
        observed = pr_checks.observation(cfg, pr)
        approval = p["landing"]
        if observed["present"]:
            self.missing = False
        elif (not approval.get("allow_missing") and
              (approval.get("missing_since") or pr_checks.earlier_head(stack, p, pr))):
            self.missing = True
            self.blocked = False
            return WAIT_CHECKS
        if state == "BLOCKED":
            return self._checks(cfg, stack, pr, blocked=True)
        if pr["mergeable"] == "UNKNOWN" or state == "UNKNOWN" or conflicts(pr) or state == "BEHIND":
            return MERGEABILITY
        if pr["mergeable"] != "MERGEABLE" or state not in ("CLEAN", "UNSTABLE", "HAS_HOOKS"):
            raise CommandError(f"GitHub reports {state}. Check the merge requirements before approving again.")
        if state == "UNSTABLE" or observed["failed"] or observed["pending"]:
            if wait := self._checks(cfg, stack, pr, blocked=False):
                return wait
        with implementer.exclusive_thread(stack.home, p["id"]):
            current = Core(stack.store)._packet(p["id"])
            # A busy checkout at approval can hide a second local branch.
            preflight(stack, current, pr, submitting=True)
            self.before_submit()
            if _put(stack, pr):
                self.submitted = True
                return "confirming merge on the project base"
        # Protection may have changed between the view and conditional PUT.
        self.on_rejection()
        return self._checks(cfg, stack, pr, blocked=True)
