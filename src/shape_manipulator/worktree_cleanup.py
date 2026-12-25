"""Bounded retirement of finished packet worktrees, independent of the dispatch lanes."""

import errno
import fcntl
import json
import os
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from pathlib import Path

from . import agents, codex_app, codex_trust, implementer, worktree_snapshot as snapshot
from .config import Config, LockBusy
from .dispatch import CommandError, Project, find_prs, run_cmd, worktree_branches, worktrees
from .store import Store

BATCH = 3
ACTOR = "system:worktrees"
ERRORS = (OSError, ValueError, CommandError, codex_app.AppServerError, KeyError, TypeError)

# A separate app-server cannot rule out a desktop session after /app.
# Leave joined and attached threads alone even if all sm locks are free.
ELIGIBLE = """
    SELECT p.id, p.handle, p.worktree, p.thread_id, p.state, p.updated_seq,
           p.branch, p.base_branch, p.base_commit, p.pr_url,
           (SELECT max(seq) FROM events WHERE subject=p.id AND kind='worktree_cleanup_failed') AS retry
    FROM packets p
    WHERE p.state IN ('merged','failed','dismissed','abandoned','rejected')
      AND p.execution='handoff' AND p.joined=0 AND p.harness='codex'
      AND p.worktree IS NOT NULL AND p.restack_job IS NULL AND p.awaiting_turn=0
      AND p.id NOT IN (SELECT c.builds_on FROM packets c WHERE c.builds_on IS NOT NULL AND
          (c.state NOT IN ('merged','dismissed','abandoned','rejected') OR c.restack_job IS NOT NULL))
"""


def _last(store: Store, pid: str):
    return store.query_one("SELECT kind,payload FROM events WHERE subject=? AND kind IN"
                           " ('worktree_snapshot','worktree_removed','worktree_restored') ORDER BY seq DESC LIMIT 1",
                           (pid,))


def _finish(project: Project, store: Store, pid: str, path: Path, saved: dict, *, restoring: bool = False) -> None:
    # Git can lose power between unlinking the directory and unregistering it.
    if path.exists() or path.is_symlink() or str(path) != saved["worktree"]:
        raise ValueError("Unexpected checkout at the snapshot path")
    if str(path) in worktrees(project.repo, run_cmd):
        snapshot.git(project.repo, "worktree", "remove", "--force", str(path))
    if not restoring:
        codex_trust.forget_worktree(path)
    try:
        path.parent.rmdir()
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY):
            raise
    store.append("worktree_removed", subject=pid, actor=ACTOR, payload=saved)


def restore_if_needed(project: Project, store: Store, packet: dict) -> None:
    """Called under the terminal and join locks before resolving Git writable roots."""
    pid = packet["id"]
    last = _last(store, pid)
    if not last or last["kind"] == "worktree_restored":
        return
    path = snapshot.packet_path(project, packet)
    saved = json.loads(last["payload"])
    if str(path) != saved["worktree"]:
        raise ValueError("Snapshot belongs to another checkout")
    if last["kind"] == "worktree_snapshot":
        if path.exists():
            snapshot.verify(project, path, saved)
            return  # Cleanup stopped before Git removed the checkout.
        _finish(project, store, pid, path, saved, restoring=True)
    if not path.exists():
        snapshot.restore(project, path, saved)
    snapshot.verify(project, path, saved)
    # Leave personal settings alone on attach. Codex can ask for trust if
    # cleanup removed the entry or the user changed it.
    store.append("worktree_restored", subject=pid, actor="human:attach", payload={"commit": saved["commit"]})


def _pinned() -> set[str]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        state = json.loads((home / ".codex-global-state.json").read_bytes())
    except FileNotFoundError:
        return set()
    pins = state.get("pinned-thread-ids", []) if isinstance(state, dict) else None
    if not isinstance(pins, list) or not all(isinstance(pin, str) for pin in pins):
        raise ValueError("Cannot read Codex desktop pins")
    return set(pins)


@contextmanager
def _exclusive(home: Path, pid: str, preview: bool):
    if not preview:
        with implementer.exclusive_thread(home, pid):
            yield
        return
    # Probe only existing locks. A preview must not create or truncate lock files.
    with ExitStack() as stack:
        for key in ("attach", "thread", "join", "implementer"):
            try:
                f = stack.enter_context(agents.locked(home, f"{key}-{pid}").path.open("rb"))
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except FileNotFoundError:
                continue
            except BlockingIOError:
                raise LockBusy(pid) from None
        yield


def _idle(server, tid: str | None, archived: bool) -> bool:
    if not tid:
        return True
    if tid in _pinned() or codex_app.cleanup_threads(server, [tid]).get(tid) != archived:
        return False
    turns = server.request("thread/turns/list", {"threadId": tid, "limit": 1, "sortDirection": "desc",
                                                 "itemsView": "notLoaded"}, timeout=10)["data"]
    return not turns or turns[0]["status"] in ("completed", "interrupted", "failed")


def _branches(project: Project, path: Path, p: dict) -> list[str] | None:
    target = replace(project, base=p["base_branch"] or project.base)
    names = worktree_branches(target, path, run_cmd, p["base_commit"], strict=True)
    if p["branch"] and p["branch"] not in names:
        names.append(p["branch"])
    # Harvest continues polling failed work. Do not race a newly opened PR.
    if p["state"] != "merged":
        if p["pr_url"] and not p["branch"]:
            return None
        if names and any(pr["state"] == "OPEN" for pr in find_prs(target, p["id"], None, names, run_cmd)):
            return None
    return names


def _current(store: Store, p: dict) -> bool:
    return bool(store.query_one(ELIGIBLE + " AND p.id=? AND p.updated_seq=?", (p["id"], p["updated_seq"])))


def _retire(project: Project, store: Store, p: dict, path: Path, server: codex_app.AppServer | None,
            archived: bool, preview: bool) -> int | None:
    pid = p["id"]
    last = _last(store, pid)
    pending = last and last["kind"] == "worktree_snapshot"
    if pending:
        saved = json.loads(last["payload"])
        if not path.exists():
            if not preview:
                _finish(project, store, pid, path, saved)
            return saved["bytes_freed"]
    if not _idle(server, p["thread_id"], archived):
        return None
    admin = snapshot.check_checkout(project, path)
    branches = _branches(project, path, p)
    if branches is None:
        return None
    size = int(run_cmd(["du", "-sk", str(path)]).split()[0]) * 1024
    if preview:
        return size
    if not pending:
        saved = snapshot.save(project, path, admin, pid)
        saved.update(branches=branches, bytes_freed=size, worktree=str(path))
    if not _idle(server, p["thread_id"], archived):
        return None
    snapshot.verify(project, snapshot.packet_path(project, p), saved)
    with store.transaction():
        if not _current(store, p):
            return None
        if not pending:
            store.append("worktree_snapshot", subject=pid, actor=ACTOR, payload=saved)
    snapshot.git(project.repo, "worktree", "remove", "--force", str(path))
    _finish(project, store, pid, path, saved)
    return size


def cleanup(cfg: Config, store: Store, *, preview: bool = False) -> list[str]:
    limit = cfg.policy["worktree_limit"]
    if limit == "off" or not cfg.project.get("repo_path"):
        return []
    home = cfg.instance_dir or cfg.db_path.parent
    project = Project.from_config(cfg, home)
    notes = []
    with ExitStack() as stack:
        if not preview:
            try:
                stack.enter_context(agents.locked(home, "worktree-cleanup"))
            except LockBusy:
                return []
        candidates = []
        for row in store.query(ELIGIBLE + " ORDER BY p.updated_seq DESC"):
            p = dict(row)
            try:
                path = snapshot.packet_path(project, p)
            except (ValueError, OSError, RuntimeError):
                continue
            last = _last(store, p["id"])
            if last and last["kind"] == "worktree_removed":
                continue
            if path.exists() or (last and last["kind"] == "worktree_snapshot"):
                candidates.append((p, path))
        ids = [p["thread_id"] for p, _ in candidates if p["thread_id"]]
        server = None
        states = {}
        if ids:
            server = stack.enter_context(closing(
                codex_app.AppServer(implementer.app_server_argv(cfg), env={}, cwd=home)))
            server.initialize(timeout=10)
            states = codex_app.cleanup_threads(server, ids)
        recent = 0
        due = []
        for p, path in candidates:
            tid = p["thread_id"]
            if tid and tid not in states:
                continue
            archived = states.get(tid, False)
            if not archived:
                recent += 1
                if recent <= limit:
                    continue
            due.append((p, path, archived))

        # Oldest first. A broken checkout must not starve the rest of the backlog.
        due.sort(key=lambda item: (item[0]["retry"] or 0, item[0]["updated_seq"]))
        for p, path, archived in due:
            pid = p["id"]
            try:
                with _exclusive(home, pid, preview):
                    if not _current(store, p):
                        continue
                    size = _retire(project, store, p, path, server, archived, preview)
                    if size is None:
                        continue
                    action = "would remove" if preview else "removed"
                    notes.append(f"{p['handle']}: {action} {path} ({size} bytes)")
            except LockBusy:
                continue
            except ERRORS as exc:
                notes.append(f"{p['handle']}: cleanup failed: {exc}")
                if not preview:
                    store.append("worktree_cleanup_failed", actor=ACTOR, subject=pid,
                                 payload={"reason": str(exc)[:500]})
            if len(notes) >= BATCH:
                break
    return notes
