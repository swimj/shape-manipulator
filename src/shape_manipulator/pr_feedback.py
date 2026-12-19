"""Justin's feedback on an open PR, from the chief's request to the verified head."""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

from . import agents, feedback_reply, implementer, launchd
from .config import Config
from .core import Core
from .dispatch import Cmd, CommandError, Project, run_cmd
from .ids import new_id
from .store import Store

if TYPE_CHECKING:
    from .restack import Restack


def _check_available(p: dict) -> None:
    from .restack import OPEN_PR_STATES

    if p["execution"] != "handoff":
        raise CommandError("Attached packets cannot receive PR feedback")
    if p["joined"]:
        raise CommandError("Justin has joined this thread")
    if p["state"] not in OPEN_PR_STATES or not p["pr_url"] or p["pr_state"] not in (None, "OPEN"):
        raise CommandError("This packet has no open PR")
    if p["harness"] != "codex":
        raise CommandError("PR feedback requires a Codex app-server hand-off")
    if not p["thread_id"] or not p["worktree"]:
        raise CommandError("This hand-off has no resumable Codex thread and worktree")
    if job := p["restack_job"]:
        name = "PR feedback" if job.get("kind") == "feedback" else "A rebase"
        raise CommandError(f"{name} is already pending on this PR")


def request(cfg: Config, store: Store, home: Path, ref: str, message: str, actor: str, *, cmd: Cmd = run_cmd) -> dict:
    from .restack import Restack

    core = Core(store)
    p = core._packet(ref)
    _check_available(p)
    pid = p["id"]
    with agents.locked(home, "harvester", wait=True), implementer.join_lock(home, pid, worktree=False):
        p = core._packet(pid)
        _check_available(p)
        stack = Restack(Project.from_config(cfg, home), store, home, cmd, actor)
        pr = stack.view(p)
        if pr["state"] != "OPEN":
            raise CommandError("This packet has no open PR")
        head = pr.get("headRefOid")
        if pr.get("isCrossRepository") is not False or not re.fullmatch(r"[0-9a-f]{40,64}", head or ""):
            raise CommandError("PR feedback requires a same-repository PR with a known head")
        if p["pr_head"] and head != p["pr_head"]:
            raise CommandError("PR head moved since sm last observed it")
        if p["branch"] in (pr["baseRefName"], stack.project.base):
            raise CommandError("PR head branch must differ from the base branch")
        job = {"kind": "feedback", "stage": "queued", "run_id": new_id("run"), "agent_push": True,
               "pr_url": p["pr_url"], "branch": p["branch"], "lease": head, "base_branch": pr["baseRefName"],
               "destination": p["owned_remote"] or stack.project_origin(p)}
        # A follow-up can continue the original thread's unpushed local work.
        local_head = stack.worktree_head(p, allow_edits=bool(p["feedback_question"]))
        if local_head != head and not p["feedback_question"]:
            raise CommandError("Worktree HEAD differs from the observed PR head")
        job.update(worktree_head=local_head, allow_edits=bool(p["feedback_question"]))
        event = store.append("pr_feedback_requested", actor=actor, subject=pid, payload={"message": message, "job": job})
    launchd.kick_dispatcher(home)
    return {"id": pid, "seq": event.seq, "status": "queued"}


def prompt(store: Store, job: dict, *, auto: bool) -> str:
    message = store.query_one("SELECT json_extract(payload,'$.message') FROM events WHERE seq=?",
                              (job["request_seq"],))[0]
    ref = "refs/heads/" + job["branch"]
    merge = ("Only after you push a fix in this turn, merge the PR using the repository's merge method "
             "once checks pass." if auto else "Leave the PR open for human review and merge.")
    return message + f"""

The message above is from Justin about your open PR {job['pr_url']}. Use the original brief and
your work on this PR to decide what he needs. These instructions govern this turn.

- For curiosity, answer directly, starting with yes or no when it fits. Explain why. Change nothing.
- For confirmation or a quality assessment, check the implementation. If it holds, explain how
  it is addressed and change nothing. If you find a gap, fix it and push before replying.
- For plain feedback, make the requested change and push it.
- For a decision Justin needs to make or work beyond the original brief, stop and ask him in
  your final reply instead of guessing. Nobody is watching live.

Leave the PR and worktree unchanged for an answer. Never merge for "answered" or "needs_decision".
For changes, verify your work, commit and push to the same PR on {shlex.quote(job['branch'])}.
Use an ordinary push. If you rewrote history, use {shlex.quote('--force-with-lease=' + ref + ':' + job['lease'])}
and stop if the lease fails. {merge}

Return your outcome and a complete reply to Justin. Use "answered" when no change was needed,
"fixed" only after pushing a change (explain what was wrong and what changed), or
"needs_decision" with your question for Justin."""


def check_before_send(stack: Restack, p: dict, job: dict) -> None:
    pr = stack.view(p)
    if (pr["state"] != "OPEN" or pr["url"] != job["pr_url"] or pr.get("isCrossRepository") is not False
            or pr["baseRefName"] != job["base_branch"] or pr["headRefName"] != job["branch"]):
        raise CommandError("PR state, repository, branch or target changed before the feedback turn")
    local_head = stack.worktree_head(p, allow_edits=job["allow_edits"])
    if pr["headRefOid"] != job["lease"] or local_head != job["worktree_head"]:
        raise CommandError("PR or worktree head moved before the feedback turn")


def verification_job(stack: Restack, p: dict, job: dict, result: agents.RunResult) -> dict:
    """Freeze the report and local evidence before releasing the worktree."""
    outcome, reply = feedback_reply.parse(result.text)
    verify = {**job, "stage": "verify", "outcome": outcome, "reply": reply or " | ".join(result.asked)}
    if result.exit_code:
        verify["error"] = f"PR feedback turn failed (exit {result.exit_code})"
    elif not outcome:
        verify["error"] = "Missing or unreadable PR feedback outcome or reply"
    else:
        try:
            verify["result"] = _local_head(stack, p, outcome, may_be_merged=True)
        except (CommandError, OSError) as exc:
            verify["error"] = str(exc)
    return verify


def _local_head(stack: Restack, p: dict, outcome: str, *, may_be_merged: bool) -> str:
    # A decision can leave work for a follow-up. An auto merge can remove the
    # branch, leaving a detached checkout of the commit GitHub must confirm.
    detached = may_be_merged and outcome == "fixed" and p["merge_policy"] == "auto"
    return stack.worktree_head(p, allow_edits=outcome == "needs_decision", allow_detached=detached)


def finish(stack: Restack, p: dict, job: dict, *, head: str | None = None, reason: str | None = None) -> str:
    outcome = None if reason else job["outcome"]
    stack.store.append("pr_feedback_finished", actor=stack.actor, subject=p["id"], payload={
        "request_seq": job["request_seq"], "result": head, "reason": reason,
        "outcome": outcome, "reply": job.get("reply") or job.get("last_message"),
    })
    return reason or feedback_reply.LABELS[outcome]


def verify(stack: Restack, p: dict, job: dict) -> str:
    from .restack import PRIdentityChanged

    outcome = job.get("outcome")
    if job.get("error") or not isinstance(outcome, str) or outcome not in feedback_reply.LABELS:
        return finish(stack, p, job, reason=job.get("error") or "Missing PR feedback outcome")
    try:
        pr = stack.view(p)
    except PRIdentityChanged as exc:
        return finish(stack, p, job, reason=str(exc))
    if (pr["state"] not in ("OPEN", "MERGED") or pr["url"] != job["pr_url"] or pr.get("isCrossRepository") is not False
            or pr["baseRefName"] != job["base_branch"] or pr["headRefName"] != job["branch"]):
        return finish(stack, p, job, reason="The PR closed or changed during the feedback turn")
    head = pr.get("headRefOid")
    if not head:
        raise CommandError("Waiting for GitHub to report the PR head")
    try:
        local = _local_head(stack, p, outcome, may_be_merged=pr["state"] == "MERGED")
    except (CommandError, OSError) as exc:
        return finish(stack, p, job, reason=str(exc))
    if local != job["result"]:
        return finish(stack, p, job, reason="Worktree HEAD moved after the feedback turn")
    if outcome != "fixed":
        if head != job["lease"] or pr["state"] != "OPEN":
            return finish(stack, p, job, reason="PR changed during a feedback turn reporting no push")
        if outcome == "answered" and local != head:
            return finish(stack, p, job, reason="Answer left unpushed commits in the worktree")
        return finish(stack, p, job)
    if head == job["lease"]:
        if local != head and pr["state"] == "OPEN":
            ref = "refs/heads/" + job["branch"]
            remote = stack.git(Path(p["worktree"]), "ls-remote", "--refs", "origin", ref).split()
            if remote and remote[0] == local:
                return "Waiting for GitHub to report the pushed feedback commit"
        return finish(stack, p, job, reason="Agent reported a fix but the PR head did not change")
    if local != head:
        return finish(stack, p, job, reason="PR head differs from the feedback turn's commit")
    return finish(stack, p, job, head=head)
