"""The dispatcher: approved packet -> implementer harness -> pull request(s).

One hand-off packet and one attached packet may be in flight at a time. Fast-lane
(urgent) packets go first. For a hand-off packet the dispatcher starts the
implementer harness in the codeline with its own worktree option (Codex
`--worktree`, Claude `-w`), so the harness sets the worktree up its usual way. The
implementer follows the codeline's own rules, including how it delivers PRs; sm
only needs each PR to carry the packet's sm-meta block. Afterwards the dispatcher
finds the worktree the run created (by comparing `git worktree list`) and, only if
the run left commits but no PR, pushes them and opens one itself. For an attached
packet it only marks the packet ready: `sm work` hands Justin the brief.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import agents
from .config import Config
from .core import _row, _rows
from .ids import new_id
from .store import Store

IN_FLIGHT = ("queued", "running", "pr_open")


class CommandError(RuntimeError):
    pass


def run_cmd(argv: list[str], cwd: Path | None = None, stdin: str | None = None) -> str:
    proc = subprocess.run(argv, cwd=cwd, input=stdin, text=True, capture_output=True)
    if proc.returncode != 0:
        raise CommandError(f"{' '.join(argv[:4])}… failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


Cmd = Callable[..., str]


@dataclass
class Project:
    repo: Path
    base: str
    github: str | None

    @classmethod
    def from_config(cls, cfg: Config, instance_dir: Path) -> Project:
        p = cfg.project
        if not p.get("repo_path"):
            raise ValueError("dispatch needs [project] repo_path in config.toml")
        return cls(
            repo=Path(p["repo_path"]).expanduser(),
            base=str(p.get("base_branch") or "main"),
            github=p.get("github"),
        )


def fallback_branch(packet_id: str) -> str:
    return f"sm/{packet_id}"


def lane_busy(store: Store, execution: str) -> bool:
    row = store.query_one(
        f"SELECT COUNT(*) FROM packets WHERE execution = ? AND state IN ({','.join('?' * len(IN_FLIGHT))})",
        (execution, *IN_FLIGHT),
    )
    return bool(row and row[0])


def next_packet(store: Store) -> dict[str, Any] | None:
    for p in _rows(store.query("SELECT * FROM packets WHERE state = 'approved' ORDER BY urgent DESC, created_seq")):
        if not lane_busy(store, p["execution"]):
            return p
    return None


def worktrees(repo: Path, cmd: Cmd) -> set[str]:
    out = cmd(["git", "-C", str(repo), "worktree", "list", "--porcelain"])
    return {line.split(" ", 1)[1] for line in out.splitlines() if line.startswith("worktree ")}


def find_run_worktree(proj: Project, before: set[str], packet_id: str, cmd: Cmd) -> str | None:
    """The worktree this run's harness created: new since the run started.

    Prefer one named for the packet (Claude's `-w sm-<id>`); otherwise, if other worktrees
    appeared meanwhile, the only one with work in it (commits ahead of base, or changes).
    """
    new = sorted(worktrees(proj.repo, cmd) - before)
    named = [w for w in new if packet_id in w]
    if named:
        return named[0]
    if len(new) == 1:
        return new[0]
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


def find_prs(proj: Project, packet_id: str, cmd: Cmd) -> list[dict[str, Any]]:
    """Every PR for a packet, oldest first: with its id in the body (each PR carries the
    sm-meta block), or on the fallback branch the dispatcher pushes to."""
    repo_args = ["--repo", proj.github] if proj.github else []
    fields = "number,url,state,body,title,headRefName"
    found: dict[int, dict[str, Any]] = {}
    for query in (["--search", f"{packet_id} in:body"], ["--head", fallback_branch(packet_id)]):
        out = cmd(["gh", "pr", "list", *repo_args, *query, "--state", "all", "--json", fields], cwd=proj.repo)
        for pr in json.loads(out or "[]"):
            found[pr.get("number", 0)] = pr
    return [found[n] for n in sorted(found)]


def ensure_meta(completion: str, packet_id: str) -> str:
    if re.search(r"(~~~|```)sm-meta", completion):
        return completion
    return completion.rstrip() + f"\n\n~~~sm-meta\npacket: {packet_id}\n~~~\n"


def open_fallback_pr(proj: Project, packet: dict[str, Any], path: Path, completion: str, cmd: Cmd) -> str:
    """Push the run's commits and open the PR when the implementer didn't."""
    if cmd(["git", "-C", str(path), "status", "--porcelain"]).strip():
        cmd(["git", "-C", str(path), "add", "-A"])
        cmd(["git", "-C", str(path), "commit", "-m", f"{packet['title']}\n\nsm: uncommitted changes from {packet['id']}"])
    if commits_ahead(proj, path, cmd) == 0:
        raise CommandError("the run left no commits")
    branch = fallback_branch(packet["id"])
    cmd(["git", "-C", str(path), "push", "origin", f"HEAD:refs/heads/{branch}"])
    repo_args = ["--repo", proj.github] if proj.github else []
    out = cmd(
        ["gh", "pr", "create", *repo_args, "--base", proj.base, "--head", branch,
         "--title", packet["title"], "--body-file", "-"],
        cwd=path, stdin=ensure_meta(completion, packet["id"]),
    )
    return out.strip().splitlines()[-1]


def dispatch_once(
    cfg: Config,
    store: Store,
    instance_dir: Path,
    *,
    cmd: Cmd = run_cmd,
    run_agent: Callable[[Config, agents.RunPlan], agents.RunResult] | None = None,
    timeout: int = 3600,
) -> str:
    packet = next_packet(store)
    if packet is None:
        return "nothing to dispatch"
    proj = Project.from_config(cfg, instance_dir)
    actor = f"dispatcher:{new_id('run')}"
    store.append("packet_queued", actor=actor, subject=packet["id"], payload={"execution": packet["execution"]})
    if packet["execution"] == "attached":
        return f"{packet['id']}: ready for you (sm work {packet['id']})"

    packet = _row(store.query_one("SELECT * FROM packets WHERE id = ?", (packet["id"],)))
    assert packet is not None
    try:
        before = worktrees(proj.repo, cmd)
        cmd(["git", "-C", str(proj.repo), "fetch", "origin", proj.base])
    except CommandError as exc:
        store.append("run_failed", actor=actor, subject=packet["id"], payload={"reason": f"codeline: {exc}"})
        return f"{packet['id']}: failed: {exc}"
    plan = agents.plan_implementer(cfg, instance_dir, packet, proj.repo, proj.base)
    store.append("run_started", actor=actor, subject=packet["id"], payload={"run_id": plan.run_id})
    print(f"{packet['id']}: implementer started; watch: tail -f {plan.log_path}", flush=True)
    with agents.locked(instance_dir, "implementer"):
        result = (run_agent or (lambda c, p: agents.execute(c, p, timeout=timeout)))(cfg, plan)
    agents.record(store, plan, result)

    failed = result.exit_code != 0 or result.text.lstrip().startswith("SM-FAILED")
    worktree: str | None = None
    try:
        worktree = find_run_worktree(proj, before, packet["id"], cmd)
        prs = find_prs(proj, packet["id"], cmd)
        pr = prs[-1] if prs else None
        if pr is None and not failed and worktree:
            pr = {"url": open_fallback_pr(proj, packet, Path(worktree), result.text, cmd), "state": "OPEN"}
    except CommandError as exc:
        store.append("run_failed", actor=actor, subject=packet["id"],
                     payload={"reason": str(exc), "run_id": plan.run_id, "worktree": worktree})
        return f"{packet['id']}: failed: {exc}"
    if pr is None:
        reason = result.text.strip().splitlines()[0][:300] if result.text.strip() else f"exit {result.exit_code}"
        if not failed and not worktree:
            reason = "no PR, and the run's worktree could not be identified: " + reason
        store.append("run_failed", actor=actor, subject=packet["id"],
                     payload={"reason": reason, "run_id": plan.run_id, "worktree": worktree})
        return f"{packet['id']}: run failed: {reason}"
    store.append("pr_opened", actor=actor, subject=packet["id"],
                 payload={"pr_url": pr["url"], "branch": pr.get("headRefName"), "worktree": worktree})
    return f"{packet['id']}: PR opened {pr['url']}"
