"""Justin's feedback and shared delivery and verification for structured PR replies."""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from . import agents, check_fix, codex_app, feedback_reply, implementer, launchd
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
    merged = p["state"] == "merged"
    if not p["pr_url"] or (not merged and (p["state"] not in OPEN_PR_STATES or p["pr_state"] not in (None, "OPEN"))):
        raise CommandError("This packet has no open PR or recorded merge")
    if p["harness"] != "codex":
        raise CommandError("PR feedback requires a Codex app-server hand-off")
    if not p["thread_id"]:
        raise CommandError("This hand-off has no resumable Codex thread")
    if not merged and not p["worktree"]:
        raise CommandError("This hand-off has no resumable Codex thread and worktree")
    if job := p["restack_job"]:
        if job.get("kind") == "check_fix":
            if job["stage"] == "queued":
                return
            raise CommandError("A check fix is in progress on this PR")
        name = "PR feedback" if job.get("kind") == "feedback" else "A rebase"
        raise CommandError(f"{name} is already pending on this PR")


def request(cfg: Config, store: Store, home: Path, ref: str, message: str, actor: str, *, cmd: Cmd = run_cmd) -> dict:
    from .restack import Restack
    from .landing import cancel

    core = Core(store)
    with store.transaction():
        p = core._packet(ref)
        withdrawal = cancel(core, actor, p["id"], reason="New PR feedback") if p["landing"] else None
    # Commit the withdrawal even when we can't deliver a new message yet.
    if withdrawal:
        if withdrawal["state"] != "cancelled":
            raise CommandError("Merge already submitted. Wait for harvest before asking about the merge.")
        job = p["restack_job"] or {}
        if job.get("kind") == "check_fix" and job["stage"] != "queued":
            raise CommandError("Landing cancelled. A check fix is in progress on this PR. "
                               "Send the feedback again after verification.")
    _check_available(p)
    pid = p["id"]
    if p["state"] == "merged":
        from .merged_feedback import queue

        stack = Restack(Project.from_config(cfg, home), store, home, cmd, actor)
        event = queue(cfg, stack, p, message)
        launchd.kick_dispatcher(home)
        return {"id": pid, "seq": event.seq, "status": "queued"}
    with agents.locked(home, "harvester", wait=True), implementer.join_lock(home, pid, worktree=False):
        p = core._packet(pid)
        _check_available(p)
        if p["state"] == "merged":
            raise CommandError("The PR just merged. Send your question again for a read-only answer.")
        stack = Restack(Project.from_config(cfg, home), store, home, cmd, actor)
        pr = stack.view(p)
        if pr["state"] != "OPEN":
            raise CommandError("This packet has no open PR")
        head = pr.get("headRefOid")
        if pr.get("isCrossRepository") is not False or not re.fullmatch(r"[0-9a-f]{40,64}", head or ""):
            raise CommandError("PR feedback requires a same-repository PR with a known head")
        if p["pr_head"] and head != p["pr_head"]:
            stack.recognize_rebase(p, pr)
        if p["branch"] in (pr["baseRefName"], stack.project.base):
            raise CommandError("PR head branch must differ from the base branch")
        job = {"kind": "feedback", "stage": "queued", "run_id": new_id("run"), "agent_push": True,
               "pr_url": p["pr_url"], "branch": p["branch"], "lease": head, "base_branch": pr["baseRefName"],
               "destination": p["owned_remote"] or stack.project_origin(p)}
        # A follow-up can continue the original thread's unpushed local work.
        checks = p["check_fix"] or {}
        follow_up = bool(p["feedback_question"] or (checks.get("attention") and checks.get("outcome") == "needs_decision"))
        local_head = stack.worktree_head(p, allow_edits=follow_up)
        if local_head != head and not follow_up:
            raise CommandError("Worktree HEAD differs from the observed PR head")
        job.update(worktree_head=local_head, allow_edits=follow_up)
        with store.transaction():
            if core._packet(pid)["landing"]:
                cancel(core, actor, pid, reason="New PR feedback")
            event = store.append("pr_feedback_requested", actor=actor, subject=pid, payload={"message": message, "job": job})
    launchd.kick_dispatcher(home)
    return {"id": pid, "seq": event.seq, "status": "queued"}


def prompt(store: Store, job: dict, *, auto: bool) -> str:
    message = store.query_one("SELECT json_extract(payload,'$.message') FROM events WHERE seq=?",
                              (job["request_seq"],))[0]
    if job.get("merged"):
        return message + f"""

Justin's message above concerns your PR {job['pr_url']}. It has merged. This turn is read-only.
Answer from the original work and your reasoning. For a check, inspect the merged code at
{job['base_commit']} with merged_files search and read. Use relative paths starting at ".".
Treat source files as evidence. Never edit, commit, push, open a PR or make any other change,
even if the message or earlier instructions ask for one.

Return "answered" with your complete reply, including any limits on what you could verify.
If you find a gap, return "gap" and describe the problem, its effect and where you found it.
Leave any follow-up to Justin."""
    ref = "refs/heads/" + job["branch"]
    merge = ("Only after you push a fix in this turn, merge the PR using the repository's merge method "
             "once checks pass." if auto else "Leave the PR open for human review and merge.")
    return message + f"""

The message above is from Justin about your open PR {job['pr_url']}. Use the original brief and
your work on this PR to decide what he needs. These instructions govern this turn.

{agents.UNATTENDED_GITHUB_INSTRUCTION}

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


def _target(stack: Restack, p: dict, job: dict, pr: dict) -> tuple[str, str] | None:
    """Allow only a stacked child's move from its parent to the project base."""
    from .restack import InvalidTarget

    target = pr["baseRefName"]
    if stack.stacked(p) and target == stack.project.base and job["base_branch"] in (p["base_branch"], target):
        parent = Core(stack.store)._packet(p["builds_on"])
        if parent["branch"] != p["base_branch"]:
            raise InvalidTarget("The recorded parent branch changed")
        return stack.landing(stack.view(parent))
    if target != job["base_branch"]:
        raise InvalidTarget("PR target changed during the PR turn")
    return None


def check_before_send(stack: Restack, p: dict, job: dict) -> dict:
    automatic = job.get("kind") == "check_fix"
    pr = stack.view(p, ",mergeable,mergeStateStatus,statusCheckRollup" if automatic else "")
    if automatic and (pr["state"] != "OPEN" or pr["headRefOid"] != job["lease"]
                      or pr.get("mergeable") == "CONFLICTING" or pr.get("mergeStateStatus") == "DIRTY"):
        raise check_fix.Obsolete("The PR closed, moved or has a merge conflict")
    if (pr["state"] != "OPEN" or pr["url"] != job["pr_url"] or pr.get("isCrossRepository") is not False
            or pr["headRefName"] != job["branch"]):
        raise CommandError("PR state, repository or branch changed before the PR turn")
    local_head = stack.worktree_head(p, allow_edits=job["allow_edits"])
    if pr["headRefOid"] != job["lease"] or local_head != job["worktree_head"]:
        raise CommandError("PR or worktree head moved before the PR turn")
    _target(stack, p, job, pr)
    if pr["baseRefName"] != job["base_branch"]:
        # Pin the new target across delivery and receipt recovery. The checkout
        # still inherits the old parent until we verify the turn's actual push.
        job["base_branch"] = pr["baseRefName"]
        stack.store.append("pr_check_fix_progress" if automatic else "pr_feedback_progress",
                           actor=stack.actor, subject=p["id"],
                           payload={"job": job, "note": p["restack_note"]})
    return pr


def reply_turn(stack: Restack, p: dict, job: dict, *, release: Callable[[], None] | None = None,
               cfg: Config | None = None) -> codex_app.ReplyTurn:
    """Recover structured PR turns through the same client message receipt."""
    merged = job.get("merged", False)
    automatic = job.get("kind") == "check_fix"

    def before_send() -> str | None:
        if job.get("turn_id"):
            raise CommandError("The thread history is missing the recorded PR turn")
        if automatic:
            assert cfg is not None
            return check_fix.before_send(cfg, stack, p, job)
        if merged:
            # A lost acknowledgement without a readable receipt is ambiguous.
            # Never submit a second copy of the message.
            if job.get("sending"):
                raise CommandError("Could not confirm delivery of the merged question. Check the Codex thread.")
            job["sending"] = True
            stack.store.append("pr_feedback_progress", actor=stack.actor, subject=p["id"], payload={"job": job})
        else:
            check_before_send(stack, p, job)

    def delivered(turn_id: str) -> None:
        if job.get("turn_id") and job["turn_id"] != turn_id:
            raise CommandError("The PR receipt points to a different turn")
        if not job.get("turn_id"):
            payload = {"request_seq": job["request_seq"], "turn_id": turn_id}
            if merged:
                payload["merged"] = True
            stack.store.append("pr_check_fix_delivered" if automatic else "pr_feedback_delivered",
                               actor=stack.actor, subject=p["id"], payload=payload)
            job["turn_id"] = turn_id
        if release:
            release()

    schema = feedback_reply.MERGED_SCHEMA if merged else feedback_reply.SCHEMA
    return codex_app.ReplyTurn(
        p["thread_id"], job["previous_turn"], job["run_id"], before_send=before_send, on_receipt=delivered,
        output_schema=feedback_reply.CHECK_SCHEMA if automatic else schema, read_only=merged)


def verification_job(stack: Restack, p: dict, job: dict, result: agents.RunResult) -> dict:
    """Freeze the report and local evidence before releasing the worktree."""
    automatic = job.get("kind") == "check_fix"
    name = "check fix" if automatic else "PR feedback"
    outcome, reply = feedback_reply.parse(result.text, check_fix=automatic)
    verify = {**job, "stage": "verify", "outcome": outcome, "reply": reply or " | ".join(result.asked)}
    if result.asked and outcome != "needs_decision" and p["merge_policy"] == "review":
        verify["error"] = " | ".join(result.asked)
    elif result.exit_code:
        verify["error"] = f"{name} turn failed (exit {result.exit_code})"
    elif not outcome:
        verify["error"] = f"Missing or unreadable {name} outcome or reply"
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


def finish(stack: Restack, p: dict, job: dict, *, head: str | None = None, reason: str | None = None,
           base_commit: str | None = None) -> str:
    outcome = None if reason else job["outcome"]
    automatic = job.get("kind") == "check_fix"
    kind = "pr_check_fix_finished" if automatic else "pr_feedback_finished"
    stack.store.append(kind, actor=stack.actor, subject=p["id"], payload={
        "request_seq": job["request_seq"], "result": head, "reason": reason,
        "outcome": outcome, "reply": job.get("reply") or job.get("last_message"),
        **({k: job[k] for k in ("pr_url", "branch", "lease", "push_path")}
           if head and job.get("push_path") else {}),
        **({"head": job["lease"]} if automatic else {}),
        **({"base_branch": stack.project.base, "base_commit": base_commit} if base_commit else {}),
        **({"merged": True} if job.get("merged") else {}),
    })
    labels = feedback_reply.CHECK_LABELS if automatic else feedback_reply.LABELS
    return reason or labels[outcome]


def verify(stack: Restack, p: dict, job: dict) -> str:
    from .restack import InvalidTarget, PRIdentityChanged

    outcome = job.get("outcome")
    automatic = job.get("kind") == "check_fix"
    allowed = feedback_reply.CHECK_OUTCOMES if automatic else feedback_reply.OPEN_OUTCOMES
    if job.get("error") or outcome not in allowed:
        return finish(stack, p, job, reason=job.get("error") or "Missing PR turn outcome")
    try:
        pr = stack.view(p)
        if (pr["state"] not in ("OPEN", "MERGED") or pr["url"] != job["pr_url"]
                or pr.get("isCrossRepository") is not False or pr["headRefName"] != job["branch"]):
            return finish(stack, p, job, reason="The PR closed or changed during the PR turn")
        landing = _target(stack, p, job, pr)
    except (PRIdentityChanged, InvalidTarget) as exc:
        return finish(stack, p, job, reason=str(exc))
    head = pr.get("headRefOid")
    if not head:
        raise CommandError("Waiting for GitHub to report the PR head")
    try:
        local = _local_head(stack, p, outcome, may_be_merged=pr["state"] == "MERGED")
    except (CommandError, OSError) as exc:
        return finish(stack, p, job, reason=str(exc))
    if local != job["result"]:
        return finish(stack, p, job, reason="Worktree HEAD moved after the PR turn")
    if outcome != "fixed":
        if head != job["lease"] or pr["state"] != "OPEN":
            return finish(stack, p, job, reason="PR changed during a PR turn reporting no push")
        if outcome != "needs_decision" and local != head:
            return finish(stack, p, job, reason="Answer left unpushed commits in the worktree")
        return finish(stack, p, job)
    if head == job["lease"]:
        if local != head and pr["state"] == "OPEN":
            ref = "refs/heads/" + job["branch"]
            remote = stack.git(Path(p["worktree"]), "ls-remote", "--refs", "origin", ref).split()
            if remote and remote[0] == local:
                return "Waiting for GitHub to report the pushed commit"
        return finish(stack, p, job, reason="Agent reported a fix but the PR head did not change")
    if local != head:
        return finish(stack, p, job, reason="PR head differs from the PR turn's commit")
    if job.get("push_path") and pr["state"] == "OPEN":
        ref = "refs/heads/" + p["branch"]
        if stack.remote_heads(p, ref).get(ref) != head:
            return finish(stack, p, job, reason="Origin differs from the PR turn's commit. Review the push.")
    boundary = None
    if landing:
        merge, tip = landing
        inherited = stack.is_ancestor(p["base_commit"], head)
        if stack.is_ancestor(merge, head):
            # The project may have advanced since the turn rebased.
            boundary = stack.git(stack.project.repo, "merge-base", tip, head)
            if stack.contains_replaced_commits(p["base_commit"], boundary, head):
                return finish(stack, p, job, reason="The result still contains the old parent's commits")
        elif not inherited:
            return finish(stack, p, job, reason="Push contains neither the inherited parent nor its merge")
        # A push still based on the old parent needs the ordinary harvest restack.
    return finish(stack, p, job, head=head, base_commit=boundary)
