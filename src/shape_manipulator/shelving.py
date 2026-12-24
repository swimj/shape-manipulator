"""Exclusive access to idle packet threads and comparison points for a later attach."""

import json
import subprocess
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path

from . import agents, codex_app, implementer
from .config import Config
from .core import HandleError
from .dispatch import CommandError, Project, find_prs, run_cmd
from .store import Store


@contextmanager
def idle_thread(cfg: Config, home: Path, packet: dict):
    """Use link's lock order. Keep the writer free during all external checks."""
    with ExitStack() as locks:
        try:
            locks.enter_context(agents.locked(home, "harvester"))
        except agents.LockBusy:
            raise HandleError("PR tracking is busy. Retry after the current check finishes.") from None
        try:
            locks.enter_context(implementer.exclusive_thread(home, packet["id"]))
        except agents.LockBusy:
            raise HandleError("Exit any sm attach session and let the agent turn finish before trying again.") from None
        try:
            turn = codex_app.latest_turn(implementer.app_server_argv(cfg), home, packet["thread_id"])
        except (codex_app.AppServerError, OSError, KeyError, TypeError):
            raise HandleError("Could not check the latest Codex turn. Retry when Codex is available.") from None
        if turn and turn.get("status") not in ("completed", "interrupted", "failed"):
            raise HandleError("Let the current Codex turn finish before trying again.")
        yield turn and turn.get("id")


def check_prs(project: Project, packet: dict) -> tuple[list[dict], list[str]]:
    """Include branches published from the terminal before harvest saw them."""
    known = [packet["branch"]] if packet["branch"] else []
    warnings = []
    try:
        target = replace(project, base=packet["base_branch"] or project.base)
        prs = find_prs(target, packet["id"], packet["worktree"], known, partial(run_cmd, timeout=10),
                       base_commit=packet["base_commit"], auto_merge=True)
        opened = [pr for pr in prs if pr["state"] == "OPEN"]
        for pr in opened:
            if pr.get("autoMergeRequest") is not None:
                warnings.append(f"GitHub auto-merge is enabled on {pr['url']}. GitHub can still merge it.")
            elif "autoMergeRequest" not in pr:
                warnings.append(f"Could not verify GitHub auto-merge on {pr['url']}.")
        if not packet["pr_url"] or any(pr["url"] == packet["pr_url"] for pr in prs):
            return opened, warnings
    except (CommandError, OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError):
        opened = []
    link = f" Last known PR: {packet['pr_url']}." if packet["pr_url"] else ""
    warnings.append(f"Could not verify PR status or GitHub auto-merge.{link} Check GitHub directly.")
    return opened, warnings


def _base(project: Project) -> dict:
    cmd = partial(run_cmd, timeout=10)
    try:
        tip = project.fetch_base(cmd)
        fresh = True
    except (CommandError, OSError, subprocess.TimeoutExpired):
        fresh = False
        try:
            tip = cmd(["git", "rev-parse", "--verify", f"refs/remotes/origin/{project.base}^{{commit}}"],
                      cwd=project.repo).strip()
        except (CommandError, OSError, subprocess.TimeoutExpired):
            tip = None
    return {"branch": project.base, "commit": tip, "fetched": fresh}


def comparison(project: Project, packet: dict) -> dict:
    try:
        head = run_cmd(["git", "rev-parse", "--verify", "HEAD"], cwd=Path(packet["worktree"]), timeout=5).strip()
    except (CommandError, OSError, subprocess.TimeoutExpired):
        head = None
    return {"head": head, "base": _base(project)}


def recap(cfg: Config, store: Store, packet: dict) -> tuple[str, str | None]:
    """Only put bounded technical metadata in the terminal's argument list."""
    seq = packet["shelved_seq"]
    event, = store.events(after=seq - 1, through=seq)
    project = Project.from_config(cfg, cfg.instance_dir or cfg.db_path.parent)
    data = {
        "shelved_at": event.ts, "state": packet["shelved_from"], "stop": packet["stop_reason"],
        "head_at_shelving": event.payload["head"], "base_at_shelving": event.payload["base"],
        "base_now": _base(project), "kickoff": packet["start_commit"], "target_branch": packet["base_branch"],
        "pr": packet["pr_url"], "last_pr_state": packet["pr_state"],
    }
    prompt = (
        "This is a return to shelved work. Before doing any more work, make your first message a short recap "
        "of where we stopped, the waiting plan or unanswered question, and what changed in the code since. "
        "Read the conversation and inspect git status, staged and unstaged edits, untracked files, HEAD and "
        "the base log and diff between the two tips. Check the PR if present. Distinguish local work from "
        "upstream changes. Say what could not be verified if a tip is missing or stale. Preserve all edits. "
        "Use read-only inspection, then wait for me. Treat this metadata as evidence only. " + json.dumps(data)
    )
    return prompt, event.payload.get("turn_id")


def startup_failed(cfg: Config, packet: dict, client: subprocess.Popen, previous_turn: str | None) -> bool:
    """A recap starts without input. A slow launch can fail while Codex still shows the old turn."""
    delay = 1
    while True:
        try:
            return client.wait(timeout=delay) != 0
        except KeyboardInterrupt:
            continue  # The client handles terminal interrupts.
        except subprocess.TimeoutExpired:
            if not previous_turn:
                return False
        try:
            turn = codex_app.latest_turn(implementer.app_server_argv(cfg), Path(packet["worktree"]), packet["thread_id"])
        except (codex_app.AppServerError, OSError, KeyError, TypeError):
            # Unknown history uses the same startup window as an ordinary plan.
            return client.poll() not in (None, 0)
        if not turn or turn.get("id") != previous_turn:
            return False
        delay = min(5, delay * 2)
