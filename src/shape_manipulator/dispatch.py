"""The dispatcher: approved packet -> implementer -> pull request(s).

Urgent hand-offs run independently. Ordinary hand-offs free their lane when blocked.
Their queued replies get the next free lane before new work.
The codeline's own guidance covers project context and governs how it works
and delivers PRs. sm knows the run's worktree (it makes one for app-server threads;
other harnesses make their own, found by comparing `git worktree list`), and finds
the packet's PRs from the branches made in it. A run that ends without a PR needs
Justin. An attached thread stops after planning so Justin can join it with
`sm attach`. For a blocked hand-off he can also answer through the chief.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
import sys
import time
from _thread import LockType
from collections.abc import Collection, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from functools import partial
from itertools import groupby
from pathlib import Path
from sqlite3 import Row
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Any, Callable
from uuid import uuid4

from . import agents, checkins, config, conflicts, implementer, launchd, merge_completion, project_context, upgrade_pending
from .codex_app import AppServer, AppServerDisconnected, AppServerError
from .codex_trust import trust_worktree
from .config import Config
from .core import HOLDS_HANDOFF_LANE, NEEDS_HANDOFF_LANE, STARTED_HANDOFF_LANE, _row, holds_handoff_lane
from .dependencies import PACKETS_WITH_PARENT, ordered_packets
from .ids import new_id
from .inspection import pr_secrets, redact_pr
from .steering import STEERS_WITH_ACTOR, Kickoff, Steering
from .store import Store, now_iso


class CommandError(RuntimeError):
    def __init__(self, message: str, *, returncode: int | None = None, stdout: str = ""):
        super().__init__(message)
        self.returncode = returncode
        self.stdout = stdout


class _SetupError(CommandError):
    """Incompatible implementer or Codex configuration."""


class _QueueClaimLost(Exception):
    """The packet changed during startup. Select again before sending a brief."""


class _DispatchWait(Exception):
    def __init__(self, packet_id: str, reason: str):
        self.packet_id = packet_id
        super().__init__(f"{packet_id}: {reason}")


class _UpgradePending(Exception):
    """Leave the queued packet for the dispatcher on the new release."""


def run_cmd(argv: list[str], cwd: Path | None = None, stdin: str | None = None, *, timeout: float | None = None) -> str:
    proc = subprocess.run(argv, cwd=cwd, input=stdin, text=True, capture_output=True, timeout=timeout)
    if proc.returncode != 0:
        raise CommandError(f"{' '.join(argv[:4])}… failed: {proc.stderr.strip() or proc.stdout.strip()}",
                           returncode=proc.returncode, stdout=proc.stdout)
    return proc.stdout


Cmd = Callable[..., str]


def origin_push_url(cwd: Path, cmd: Cmd) -> str:
    urls = cmd(["git", "remote", "get-url", "--push", "--all", "origin"], cwd=cwd).splitlines()
    if len(urls) != 1:
        raise CommandError("A leased push needs a single origin push destination")
    return urls[0]


def push_destination(url: str) -> str:
    """Persist an origin identity without storing credentials embedded in a URL."""
    return hashlib.sha256(url.encode()).hexdigest()


@dataclass
class Project:
    repo: Path
    base: str
    github: str | None
    worktree_root: Path

    @classmethod
    def from_config(cls, cfg: Config, instance_dir: Path) -> Project:
        p = cfg.project
        if not p.get("repo_path"):
            raise ValueError("configure [project] repo_path in config.toml")
        return cls(
            repo=Path(p["repo_path"]).expanduser(),
            base=cfg.base_branch,
            github=p.get("github"),
            worktree_root=Path(p.get("worktree_root") or instance_dir / "worktrees").expanduser(),
        )

    def fetch_base(self, cmd: Cmd = run_cmd) -> str:
        """Fetch the configured branch without changing local branches or FETCH_HEAD."""
        ref = f"refs/remotes/origin/{self.base}"
        cmd(["git", "fetch", "--no-tags", "--no-write-fetch-head", "origin",
             f"+refs/heads/{self.base}:{ref}"], cwd=self.repo)
        return cmd(["git", "rev-parse", "--verify", ref + "^{commit}"], cwd=self.repo).strip()

    def git_writable_roots(self, worktree: Path, cmd: Cmd = run_cmd) -> list[str]:
        """Codex needs explicit roots for shared refs and the worktree's own index."""
        common_dir = cmd(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=self.repo).rstrip("\n")
        worktree_dir = cmd(["git", "rev-parse", "--absolute-git-dir"], cwd=worktree).rstrip("\n")
        if not Path(worktree_dir).is_relative_to(common_dir):
            raise CommandError(f"worktree Git directory {worktree_dir} is outside {common_dir}")
        return [common_dir, worktree_dir]


def prepare_worktree(proj: Project, packet_id: str, cmd: Cmd, *, revision: str | None = None,
                     trust: bool = True) -> Path:
    """Prepare the packet checkout at the selected revision on a detached HEAD."""
    root = proj.worktree_root.resolve()
    path = (root / packet_id / proj.repo.name).resolve()
    if not path.is_relative_to(root) or path.relative_to(root).parts != (packet_id, proj.repo.name):
        raise CommandError(f"unexpected packet worktree path: {path}")
    if path.exists():
        if str(path) not in worktrees(proj.repo, cmd):
            raise CommandError(f"{path} is not a registered worktree of {proj.repo}")
        head = cmd(["git", "rev-parse", "HEAD"], cwd=path).strip() if revision else None
        if revision and head != revision:
            # A paused or revised queue claim can leave an unused checkout on an older base.
            if cmd(["git", "branch", "--show-current"], cwd=path).strip() or cmd(["git", "status", "--porcelain"], cwd=path):
                raise CommandError(f"could not advance occupied worktree {path} to {revision}")
            # A squash-merged parent and the fresh base can have divergent histories.
            # Only move a divergent HEAD if it is exactly where sm left this worktree.
            prepared = cmd(["git", "for-each-ref", "--format=%(objectname)", "refs/worktree/sm-prepared"], cwd=path)
            if prepared.strip() != head:
                cmd(["git", "merge-base", "--is-ancestor", "HEAD", revision], cwd=path)
            cmd(["git", "checkout", "--detach", revision], cwd=path)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        cmd(["git", "-C", str(proj.repo), "worktree", "add", "--detach", str(path), revision or f"origin/{proj.base}"])
    if revision:
        cmd(["git", "update-ref", "refs/worktree/sm-prepared", revision], cwd=path)
    if trust:
        try:
            trust_worktree(path)
        except (OSError, ValueError) as exc:
            raise _SetupError(f"could not trust worktree in Codex: {exc}") from exc
    return path


# A queued child can lose eligibility while the dispatcher is down. Only eligible
# startups reserve a lane, and dispatch recovers those claims before fresh approvals.
READY = "state IN ('approved', 'queued') AND waiting_on IS NULL"
CONFLICT_RETRY_SECONDS = 5


def _started_handoffs(store: Store) -> int:
    return store.query_one(f"SELECT COUNT(*) FROM packets WHERE {STARTED_HANDOFF_LANE}")[0]


def _free_lanes(store: Store, lanes: int) -> int:
    busy = store.query_one(f"SELECT COUNT(*) FROM {PACKETS_WITH_PARENT} WHERE {HOLDS_HANDOFF_LANE}")[0]
    return lanes - busy


def dispatch_waiting(store: Store, *, lane_freed: bool, parent: str | None = None, lanes: int = 1) -> bool:
    """Can a lane release or a parent's progress start other work?"""
    if lane_freed and (pending_reply(store, lanes=lanes) or _pending_feedback(store, (), _free_lanes(store, lanes))):
        return True
    return store.query_one(
        f"SELECT 1 FROM {PACKETS_WITH_PARENT} WHERE {READY} AND (NOT ({NEEDS_HANDOFF_LANE}) OR ?)"
        " AND ((? AND execution='handoff') OR builds_on=?) LIMIT 1",
        (_started_handoffs(store) < lanes, lane_freed, parent)
    ) is not None


def nudge_if_waiting(store: Store, instance_dir: Path) -> None:
    lanes = config.load(instance_dir / "config.toml").handoff_lanes
    if dispatch_waiting(store, lane_freed=True, lanes=lanes):
        launchd.kick_dispatcher(instance_dir)


def next_packet(store: Store, active: Collection[str] = (), *, independent_only: bool = False,
                lanes: int = 1, skipped: Collection[str] = ()) -> dict[str, Any] | None:
    queue = ordered_packets(store.query, f"p.*, ({NEEDS_HANDOFF_LANE}) AS needs_lane", "state IN ('approved', 'queued')")
    ready = [p for p in queue if p["waiting_on"] is None and p["id"] not in skipped]
    # Running turns and active startups already have workers. Recover the other
    # eligible queued claims within the current limit, even after a limit reduction.
    starting = {p["id"] for p in ready
                if p["state"] == "queued" and p["needs_lane"] and p["id"] in active}
    available = lanes - _started_handoffs(store) - len(starting)
    for packet in ready:
        if packet["needs_lane"]:
            if independent_only or available <= 0 or packet["id"] in starting:
                continue
            # Keep a revised approval's place while its stale startup unwinds.
            available -= 1
        if packet["id"] not in active:
            return _row(packet)
    return None


def pending_reply(store: Store, attempted: Collection[int] = (), *, lanes: int = 1,
                  ordinary_only: bool = False) -> dict[str, Any] | None:
    free = _free_lanes(store, lanes) > 0
    args = (json.dumps(list(attempted)), not ordinary_only, free)
    pending = _row(store.query_one(f"""
        SELECT a.* FROM packet_amendments a JOIN packets p ON p.id = a.packet_id AND p.blocked_seq = a.blocked_seq
        WHERE p.joined=0 AND a.seq NOT IN (SELECT value FROM json_each(?))
          AND (? OR ({NEEDS_HANDOFF_LANE}))
          AND ((p.state = 'blocked' AND (? OR NOT ({NEEDS_HANDOFF_LANE})))
               OR (p.state = 'running' AND p.run_id = a.run_id))
        ORDER BY a.seq LIMIT 1
    """, args))
    if pending:
        return pending
    # A review has no tension or human answer. It shares the reply scheduler and receipt.
    return _row(store.query_one("""
        SELECT id AS packet_id, blocked_seq AS seq, json_extract(handback,'$.run_id') AS run_id,
               1 AS is_handback, '' AS reply
        FROM packets WHERE execution='handoff' AND blocked_seq NOT IN (SELECT value FROM json_each(?))
          AND (? OR urgent=0)
          AND ((state='blocked' AND joined=1 AND json_extract(handback,'$.stage')='queued' AND (? OR urgent))
            OR (state='running' AND joined=0 AND json_extract(handback,'$.stage')='running'))
        ORDER BY blocked_seq LIMIT 1
    """, args))


def _pending_conflict(store: Store, active: Collection[str]) -> dict[str, Any] | None:
    for pid in conflicts.slots(store.query):
        if pid not in active:
            return _row(store.query_one("SELECT * FROM packets WHERE id=?", (pid,)))
    return None


def _pending_feedback(store: Store, active: Collection[str], free: int, *,
                      ordinary_only: bool = False) -> dict[str, Any] | None:
    # An auto PR can reuse its own lane. A claimed turn can reconnect after a limit reduction.
    return _row(store.query_one(f"""
        SELECT * FROM packets WHERE state IN ('pr_open','merge_blocked') AND joined=0
          AND json_extract(restack_job,'$.kind')='feedback'
          AND id NOT IN (SELECT value FROM json_each(?))
          AND (? OR ({NEEDS_HANDOFF_LANE}))
          AND (json_extract(restack_job,'$.stage')='agent' OR (
              json_extract(restack_job,'$.stage')='queued'
              AND (NOT ({NEEDS_HANDOFF_LANE}) OR ? OR (? AND ({STARTED_HANDOFF_LANE})))
          ))
        ORDER BY updated_seq LIMIT 1
    """, (json.dumps(list(active)), not ordinary_only, free > 0, free == 0)))


def worktrees(repo: Path, cmd: Cmd) -> set[str]:
    out = cmd(["git", "-C", str(repo), "worktree", "list", "--porcelain", "-z"])
    return {field.removeprefix("worktree ") for field in out.split("\0") if field.startswith("worktree ")}


def find_run_worktree(proj: Project, trace: Path, packet_id: str, cmd: Cmd, *, exclusive: bool) -> str | None:
    """Identify the new checkout from this harness's own Git processes.

    The first line records the worktrees present at launch. Git appends its setup
    trace, including the checkout used by worktree add, even for a detached HEAD.
    """
    with trace.open(errors="replace") as lines:
        before = set(json.loads(lines.readline()))
        observed = {line.partition(" setup: worktree: ")[2].rstrip("\n")
                    for line in lines if " setup: worktree: " in line}
    new = worktrees(proj.repo, cmd) - before
    named = {w for w in new if packet_id in w or trace.stem in Path(w).parts}
    candidates = named or (new & observed)
    if len(candidates) == 1:
        return candidates.pop()
    if not exclusive:
        return None
    # Single hand-off harnesses that do not use the Git CLI have no setup trace.
    if len(new) == 1:
        return new.pop()
    worked = [w for w in new if commits_ahead(proj, Path(w), cmd) > 0 or is_dirty(Path(w), cmd)]
    return worked[0] if len(worked) == 1 else None


def is_dirty(path: Path, cmd: Cmd) -> bool:
    try:
        return bool(cmd(["git", "-C", str(path), "status", "--porcelain"]).strip())
    except CommandError:
        return False


def commits_ahead(proj: Project, path: Path, cmd: Cmd) -> int:
    try:
        return int(cmd(["git", "-C", str(path), "rev-list", "--count", f"origin/{proj.base}..HEAD"]).strip() or 0)
    except CommandError:
        return 0


def worktree_branches(proj: Project, path: Path, cmd: Cmd, base_commit: str | None = None,
                      *, strict: bool = False) -> list[str]:
    """Branches made in a worktree: its current branch and every local branch whose tip is in
    its history but not in the base branch (a stack built there)."""
    if not path.exists():
        return []
    try:
        current = cmd(["git", "-C", str(path), "branch", "--show-current"]).strip()
        out = cmd(["git", "-C", str(path), "for-each-ref", "--format=%(refname:short)%00%(worktreepath)",
                   "--merged", "HEAD", "--no-merged", base_commit or f"origin/{proj.base}", "refs/heads"])
    except CommandError:
        if strict:
            raise
        return []
    # Another packet can reach the same commit in its own checkout. Include
    # earlier branches of this stack only when they are not checked out elsewhere.
    stack = [line.partition("\0")[0] for line in out.splitlines() if line.endswith("\0")]
    return list(dict.fromkeys(b for b in [current, *stack] if b and b != proj.base))


def find_prs(proj: Project, packet_id: str, worktree: str | None, known: list[str],
             cmd: Cmd, *, base_commit: str | None = None, checks: bool = False,
             auto_merge: bool = False) -> list[dict[str, Any]]:
    """Every PR for a packet, oldest first: on the branches made in its worktree, plus any
    recorded before (the worktree may be gone). A packet with neither (attached work started
    before sm made its worktrees) falls back to its id in a PR body."""
    local = worktree_branches(proj, Path(worktree), cmd, base_commit, strict=auto_merge) if worktree else []
    branches = list(dict.fromkeys([*known, *local]))
    repo_args = ["--repo", proj.github] if proj.github else []
    queries = [["--head", b] for b in branches] or ([["--search", f"{packet_id} in:body"]] if not worktree else [])
    found: dict[int, dict[str, Any]] = {}
    fields = "number,url,state,body,title,headRefName,headRefOid,mergeStateStatus,mergeable,baseRefName,baseRefOid,mergeCommit"
    if checks:
        fields += ",isCrossRepository,statusCheckRollup"
    if auto_merge:
        fields += ",autoMergeRequest"
    for query in queries:
        out = cmd(["gh", "pr", "list", *repo_args, *query, "--state", "all", "--json", fields], cwd=proj.repo)
        for pr in json.loads(out or "[]"):
            found[pr.get("number", 0)] = pr
    return [found[n] for n in sorted(found)]


def pr_fields(pr: dict) -> dict:
    return {"pr_url": pr["url"], "branch": pr.get("headRefName"), "pr_head": pr.get("headRefOid"),
            "pr_state": pr["state"].upper()}


def open_pr_outcome(pr: dict, merge_policy: str | None, last_message: str = "") -> tuple[str, dict]:
    """Classify a PR that still needs tracking after a hand-off."""
    payload = pr_fields(pr)
    if merge_policy != "auto" or payload["pr_state"] != "OPEN":
        return "pr_opened", payload
    status = {
        "DIRTY": "GitHub reports merge conflicts.",
        "BLOCKED": "GitHub reports that merge requirements are unmet.",
        "BEHIND": "The PR branch is behind its base.",
        "DRAFT": "The PR is a draft.",
        "UNSTABLE": "GitHub reports checks that have not passed.",
    }.get(pr.get("mergeStateStatus"), "")
    reason = f"PR #{pr['number']} is still open after the hand-off."
    if status:
        reason += f" {status}"
    if last_message.strip():
        reason += f" Agent reported: {_brief(last_message)}"
    return "pr_merge_blocked", {**payload, "reason": reason}


def _record_turn_pr(cfg: Config, store: Store, pid: str, actor: str, prs: list[dict], policy: str | None,
                    where: dict, message: str = "") -> tuple[str, dict, bool]:
    """Settle a dispatcher-owned turn in its existing outcome transaction."""
    opened = next((p for p in prs if p["state"].upper() == "OPEN"), None)
    merged = [p for p in prs if p["state"].upper() == "MERGED"]
    if opened or not merged:
        kind, payload = open_pr_outcome(opened or prs[-1], policy, message)
        store.append(kind, actor=actor, subject=pid, payload={**payload, **where})
        return kind, payload, False

    held = holds_handoff_lane(store, pid)
    # Preserve the discovery (including thread and worktree) and its time
    # without ever exposing an intermediate PR awaiting harvest.
    store.append("pr_opened", actor=actor, subject=pid, payload={**pr_fields(merged[-1]), **where, "merged_in_turn": True})
    payload = merge_completion.capture(cfg, store, pid, prs)
    merge_completion.record(store, pid, actor, payload)
    return "packet_merged", payload, dispatch_waiting(store, lane_freed=held, parent=pid, lanes=cfg.handoff_lanes)


def _wake_after_merge(home: Path, wake_dispatcher: bool) -> None:
    if wake_dispatcher:
        launchd.kick_dispatcher(home)
    launchd.kick_worker(home, merge_completion.WORKER)
    launchd.kick_worker(home, "harvester")  # conflict sweep, stacks and Chief copy


def notify_merge_blocked(cfg: Config, packet: dict, payload: dict) -> None:
    agents.notify(cfg, f"sm: {cfg.name} needs you", f"{packet['title']}: {payload['reason']} {payload['pr_url']}")


def _recover_guidance(cfg: Config, store: Store, instance_dir: Path, actor: str) -> None:
    """Under the dispatcher lock, retire orphaned turns and check missing acknowledgements."""
    runs_dir = instance_dir / "runs"
    for row in store.query("SELECT id, run_id FROM packets WHERE steer_turn_id IS NOT NULL OR awaiting_turn"
                           " UNION SELECT packet_id, run_id FROM run_steers WHERE status IN ('pending','sending')"):
        Steering(store, row["id"], row["run_id"], actor, runs_dir).close("the owning dispatcher exited")

    kickoffs = {}
    for row in store.query("SELECT DISTINCT packet_id,run_id,thread_id,status FROM kickoff_guidance"
                           " WHERE status IN ('committed','sending','unconfirmed')"):
        kickoff = Kickoff(store, row["packet_id"], row["run_id"], actor)
        if row["status"] == "committed":
            kickoff.record("undelivered", "the dispatcher exited before sending the kickoff")
            continue
        if row["status"] == "sending":
            kickoff.record("unconfirmed", "the dispatcher exited before confirming the kickoff")
        if row["thread_id"]:
            kickoffs[row["thread_id"]] = kickoff

    unresolved = store.query(f"SELECT * FROM {STEERS_WITH_ACTOR} WHERE status='unconfirmed' ORDER BY thread_id,seq")
    if not unresolved and not kickoffs:
        return
    # Reading stored turns does not resume the worker or start a turn. The receipt
    # is the client id, since a human or another steer could have used identical text.
    argv = implementer.app_server_argv(cfg)
    try:
        with closing(AppServer(argv, env={}, cwd=instance_dir)) as server:
            server.initialize()
            steers = {thread: list(group) for thread, group in groupby(unresolved, key=lambda row: row["thread_id"])}
            for thread_id in dict.fromkeys([*kickoffs, *steers]):
                try:
                    history = server.request("thread/read", {"threadId": thread_id, "includeTurns": True}, timeout=5)
                except AppServerDisconnected:
                    break
                except AppServerError:
                    continue  # leave unconfirmed visible for a later read
                if thread_id in kickoffs:
                    kickoffs[thread_id].reconcile(history["thread"]["turns"])
                turns = {t["id"]: t for t in history["thread"]["turns"]}
                for steer in steers.get(thread_id, []):
                    turn = turns.get(steer["turn_id"])
                    if turn:
                        delivery = Steering(store, steer["packet_id"], steer["run_id"], actor, runs_dir)
                        delivery.reconcile(steer, turn)
    except (OSError, AppServerError) as exc:
        print(f"Could not check Codex guidance receipts: {exc}", flush=True)


def _orphaned_kickoffs(store: Store, instance_dir: Path) -> Iterator[tuple[Row, Path]]:
    # Replies and conflict turns have their own receipts in the claim loop.
    for packet in store.query("SELECT * FROM packets WHERE execution='handoff' AND joined=0 AND state='running'"
                              " AND blocked_seq IS NULL AND run_id IS NOT NULL"):
        run_id = packet["run_id"]
        if Path(run_id).name == run_id:
            trace = instance_dir / "runs" / f"{run_id}.worktrees"
            if packet["worktree"] or trace.is_file():
                yield packet, trace


def _review_branch(wt: str | None, base: str, cmd: Cmd) -> dict[str, str]:
    if wt:
        try:
            branch = cmd(["git", "branch", "--show-current"], cwd=Path(wt)).strip()
            if branch and branch != base:
                return {"review_branch": branch}
        except (OSError, CommandError):
            pass  # Keep the notice. A missing checkout blocks hand-back.
    return {}


def _recover_outcome(cfg: Config, instance_dir: Path, packet: Row) -> tuple[str, dict] | None:
    reason = "Dispatcher exited before recording the hand-off outcome."
    if packet["thread_id"]:
        with closing(AppServer(implementer.app_server_argv(cfg), env={}, cwd=instance_dir)) as server:
            server.initialize()
            history = server.request("thread/read", {"threadId": packet["thread_id"], "includeTurns": True})
        turns = history["thread"]["turns"]
        if turns:
            turn = turns[-1]
            if turn["status"] == "inProgress":
                return None
            message = next((i["text"] for i in reversed(turn["items"]) if i["type"] == "agentMessage"), "")
            if turn["status"] == "completed":
                return "run_blocked", {"question": message or "Hand-off ended without a PR.", "turn_id": turn["id"]}
            reason = message or f"Codex reported that the hand-off turn {turn['status']}."
    return "run_failed", {"reason": reason}


def _recover_kickoff(cfg: Config, store: Store, instance_dir: Path, actor: str, cmd: Cmd,
                     packet: Row, trace: Path, *, wait: bool) -> str:
    """Wait for a surviving harness, then settle its recorded run without sending the brief again."""
    pid = packet["id"]
    same_run = "SELECT 1 FROM packets WHERE id=? AND run_id=? AND state='running' AND joined=0"
    identity = (pid, packet["run_id"])
    try:
        with agents.locked(instance_dir, f"implementer-{pid}", wait=wait):
            if not store.query_one(same_run, identity):
                return f"{pid}: hand-off already settled or joined"
            proj = Project.from_config(cfg, instance_dir)
            wt = packet["worktree"]
            if not wt:
                wt = find_run_worktree(proj, trace, pid, cmd, exclusive=False)
            target = replace(proj, base=packet["base_branch"] or proj.base)
            reviewing = checkins.named(packet["body_md"])
            outcome = _recover_outcome(cfg, instance_dir, packet) if reviewing else None
            if outcome and outcome[0] == "run_blocked" and (review := checkins.stop(packet["body_md"], outcome[1]["question"])):
                outcome[1].update(stop_reason="check_in", question=review, thread_id=packet["thread_id"],
                                  **_review_branch(wt, target.base, cmd))
                prs = []
            else:
                prs = find_prs(target, pid, wt, [], cmd, base_commit=packet["base_commit"]) if wt else []
                if prs:
                    outcome = None
                elif not reviewing:
                    outcome = _recover_outcome(cfg, instance_dir, packet)
            if not prs and not outcome:
                return f"{pid}: Codex turn still in progress"
            with store.transaction():
                if not store.query_one(same_run, identity):
                    return f"{pid}: hand-off already settled or joined"
                if outcome:
                    kind, payload = outcome
                    wake = False
                    store.append(kind, actor=actor, subject=pid, payload={**payload, "worktree": wt})
                else:
                    kind, payload, wake = _record_turn_pr(cfg, store, pid, actor, prs, packet["merge_policy"],
                                                          {"worktree": wt})
            trace.unlink(missing_ok=True)
        if kind == "packet_merged":
            _wake_after_merge(instance_dir, wake)
        if kind == "pr_merge_blocked":
            notify_merge_blocked(cfg, packet, payload)
        if kind == "run_blocked" and payload.get("stop_reason") == "check_in":
            return _notify_check_in(cfg, packet, payload["question"])
        if kind == "run_blocked":
            agents.notify(cfg, f"sm: {cfg.name} needs you", f"{packet['title']}: {_brief(payload['question'])}")
        else:
            implementer.archive_finished_thread(cfg, store, instance_dir, pid)
        return f"{pid}: recovered {kind}"
    except (CommandError, OSError, AppServerError, ValueError, agents.LockBusy) as exc:
        return f"{pid}: could not recover hand-off (will retry): {exc}"


@dataclass
class DispatchClaim:
    packet: dict[str, Any]
    project: Project
    amendment: dict[str, Any] | None = None
    pr_turn: bool = False
    kickoff: implementer.KickoffSettings | None = None


def _parent_pr_finished(store: Store, claim: DispatchClaim, actor: str, cmd: Cmd) -> bool:
    """A missing remote branch can be a squash merge between dispatch and harvest."""
    parent_id = claim.packet["builds_on"]
    parent = store.query_one("SELECT pr_url, branch FROM packets WHERE id=?", (parent_id,))
    if not parent or parent["branch"] != claim.project.base:
        return False
    try:
        prs = find_prs(claim.project, parent_id, None, [parent["branch"]], cmd)
    except (CommandError, OSError, subprocess.TimeoutExpired):
        return False
    finished = next((pr for pr in prs if pr["url"] == parent["pr_url"] and pr["state"] in ("MERGED", "CLOSED")), None)
    if not finished:
        return False
    with store.transaction():
        if store.query_one("SELECT 1 FROM packets WHERE id=? AND state='pr_open' AND branch=? AND pr_url=?"
                           " AND coalesce(pr_state, 'OPEN')='OPEN'", (parent_id, parent["branch"], parent["pr_url"])):
            store.append("pr_opened", actor=actor, subject=parent_id, payload=pr_fields(finished))
    return True


def _claim_next(cfg: Config, store: Store, instance_dir: Path, actor: str,
                active: Collection[str], attempted: Collection[int], *, check_settings: bool = False,
                skipped: Collection[str] = ()) -> DispatchClaim | None:
    with ExitStack() as locks, store.transaction():
        if upgrade_pending.is_pending(instance_dir):
            raise _UpgradePending
        # Merged questions own neither a lane nor a packet worktree. Claim
        # them independently even while harvest or a dependent run is busy.
        merged = _row(store.query_one(
            "SELECT * FROM packets WHERE state='merged' AND joined=0 AND execution='handoff'"
            " AND restack_job IS NOT NULL AND json_extract(restack_job,'$.merged')=1"
            " AND id NOT IN (SELECT value FROM json_each(?))"
            " ORDER BY updated_seq LIMIT 1", (json.dumps(list(active)),)))
        if merged:
            job = merged["restack_job"]
            if job["stage"] == "queued":
                job.update(stage="agent", context_version=project_context.version(store))
                store.append("pr_feedback_progress", actor=actor, subject=merged["id"], payload={"job": job})
            return DispatchClaim(merged, Project.from_config(cfg, instance_dir), pr_turn=True)
        lanes = cfg.handoff_lanes
        conflict = _pending_conflict(store, active)
        amendment = pending_reply(store, attempted, lanes=lanes)
        feedback = None if amendment else _pending_feedback(store, active, _free_lanes(store, lanes))
        if conflict or amendment or feedback:
            # All three use packet worktrees. Keep harvest out through commit,
            # but only replies and feedback have priority over a new hand-off.
            try:
                locks.enter_context(agents.locked(instance_dir, "harvester"))
            except agents.LockBusy:
                # Reserve ordinary capacity only for work that competes for it.
                # An urgent reply waiting for harvest mustn't hold up an approval.
                amendment = pending_reply(store, attempted, lanes=lanes, ordinary_only=True)
                feedback = _pending_feedback(store, active, _free_lanes(store, lanes), ordinary_only=True)
            else:
                proj = Project.from_config(cfg, instance_dir)
                if amendment and not conflict:
                    packet = _row(store.query_one("SELECT * FROM packets WHERE id=?", (amendment["packet_id"],)))
                    assert packet is not None
                    if packet["base_branch"]:
                        proj = replace(proj, base=packet["base_branch"])
                    if amendment.get("is_handback") and packet["state"] == "blocked":
                        # Do not take ownership or a lane until Codex has granted its writer.
                        amendment["context_version"] = project_context.version(store)
                    elif packet["state"] == "blocked":
                        amendment["context_version"] = project_context.version(store)
                        store.append("run_resumed", actor=actor, subject=packet["id"],
                                     payload={"run_id": amendment["run_id"], "base_commit": packet["start_commit"],
                                              "context_version": amendment["context_version"]})
                    else:
                        # Recovery can find a delivered reply and skip the thread-start callback.
                        previous = store.query_one(
                            "SELECT json_extract(payload,'$.context_version') FROM events WHERE subject=?"
                            " AND kind='run_resumed' AND json_extract(payload,'$.run_id')=? ORDER BY seq DESC LIMIT 1",
                            (packet["id"], amendment["run_id"]))
                        amendment["context_version"] = previous[0] if previous else None
                    return DispatchClaim(packet, proj, amendment)
                from .restack import pending
                pr_turn = conflict or feedback
                assert pr_turn is not None
                job = {**pr_turn["restack_job"], "stage": "agent"}
                job.setdefault("context_version", project_context.version(store))
                if job.get("kind") == "check_fix":
                    job.setdefault("started_at", now_iso())
                    note = "Agent is investigating failed PR checks"
                elif job.get("kind") == "feedback":
                    job.setdefault("started_at", now_iso())
                    note = "PR feedback · working on Justin's message"
                else:
                    note = f"Agent is resolving the rebase onto {job['base_branch']}"
                pending(store, pr_turn, actor, job, note)
                return DispatchClaim(pr_turn, proj, pr_turn=True)
        packet = next_packet(store, active, lanes=lanes, independent_only=bool(amendment or feedback), skipped=skipped)
        if packet is None:
            return None
        proj = Project.from_config(cfg, instance_dir)
        if packet["parent_pr_branch"]:
            proj = replace(proj, base=packet["parent_pr_branch"])
        claim = DispatchClaim(packet, proj)
        if not check_settings:
            _queue(store, packet, actor)
            return claim

    # Probe outside the SQLite writer and before reserving a lane or preparing Git.
    reason = None
    try:
        claim.kickoff = implementer.kickoff_settings(cfg, instance_dir, packet, proj.repo)
    except implementer.SettingsUnavailable as exc:
        reason = str(exc)
    with store.transaction():
        if upgrade_pending.is_pending(instance_dir):
            raise _UpgradePending
        fresh = store.query_one(f"SELECT parent_pr_branch FROM {PACKETS_WITH_PARENT} WHERE id=? AND updated_seq=? AND {READY}",
                                (packet["id"], packet["updated_seq"]))
        if fresh is None or fresh["parent_pr_branch"] != packet["parent_pr_branch"]:
            raise _QueueClaimLost
        if reason is None:
            _queue(store, packet, actor)
            return claim
        if reason != packet["settings_wait"]:
            store.append("packet_route_waiting", actor=actor, subject=packet["id"], payload={"reason": reason})
    raise _DispatchWait(packet["id"], reason)


def _queue(store: Store, packet: dict, actor: str) -> None:
    if packet["state"] == "approved":
        packet["updated_seq"] = store.append("packet_queued", actor=actor, subject=packet["id"],
                                              payload={"execution": packet["execution"]}).seq


def dispatch_once(
    cfg: Config,
    store: Store,
    instance_dir: Path,
    *,
    cmd: Cmd = run_cmd,
    run_agent: Callable[[Config, agents.RunPlan], agents.RunResult] | None = None,
    drain: bool = False,
) -> str:
    if upgrade_pending.is_pending(instance_dir):
        return upgrade_pending.PAUSED
    actor = f"dispatcher:{new_id('run')}"
    _recover_guidance(cfg, store, instance_dir, actor)
    run = partial(_run_packet, store=store, instance_dir=instance_dir, actor=actor, cmd=cmd,
                  run_agent=run_agent, worktree_setup=Lock())
    active: dict[Future[str], str] = {}
    attempted: set[int] = set()
    review_retries: dict[int, tuple[str, float]] = {}
    retry_later: set[str] = set()
    startup_retries: dict[str, float] = {}
    conflict_retries: dict[str, tuple[float, float]] = {}  # packet -> (deadline, delay)
    # Threads are allocated on demand. Packet eligibility sets the concurrency limit.
    with ThreadPoolExecutor(max_workers=sys.maxsize) as workers:
        recover = partial(_recover_kickoff, cfg, store, instance_dir, actor, cmd, wait=drain)
        for packet, trace in _orphaned_kickoffs(store, instance_dir):
            if drain:
                active[workers.submit(recover, packet, trace)] = packet["id"]
            else:
                print(recover(packet, trace), flush=True)
        while True:
            if drain:
                cfg = config.load(instance_dir / "config.toml")
            try:
                unavailable = retry_later.union(active.values())
                now = time.monotonic()
                # An app may hold its writer briefly after Justin leaves. A long-running
                # sibling can keep this dispatcher alive through many harvest ticks.
                for seq, (pid, deadline) in tuple(review_retries.items()):
                    if deadline <= now and pid not in active.values():
                        attempted.discard(seq)
                        del review_retries[seq]
                unavailable.update(pid for pid, (deadline, _) in conflict_retries.items() if deadline > now)
                claim = _claim_next(cfg, store, instance_dir, actor, unavailable, attempted,
                                    check_settings=run_agent is None and agents.is_app_server(cfg),
                                    skipped={pid for pid, deadline in startup_retries.items() if deadline > now})
                if claim:
                    if not drain:
                        return run(claim, cfg)
                    pid = claim.packet["id"]
                    if claim.packet["state"] == "merged":
                        # Keep the app-server's stdio client alive across dispatcher restarts.
                        from .merged_feedback import supervise

                        future = workers.submit(supervise, instance_dir, pid, actor)
                    else:
                        future = workers.submit(run, claim, cfg)
                    active[future] = pid
                    if claim.amendment:
                        # A disconnected reply is recovered on the next invocation.
                        attempted.add(claim.amendment["seq"])
                        if claim.amendment.get("is_handback"):
                            review_retries[claim.amendment["seq"]] = (pid, now + 30)
                    continue
            except _DispatchWait as exc:
                print(exc, flush=True)
                startup_retries[exc.packet_id] = time.monotonic() + 60
                continue
            except _QueueClaimLost:
                continue
            except _UpgradePending:
                if not active:
                    return upgrade_pending.PAUSED

            if not active:
                if drain and (_pending_conflict(store, retry_later) or pending_reply(store, attempted, lanes=cfg.handoff_lanes)
                              or _pending_feedback(store, retry_later, _free_lanes(store, cfg.handoff_lanes))):
                    time.sleep(1)  # harvest owns the worktree or a conflict is backing off
                    continue
                return "nothing to dispatch"
            # Approvals and joins can arrive while launchd's dispatcher is already running.
            done, _ = wait(active, timeout=1, return_when=FIRST_COMPLETED)
            for future in done:
                packet_id = active.pop(future)
                busy = False
                try:
                    print(future.result(), flush=True)
                except _DispatchWait as exc:
                    print(exc, flush=True)
                    startup_retries[packet_id] = time.monotonic() + 60
                    continue
                except (_QueueClaimLost, _UpgradePending):
                    continue  # select the revised brief or honor the upgrade mark
                except agents.LockBusy as exc:
                    # A child of a crashed dispatcher can still own this packet.
                    busy = True
                    print(str(exc), flush=True)
                # A conflict keeps its slot through a disconnect. Recheck its
                # receipt even if another hand-off keeps this dispatcher alive.
                job = store.query_one(
                    "SELECT json_extract(restack_job,'$.kind') FROM packets WHERE id=?"
                    " AND json_extract(restack_job,'$.stage')='agent'", (packet_id,))
                previous = conflict_retries.pop(packet_id, None)
                if job and job[0] != "feedback":
                    delay = min(previous[1] * 2, 60) if previous else CONFLICT_RETRY_SECONDS
                    conflict_retries[packet_id] = (time.monotonic() + delay, delay)
                elif busy or job:
                    retry_later.add(packet_id)


CHECKOUT_ATTEMPTS = 3


def _checkout_failure(cfg: Config, store: Store, packet: dict, actor: str, error: Exception) -> tuple[bool, str]:
    # Count only completed failures under this go or explicit retry, across restarts.
    pid = packet["id"]
    attempt = 1 + store.query_one("""
        SELECT count(*) FROM events WHERE subject=? AND kind='packet_checkout_waiting'
        AND seq > ? AND seq > coalesce((SELECT max(seq) FROM events
            WHERE subject=? AND kind='packet_retried'), 0)
    """, (pid, packet["approved_seq"], pid))[0]
    detail = re.sub(r"\w+://\S+", "[remote]", str(error))
    detail = redact_pr(pr_secrets(cfg), detail.encode()).decode()
    reason = f"Checkout failed ({attempt}/{CHECKOUT_ATTEMPTS}): {_brief(detail)}"
    if attempt < CHECKOUT_ATTEMPTS:
        reason = f"Will retry. {reason}"
        store.append("packet_checkout_waiting", actor=actor, subject=pid, payload={"reason": reason})
        return True, reason
    command = shlex.join(["sm", "-i", cfg.name, "call", "packet_retry", f"id={packet['handle']}"])
    failure = f"codeline: Ask Chief to retry {packet['handle']} or run {command}\n{reason}"
    store.append("run_failed", actor=actor, subject=pid, payload={"reason": failure})
    return False, failure


def _run_packet(claim: DispatchClaim, cfg: Config, store: Store, instance_dir: Path, actor: str, cmd: Cmd,
                run_agent: Callable[[Config, agents.RunPlan], agents.RunResult] | None,
                worktree_setup: LockType) -> str:
    packet, proj, amendment = claim.packet, claim.project, claim.amendment
    if claim.pr_turn:
        from .restack import Restack
        if cmd is run_cmd and packet["restack_job"].get("approval_seq"):
            from .landing import COMMAND_TIMEOUT

            cmd = partial(run_cmd, timeout=COMMAND_TIMEOUT)
        stack = Restack(proj, store, instance_dir, cmd, actor)
        if packet["state"] == "merged":
            from .merged_feedback import resolve

            return resolve(cfg, stack, packet["id"])
        result = stack.resolve(cfg, packet["id"])
        stage = store.query_one("SELECT json_extract(restack_job,'$.stage') FROM packets WHERE id=?", (packet["id"],))[0]
        if stage != "agent":
            if stage == "verify":
                launchd.kick_worker(instance_dir, "harvester")
            implementer.archive_finished_thread(cfg, store, instance_dir, packet["id"])
        return result
    handback = bool(amendment and amendment.get("is_handback"))
    strict_pr = handback or (packet.get("handback") or {}).get("stage") == "verify"
    if strict_pr:
        from .restack import Restack
        stack = Restack(proj, store, instance_dir, cmd, actor)
    before = None  # only harnesses that make their own worktree need a before/after comparison
    exclusive = False
    queued_seq = None if amendment else packet["updated_seq"]

    def check_queue_claim() -> None:
        # Call inside the transaction that records a start or a startup failure.
        if queued_seq is None:
            return
        fresh = store.query_one(
            f"SELECT parent_pr_branch FROM {PACKETS_WITH_PARENT} WHERE id=? AND state='queued'"
            f" AND updated_seq=? AND {READY}", (packet["id"], queued_seq)
        )
        if (fresh is None or fresh["parent_pr_branch"] != packet["parent_pr_branch"]
                or (packet["needs_lane"] and _started_handoffs(store) >= cfg.handoff_lanes)):
            raise _QueueClaimLost

    if amendment:
        cwd = Path(packet["worktree"])
    else:
        app_server = agents.is_app_server(cfg)
        try:
            if not app_server and packet["execution"] == "handoff" and checkins.named(packet["body_md"]):
                raise _SetupError("a check-in needs the Codex app-server implementer")
            if not app_server and packet["execution"] == "attached":
                raise _SetupError("attached planning requires a resumable implementer (codex app-server)")
            with worktree_setup:
                revision = proj.fetch_base(cmd)
                auto = packet["execution"] == "handoff" and cfg.merge_policy == "auto"
                if app_server or auto or packet["builds_on"]:
                    cwd = prepare_worktree(proj, packet["id"], cmd, revision=revision, trust=app_server)
                else:
                    cwd = proj.repo
                    revision = cmd(["git", "rev-parse", "--verify", "HEAD"], cwd=cwd).strip()
                if app_server and not run_agent:
                    git_dirs = proj.git_writable_roots(cwd, cmd)
                if not app_server:
                    # A harness making its own worktree inherits the launch checkout's base.
                    # Even at one lane, an earlier worker may still be creating
                    # its checkout when an urgent or ordinary hand-off starts.
                    exclusive = cfg.handoff_lanes == 1 and not store.query_one(
                        "SELECT 1 FROM packets WHERE id!=? AND state IN ('queued','running')"
                        " AND execution='handoff' AND worktree IS NULL LIMIT 1", (packet["id"],))
                    before = worktrees(proj.repo, cmd)
        except _SetupError as exc:
            with store.transaction():
                check_queue_claim()
                store.append("run_failed", actor=actor, subject=packet["id"], payload={"reason": str(exc)})
            return f"{packet['id']}: failed: {exc}"
        except (CommandError, OSError, subprocess.TimeoutExpired) as exc:
            if packet["parent_pr_branch"] and _parent_pr_finished(store, claim, actor, cmd):
                raise _QueueClaimLost from exc
            with store.transaction():
                check_queue_claim()
                waiting, failure = _checkout_failure(cfg, store, packet, actor, exc)
            if waiting:
                raise _DispatchWait(packet["id"], failure) from exc
            agents.notify(cfg, f"sm: {cfg.name} needs you", f"{packet['title']}: {failure}")
            return f"{packet['id']}: failed: {failure}"

    if not amendment:
        packet["base_branch"] = proj.base
        packet["base_commit"] = revision if packet["parent_pr_branch"] else None
        if (packet["base_commit"] and cfg.merge_policy == "review" and packet["execution"] == "handoff"
                and store.query_one("SELECT execution FROM packets WHERE id=?", (packet["builds_on"],))[0] == "handoff"):
            packet["owned_branch"] = f"sm/stack-{uuid4().hex[:16]}"
    plan = agents.plan_implementer(cfg, instance_dir, packet, cwd, amendment)
    plan.base_commit = packet["start_commit"] if amendment else revision
    if amendment:
        plan.context_version = amendment["context_version"]

    trace = plan.log_path.with_suffix(".worktrees")

    kickoff_settings = claim.kickoff

    def check_handback(*, claiming: bool = False) -> None:
        if not store.query_one("SELECT 1 FROM packets WHERE id=? AND blocked_seq=? AND thread_id=?"
                               " AND json_extract(handback,'$.run_id')=?", (packet["id"], packet["blocked_seq"],
                                                                           packet["thread_id"], plan.run_id)):
            raise _QueueClaimLost
        if claiming and packet["state"] == "blocked" and not packet["urgent"] and _free_lanes(store, cfg.handoff_lanes) <= 0:
            raise _QueueClaimLost
        if upgrade_pending.is_pending(instance_dir):
            raise _UpgradePending

    def record_start(thread_id: str | None = None, effective: dict[str, str] | None = None) -> Kickoff | None:
        nonlocal queued_seq
        kickoff = None
        payload: dict[str, Any] = {"run_id": plan.run_id, "harness": Path(plan.argv[0]).name,
                                   "base_commit": plan.base_commit, **(effective or {})}
        if handback:
            # The app-server owns the writer and has ruled out a prior receipt.
            # Check Git and GitHub here, before the database write, even on retry.
            existing = checkins.delivery(stack, packet, finished=False)
            if existing:
                packet.update(pr_url=existing[0]["url"], branch=existing[0]["headRefName"])
            if run_agent:
                plan.task = checkins.continuation(packet)
        if amendment:
            # A retry before turn/start can reopen the thread for this same reply.
            if effective and packet["run_id"] == plan.run_id and all(packet[k] == v for k, v in effective.items()):
                return
            payload["resumed"] = True
        else:
            if kickoff_settings:
                payload["requested_implementer"] = kickoff_settings.requested
            payload["base_branch"] = packet["base_branch"]
            payload["stacked"] = bool(packet["base_commit"])
            if packet["execution"] == "handoff":
                payload["merge_policy"] = cfg.merge_policy
        if before is None:  # sm prepared this worktree; other harnesses create theirs during the run
            payload["worktree"] = str(cwd)
        if thread_id:
            payload["thread_id"] = thread_id
        with store.transaction():
            check_queue_claim()
            if handback:
                check_handback(claiming=True)
                if packet["state"] == "blocked":
                    store.append("run_resumed", actor=actor, subject=packet["id"],
                                 payload={"run_id": plan.run_id, "base_commit": plan.base_commit, "handback": True,
                                          "context_version": plan.context_version, "pr_url": packet["pr_url"],
                                          "branch": packet["branch"]})
            if not amendment and upgrade_pending.is_pending(instance_dir):
                raise _UpgradePending
            if before is not None:
                trace.parent.mkdir(parents=True, exist_ok=True)
                trace.write_text(json.dumps(sorted(before)) + "\n")
                plan.env["GIT_TRACE_SETUP"] = str(trace.resolve())
            if not amendment:
                plan.context_version = project_context.version(store)
                # Only this transaction cuts off changes to the opening message.
                # packet_queued reserves the lane and can be lost or reclaimed.
                entries = store.query("SELECT seq,message FROM kickoff_guidance WHERE packet_id=?"
                                      " AND status='waiting' ORDER BY seq", (packet["id"],))
                if entries:
                    payload["guidance_seqs"] = [r["seq"] for r in entries]
                    plan.task = agents.kickoff_task(cfg, packet, tuple(r["message"] for r in entries))
                    kickoff = Kickoff(store, packet["id"], plan.run_id, actor, plan.task)
            payload["context_version"] = plan.context_version
            store.append("run_started", actor=actor, subject=packet["id"], payload=payload)
            queued_seq = None
        if not amendment and packet.get("owned_branch"):
            ref = "refs/heads/" + packet["owned_branch"]
            destination = push_destination(origin_push_url(cwd, cmd))
            receipt = cmd(["git", "push", "--porcelain", f"--force-with-lease={ref}:", "origin",
                           f"{revision}:{ref}"], cwd=cwd)
            if not any(line.startswith("*\t") for line in receipt.splitlines()):
                raise CommandError("Could not confirm creation of the child PR branch")
            store.append("pr_branch_created", actor=actor, subject=packet["id"],
                         payload={"branch": packet["owned_branch"], "destination": destination})
        if not amendment:
            plan.log_path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=plan.log_path.parent) as saved:
                saved.write(plan.task.encode("utf-8"))
                saved.flush()
                plan.log_path.with_suffix(".kickoff.txt").hardlink_to(saved.name)
        return kickoff

    print(f"Starting implementer for {packet['id']}. Follow the log with tail -f {plan.log_path}", flush=True)
    try:
        with agents.locked(instance_dir, f"implementer-{packet['id']}") as lock, ExitStack() as joining:
            if amendment:
                assert plan.reply
                joining.enter_context(agents.locked(instance_dir, f"attach-{packet['id']}"))
                joining.enter_context(implementer.join_lock(instance_dir, packet["id"], wait=False))
                if not handback and not store.query_one("SELECT 1 FROM packets WHERE id=? AND run_id=? AND joined=0",
                                                        (packet["id"], plan.run_id)):
                    raise _QueueClaimLost
                plan.reply = replace(plan.reply, on_receipt=lambda _: joining.close())
                if handback:
                    check_handback(claiming=True)
                    checkins.check_location(stack, packet)
                    plan.reply = replace(plan.reply, before_send=lambda: checkins.continuation(packet))
                    if run_agent:
                        record_start(packet["thread_id"])
                if run_agent:
                    joining.close()
            kickoff = record_start() if not amendment and (run_agent or before is not None) else None
            if run_agent:
                result = run_agent(cfg, plan)
                if kickoff and (result.turn_id or result.exit_code == 0):
                    kickoff.record("kickoff")
            elif before is None:
                if amendment:
                    git_dirs = proj.git_writable_roots(plan.cwd, cmd)
                steering = (Steering(store, packet["id"], plan.run_id, actor, plan.log_path.parent, continuation=handback)
                            if packet["execution"] == "handoff" else None)
                if handback:
                    settings = implementer.recorded_settings(store, packet["id"])
                elif plan.reply:
                    settings = implementer.resume_settings(cfg, store, instance_dir, packet, plan)
                else:
                    assert kickoff_settings is not None
                    settings = kickoff_settings.values
                # If dispatch dies, keep a retry out until this app-server has exited.
                grant = packet["execution"] == "handoff" and (handback or not packet["joined"])
                result = agents.execute_app_thread(plan, git_dirs=git_dirs, inbox=cfg if grant else None,
                                                   pass_fds=(lock.f.fileno(),),
                                                   steering=steering, settings=settings, on_thread_started=record_start)
            else:
                result = agents.execute(cfg, plan, pass_fds=(lock.f.fileno(),), kickoff=kickoff)
    except agents.LockBusy:
        if amendment:
            return f"{packet['id']}: waiting for the thread to be released"
        raise
    except AppServerDisconnected as exc:
        if amendment:
            return f"{packet['id']}: will check the thread for the reply on the next dispatch: {exc}"
        result = agents.RunResult(plan.run_id, 1, str(exc), 0)
    except (CommandError, AppServerError, ValueError, OSError) as exc:
        if handback:
            if isinstance(exc, AppServerError) and "already has an active writer" in str(exc):
                return f"{packet['id']}: waiting for Codex to release the thread"
            question = f"Hand-back held · {str(exc)[:400]}"
            with store.transaction():
                check_handback()
                store.append("run_blocked", actor=actor, subject=packet["id"],
                             payload={"stop_reason": "check_in", "turn_id": packet["blocked_turn_id"],
                                      "question": question})
            return _notify_check_in(cfg, packet, question)
        result = agents.RunResult(plan.run_id, 1, str(exc), 0)
    worktree: str | None = str(plan.cwd) if before is None else None
    try:
        if before is not None:
            # Preserve the legacy fallback only when no other startup overlapped
            # this run, including a lane increase while the harness was working.
            overlap = store.query_one("SELECT 1 FROM events WHERE seq>? AND kind IN ('packet_queued','run_started')"
                                      " AND subject!=? LIMIT 1", (packet["updated_seq"], packet["id"]))
            worktree = find_run_worktree(proj, trace, packet["id"], cmd, exclusive=exclusive and not overlap)
    except (CommandError, ValueError, OSError):
        pass
    planning = packet["execution"] == "attached"
    review = (checkins.stop(packet["body_md"], result.text)
              if not planning and not strict_pr and result.exit_code == 0 and result.thread_id and result.turn_id else None)
    lookup_error = None
    try:
        if review or (strict_pr and result.asked):
            prs = []
        elif strict_pr:
            prs = checkins.delivery(stack, packet, finished=True)
        else:
            prs = find_prs(proj, packet["id"], worktree, [], cmd, base_commit=packet["base_commit"]) if worktree else []
    except (CommandError, ValueError, OSError) as exc:
        lookup_error = str(exc)
        prs = []
    where = {"run_id": plan.run_id, "worktree": worktree, "thread_id": result.thread_id}
    if review:
        where.update(stop_reason="check_in", **_review_branch(worktree, proj.base, cmd))
    if queued_seq is not None and packet["base_commit"]:
        # A thread can fail to open. Harvest still needs the boundary of this worktree.
        where.update(base_branch=proj.base, base_commit=packet["base_commit"])
    with store.transaction():
        check_queue_claim()  # the harness may have failed before opening its thread
        agents.record(store, plan, result)
        current = store.query_one("SELECT state, joined, merge_policy FROM packets WHERE id=?", (packet["id"],))
        # A joined thread can be harvested before its original turn finishes.
        if current["state"] not in ("queued", "running"):
            return f"{packet['id']}: {current['state']}"
        if handback and current["joined"]:
            return f"{packet['id']}: continuing with you in the thread"
        # Harvest can still discover an auto PR after a temporary gh outage.
        unverified = current["merge_policy"] == "auto" and lookup_error is not None
        if prs:
            kind, payload, wake_dispatcher = _record_turn_pr(
                cfg, store, packet["id"], actor, prs, current["merge_policy"], where, result.text)
        elif result.exit_code != 0 and (planning or not result.asked) and not unverified:
            reason = f"exit {result.exit_code}: " + (result.text.strip().splitlines() or [""])[0][:300]
            kind, payload = "run_failed", {"reason": reason}
        elif current["joined"]:
            return f"{packet['id']}: continuing with you in the thread"
        else:
            question = review or agents.stop_message(result, planning=planning)
            if strict_pr and result.asked:
                where["asked"] = True
            if unverified or (strict_pr and lookup_error and not result.asked):
                question = f"Could not verify the hand-off PR: {lookup_error}.\n\n{question}"
            kind, payload = "run_blocked", {"question": question, "turn_id": result.turn_id}
            if planning:
                where["stop_reason"] = "plan_ready"
        if not prs:
            store.append(kind, actor=actor, subject=packet["id"], payload={**payload, **where})
            wake_dispatcher = kind == "run_blocked" and not planning and dispatch_waiting(store, lane_freed=True, lanes=cfg.handoff_lanes)
    if kind == "packet_merged":
        _wake_after_merge(instance_dir, wake_dispatcher)
    if before is not None:
        trace.unlink(missing_ok=True)
    if kind != "run_blocked":
        implementer.archive_finished_thread(cfg, store, instance_dir, packet["id"])
        if kind == "packet_merged":
            return f"{packet['id']}: merged {payload['pr_url']}"
        if kind == "pr_opened":
            return f"{packet['id']}: PR opened {payload['pr_url']}"
        if kind == "run_failed":
            return f"{packet['id']}: run failed: {payload['reason']}"
        notify_merge_blocked(cfg, packet, payload)
        return f"{packet['id']}: needs you: {payload['reason']}"
    if wake_dispatcher:
        launchd.kick_dispatcher(instance_dir)
    if where.get("stop_reason") == "check_in":
        return _notify_check_in(cfg, {**packet, "thread_id": result.thread_id}, question)
    if result.thread_id:
        join = cfg.attach_command(packet["handle"])
        next_step = f"attached plan ready, {join}" if planning else f"answer through the chief or run {join}"
    elif worktree:
        next_step = f"continue in the worktree {worktree}"
    else:
        next_step = f"worktree unidentified. Link the PR with sm -i {cfg.name} link {packet['handle']} <pr>"
    message = f"{_brief(question)} ({next_step})"
    agents.notify(cfg, f"sm: {cfg.name} needs you", f"{packet['title']}: {message}")
    return f"{packet['id']}: needs you: {message}"


def _notify_check_in(cfg: Config, packet: dict | Row, question: str) -> str:
    info = checkins.details(dict(packet), cfg.name)
    message = f"{info['thread_title']} · {_brief(question)} · {info['link']} · {info['attach']}"
    agents.notify(cfg, f"sm: {cfg.name} check-in", message)
    return f"{packet['id']}: check-in: {message}"


def _brief(text: str, limit: int = 200) -> str:
    """The last paragraph of an agent's message, shortened for a notification."""
    paragraphs = [p.strip() for p in text.strip().split("\n\n") if p.strip()]
    last = " ".join((paragraphs[-1] if paragraphs else text).split())
    return last if len(last) <= limit else last[: limit - 1] + "…"
