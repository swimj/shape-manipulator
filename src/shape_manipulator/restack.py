"""Synchronize hand-off PRs and resume their original threads for PR turns."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

from . import agents, check_fix, codex_app, config, conflicts, implementer, launchd, pr_feedback, upgrade_pending
from .config import Config
from .core import Core
from .dispatch import Cmd, CommandError, Project, _UpgradePending, origin_push_url, push_destination, run_cmd
from .ids import new_id
from .store import Store


PR_FIELDS = "number,url,state,headRefName,headRefOid,baseRefName,isCrossRepository,mergeCommit"
OPEN_PR_STATES = ("pr_open", "merge_blocked")
IDENTITY = ("pr_url", "branch", "destination", "thread_id")


class PRIdentityChanged(CommandError):
    """GitHub resolved a different PR or head branch than the recorded run."""


class RetryLater(CommandError):
    """Remote evidence is unavailable. Keep the job for another pass."""


class MergePending(RetryLater):
    """GitHub or the local repository cannot yet confirm a merge."""


class InvalidTarget(CommandError):
    """A PR cannot be treated as targeting the project base."""


class CheckoutProblem(CommandError):
    """The original implementer can inspect or repair this in the packet checkout."""


class Replanned(Exception):
    """The unsent turn was superseded while checking its inputs."""


@dataclass(frozen=True)
class Target:
    branch: str
    commit: str
    parent_pr: dict | None = None
    merge: str | None = None


def pending(store: Store, p: dict, actor: str, job: dict | None, note: str, *, attention: bool = False) -> str:
    if job and job.get("kind") == "check_fix":
        if job != p["restack_job"]:
            store.append("pr_check_fix_progress", actor=actor, subject=p["id"], payload={"job": job})
            p["restack_job"] = job
        return note
    if (job, note, attention) != (p["restack_job"], p["restack_note"], p["restack_attention"]):
        kind = "pr_feedback_progress" if job and job.get("kind") == "feedback" else "pr_restack_pending"
        store.append(kind, actor=actor, subject=p["id"],
                     payload={"job": job, "note": note, "attention": attention})
        p.update(restack_job=job, restack_note=note, restack_attention=attention)
    return note


def rebase_refusal(p: dict) -> str | None:
    if p["execution"] != "handoff":
        return "Attached packets cannot be rebased by sm"
    if p["joined"]:
        return "You joined this packet"
    if p["state"] not in OPEN_PR_STATES or not p["pr_url"] or p["pr_state"] not in (None, "OPEN"):
        return "This packet has no open PR"
    return None


def stopped_rebase(p: dict) -> bool:
    job = p.get("restack_job") or {}
    return (not job.get("kind") and job.get("stage") not in ("conflict", "agent")
            and (job.get("stage") == "manual" or bool(p.get("restack_attention"))))


def rebase_advice(note: str, *, can_land: bool) -> str:
    review = "Land again or ask Chief for a rebase."
    auto = "Ask Chief for a rebase."
    # A saved stop can outlive a change to the project's merge policy.
    reason = note.removesuffix(review).removesuffix(auto).rstrip()
    return f"{reason} {review if can_land else auto}"


def _existing_request(p: dict) -> str | None:
    if p.get("landing") and p["landing"]["stage"] != "needs_you":
        raise CommandError("A landing is pending. Cancel it before requesting a rebase.")
    if reason := rebase_refusal(p):
        raise CommandError(reason)
    if p["restack_job"]:
        if p["restack_job"].get("kind") == "check_fix":
            if p["restack_job"]["stage"] == "queued":
                return None
            raise CommandError("A check fix is in progress on this PR")
        if p["restack_job"].get("kind") == "feedback":
            raise CommandError("PR feedback is already pending on this PR")
        if stopped_rebase(p) or p["restack_job"]["stage"] in ("requested", "planned"):
            return None
        return f"Rebase already pending · {p['restack_note']}"
    return None


def request_rebase(cfg: Config, store: Store, home: Path, ref: str, actor: str, *,
                   seen_through: int | None = None, cmd: Cmd = run_cmd) -> str:
    """Chief and CLI entry point. Serialize with harvest and other requests."""
    core = Core(store)
    if note := _existing_request(core._packet(ref, seen_through=seen_through)):
        return note
    with agents.locked(home, "harvester", wait=True):
        with store.transaction():
            p = core._packet(ref, seen_through=seen_through)
            stack, note = admit_rebase(cfg, store, home, p, actor, cmd)
            if stack is None:
                return note
        note, conflict = finish_rebase(stack, p["id"])
    if conflict:
        launchd.kick_dispatcher(home)
    return note


def admit_rebase(cfg: Config, store: Store, home: Path, p: dict, actor: str, cmd: Cmd) -> tuple[Restack | None, str]:
    """With the harvester and project writer held, record the request before doing any Git work."""
    if note := _existing_request(p):
        return None, note
    stack = Restack(Project.from_config(cfg, home), store, home, cmd, actor)
    stack.request(p)
    return stack, "Rebase requested"


def finish_rebase(stack: Restack, pid: str) -> tuple[str, bool]:
    """Keep the harvester lock, release the database writer. Harvest can resume a lost owner."""
    note = stack.sync(pid)
    p = Core(stack.store)._packet(pid)
    if p["restack_attention"]:
        raise CommandError(p["restack_note"])
    errors = stack.post_comments(pid)
    conflict = (p["restack_job"] or {}).get("stage") == "conflict"
    return "\n".join([note or p["restack_note"], *errors]), conflict


@dataclass
class Restack:
    project: Project
    store: Store
    home: Path
    cmd: Cmd
    actor: str

    def gh(self, url: str, action: str, *args: str) -> str:
        number = (url or "").rstrip("/").rsplit("/", 1)[-1]
        if not number.isdecimal():
            raise CommandError(f"Missing PR number in {url!r}")
        repo = ["--repo", self.project.github] if self.project.github else []
        return self.cmd(["gh", "pr", action, number, *repo, *args], cwd=self.project.repo)

    def view(self, p: dict, extra: str = "") -> dict:
        try:
            pr = json.loads(self.gh(p["pr_url"], "view", "--json", PR_FIELDS + extra))
        except (CommandError, OSError, json.JSONDecodeError) as exc:
            raise RetryLater(f"Could not read {p['pr_url']} from GitHub") from exc
        if pr["url"] != p["pr_url"] or pr["headRefName"] != p["branch"]:
            raise PRIdentityChanged(f"PR identity changed for {p['handle']} · check {p['pr_url']} and "
                                    f"restore the recorded branch {p['branch']} before retrying")
        return pr

    def request(self, p: dict, head: str | None = None) -> None:
        prior = p["restack_job"] or {}
        job = {"stage": "requested", "pr_url": p["pr_url"], "branch": p["branch"],
               "lease": head if p["landing"] and head else p["pr_head"] or head}
        if prior and not prior.get("kind"):
            # A new attempt discards the plan, never the identity it protected.
            for key in IDENTITY:
                if prior.get(key):
                    job[key] = prior[key]
            if prior.get("check_idle") or self.uncertain_delivery(p, prior):
                job["check_idle"] = True
        self.store.append("pr_rebase_requested", actor=self.actor, subject=p["id"],
                          payload={"job": job, "note": "Rebase requested"})

    def sync(self, pid: str, *, expected_head: str | None = None, observe_only: bool = False) -> str | None:
        """Serialize worktree changes with interactive joins and other PR workers."""
        try:
            with implementer.join_lock(self.home, pid, wait=False), agents.locked(self.home, f"implementer-{pid}"):
                p = Core(self.store)._packet(pid)
                if p["landing"] and self.actor != "system:landing" and p["landing"]["stage"] != "needs_you":
                    return "Waiting for the approved landing"
                if p["state"] not in OPEN_PR_STATES:
                    return None
                if self.stacked(p):
                    parent = Core(self.store)._packet(p["builds_on"])
                    if parent["state"] == "shelved":
                        return f"Waiting on shelved parent {parent['handle']}"
                try:
                    return self._sync(p, expected_head, observe_only)
                except (CommandError, OSError, json.JSONDecodeError) as exc:
                    job = p["restack_job"]
                    if job and job.get("kind") == "feedback":
                        return f"Waiting to verify PR feedback · {exc}"
                    if job and job.get("kind") == "check_fix":
                        if job["stage"] != "queued":
                            return f"Waiting to verify check fix · {exc}"
                        job = None  # a stacked rebase takes precedence over an unsent fix
                    if isinstance(exc, RetryLater):
                        return pending(self.store, p, self.actor, job, f"Rebase will retry · {exc}")
                    return self.stop(p, job, str(exc))
        except agents.LockBusy:
            return "Restack waiting for the packet worktree"

    def stop(self, p: dict, job: dict | None, reason: str) -> str:
        if p["joined"]:
            return pending(self.store, p, self.actor, None,
                           "sm skipped the rebase because you joined this packet. Rebase manually in the thread.",
                           attention=True)
        reason = reason.strip() or "The command returned no diagnostic"
        if reason.endswith("failed:"):
            reason = reason[:-1] + " without reporting a reason"
        tried = "sm checked the rebase"
        if job and (job.get("stage") in ("agent", "verify") or job.get("method") == "agent"):
            problem = job.get("problem", "Git conflict").split(" · ")[0]
            tried = f"{problem}. sm tried the original agent"
            if job.get("reply"):
                reason += f" · {job['reply']}"
        if not reason.endswith((".", "?", "!")):
            reason += "."
        action = ("Check the PR and checkout." if p["thread_id"] and p["harness"] == "codex"
                  else "Resolve any conflicts manually in the packet checkout.")
        note = rebase_advice(f"{tried} · {reason} {action}", can_land=p["merge_policy"] == "review")
        stopped = {**job, "stage": "manual", "reason": reason} if job else None
        return pending(self.store, p, self.actor, stopped, note, attention=True)

    def uncertain_delivery(self, p: dict, job: dict) -> bool:
        if job.get("stage") != "manual":
            return False
        if job.get("sending") or job.get("previous_turn"):
            return True
        if not job.get("run_id") or job.get("reason"):
            return False
        # Older exception handlers could overwrite the last progress with
        # their initial job. The earliest turns saved only the preceding ID.
        return bool(self.store.query_one(
            "SELECT 1 FROM events WHERE subject=? AND kind='pr_restack_pending'"
            " AND json_extract(payload,'$.job.run_id')=? AND (json_extract(payload,'$.job.sending')=1"
            " OR json_extract(payload,'$.job.previous_turn') IS NOT NULL) LIMIT 1",
            (p["id"], job["run_id"])))

    def check_idle(self, p: dict) -> None:
        """A new request after uncertain delivery must wait for an idle thread."""
        if not p["thread_id"] or not p["worktree"] or not Path(p["worktree"]).is_dir():
            raise CommandError("Cannot check the prior turn without its thread and checkout")
        argv = implementer.app_server_argv(config.load(self.home / "config.toml"))
        try:
            turn = codex_app.latest_turn(argv, Path(p["worktree"]), p["thread_id"])
        except (codex_app.AppServerError, OSError, KeyError, TypeError):
            turn = None
        if not turn or turn.get("status") not in ("completed", "complete", "failed", "interrupted"):
            raise CommandError("The prior rebase turn may still be running. Check the original Codex thread first")

    def parent_closed(self, p: dict, parent: dict) -> None:
        question = (f"Parent {parent['handle']} closed without merging. Rebase this work onto "
                    f"{self.project.base}, or abandon the packet?")
        with self.store.transaction():
            # Dispatch or the shaper may have revised an unstarted dependency during lookup.
            if not self.store.query_one("SELECT 1 FROM packets WHERE id=? AND state=? AND builds_on=?",
                                        (p["id"], p["state"], parent["id"])):
                return
            pending(self.store, p, self.actor, None, question, attention=True)
            self.store.append("run_blocked", actor=self.actor, subject=p["id"],
                              payload={"stop_reason": "parent_closed", "question": question})

    def stacked(self, p: dict) -> bool:
        return bool(p["builds_on"] and p["base_commit"] and p["base_branch"] != self.project.base)

    def is_ancestor(self, commit: str, tip: str) -> bool:
        try:
            self.git(self.project.repo, "merge-base", "--is-ancestor", commit, tip)
        except CommandError as exc:
            if exc.returncode == 1:
                return False
            raise  # An unknown object or failed lookup says nothing about ancestry.
        return True

    def landing(self, pr: dict) -> tuple[str, str]:
        """Return the PR merge commit and the fetched project tip containing it.

        GitHub keeps the original baseRefName on upper PRs in a merged stack.
        """
        if pr["state"] != "MERGED":
            raise InvalidTarget(f"PR #{pr['number']} has not merged")
        merge = (pr.get("mergeCommit") or {}).get("oid")
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", merge or ""):
            raise MergePending(f"Waiting for GitHub to report the merge commit for PR #{pr['number']} · retry later")
        label = f"PR #{pr['number']} merge commit {merge[:12]}"
        try:
            tip = self.fetch(self.project.base)
            landed = self.is_ancestor(merge, tip)
        except CommandError as exc:
            raise MergePending(f"Could not verify {label} on origin/{self.project.base} · retry later") from exc
        if not landed:
            raise InvalidTarget(f"{label} is not on the fetched project base origin/{self.project.base} · "
                                "check where the PR landed before retrying")
        return merge, tip

    def fetch(self, branch: str) -> str:
        try:
            return replace(self.project, base=branch).fetch_base(self.cmd)
        except (CommandError, OSError) as exc:
            raise RetryLater(f"Could not fetch origin/{branch}") from exc

    def target(self, p: dict) -> Target | None:
        if not self.stacked(p):
            return Target(self.project.base, self.fetch(self.project.base))
        parent = Core(self.store)._packet(p["builds_on"])
        parent_pr = self.view(parent)
        if parent["branch"] != p["base_branch"] or parent_pr.get("isCrossRepository") is not False:
            raise CommandError("Parent PR branch or repository changed · check the recorded parent before retrying")
        if parent_pr["state"] == "MERGED":
            merge, revision = self.landing(parent_pr)
            return Target(self.project.base, revision, parent_pr, merge)
        if parent_pr["state"] == "CLOSED":
            if p["stop_reason"] == "restack_onto_base":
                return Target(self.project.base, self.fetch(self.project.base))
            self.parent_closed(p, parent)
            return None
        if parent_pr["state"] == "OPEN":
            # A fetch verifies the host/ref before we use the object in a rebase.
            if parent_pr.get("headRefOid") == p["base_commit"]:
                return Target(parent["branch"], p["base_commit"], parent_pr)
            revision = self.fetch(parent["branch"])
            if parent_pr.get("headRefOid") and revision != parent_pr["headRefOid"]:
                raise RetryLater("Parent head changed during fetch")
            return Target(parent["branch"], revision, parent_pr)
        raise CommandError("Unexpected parent PR state")

    def _sync(self, p: dict, expected_head: str | None, observe_only: bool) -> str | None:
        job = p["restack_job"]
        if job and job.get("kind") == "check_fix" and job["stage"] == "queued":
            # Let an upstream change replace this job. An unchanged parent
            # leaves the queue position and client message ID intact.
            job = None
        if observe_only:
            # Before a middle PR can be rewritten, capture any verified work
            # above it. Leave active jobs and all branch changes to normal sync.
            if p["joined"] or not self.stacked(p) or not p["pr_head"] or (job and job["stage"] != "requested"):
                return None
        if job and job.get("kind") in ("feedback", "check_fix"):
            if p["joined"]:
                if job["kind"] == "check_fix":
                    return check_fix.cancel(self, p, "Justin joined the thread")
                return pr_feedback.finish(self, p, job, reason="Justin joined the thread during PR feedback")
            if job["stage"] == "verify":
                return pr_feedback.verify(self, p, job)
            return p["restack_note"]
        if p["execution"] != "handoff":
            return None
        if not job and p["feedback_question"]:
            return None  # An unresolved PR reply is already waiting for Justin.
        if job and job["stage"] in ("conflict", "agent"):
            return p["restack_note"]
        if job and job["stage"] == "manual":
            if job.get("reason") or p["joined"]:
                return p["restack_note"]
            if self.uncertain_delivery(p, job):
                return self.stop(p, {**job, "check_idle": True},
                                 "sm could not confirm the outcome of the earlier turn. Check the Codex thread")
            if not job.get("agent_push") or job.get("method") != "mechanical" or not job.get("run_id"):
                return self.stop(p, job, p["restack_note"] or "Could not resume the original agent")
        if (not job and not self.stacked(p)) or (job and job["stage"] == "manual"):
            if p["joined"] or not p["restack_attention"]:
                return None
            # Recover older stops before planning or during preflight.
            self.request(p)
            p.update(Core(self.store)._packet(p["id"]))
            job = p["restack_job"]
        if job and job.get("pr_url", p["pr_url"]) != p["pr_url"]:
            raise CommandError("The packet's recorded PR changed")
        if job and job.get("branch", p["branch"]) != p["branch"]:
            raise CommandError("The packet's recorded PR branch changed")
        if job and job.get("thread_id", p["thread_id"]) != p["thread_id"]:
            raise CommandError("The packet's original Codex thread changed")
        if p["joined"] and (job or expected_head):
            raise CommandError("You joined this packet")
        if job and job.get("check_idle"):
            self.check_worktree(p)
            self.check_idle(p)

        planning = not observe_only and (not job or job["stage"] in ("requested", "planned"))
        pr = self.view(p, ",statusCheckRollup,autoMergeRequest" if planning else "")
        if job and job["stage"] == "verify":
            return self.verify_push(p, job, pr)
        if pr["state"] != "OPEN":
            if job:
                raise CommandError("This packet has no open PR")
            return None
        if (expected_head and pr["headRefOid"] != expected_head
                and not (job and job["stage"] == "ready" and job.get("result") == pr["headRefOid"])):
            raise CommandError("PR head changed after approval. Review the new head and approve again.")
        if pr.get("isCrossRepository") is not False:
            raise CommandError("The recorded PR is not in the project repository · check the PR and its origin")
        try:
            return self.rebase(p, pr, job, observe_only)
        except CheckoutProblem as exc:
            if job and job.get("method") == "agent":
                raise  # A legacy agent result awaiting publication gets no second turn.
            return self.queue_recovery(p, str(exc))

    def rebase(self, p: dict, pr: dict, job: dict | None, observe_only: bool) -> str | None:
        if observe_only:
            target = self.target(p)
            if target and self.needs_recognition(p, pr["headRefOid"], target):
                self.recognize_rebase(p, pr, target)
            return None

        if job and job["stage"] == "ready":
            target = self.target(p)
            if not target:
                return p["restack_note"]
            self.branch_destination(p, pr, target.branch)
            # A different landing may have advanced main during publication.
            # Finish the pinned replay if its target is still on main.
            if target.branch != job["base_branch"] or (target.commit != job["base_commit"] and (
                    target.branch != self.project.base or not self.is_ancestor(job["base_commit"], target.commit))):
                raise CheckoutProblem("The base advanced after the local rebase")
        else:
            requested = job is not None
            previous = p["pr_head"]
            job = self.plan(p, pr, job)
            if not job:
                return p["restack_note"] if p["restack_attention"] or requested or p["pr_head"] != previous else None
        if pr["baseRefName"] not in (job.get("prior_target", p["base_branch"]), job["base_branch"]):
            raise CommandError("PR target moved during the rebase")
        if job["stage"] == "planned":
            if pr.get("autoMergeRequest") and pr["baseRefName"] != job["base_branch"]:
                raise CommandError("Disable GitHub auto-merge before restacking this PR.")
            job = self.mechanical(p, job, pr)
        return self.publish(p, job, pr)

    def project_origin(self, p: dict) -> str:
        """Validate both ends of origin before using an agent-named branch. Pin only its fingerprint."""
        push = origin_push_url(Path(p["worktree"]), self.cmd)
        fetch = self.git(self.project.repo, "remote", "get-url", "origin")
        for url in dict.fromkeys((fetch, push)):
            # gh authenticates itself. Keep any embedded Git credentials out of its argv and errors.
            lookup = re.sub(r"^(\w+://)[^/]+@", r"\1", url)
            try:
                repo = self.cmd(["gh", "repo", "view", "--json", "url", "--jq", ".url", "--", lookup],
                                cwd=self.project.repo).strip()
            except (CommandError, OSError):
                raise RetryLater("Could not verify the project origin against the PR repository") from None
            if repo.casefold() != p["pr_url"].rsplit("/", 2)[0].casefold():
                raise CommandError("The project origin differs from the PR repository")
        return push_destination(push)

    def branch_destination(self, p: dict, pr: dict, branch: str) -> str:
        """Check the target and branch ownership before accepting a head or planning a push."""
        if p["joined"]:
            raise CommandError("Restack manually because you joined this packet")
        stacked = self.stacked(p)
        if stacked and pr["baseRefName"] not in (p["base_branch"], branch):
            raise CommandError(f"PR target differs from the recorded stack · check the PR base and retarget to {branch}")
        if (stacked and p["merge_policy"] == "review" and not p["owned_branch"]
                and Core(self.store)._packet(p["builds_on"])["execution"] == "handoff"):
            raise CommandError("This PR needs a manual restack. Its branch was not created by sm")
        if not p["branch"] or p["branch"] in (self.project.base, branch):
            raise CommandError("PR head branch must differ from the base branch · check the PR branches")
        self.check_worktree(p)
        return p["owned_remote"] if p["owned_branch"] else self.project_origin(p)

    def contains_replaced_commits(self, old: str, new: str, head: str) -> bool:
        """Given new is an ancestor of head, did head keep any commits unique to old?"""
        # old minus head is a subset of old minus new. A smaller count means
        # at least one replaced commit survived, even if the old tip did not.
        def missing(tip: str) -> str:
            return self.git(self.project.repo, "rev-list", "--count", old, "--not", tip)

        return old != new and missing(new) != missing(head)

    def _verify_inheritance(self, old: str, tip: str, head: str, landing: tuple[str, str] | None) -> None:
        action = f"rebase only the child's commits onto parent {tip[:12]}, push with a lease and retry"
        try:
            inherited = self.is_ancestor(tip, head)
            replaced = inherited and self.contains_replaced_commits(old, tip, head)
        except CommandError as exc:
            raise CheckoutProblem(f"Could not verify the current parent head {tip[:12]} or its history") from exc
        if not inherited:
            raise CheckoutProblem(f"Child is missing the current parent head {tip[:12]} · {action}")
        if replaced:
            raise CheckoutProblem(f"Child still contains replaced parent commits · {action}")
        if landing and self.is_ancestor(landing[0], head) and not self.is_ancestor(tip, landing[1]):
            raise CheckoutProblem(f"Child contains both the parent branch and its squash merge · {action}")

    def remote_heads(self, p: dict, *refs: str) -> dict[str, str]:
        try:
            output = self.git(Path(p["worktree"]), "ls-remote", "--refs", "origin", *refs)
        except (CommandError, OSError) as exc:
            raise RetryLater("Could not read the branch heads on origin") from exc
        return {ref: oid for oid, ref in (line.split() for line in output.splitlines())}

    def confirm_lease(self, p: dict, job: dict) -> None:
        ref = "refs/heads/" + p["branch"]
        remote = self.remote_heads(p, ref).get(ref)
        if not remote:
            raise CommandError("The recorded PR branch is missing on origin")
        if remote != job["lease"]:
            raise RetryLater("GitHub and origin disagree on the PR head")

    def agent_push_path(self, p: dict, job: dict, result: agents.RunResult) -> list[str]:
        """Freeze positive push evidence under the original turn's checkout locks.

        A local HEAD matching GitHub could just be a fetch and reset. Require
        Git's origin tracking log to connect the turn's result to its lease
        through local pushes only. Missing or ambiguous history fails closed.
        """
        head = job.get("result")
        if (not head or head == job["lease"] or not result.turn_id or result.run_id != job["run_id"]
                or job.get("turn_id", result.turn_id) != result.turn_id or not job.get("agent_push")):
            return []
        try:
            history = self.git(Path(p["worktree"]), "reflog", "show", "-n", "32", "--format=%H %gs",
                               "refs/remotes/origin/" + job["branch"]).splitlines()
        except (CommandError, OSError, subprocess.TimeoutExpired):
            return []
        if not history or history[0].partition(" ")[0] != head:
            return []
        # Justin can approve between two pushes of the same turn.
        path = []
        for line in history:
            commit, _, action = line.partition(" ")
            path.append(commit)
            if commit == job["lease"]:
                return path[::-1]
            if action != "update by push":
                return []
        return []

    def _confirm_heads(self, p: dict, pr: dict, parent: dict, parent_pr: dict) -> None:
        """Recheck the two PR snapshots and live refs after the ancestry checks."""
        refs = {}
        for packet, before in ((parent, parent_pr), (p, pr)):
            after = self.view(packet)
            if any(after.get(k) != before.get(k) for k in PR_FIELDS.split(",")):
                raise CheckoutProblem(f"PR #{before['number']} changed during verification")
            if before["state"] == "OPEN":  # A merged parent may have lost its branch.
                refs["refs/heads/" + packet["branch"]] = before["headRefOid"]
        if self.worktree_head(p) != pr["headRefOid"]:
            raise CheckoutProblem("Packet worktree HEAD moved during verification")
        actual = self.remote_heads(p, *refs)
        for ref, oid in refs.items():
            if actual.get(ref) != oid:
                raise CheckoutProblem(f"{ref} moved during verification")

    def needs_recognition(self, p: dict, head: str, target: Target) -> bool:
        if p["pr_head"] and p["pr_head"] != head:
            return True
        if not target.parent_pr:
            return False
        # The first observed child head can already be based on a different
        # parent. Check for a fast-forwarded parent as well as a rewrite.
        old, tip = p["base_commit"], target.parent_pr.get("headRefOid")
        try:
            return not self.is_ancestor(old, head) or bool(tip and tip != old and self.is_ancestor(tip, head))
        except CommandError as exc:
            raise CheckoutProblem("Could not confirm the inherited parent in the child history") from exc

    def recognize_rebase(self, p: dict, pr: dict, target: Target | None = None) -> None:
        """Record the verified inherited boundary, even at first PR discovery."""
        if not self.stacked(p):
            raise CheckoutProblem("PR head moved since sm last observed it")
        if not pr.get("headRefOid"):
            raise CommandError("Missing PR head · check the PR on GitHub and retry")
        parent = Core(self.store)._packet(p["builds_on"])
        target = target or self.target(p)
        if not target or not target.parent_pr:
            raise CommandError("Parent PR closed without merging · review the stack before restacking manually")
        parent_pr = target.parent_pr
        tip = parent_pr.get("headRefOid")
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tip or ""):
            raise CommandError("Missing parent PR head · check the parent on GitHub and retry")
        self.branch_destination(p, pr, target.branch)
        head = pr["headRefOid"]
        if self.worktree_head(p) != head:
            raise CheckoutProblem("Packet worktree HEAD differs from the GitHub PR head · review the push and "
                                  "reconcile the packet branch with GitHub before retrying")
        landing = (target.merge, target.commit) if target.merge else None
        self._verify_inheritance(p["base_commit"], tip, head, landing)
        self._confirm_heads(p, pr, parent, parent_pr)

        note = f"Verified existing head {head[:12]} on {parent['branch']} at {tip[:12]}"
        # No push connects the old PR head to this one. An outside rebase
        # cannot transfer landing approval to a different head.
        self.store.append("pr_restacked", actor=self.actor, subject=p["id"], payload={
            "method": "external", "stacked": True, "pr_url": p["pr_url"], "branch": p["branch"],
            "lease": head, "result": head, "old_base": p["base_commit"], "base_branch": parent["branch"],
            "base_commit": tip, "note": note})
        p.update(Core(self.store)._packet(p["id"]))

    def plan(self, p: dict, pr: dict, request: dict | None) -> dict | None:
        """Pin the target, replay boundary and lease before the first worktree mutation."""
        stacked = self.stacked(p)
        observed = (request or {}).get("lease") or p["pr_head"]
        head = pr.get("headRefOid")
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head or ""):
            raise CommandError("Missing PR head · check the PR on GitHub and retry")
        target = self.target(p)
        if not target:
            return None
        if (observed and observed != head) or self.needs_recognition(p, head, target):
            self.recognize_rebase(p, pr, target)
            if not target.merge:
                return None
        branch, revision = target.branch, target.commit
        recorded = (branch, revision) == (p["base_branch"], p["base_commit"])
        if not request and recorded:
            if p["restack_attention"]:
                pending(self.store, p, self.actor, None, "")
            return None
        job = self.rebase_inputs(p, pr, target)
        try:
            common = self.git(self.project.repo, "merge-base", revision, head)
        except CommandError as exc:
            raise CheckoutProblem("Could not find a common commit between the PR and its target") from exc
        current = common == revision and pr["baseRefName"] == branch and (not stacked or recorded)
        if (not observed or not current) and self.worktree_head(p) != head:
            raise CheckoutProblem("Worktree HEAD differs from the observed PR head")
        if current:
            pending(self.store, p, self.actor, None, f"PR is already up to date with {branch}")
            return None
        job.update(stage="planned", old_base=p["base_commit"] if stacked else common, method="mechanical")
        pending(self.store, p, self.actor, job, f"Restacking onto {branch}")
        return job

    def rebase_inputs(self, p: dict, pr: dict, target: Target) -> dict:
        """Shared safety checks. The agent may repair local state but never PR identity or ownership."""
        if pr["state"] != "OPEN" or pr.get("isCrossRepository") is not False:
            raise CommandError("Rebasing requires an open PR in the project repository")
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", pr.get("headRefOid") or ""):
            raise CommandError("Missing PR head · check the PR on GitHub and retry")
        destination = self.branch_destination(p, pr, target.branch)
        return {"pr_url": p["pr_url"], "branch": p["branch"], "lease": pr["headRefOid"],
                **({"checked_head": pr["headRefOid"]} if pr.get("statusCheckRollup") else {}),
                "thread_id": p["thread_id"], "destination": destination, "prior_target": pr["baseRefName"],
                "base_branch": target.branch, "base_commit": target.commit, "stacked": self.stacked(p),
                "parent_head": (target.parent_pr or {}).get("headRefOid"), "agent_push": True}

    def queue_recovery(self, p: dict, problem: str) -> str:
        """Inspect again after a local failure or lost lease. Never reuse the local result as the PR head."""
        prior = p["restack_job"] or {}
        pr = self.view(p, ",statusCheckRollup")
        target = self.target(p)
        if not target:
            return p["restack_note"]
        job = self.rebase_inputs(p, pr, target)
        if p["landing"] and p["landing"]["stage"] != "needs_you" and p["landing"]["head"] != job["lease"]:
            raise CommandError("PR head changed after approval. Review the new head and approve again.")
        if p["harness"] != "codex" or not p["thread_id"]:
            raise CommandError(f"{problem} · no resumable Codex thread")
        self.confirm_lease(p, job)
        job.update(stage="conflict", method="mechanical", problem=problem, run_id=new_id("run"),
                   old_base=p["base_commit"] if job["stacked"] else prior.get("old_base"))
        note = conflicts.queued_note(self.store.query, p["id"], target.branch, problem)
        return pending(self.store, p, self.actor, job, note)

    def mechanical(self, p: dict, job: dict, pr: dict) -> dict:
        head = self.worktree_head(p)
        wt = Path(p["worktree"])
        if head != job["lease"] or pr["headRefOid"] != head:
            raise CheckoutProblem("Packet HEAD differs from the recorded lease")
        if not self.is_ancestor(job["old_base"], head):
            raise CheckoutProblem(f"The replay boundary {job['old_base'][:12]} is missing from the PR history")
        try:
            self.git(wt, "-c", "rebase.updateRefs=false", "rebase", "--no-autostash", "--no-autosquash",
                     "--onto", job["base_commit"], job["old_base"])
        except CommandError as exc:
            if not self.git(wt, "ls-files", "--unmerged"):
                raise CheckoutProblem("Git could not replay the PR commits") from exc
            try:
                self.git(wt, "rebase", "--abort")
            except CommandError as abort:
                raise CheckoutProblem("Git could not abort the conflicting rebase") from abort
            raise CheckoutProblem("Git conflict") from exc
        head = self.worktree_head(p)
        job = {**job, "stage": "ready", "result": head}
        pending(self.store, p, self.actor, job, f"Publishing restack onto {job['base_branch']}")
        return job

    def prepare_target(self, p: dict, job: dict, head: str) -> None:
        """Make the leased push a synchronize event on the final PR base.

        The ready result or unsent agent turn is already durable. After a
        lost edit response, read the live base before doing anything else.
        """
        base = job["base_branch"]
        prior = job.get("prior_target", p["base_branch"])
        if base != self.project.base or (prior == base and not self.stacked(p)):
            return

        def current_base() -> str:
            pr = self.view(p, ",autoMergeRequest")
            if (pr["state"] != "OPEN" or pr.get("isCrossRepository") is not False
                    or pr["headRefOid"] != head or pr["baseRefName"] not in (prior, base)):
                raise CommandError("PR changed while retargeting the rebased branch. Review the PR before retrying.")
            if pr.get("autoMergeRequest"):
                raise CommandError("Disable GitHub auto-merge before restacking this PR.")
            return pr["baseRefName"]

        if current_base() == base:
            return
        try:
            self.gh(p["pr_url"], "edit", "--base", base)
        except (CommandError, OSError) as exc:
            raise RetryLater(f"Could not retarget the PR to {base}") from exc
        if current_base() != base:
            raise RetryLater(f"Waiting for GitHub to confirm the PR targets {base}")

    def publish(self, p: dict, job: dict, pr: dict) -> str:
        head = self.worktree_head(p)
        wt = Path(p["worktree"])
        if head != job["result"]:
            raise CheckoutProblem("Worktree moved after the rebase")
        self.verify_history(job, head)
        ref = "refs/heads/" + p["branch"]
        # A previous push may have succeeded even if its acknowledgement was lost.
        remote = self.remote_heads(p, ref).get(ref)
        if pr["headRefOid"] not in (job["lease"], head) or remote not in (job["lease"], head):
            raise CheckoutProblem("PR branch moved since the recorded lease")
        if remote != head:
            self.prepare_target(p, job, job["lease"])
            try:
                self.git(wt, "push", "--no-follow-tags", "--recurse-submodules=no",
                         f"--force-with-lease={ref}:{job['lease']}", "origin", f"{head}:{ref}")
            except (CommandError, OSError) as exc:
                remote = self.remote_heads(p, ref).get(ref)
                if remote == job["lease"]:
                    # A transport error may leave both refs untouched. Retry
                    # the identical leased push once before asking for help.
                    if not job.get("push_retried"):
                        return pending(self.store, p, self.actor, {**job, "push_retried": True},
                                       "Could not confirm the push · will retry with the same lease")
                    raise CheckoutProblem("Git could not publish the rebased branch with its lease") from exc
            else:
                remote = self.remote_heads(p, ref).get(ref)
            if remote != head:
                raise CheckoutProblem("Could not verify the leased push on origin")
        pr = self.view(p)
        if (pr["state"] != "OPEN" or pr.get("isCrossRepository") is not False
                or pr["baseRefName"] not in (job.get("prior_target", p["base_branch"]), job["base_branch"])):
            raise CommandError("PR state, repository or target changed during the push")
        if pr["headRefOid"] == job["lease"] != head:
            raise RetryLater("Waiting for GitHub to report the pushed commit")
        if pr["headRefOid"] != head:
            raise CheckoutProblem("PR head changed after the leased push")
        return self.record_result(p, job, pr, head)

    def verify_push(self, p: dict, job: dict, pr: dict) -> str:
        if job.get("question"):
            raise CommandError("The agent needs your decision")
        if pr["state"] not in ("OPEN", "MERGED") or pr.get("isCrossRepository") is not False:
            raise CommandError("The PR was closed or its repository changed")
        if pr["baseRefName"] not in (job["prior_target"], job["base_branch"]):
            if not self.stacked(p) or pr["baseRefName"] != self.project.base:
                raise CommandError("PR target moved during the agent turn")
            # GitHub can retarget while the agent is working on the open
            # parent. Verify that push first, then harvest the landed parent.
            parent = Core(self.store)._packet(p["builds_on"])
            self.landing(self.view(parent))
        head = pr.get("headRefOid")
        if head == job["lease"] and job.get("result") and job["result"] != head and pr["state"] == "OPEN":
            ref = "refs/heads/" + p["branch"]
            if self.remote_heads(p, ref).get(ref) == job["result"]:
                raise RetryLater("Waiting for GitHub to report the agent's pushed commit")
        if not head or head == job["lease"]:
            raise CommandError("The agent did not push a new PR head")
        if job.get("result") and head != job["result"]:
            raise CommandError("PR head differs from the agent's rebased commit")
        if not job.get("result") and pr["state"] == "OPEN":
            raise CommandError("Missing rebased branch in the packet worktree")
        if pr["state"] == "OPEN":
            if self.worktree_head(p, allow_edits=True) != head:
                raise CommandError("Packet HEAD differs from the agent's push")
            ref = "refs/heads/" + p["branch"]
            if self.remote_heads(p, ref).get(ref) != head:
                raise CommandError("Could not verify the agent's PR head on origin")
        self.verify_history(job, head)
        # A turn recovered without push evidence can still finish the
        # restack, but cannot carry an approval to a different commit.
        return self.record_result(p, {**job, "push_path": job.get("push_path", [])}, pr, head)

    def verify_history(self, job: dict, head: str) -> None:
        if not self.is_ancestor(job["base_commit"], head):
            raise CheckoutProblem(f"The result does not contain the target {job['base_commit'][:12]}")
        if job.get("stacked", True):
            # A stale recorded boundary and a squashed parent's final head
            # can each have their own commits that must not survive.
            for old in {job["old_base"], job.get("parent_head")}:
                if old and self.contains_replaced_commits(old, job["base_commit"], head):
                    raise CheckoutProblem("The result still contains the old parent's commits")

    def record_result(self, p: dict, job: dict, pr: dict, head: str) -> str:
        if job["base_branch"] == self.project.base and pr["baseRefName"] != job["base_branch"]:
            # A saved publication or delivered turn can predate base-first pushes.
            if pr["state"] != "OPEN":
                raise CommandError(f"PR closed against {pr['baseRefName']}")
            self.prepare_target(p, job, head)
        note = f"Rebased onto {job['base_branch']} at {job['base_commit'][:12]} ({job['method']})"
        comment = (f"Rebased `{job['lease'][:12]}` onto `{job['base_branch']}` at `{job['base_commit'][:12]}` "
                   f"({job['method']}). New head: `{head[:12]}`.")
        self.store.append("pr_restacked", actor=self.actor, subject=p["id"],
                          payload={**job, "result": head, "pr_url": p["pr_url"], "comment": comment, "note": note})
        return note

    def post_comments(self, pid: str | None = None) -> list[str]:
        """Retry delivery even if the child has since merged."""
        where, args = (" AND packet_id=?", (pid,)) if pid else ("", ())
        errors = []
        for row in self.store.query(f"""SELECT * FROM restack_comments
            WHERE packet_id NOT IN (SELECT id FROM packets WHERE state='shelved'){where} ORDER BY seq""", args):
            url = row["pr_url"]
            try:
                pr = json.loads(self.gh(url, "view", "--json", "url,comments"))
                if pr["url"] != url:
                    raise CommandError("Recorded PR URL differs from the project's PR")
                if not any(c["body"] == row["body"] for c in pr["comments"]):
                    self.gh(url, "comment", "--body", row["body"])
                self.store.append("pr_restack_commented", actor=self.actor, subject=row["packet_id"],
                                  payload={"restack_seq": row["seq"]})
            except (CommandError, OSError, json.JSONDecodeError) as exc:
                errors.append(f"Restack comment pending on {row['pr_url']}: {exc}")
        return errors

    def git(self, wt: Path, *args: str) -> str:
        return self.cmd(["git", *args], cwd=wt).strip()

    def check_worktree(self, p: dict) -> Path:
        if not p["worktree"] or not Path(p["worktree"]).is_dir():
            raise CommandError("Missing packet worktree · restore the packet checkout before retrying")
        wt = Path(p["worktree"])
        common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        if (self.git(wt, *common) != self.git(self.project.repo, *common) or wt.resolve() == self.project.repo.resolve()
                or Path(self.git(wt, "rev-parse", "--show-toplevel")).resolve() != wt.resolve()):
            raise CommandError("Packet checkout is not a separate project worktree · restore it before retrying")
        if p["owned_branch"] and (p["owned_branch"] != p["branch"] or not p["owned_remote"]):
            raise CommandError("The PR head or push destination differs from its managed stack record · "
                               "check the PR branch and origin before retrying")
        job = p["restack_job"] or {}
        destination = p["owned_remote"] or job.get("destination")
        if destination and push_destination(origin_push_url(wt, self.cmd)) != destination:
            raise CommandError("The origin push destination changed · check and restore origin before retrying")
        return wt

    def worktree_head(self, p: dict, *, allow_edits: bool = False, allow_detached: bool = False) -> str:
        wt = self.check_worktree(p)
        git_dir = Path(self.git(wt, "rev-parse", "--absolute-git-dir"))
        if any((git_dir / name).exists() for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD",
                                                       "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer", "BISECT_START")):
            raise CheckoutProblem("Packet worktree has a Git operation in progress · finish or abort it and retry")
        branch = self.git(wt, "branch", "--show-current")
        if branch != p["branch"] and not (allow_detached and not branch):
            raise CheckoutProblem(f"Packet worktree is on a different branch · switch back to {p['branch']} and retry")
        # A local status.showUntrackedFiles setting must not hide unfinished work.
        if not allow_edits and self.git(wt, "status", "--porcelain", "--untracked-files=normal"):
            raise CheckoutProblem("Packet worktree is dirty · commit or stash the changes and retry")
        return self.git(wt, "rev-parse", "HEAD")

    def turn_prompt(self, p: dict, job: dict) -> str:
        if job.get("kind") == "check_fix":
            return check_fix.prompt(job, auto=p["merge_policy"] == "auto")
        if job.get("kind") == "feedback":
            return pr_feedback.prompt(self.store, job, auto=p["merge_policy"] == "auto")
        boundary = f"The recorded boundary {job['old_base']} may be stale." if job.get("old_base") else ""
        prompt = f"""sm could not finish rebasing your PR {p['pr_url']}. {job.get('problem', 'Git conflict').split(' · ')[0]}.
The live PR branch {p['branch']} is at {job['lease']}. Rebase its work onto
{job['base_branch']} at {job['base_commit']}. {boundary}
Inspect the actual history and choose a safe replay.
Preserve the PR's intent and every contributor's changes, including commits pushed by others.
Inspect local edits, untracked files, unpushed commits and unfinished Git operations first.
Preserve uncommitted work and restore it afterwards. Never discard it or include unrelated edits.
Use only the packet worktree and PR branch. Disable rebase.updateRefs. Do not change origin.
If you need a decision or cannot safely finish, stop and explain the blocker and next step in your reply.
"""
        if job.get("stacked", True):
            prompt += ("Replay only the child's work. Exclude replaced and squashed parent commits. "
                       f"The parent's observed head is {job.get('parent_head') or 'unavailable'}.\n")
        if not job.get("agent_push"):
            return prompt + "Finish the rebase locally. Leave pushing, PR edits and merging to the caller."
        ref = "refs/heads/" + p["branch"]
        lease = shlex.quote(f"--force-with-lease={ref}:{job['lease']}")
        prompt += (f"{agents.UNATTENDED_GITHUB_INSTRUCTION}\n"
                   f"Fetch {shlex.quote(ref)} from origin and verify the live PR head before replaying. "
                   f"sm has prepared the PR base. Verify it targets {job['base_branch']} immediately before pushing. "
                   "Do not edit the PR base. Stop if the head, target, PR or repository changed or auto-merge "
                   "is enabled. Verify your result. Push only with "
                   f"git push --no-follow-tags --recurse-submodules=no {lease} origin {shlex.quote('HEAD:' + ref)}. "
                   "Stop if the lease fails. Never use plain force or change the lease. ")
        prompt += ("Merge it using the repository's merge method once checks pass."
                   if p["merge_policy"] == "auto" else "Leave the PR open for human review and merge.")
        return prompt

    def check_recovery(self, p: dict, job: dict) -> None:
        """Never send a prompt with an obsolete target or lease, even after a pre-send restart."""
        pr = self.view(p)
        target = self.target(p)
        if not target:
            raise Replanned(p["restack_note"])
        live = self.rebase_inputs(p, pr, target)
        if any(job.get(k, live[k]) != live[k] for k in IDENTITY):
            raise CommandError("PR, branch, thread or push destination changed before the turn")
        if any(job.get(k, live[k]) != live[k] for k in ("lease", "base_branch", "base_commit", "parent_head")):
            # No turn was sent. Leave the lease intact until harvest inspects
            # the new history and either recognizes, rebases or queues it.
            renewed = {k: job[k] for k in ("lease", *IDENTITY) if k in job}
            raise Replanned(pending(self.store, p, self.actor, {**renewed, "stage": "requested"},
                                    "Head or base moved · waiting for a fresh rebase"))
        if pr["baseRefName"] not in (job.get("prior_target", p["base_branch"]), job["base_branch"]):
            raise CommandError("PR target changed before the agent turn")
        self.confirm_lease(p, job)

    def _resume_pr_turn(self, cfg: Config, p: dict, plan: agents.RunPlan, pass_fds: tuple[int, ...]) -> agents.RunResult | None:
        """Restore and deliver one turn, or recover it by its persisted receipt."""
        pid, wt, job = p["id"], plan.cwd, p["restack_job"]
        structured = job.get("kind") in ("feedback", "check_fix")
        with ExitStack() as joining:
            joining.enter_context(implementer.join_lock(self.home, pid, worktree=False))
            if Core(self.store)._packet(pid)["joined"]:
                return None
            codex_app.set_thread_archived(plan.argv, wt, p["thread_id"], archived=False)
            if not structured:
                joining.close()
            if not job.get("previous_turn"):
                turn = codex_app.latest_completed_turn(plan.argv, wt, p["thread_id"])
                job = {**job, "previous_turn": turn}
                if not structured:
                    job["sending"] = False
                pending(self.store, p, self.actor, job, p["restack_note"])

            if structured:
                plan.defer_answer = "Justin is away. Stop and return needs_decision with your question in the reply."
                plan.reply = pr_feedback.reply_turn(self, p, job, release=joining.close, cfg=cfg)
            else:
                def before_send() -> None:
                    # Receipt lookup runs first. An ambiguous turn/start must
                    # never send another copy even if history is incomplete.
                    if job.get("sending", True):
                        raise CommandError("Could not confirm delivery of the rebase request. Check the Codex thread")
                    self.check_recovery(p, job)
                    if job.get("agent_push"):
                        self.prepare_target(p, job, job["lease"])
                    with self.store.transaction():
                        if upgrade_pending.is_pending(self.home):
                            raise _UpgradePending
                        pending(self.store, p, self.actor, {**job, "sending": True}, p["restack_note"])

                plan.reply = codex_app.ReplyTurn(p["thread_id"], job["previous_turn"], job["run_id"],
                                                before_send=before_send)
            return agents.execute_app_thread(
                plan, git_dirs=self.project.git_writable_roots(wt, self.cmd),
                inbox=cfg if structured else None,
                network_access=bool(job.get("agent_push")),
                settings=implementer.resume_settings(cfg, self.store, self.home, p, plan),
                pass_fds=pass_fds)

    def resolve(self, cfg: Config, pid: str) -> str:
        """Resume the original thread once, including after a dispatcher disconnect."""
        with implementer.thread_lock(self.home, pid) as thread, agents.locked(self.home, f"implementer-{pid}") as worker:
            p = Core(self.store)._packet(pid)
            job = p["restack_job"]
            if p["joined"] or p["state"] not in OPEN_PR_STATES or not job or job["stage"] != "agent":
                return f"{p['handle']}: PR turn deferred"
            structured = job.get("kind") in ("feedback", "check_fix")
            if not structured:
                if not p["thread_id"] or p["thread_id"] != job.get("thread_id", p["thread_id"]):
                    return self.stop(p, job, "The original Codex thread is unavailable")
                if not p["worktree"] or not Path(p["worktree"]).is_dir():
                    return self.stop(p, job, "Missing packet worktree · restore the checkout before retrying")
            wt = Path(p["worktree"])
            prompt = self.turn_prompt(p, job)
            plan = agents.plan_implementer(cfg, self.home, p, wt, {"reply": prompt, "run_id": job["run_id"]})
            plan.context_version = job.get("context_version")
            plan.base_commit = job.get("base_commit") or p["start_commit"]
            try:
                if not structured and not job.get("previous_turn"):
                    self.check_recovery(p, job)
                result = self._resume_pr_turn(cfg, p, plan, (worker.f.fileno(), thread.f.fileno()))
                if result is None:
                    return f"{p['handle']}: PR turn deferred"
                job = p["restack_job"]
                if result.exit_code and not (structured and result.turn_id):
                    agents.record(self.store, plan, result)
                    raise CommandError(result.text or f"Agent exited with {result.exit_code}")
                if structured:
                    verify = pr_feedback.verification_job(self, p, job, result)
                    if p["merge_policy"] == "review" and verify.get("outcome") == "fixed":
                        verify["push_path"] = self.agent_push_path(p, verify, result)
                    with self.store.transaction():
                        agents.record(self.store, plan, result)
                        name = "Check fix" if job["kind"] == "check_fix" else "PR feedback"
                        return pending(self.store, p, self.actor, verify, f"{name} · verifying the reply")
                if job.get("agent_push"):
                    # An auto merge can delete the branch before the turn ends. GitHub retains the PR head.
                    ref = "refs/heads/" + p["branch"]
                    head = self.git(wt, "for-each-ref", "--format=%(objectname)", ref)
                    verify = {**job, "stage": "verify", "method": "agent", "result": head or None,
                              "reply": (" | ".join(result.asked) or result.text.strip())[:500]}
                    if p["merge_policy"] == "review":
                        verify["push_path"] = self.agent_push_path(p, verify, result)
                        if result.asked:
                            verify["question"] = True
                    note = f"Agent finished · waiting to verify the push onto {job['base_branch']}"
                    with self.store.transaction():
                        agents.record(self.store, plan, result)
                        return pending(self.store, p, self.actor, verify, note)
                agents.record(self.store, plan, result)
                head = self.worktree_head(p)
                self.verify_history(job, head)
                return pending(self.store, p, self.actor, {**job, "stage": "ready", "method": "agent", "result": head},
                               f"Agent restacked onto {job['base_branch']} · waiting to publish")
            except codex_app.AppServerDisconnected as exc:
                # Retry this receipt, never send a second resolution turn.
                return f"PR turn will reconnect to the agent: {exc}"
            except Replanned as exc:
                return str(exc)
            except (RetryLater, subprocess.TimeoutExpired) as exc:
                # Keep the lease and client message ID. Recovery checks for
                # the receipt before it does any more work on this turn.
                return pending(self.store, p, self.actor, p["restack_job"], str(exc))
            except check_fix.Obsolete as exc:
                return check_fix.cancel(self, p, str(exc))
            except (CommandError, OSError, ValueError, codex_app.AppServerError) as exc:
                if structured:
                    return pr_feedback.finish(self, p, job, reason=str(exc))
                return self.stop(p, p["restack_job"], str(exc))
