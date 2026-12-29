"""Bounded retirement of finished packet worktrees, independent of the dispatch lanes."""

import errno
import fcntl
import json
import os
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from pathlib import Path
from time import time

from . import agents, codex_app, codex_trust, implementer, worktree_snapshot as snapshot
from .config import Config, LockBusy
from .dispatch import CommandError, Project, find_prs, run_cmd, worktree_branches, worktrees
from .store import Store
from .worktree_snapshot import KeepCheckout

BATCH = 3
ACTOR = "system:worktrees"
ERRORS = (OSError, ValueError, CommandError, codex_app.AppServerError, KeyError, TypeError)

# Use current ownership. A resumed hand-back is an ordinary unjoined hand-off.
ELIGIBLE = """
    SELECT p.id, p.handle, p.worktree, p.thread_id, p.state, p.updated_seq,
           p.branch, p.base_branch, p.base_commit, p.pr_url,
           (p.execution='attached' OR p.joined=1) AS needs_idle,
           CASE WHEN p.restack_job IS NOT NULL OR p.awaiting_turn THEN 'pending work'
                WHEN p.id IN (SELECT c.builds_on FROM packets c WHERE c.builds_on IS NOT NULL AND
                    (c.state NOT IN ('merged','dismissed','abandoned','rejected') OR c.restack_job IS NOT NULL))
                THEN 'outstanding child packet' END AS protected,
           (SELECT max(seq) FROM events WHERE subject=p.id AND kind='worktree_cleanup_failed') AS retry
    FROM packets p
    WHERE p.state IN ('merged','failed','dismissed','abandoned','rejected')
      AND p.execution IN ('handoff','attached') AND p.harness='codex' AND p.worktree IS NOT NULL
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


def restore_if_needed(project: Project, store: Store, packet: dict) -> bool:
    """Under the terminal and join locks, report whether attach uses a restored checkout."""
    pid = packet["id"]
    last = _last(store, pid)
    if not last:
        return False
    if last["kind"] == "worktree_restored":
        return True  # Retrying attach after a failed unarchive still needs to unarchive.
    path = snapshot.packet_path(project, packet)
    saved = json.loads(last["payload"])
    if str(path) != saved["worktree"]:
        raise ValueError("Snapshot belongs to another checkout")
    if last["kind"] == "worktree_snapshot":
        if path.exists():
            snapshot.verify(project, path, saved)
            return False  # Cleanup stopped before Git removed the checkout.
        _finish(project, store, pid, path, saved, restoring=True)
    if not path.exists():
        snapshot.restore(project, path, saved)
    snapshot.verify(project, path, saved)
    # Leave personal settings alone on attach. Codex can ask for trust if
    # cleanup removed the entry or the user changed it.
    store.append("worktree_restored", subject=pid, actor="human:attach", payload={"commit": saved["commit"]})
    return True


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


def _archive_state(states: dict[str, codex_app.CleanupThread], tid: str, cutoff: float | None) -> bool:
    state = states.get(tid)
    if state is None:
        raise KeepCheckout("thread activity unavailable")
    if state.protected:
        raise KeepCheckout(state.protected)
    if cutoff is not None:
        if state.updated is None:
            raise KeepCheckout("thread activity timestamp unavailable")
        if state.updated > cutoff:
            raise KeepCheckout("recent thread activity")
    return state.archived


def _check_idle(server, tid: str | None, archived: bool, cutoff: float | None) -> None:
    if not tid:
        if cutoff is not None:
            raise KeepCheckout("thread activity unavailable (no thread ID)")
        return
    try:
        if tid in _pinned():
            raise KeepCheckout("pinned chat")
        if _archive_state(codex_app.cleanup_threads(server, [tid]), tid, cutoff) != archived:
            raise KeepCheckout("thread archive state changed")
        turns = server.request("thread/turns/list", {
            "threadId": tid, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded",
        }, timeout=10)["data"]
    except ERRORS as exc:
        if cutoff is None:
            raise
        raise KeepCheckout("cannot read thread activity or pins") from exc
    if not isinstance(turns, list):
        raise KeepCheckout("latest thread turn unavailable")
    if not turns:
        return
    turn = turns[0]
    if not isinstance(turn, dict) or turn.get("status") not in ("completed", "interrupted", "failed"):
        raise KeepCheckout("busy or unknown thread turn")
    if cutoff is None:
        return
    # Older turns can omit these times. A newer message takes precedence
    # even if the listing hasn't caught up with it.
    for key in ("startedAt", "completedAt"):
        stamp = turn.get(key)
        if stamp is None:
            continue
        if type(stamp) is not int or stamp <= 0:
            raise KeepCheckout("invalid thread turn timestamp")
        if stamp > cutoff:
            raise KeepCheckout("recent thread activity")


def _branches(project: Project, path: Path, p: dict) -> list[str] | None:
    target = replace(project, base=p["base_branch"] or project.base)
    names = worktree_branches(target, path, run_cmd, p["base_commit"], strict=True)
    if p["branch"] and p["branch"] not in names:
        names.append(p["branch"])
    # Harvest still polls failed work. A user can also open a follow-up
    # PR from a joined or attached checkout after merge.
    if p["state"] != "merged" and p["pr_url"] and not p["branch"]:
        return None
    if p["state"] != "merged" or p["needs_idle"]:
        if names and any(pr["state"] == "OPEN" for pr in find_prs(target, p["id"], None, names, run_cmd)):
            return None
    return names


def _current(store: Store, p: dict) -> bool:
    row = store.query_one(ELIGIBLE + " AND p.id=? AND p.updated_seq=?", (p["id"], p["updated_seq"]))
    return bool(row and not row["protected"])


def _retire(project: Project, store: Store, p: dict, path: Path, server: codex_app.AppServer | None,
            archived: bool, preview: bool, cutoff: float | None) -> int:
    pid = p["id"]
    last = _last(store, pid)
    pending = last and last["kind"] == "worktree_snapshot"
    if pending:
        saved = json.loads(last["payload"])
        if not path.exists():
            if not preview:
                _finish(project, store, pid, path, saved)
            return saved["bytes_freed"]
    _check_idle(server, p["thread_id"], archived, cutoff)
    admin = snapshot.check_checkout(project, path, cutoff=cutoff)
    branches = _branches(project, path, p)
    if branches is None:
        raise KeepCheckout("open or unverifiable PR")
    size = int(run_cmd(["du", "-sk", str(path)]).split()[0]) * 1024
    if preview:
        return size
    if not pending:
        saved = snapshot.save(project, path, admin, pid)
        saved.update(branches=branches, bytes_freed=size, worktree=str(path))
    _check_idle(server, p["thread_id"], archived, cutoff)
    snapshot.verify(project, snapshot.packet_path(project, p), saved, cutoff=cutoff)
    with store.transaction():
        if not _current(store, p):
            raise KeepCheckout("packet changed")
        if not pending:
            store.append("worktree_snapshot", subject=pid, actor=ACTOR, payload=saved)
    snapshot.git(project.repo, "worktree", "remove", "--force", str(path))
    _finish(project, store, pid, path, saved)
    return size


def cleanup(cfg: Config, store: Store, *, preview: bool = False) -> list[str]:
    limit = cfg.policy["worktree_limit"]
    days = cfg.policy["worktree_idle_days"]
    if (limit == "off" and not preview) or not cfg.project.get("repo_path"):
        return []
    cutoff = time() - days * 86400 if days != "off" else None
    home = cfg.instance_dir or cfg.db_path.parent
    project = Project.from_config(cfg, home)
    notes = []

    def kept(packet: dict, reason: str) -> None:
        if preview and packet["needs_idle"]:
            notes.append(f"{packet['handle']}: keep {packet['worktree']} ({reason})")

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
                kept(p, "cannot verify packet worktree path")
                continue
            last = _last(store, p["id"])
            if last and last["kind"] == "worktree_removed":
                continue
            if not path.exists() and not (last and last["kind"] == "worktree_snapshot"):
                continue
            if limit == "off":
                kept(p, "cleanup disabled by policy.worktree_limit")
            elif p["protected"]:
                kept(p, p["protected"])
            elif p["needs_idle"] and cutoff is None:
                kept(p, "policy.worktree_idle_days is off")
            elif p["needs_idle"] and not p["thread_id"]:
                kept(p, "thread activity unavailable (no thread ID)")
            else:
                candidates.append((p, path))
        ids = [p["thread_id"] for p, _ in candidates if p["thread_id"]]
        server = None
        states = {}
        if ids:
            try:
                server = stack.enter_context(closing(
                    codex_app.AppServer(implementer.app_server_argv(cfg), env={}, cwd=home)))
                server.initialize(timeout=10)
                states = codex_app.cleanup_threads(server, ids)
            except ERRORS as exc:
                if not preview:
                    raise
                notes.append(f"cleanup failed: cannot read thread activity: {exc}")
        recent = 0
        due = []
        for p, path in candidates:
            tid = p["thread_id"]
            idle_since = cutoff if p["needs_idle"] else None
            try:
                archived = _archive_state(states, tid, idle_since) if tid else False
            except KeepCheckout as exc:
                kept(p, str(exc))
                continue
            if not archived and not p["needs_idle"]:
                recent += 1
                if recent <= limit:
                    continue
            due.append((p, path, archived, idle_since))

        # Oldest first. A broken checkout must not starve the rest of the backlog.
        due.sort(key=lambda item: (item[0]["retry"] or 0, item[0]["updated_seq"]))
        attempts = 0
        for p, path, archived, idle_since in due:
            if attempts >= BATCH:
                if not preview:
                    break
                kept(p, "batch full, deferred to a later pass")
                continue
            pid = p["id"]
            try:
                with _exclusive(home, pid, preview):
                    if not _current(store, p):
                        raise KeepCheckout("packet changed")
                    size = _retire(project, store, p, path, server, archived, preview, idle_since)
                    action = "would remove" if preview else "removed"
                    reason = ""
                    if p["needs_idle"]:
                        unit = "day" if days == 1 else "days"
                        reason = f", thread and worktree idle for at least {days} {unit}"
                    notes.append(f"{p['handle']}: {action} {path} ({size} bytes{reason})")
            except LockBusy:
                kept(p, "busy session or packet lock")
                continue
            except KeepCheckout as exc:
                kept(p, str(exc))
                continue
            except ERRORS as exc:
                notes.append(f"{p['handle']}: cleanup failed: {exc}")
                if not preview:
                    store.append("worktree_cleanup_failed", actor=ACTOR, subject=pid,
                                 payload={"reason": str(exc)[:500]})
            attempts += 1
    return notes
