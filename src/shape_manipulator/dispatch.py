"""The dispatcher: approved packet -> worktree -> implementer -> pull request.

One hand-off packet and one attached packet may be in flight at a time. Fast-lane
(urgent) packets go first. For a hand-off packet the implementer works headless and
follows the codeline's own rules, including opening the PR (or a stack of PRs);
the dispatcher only opens one itself if the run left commits but no PR. For an attached packet the
dispatcher prepares the worktree and stops: `sm work` picks it up with Justin.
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
    worktree_root: Path

    @classmethod
    def from_config(cls, cfg: Config, instance_dir: Path) -> Project:
        p = cfg.project
        if not p.get("repo_path"):
            raise ValueError("dispatch needs [project] repo_path in config.toml")
        return cls(
            repo=Path(p["repo_path"]).expanduser(),
            base=str(p.get("base_branch") or "main"),
            github=p.get("github"),
            worktree_root=Path(p.get("worktree_root") or instance_dir / "worktrees").expanduser(),
        )


def branch_for(packet_id: str) -> str:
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


def prepare_worktree(proj: Project, packet_id: str, cmd: Cmd) -> Path:
    branch = branch_for(packet_id)
    path = proj.worktree_root / packet_id
    if path.exists():
        return path
    proj.worktree_root.mkdir(parents=True, exist_ok=True)
    cmd(["git", "-C", str(proj.repo), "fetch", "origin", proj.base])
    try:
        cmd(["git", "-C", str(proj.repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"])
        cmd(["git", "-C", str(proj.repo), "worktree", "add", str(path), branch])
    except CommandError:
        cmd(["git", "-C", str(proj.repo), "worktree", "add", "-b", branch, str(path), f"origin/{proj.base}"])
    return path


def find_prs(proj: Project, packet_id: str, cmd: Cmd) -> list[dict[str, Any]]:
    """Every PR for a packet, oldest first: on its branch, or with its id in the body.

    A packet may be delivered as several PRs (for example a Graphite stack); each one
    carries the packet's sm-meta block, so the body search finds them all.
    """
    repo_args = ["--repo", proj.github] if proj.github else []
    fields = "number,url,state,body,title,headRefName"
    found: dict[int, dict[str, Any]] = {}
    for query in (["--head", branch_for(packet_id)], ["--search", f"{packet_id} in:body"]):
        out = cmd(["gh", "pr", "list", *repo_args, *query, "--state", "all", "--json", fields], cwd=proj.repo)
        for pr in json.loads(out or "[]"):
            found[pr.get("number", 0)] = pr
    return [found[n] for n in sorted(found)]


def ensure_meta(completion: str, packet_id: str) -> str:
    if re.search(r"(~~~|```)sm-meta", completion):
        return completion
    return completion.rstrip() + f"\n\n~~~sm-meta\npacket: {packet_id}\n~~~\n"


def open_fallback_pr(proj: Project, packet: dict[str, Any], path: Path, completion: str, cmd: Cmd) -> str:
    """Push the branch and open the PR when the implementer didn't."""
    branch = branch_for(packet["id"])
    if cmd(["git", "-C", str(path), "status", "--porcelain"]).strip():
        cmd(["git", "-C", str(path), "add", "-A"])
        cmd(["git", "-C", str(path), "commit", "-m", f"{packet['title']}\n\nsm: uncommitted changes from {packet['id']}"])
    ahead = int(cmd(["git", "-C", str(path), "rev-list", "--count", f"origin/{proj.base}..HEAD"]).strip() or 0)
    if ahead == 0:
        raise CommandError("the run left no commits")
    cmd(["git", "-C", str(path), "push", "-u", "origin", branch])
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
    branch = branch_for(packet["id"])
    try:
        path = prepare_worktree(proj, packet["id"], cmd)
    except CommandError as exc:
        store.append("run_failed", actor=actor, subject=packet["id"], payload={"reason": f"worktree: {exc}"})
        return f"{packet['id']}: failed to prepare worktree: {exc}"
    store.append(
        "packet_queued", actor=actor, subject=packet["id"],
        payload={"execution": packet["execution"], "worktree": str(path), "branch": branch},
    )
    if packet["execution"] == "attached":
        return f"{packet['id']}: ready for you in {path} (sm work {packet['id']})"

    packet = _row(store.query_one("SELECT * FROM packets WHERE id = ?", (packet["id"],)))
    assert packet is not None
    plan = agents.plan_implementer(cfg, instance_dir, packet, path, proj.base)
    store.append("run_started", actor=actor, subject=packet["id"], payload={"run_id": plan.run_id, "branch": branch})
    with agents.locked(instance_dir, "implementer"):
        result = (run_agent or (lambda c, p: agents.execute(c, p, timeout=timeout)))(cfg, plan)
    agents.record(store, plan, result)

    failed = result.exit_code != 0 or result.text.lstrip().startswith("SM-FAILED")
    try:
        prs = find_prs(proj, packet["id"], cmd)
        pr = prs[-1] if prs else None
        if pr is None and not failed:
            url = open_fallback_pr(proj, packet, path, result.text, cmd)
            pr = {"url": url, "state": "OPEN"}
    except CommandError as exc:
        store.append("run_failed", actor=actor, subject=packet["id"], payload={"reason": str(exc), "run_id": plan.run_id})
        return f"{packet['id']}: failed: {exc}"
    if pr is None:
        reason = result.text.strip().splitlines()[0][:300] if result.text.strip() else f"exit {result.exit_code}"
        store.append("run_failed", actor=actor, subject=packet["id"], payload={"reason": reason, "run_id": plan.run_id})
        return f"{packet['id']}: run failed: {reason}"
    store.append("pr_opened", actor=actor, subject=packet["id"], payload={"pr_url": pr["url"], "branch": branch})
    return f"{packet['id']}: PR opened {pr['url']}"
