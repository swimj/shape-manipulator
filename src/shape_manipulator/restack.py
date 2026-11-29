"""Restack a review PR. Persist the old remote head and the rebased head across retries."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path

from . import agents, codex_app, implementer
from .config import Config
from .core import Core
from .dispatch import Cmd, CommandError, Project, push_destination
from .ids import new_id
from .store import Store


PR_FIELDS = "number,url,state,headRefName,headRefOid,baseRefName,isCrossRepository,mergeCommit"


def pending(store: Store, p: dict, actor: str, job: dict | None, note: str, *, attention: bool = False) -> str:
    if (job, note, attention) != (p["restack_job"], p["restack_note"], p["restack_attention"]):
        store.append("pr_restack_pending", actor=actor, subject=p["id"],
                     payload={"job": job, "note": note, "attention": attention})
        p.update(restack_job=job, restack_note=note, restack_attention=attention)
    return note


@dataclass
class ReviewStack:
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
        pr = json.loads(self.gh(p["pr_url"], "view", "--json", PR_FIELDS + extra))
        if pr["url"] != p["pr_url"] or pr["headRefName"] != p["branch"]:
            raise CommandError(f"PR identity changed for {p['handle']}")
        return pr

    def sync(self, pid: str, *, expected_head: str | None = None) -> str | None:
        """Caller holds the harvester lock. Serialize worktree changes with interactive joins."""
        try:
            with agents.locked(self.home, f"thread-{pid}"), agents.locked(self.home, f"implementer-{pid}"):
                p = Core(self.store)._packet(pid)
                if p["state"] != "pr_open":
                    return None
                try:
                    return self._sync(p, expected_head)
                except (CommandError, OSError) as exc:
                    return pending(self.store, p, self.actor, p["restack_job"],
                                   f"Restack pending · {exc}", attention=True)
        except agents.LockBusy:
            return "Restack waiting for the packet worktree"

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

    def target(self, p: dict) -> tuple[str, str] | None:
        parent = Core(self.store)._packet(p["builds_on"])
        if parent["execution"] == "attached" or parent["merge_policy"] == "auto":
            return None
        parent_pr = self.view(parent)
        if parent_pr["state"] == "CLOSED" and p["stop_reason"] != "restack_onto_base":
            self.parent_closed(p, parent)
            return None
        if parent_pr["state"] == "OPEN" and p["stop_reason"] != "restack_onto_base":
            if p["base_branch"] != parent["branch"]:
                raise CommandError("The recorded parent branch changed")
            # A fetch verifies the host/ref before we use the object in a rebase.
            if parent_pr.get("headRefOid") == p["base_commit"]:
                return parent["branch"], p["base_commit"]
            revision = replace(self.project, base=parent["branch"]).fetch_base(self.cmd)
            if parent_pr.get("headRefOid") and revision != parent_pr["headRefOid"]:
                raise CommandError("Parent head changed during fetch")
            if parent_pr.get("isCrossRepository"):
                raise CommandError("Parent PR is in a fork")
            return parent["branch"], revision
        if parent_pr["state"] == "MERGED" and parent_pr["baseRefName"] != self.project.base:
            raise CommandError(f"Parent merged into {parent_pr['baseRefName']}")
        revision = self.project.fetch_base(self.cmd)
        if parent_pr["state"] == "MERGED":
            merge = (parent_pr.get("mergeCommit") or {}).get("oid")
            if not merge:
                raise CommandError("Waiting for the parent's merge commit")
            self.cmd(["git", "merge-base", "--is-ancestor", merge, revision], cwd=self.project.repo)
        return self.project.base, revision

    def _sync(self, p: dict, expected_head: str | None) -> str | None:
        if (p["execution"] != "handoff" or p["merge_policy"] != "review" or not p["builds_on"]
                or not p["base_commit"] or p["base_branch"] == self.project.base):
            return None
        pr = self.view(p)
        if pr["state"] != "OPEN":
            return None
        if expected_head and pr["headRefOid"] != expected_head:
            raise CommandError("Child head changed since the stack merge started")
        target = self.target(p)
        if not target:
            return p["restack_note"]
        branch, revision = target
        job = p["restack_job"]
        if not job and target == (p["base_branch"], p["base_commit"]):
            if p["restack_attention"]:
                pending(self.store, p, self.actor, None, "")
            return None
        if p["joined"]:
            return pending(self.store, p, self.actor, job, f"Restack onto {branch} pending · you joined this packet",
                           attention=True)
        if p["owned_branch"] != p["branch"] or not p["owned_branch"] or p["branch"] in (self.project.base, branch):
            raise CommandError("This PR needs a manual restack. Its branch was not created by sm")
        if pr.get("isCrossRepository") is not False or pr.get("baseRefName") not in (p["base_branch"], branch):
            raise CommandError("PR repository or target differs from the recorded stack")
        if not job:
            if not re.fullmatch(r"[0-9a-f]{40,64}", pr.get("headRefOid") or ""):
                raise CommandError("Missing child PR head")
            job = {"stage": "planned", "lease": pr["headRefOid"], "base_branch": branch, "base_commit": revision,
                   "old_base": p["base_commit"], "method": "mechanical", "run_id": new_id("run")}
            pending(self.store, p, self.actor, job, f"Restacking onto {branch}")
        if job["stage"] in ("manual", "conflict", "agent"):
            return p["restack_note"]
        if job["stage"] == "planned":
            job = self.mechanical(p, job, pr)
            if not job:
                return p["restack_note"]
        return self.publish(p, job, pr)

    def mechanical(self, p: dict, job: dict, pr: dict) -> dict | None:
        head = self.clean_head(p)
        wt = Path(p["worktree"])
        if head != job["lease"] or pr["headRefOid"] != head:
            raise CommandError("Child HEAD differs from the recorded lease")
        self.git(wt, "merge-base", "--is-ancestor", job["old_base"], head)
        try:
            self.git(wt, "-c", "rebase.updateRefs=false", "rebase", "--no-autostash", "--no-autosquash",
                     "--onto", job["base_commit"], job["old_base"])
        except CommandError:
            if not self.git(wt, "ls-files", "--unmerged"):
                raise
            self.git(wt, "rebase", "--abort")
            can_resume = p["harness"] == "codex" and bool(p["thread_id"])
            stage = "conflict" if can_resume else "manual"
            note = "waiting for the hand-off lane" if can_resume else "needs your resolution"
            pending(self.store, p, self.actor, {**job, "stage": stage},
                    f"Restack conflict onto {job['base_branch']} · {note}", attention=not can_resume)
            return None
        head = self.clean_head(p)
        job = {**job, "stage": "ready", "result": head}
        pending(self.store, p, self.actor, job, f"Publishing restack onto {job['base_branch']}")
        return job

    def publish(self, p: dict, job: dict, pr: dict) -> str:
        head = self.clean_head(p)
        wt = Path(p["worktree"])
        if head != job["result"]:
            raise CommandError("Worktree moved after the rebase")
        self.git(wt, "merge-base", "--is-ancestor", job["base_commit"], head)
        ref = "refs/heads/" + p["owned_branch"]
        # A previous push may have succeeded even if its acknowledgement was lost.
        remote = self.git(wt, "ls-remote", "--refs", "origin", ref).split()
        if not remote or remote[0] not in (job["lease"], head):
            raise CommandError("Child branch moved since the recorded lease")
        if remote[0] != head:
            self.git(wt, "push", f"--force-with-lease={ref}:{job['lease']}", "origin", f"{head}:{ref}")
        if job["base_branch"] == self.project.base and pr["baseRefName"] != job["base_branch"]:
            self.gh(p["pr_url"], "edit", "--base", job["base_branch"])
        note = f"Rebased onto {job['base_branch']} at {job['base_commit'][:12]} ({job['method']})"
        comment = (f"Rebased `{job['lease'][:12]}` onto `{job['base_branch']}` at `{job['base_commit'][:12]}` "
                   f"({job['method']}). New head: `{head[:12]}`.")
        self.store.append("pr_restacked", actor=self.actor, subject=p["id"],
                          payload={**job, "pr_url": p["pr_url"], "comment": comment, "note": note})
        return note

    def post_comments(self, pid: str | None = None) -> list[str]:
        """Caller holds the harvester lock. Retry delivery even if the child has since merged."""
        where, args = (" WHERE packet_id=?", (pid,)) if pid else ("", ())
        errors = []
        for row in self.store.query(f"SELECT * FROM restack_comments{where} ORDER BY seq", args):
            url = row["pr_url"]
            try:
                pr = json.loads(self.gh(url, "view", "--json", "url,comments"))
                if pr["url"] != url:
                    raise CommandError("Recorded PR URL differs from the project's PR")
                if not any(c["body"] == row["body"] for c in pr["comments"]):
                    self.gh(url, "comment", "--body", row["body"])
                self.store.append("pr_restack_commented", actor=self.actor, subject=row["packet_id"],
                                  payload={"restack_seq": row["seq"]})
            except (CommandError, OSError) as exc:
                errors.append(f"Restack comment pending on {row['pr_url']}: {exc}")
        return errors

    def git(self, wt: Path, *args: str) -> str:
        return self.cmd(["git", *args], cwd=wt).strip()

    def clean_head(self, p: dict) -> str:
        if not p["worktree"]:
            raise CommandError("Missing child worktree")
        wt = Path(p["worktree"])
        common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        if self.git(wt, *common) != self.git(self.project.repo, *common) or wt.resolve() == self.project.repo.resolve():
            raise CommandError("Child checkout is not a project worktree")
        if push_destination(wt, self.cmd) != p["owned_remote"]:
            raise CommandError("The child branch was created on a different origin")
        if self.git(wt, "branch", "--show-current") != p["owned_branch"] or self.git(wt, "status", "--porcelain"):
            raise CommandError("Child worktree is dirty or on a different branch")
        git_dir = Path(self.git(wt, "rev-parse", "--absolute-git-dir"))
        if any((git_dir / name).exists() for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD",
                                                       "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer")):
            raise CommandError("Child worktree has a Git operation in progress")
        return self.git(wt, "rev-parse", "HEAD")

    def resolve(self, cfg: Config, pid: str, timeout: int) -> str:
        """Dispatcher owns the lane. The agent edits locally and sm owns publication."""
        with implementer.thread_lock(self.home, pid) as thread, agents.locked(self.home, f"implementer-{pid}") as worker:
            p = Core(self.store)._packet(pid)
            job = p["restack_job"]
            if p["joined"] or p["state"] != "pr_open" or not job or job["stage"] != "agent":
                return f"{p['handle']}: restack deferred"
            wt = Path(p["worktree"])
            prompt = (f"Rebase your current branch onto {job['base_commit']} ({job['base_branch']}) with "
                      f"git -c rebase.updateRefs=false rebase --onto {job['base_commit']} {job['old_base']}. "
                      "Resolve the conflict and keep the intent of your PR. Finish the rebase locally. "
                      "Leave pushing, PR edits and merging to the caller.")
            plan = agents.plan_implementer(cfg, self.home, p, wt, {"reply": prompt, "run_id": job["run_id"]})
            try:
                if not job.get("previous_turn"):
                    target = self.target(p)
                    if not target:
                        return p["restack_note"]
                    if target != (job["base_branch"], job["base_commit"]):
                        return pending(self.store, p, self.actor, None, "Parent moved · waiting to restack")
                    pr = self.view(p)
                    if pr["state"] != "OPEN" or pr.get("isCrossRepository") is not False:
                        raise CommandError("The recorded child PR is no longer an open project PR")
                    if self.clean_head(p) != job["lease"] or pr["headRefOid"] != job["lease"]:
                        raise CommandError("Child HEAD differs from the recorded lease")
                codex_app.set_thread_archived(plan.argv, wt, p["thread_id"], archived=False)
                if not job.get("previous_turn"):
                    turn = codex_app.latest_completed_turn(plan.argv, wt, p["thread_id"])
                    job = {**job, "previous_turn": turn}
                    pending(self.store, p, self.actor, job, p["restack_note"])
                plan.reply = codex_app.ReplyTurn(p["thread_id"], job["previous_turn"], job["run_id"])
                git_dirs = [self.git(wt, "rev-parse", "--path-format=absolute", flag)
                            for flag in ("--git-common-dir", "--git-dir")]
                result = agents.execute_app_thread(plan, git_dirs=git_dirs, timeout=timeout, network_access=False,
                                                   settings=implementer.settings(cfg, self.home, cwd=wt),
                                                   pass_fds=(worker.f.fileno(), thread.f.fileno()))
                agents.record(self.store, plan, result)
                if result.exit_code:
                    raise CommandError(result.text or f"Agent exited with {result.exit_code}")
                head = self.clean_head(p)
                self.git(wt, "merge-base", "--is-ancestor", job["base_commit"], head)
                if (self.git(wt, "merge-base", job["old_base"], job["base_commit"]) != job["old_base"]
                        and self.git(wt, "merge-base", job["old_base"], head) == job["old_base"]):
                    raise CommandError("The result still contains the old parent's commits")
                return pending(self.store, p, self.actor, {**job, "stage": "ready", "method": "agent", "result": head},
                               f"Agent restacked onto {job['base_branch']} · waiting to publish")
            except codex_app.AppServerDisconnected as exc:
                # Retry this receipt, never send a second resolution turn.
                return f"Restack will reconnect to the agent: {exc}"
            except (CommandError, OSError, ValueError, codex_app.AppServerError) as exc:
                return pending(self.store, p, self.actor, {**job, "stage": "manual"},
                               f"Restack needs you · {exc}", attention=True)
