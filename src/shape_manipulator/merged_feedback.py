"""Read-only questions for the original implementer after harvest."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryFile

from . import agents, chief_copy, codex_app, feedback_reply, implementer, pr_feedback
from .config import Config, load
from .core import Core
from .dispatch import CommandError, Project, run_cmd
from .ids import new_id
from .restack import Restack
from .store import Event, Store


@contextmanager
def _exclusive(home: Path, pid: str):
    # Take the terminal session lock first, in the same order as attach and link.
    with (agents.locked(home, f"attach-{pid}") as terminal,
          implementer.thread_lock(home, pid, wait=False) as thread,
          implementer.join_lock(home, pid, worktree=False, wait=False),
          agents.locked(home, f"implementer-{pid}") as worker):
        yield (terminal.f.fileno(), thread.f.fileno(), worker.f.fileno())


def queue(cfg: Config, stack: Restack, packet: dict, message: str) -> Event:
    pid = packet["id"]
    with _exclusive(stack.home, pid):
        p = Core(stack.store)._packet(pid)
        pr_feedback._check_available(p)
        try:
            previous = codex_app.latest_completed_turn(implementer.app_server_argv(cfg), stack.home, p["thread_id"])
        except (codex_app.AppServerError, OSError, KeyError, TypeError):
            raise CommandError("No resumable Codex thread with an idle turn history for this merged hand-off") from None
        # Harvest can observe a merge directly, without ever recording an open
        # head branch. Resolve the recorded URL by number in this repository.
        pr = json.loads(stack.gh(p["pr_url"], "view", "--json", "url,state,mergeCommit"))
        commit = (pr.get("mergeCommit") or {}).get("oid")
        if (pr.get("url") != p["pr_url"] or pr.get("state") != "MERGED"
                or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit or "")):
            raise CommandError("Could not confirm the recorded PR and its merge commit")
        job = {"kind": "feedback", "merged": True, "stage": "queued", "run_id": new_id("run"),
               "pr_url": p["pr_url"], "base_commit": commit, "previous_turn": previous}
        return stack.store.append("pr_feedback_requested", actor=stack.actor, subject=pid,
                                  payload={"message": message, "job": job})


def _fingerprint(root: Path) -> str:
    """Include ignored files, symlinks, the detached HEAD, index and all private refs."""
    digest = hashlib.sha256()

    def visit(path: Path) -> None:
        mode = path.lstat().st_mode
        digest.update(os.fsencode(path.relative_to(root)) + b"\0" + mode.to_bytes(4))
        if stat.S_ISDIR(mode):
            for child in sorted(path.iterdir()):
                visit(child)
        elif stat.S_ISREG(mode):
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
        elif stat.S_ISLNK(mode):
            digest.update(os.fsencode(os.readlink(path)) + b"\0")
        else:
            raise CommandError("Unexpected file in merged checkout")

    visit(root)
    return digest.hexdigest()


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _inspect(cfg: Config, stack: Restack, p: dict, wt: Path, pass_fds: tuple[int, ...]) -> None:
    job = p["restack_job"]
    result = None
    try:
        if not job.get("sending"):
            chief_copy.private_checkout(wt, stack.project.repo.resolve(), job["base_commit"], fetch_missing=True)
            job["fingerprint"] = _fingerprint(wt)
        prompt = pr_feedback.prompt(stack.store, job, auto=False)
        plan = agents.plan_implementer(cfg, stack.home, p, wt, {"reply": prompt, "run_id": job["run_id"]})
        plan.base_commit, plan.context_version = job["base_commit"], job["context_version"]
        plan.reply = pr_feedback.reply_turn(stack, p, job)
        plan.defer_answer = "Explain the limits of what you can check in your reply. Change nothing."
        settings = implementer.resume_settings(cfg, stack.store, stack.home, p, plan)
        codex_app.set_thread_archived(plan.argv, stack.home, p["thread_id"], archived=False, any_cwd=True)
        result = agents.execute_app_thread(plan, git_dirs=[], network_access=False, settings=settings, pass_fds=pass_fds)
        if not result.turn_id:
            job["error"] = result.text or "Codex resume failed"
        else:
            outcome, reply = feedback_reply.parse(result.text, merged=True)
            job.update(outcome=outcome, reply=reply)
            if result.exit_code:
                job["error"] = "Read-only feedback turn failed"
            elif not outcome:
                job["error"] = "Missing or unreadable read-only feedback outcome or reply"
    except codex_app.AppServerDisconnected:
        if job.get("sending"):
            raise  # Recover the checkout, client ID and turn on the next pass.
        job["error"] = "Codex disconnected before the read-only turn could start"
    except (CommandError, codex_app.AppServerError, OSError, ValueError) as exc:
        job["error"] = str(exc) or "Could not start read-only feedback"
    except (KeyError, TypeError, AttributeError):
        job["error"] = "Could not verify Codex settings or the read-only thread"
    if job.get("fingerprint"):
        try:
            if _fingerprint(wt) != job["fingerprint"]:
                job["error"] = "The merged checkout or its Git data (including refs) changed during read-only feedback"
        except (CommandError, OSError):
            job["error"] = "The merged checkout or its Git refs disappeared or could not be verified"

    # Persist the reply and verification together before deleting the evidence.
    # Recovery after this point retries only cleanup and archiving.
    job["checked"] = True
    with stack.store.transaction():
        if result is not None:
            agents.record(stack.store, plan, result)
        stack.store.append("pr_feedback_progress", actor=stack.actor, subject=p["id"], payload={"job": job})


def resolve(cfg: Config, stack: Restack, pid: str) -> str:
    with _exclusive(stack.home, pid) as pass_fds:
        p = Core(stack.store)._packet(pid)
        job = p["restack_job"] or {}
        if (p["state"] != "merged" or p["joined"] or p["execution"] != "handoff" or p["harness"] != "codex"
                or not job.get("merged") or job.get("stage") != "agent"):
            return "Read-only feedback deferred"
        wt = stack.home.resolve() / f".feedback-{job['run_id']}"
        if not job.get("checked"):
            try:
                _inspect(cfg, stack, p, wt, pass_fds)
            except codex_app.AppServerDisconnected:
                return "Read-only feedback will reconnect to the original turn"
        try:
            _remove(wt)
            codex_app.set_thread_archived(implementer.app_server_argv(cfg), stack.home, p["thread_id"],
                                          archived=True, any_cwd=True)
        except (OSError, codex_app.AppServerError) as exc:
            return f"Read-only feedback will retry cleanup and archiving: {exc}"
        return pr_feedback.finish(stack, p, job, reason=job.get("error"))


def supervise(home: Path, pid: str, actor: str) -> str:
    """Codex interrupts the turn on stdin EOF. Give the worker its own session."""
    # An anonymous file stays writable if the dispatcher disappears.
    with TemporaryFile(mode="w+") as output:
        proc = subprocess.run(
            [sys.executable, "-I", "-m", __name__, str(home), pid, actor],
            stdin=subprocess.DEVNULL, stdout=output, start_new_session=True)
        if proc.returncode:
            return f"{pid}: read-only feedback worker exited {proc.returncode}. Dispatch will check the receipt."
        output.seek(0)
        return output.read().strip()


if __name__ == "__main__":
    home, pid, actor = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    cfg = load(home / "config.toml")
    with closing(Store(cfg.db_path)) as store:
        try:
            print(resolve(cfg, Restack(Project.from_config(cfg, home), store, home, run_cmd, actor), pid))
        except agents.LockBusy:
            print(f"{pid}: another worker owns the thread")
