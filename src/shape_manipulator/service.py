"""Explicit deploys of one local, project-owned LaunchAgent per instance."""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tarfile
import time
from concurrent.futures import Future
from functools import partial
from pathlib import Path
from tempfile import TemporaryFile
from threading import Thread
from typing import BinaryIO
from urllib.parse import SplitResult
from uuid import uuid4

from . import agents, launchd
from .config import Config
from .dispatch import CommandError, Project, run_cmd
from .inspection import open_readonly
from .service_runbook import RELEASE, SERVICE_LOG, SNAPSHOT, Runbook, current, prepare, release_dir
from .store import Event, Store

KEEP_RELEASES = 3
COMMIT = re.compile(r"[0-9a-fA-F]{4,64}")


class ServiceError(RuntimeError):
    """A service operation failed. Safe to display without command lines or log contents."""


def _latest(store: Store, *kinds: str, manual: bool = False) -> dict:
    sql = "SELECT seq, kind, actor, ts, payload FROM events WHERE subject='service' AND ledger='service'"
    if manual:
        sql += " AND actor != 'system:service'"
    if kinds:
        sql += f" AND kind IN ({','.join('?' * len(kinds))})"
    row = store.query_one(sql + " ORDER BY seq DESC LIMIT 1", kinds)
    if row is None:
        return {}
    return {"seq": row["seq"], "kind": row["kind"], "actor": row["actor"], "ts": row["ts"],
            **json.loads(row["payload"])}


def history(store: Store) -> dict:
    """Event-only view for the chief and board. Never run launchctl or project code here."""
    last = _latest(store)
    deploy = _latest(store, "service_deploy_started", "service_deploy_succeeded", "service_deploy_failed")
    active = _latest(store, "service_deploy_succeeded", "service_rolled_back")
    return {
        "current": active.get("release"), "previous": active.get("previous"),
        "last_deploy": deploy or None, "last_event": last or None,
        "needs_you": last.get("kind", "").endswith("_failed") or bool(last.get("automatic")),
    }


def describe(status: dict) -> str:
    def outcome(event: dict) -> str:
        if event["kind"] == "service_rolled_back" and not event.get("release"):
            return "stopped (no prior release)"
        text = event["kind"].removeprefix("service_").replace("_", " ")
        if event.get("automatic"):
            text = "automatically " + text
        if event.get("release") and event["release"] != status["current"]:
            text += f" {event['release']}"
        if event.get("step"):
            text += f" at {event['step']} ({event['reason']})"
        return text

    deploy, last = status["last_deploy"], status["last_event"]
    parts = [f"current {status['current'] or 'none'}", f"previous {status['previous'] or 'none'}",
             f"last {outcome(deploy)} at {deploy['ts'][:19]}Z" if deploy else "no deploys"]
    if last and last != deploy:
        parts.append(outcome(last))
    return " · ".join(parts)


def _revision(project: Project, requested: str | None) -> str:
    if requested is not None and not COMMIT.fullmatch(requested):
        raise ServiceError("--commit requires a commit SHA")
    git = partial(run_cmd, cwd=project.repo, timeout=180)
    try:
        tip = project.fetch_base(partial(run_cmd, timeout=180))
    except CommandError as exc:
        raise ServiceError(f"could not fetch origin/{project.base}") from exc
    if requested is None:
        return tip
    try:
        sha = git(["git", "--no-replace-objects", "rev-parse", "--verify", requested + "^{commit}"]).strip()
        if not sha.startswith(requested.lower()):
            raise ServiceError("expected a commit SHA")
        git(["git", "--no-replace-objects", "merge-base", "--is-ancestor", sha, tip])
    except CommandError as exc:
        raise ServiceError(f"unknown commit or not on origin/{project.base}") from exc
    return sha


def _subject(project: Project, sha: str) -> str:
    try:
        text = run_cmd(["git", "--no-replace-objects", "log", "-1", "--format=%s", sha, "--"],
                       cwd=project.repo, timeout=5)
        return " ".join(text.split())[:200]
    except (CommandError, OSError, subprocess.TimeoutExpired, UnicodeError):
        return ""  # A missing description must not change the deploy.


def _checkout(project: Project, sha: str, release: Path) -> None:
    # Use the committed tree only. No worktree registration, hooks or shared index.
    with TemporaryFile() as archive:
        subprocess.run(["git", "--no-replace-objects", "archive", "--format=tar", sha], cwd=project.repo,
                       stdout=archive, stderr=subprocess.PIPE, check=True, timeout=180)
        archive.seek(0)
        with tarfile.open(fileobj=archive) as source:
            source.extractall(release, filter="data")


def _switch(root: Path, release: Path | None) -> None:
    link = root / "current"
    if release is None:
        link.unlink()
        return
    release_dir(root, release.name)
    pending = root / f".current-{uuid4().hex}"
    pending.symlink_to(release.relative_to(root), target_is_directory=True)
    try:
        pending.replace(link)
    finally:
        pending.unlink(missing_ok=True)


def _run(argv: list[str], release: Path, book: Runbook, log: BinaryIO, timeout: float | None = None) -> None:
    with subprocess.Popen(argv, cwd=release, env=book.environment(release), stdin=subprocess.DEVNULL,
                          stdout=log, stderr=subprocess.STDOUT, start_new_session=True) as proc:
        try:
            code = proc.wait(timeout=timeout)
        except BaseException:
            # A probe or migration may itself spawn children.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
    if code:
        raise ServiceError(f"command exited with status {code}")


def _probe(url: SplitResult, timeout: float) -> None:
    # Avoid proxy settings, redirects and DNS for a strictly local check.
    host = "::1" if url.hostname == "::1" else "127.0.0.1"
    conn = http.client.HTTPConnection(host, url.port, timeout=timeout)
    try:
        target = (url.path or "/") + ("?" + url.query if url.query else "")
        conn.request("GET", target)
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                raise ServiceError(f"HTTP {response.status}")
    finally:
        conn.close()


def _reason(error: BaseException) -> str:
    if isinstance(error, KeyboardInterrupt):
        return "interrupted"
    if isinstance(error, (subprocess.TimeoutExpired, TimeoutError)):
        return "timed out"
    if isinstance(error, subprocess.CalledProcessError):
        return f"exit status {error.returncode}"
    if isinstance(error, OSError):
        return error.strerror or "OS error"
    if isinstance(error, (ServiceError, ValueError)):
        return str(error)
    return type(error).__name__


class Service:
    def __init__(self, cfg: Config, store: Store, *, actor: str = "human:service"):
        if not cfg.service_runbook:
            raise ValueError("No managed service. Configure [service] runbook in config.toml")
        self.cfg = cfg
        self.store = store
        self.actor = actor
        self.runbook = cfg.service_runbook
        self.home = (cfg.instance_dir or cfg.db_path.parent).resolve()
        self.root = self.home / "service"
        self.log = self.home / SERVICE_LOG
        self.target = f"gui/{os.getuid()}/{launchd.job_label(self.home, 'service')}"

    def _job(self, timeout: float = 5) -> tuple[bool, bool]:
        result = subprocess.run(["launchctl", "print", self.target], capture_output=True, text=True, timeout=timeout)
        loaded = result.returncode == 0
        return loaded, loaded and bool(re.search(r"^\s*state = running\s*$", result.stdout or "", re.M))

    def status(self) -> dict:
        with self.store.transaction():
            status = history(self.store)
            # A failed manual rollback and its automatic recovery commit together.
            status["last_action"] = _latest(self.store, manual=True) or None
            target = _latest(self.store, "service_deploy_started", "service_deploy_target")
            status["deploy_target"] = target if target.get("kind") == "service_deploy_target" else None
        active = current(self.root)
        status["current"] = active.name if active else None
        status["loaded"], status["running"] = self._job()
        return status

    def logs(self, lines: int = 40, *, max_bytes: int | None = None) -> str:
        if lines < 0:
            raise ValueError("-n must be nonnegative")
        if not lines:
            return ""
        try:
            with open_readonly(self.log) as fd:
                if max_bytes is None:
                    return subprocess.run(["tail", "-n", str(lines)], stdin=fd, capture_output=True,
                                          text=True, errors="replace", check=True).stdout
                start = max(0, os.fstat(fd).st_size - max_bytes)
                tail = os.pread(fd, max_bytes, start).decode("utf-8", errors="replace").splitlines(keepends=True)
                marker = "[... log truncated ...]\n" if start and len(tail) <= lines else ""
                return marker + "".join(tail[-lines:])
        except FileNotFoundError:
            return ""

    def deploy(self, commit: str | None = None, *, background: bool = False) -> dict:
        return self._change("deploy", commit, background)

    def restart(self, *, background: bool = False) -> dict:
        return self._change("restart", None, background)

    def rollback(self, *, background: bool = False) -> dict:
        return self._change("rollback", None, background)

    def _record(self, kind: str, **payload) -> Event:
        if release := payload.get("release"):
            payload["commit"] = release.split("-")[0]
        actor = "system:service" if payload.get("automatic") else self.actor
        return self.store.append("service_" + kind, subject="service", actor=actor, payload=payload)

    def _kick(self) -> None:
        subprocess.run(["launchctl", "kickstart", "-k", self.target], check=True, capture_output=True, timeout=60)

    def _healthy(self, release: Path, book: Runbook, log: BinaryIO) -> None:
        deadline = time.monotonic() + book.timeout
        reason = "timed out"
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                if isinstance(book.health, list):
                    _run(book.health, release, book, log, remaining)
                else:
                    _probe(book.health, remaining)
                remaining = deadline - time.monotonic()
                if remaining > 0 and self._job(min(5, remaining))[1]:
                    return
                reason = "LaunchAgent is not running"
            except (OSError, ServiceError, http.client.HTTPException, subprocess.TimeoutExpired) as exc:
                reason = _reason(exc)
            time.sleep(min(0.25, max(0, deadline - time.monotonic())))
        raise ServiceError(f"health check failed after {book.timeout:g}s: {reason}")

    def _recover(self, old: Path | None, previous: str | None, log: BinaryIO) -> tuple[str, dict]:
        step = "switch"
        try:
            _switch(self.root, old)
            # With no previous release the launcher exits and KeepAlive is inactive.
            step = "restart"
            self._kick()
            if old is None:
                return "rolled_back", {"release": None, "previous": None}
            step = "health"
            self._healthy(old, Runbook.read(old), log)
            return "rolled_back", {"release": old.name, "previous": previous}
        except (Exception, KeyboardInterrupt) as exc:
            return "rollback_failed", {"release": old.name if old else None, "step": step, "reason": _reason(exc)}

    def _change(self, action: str, commit: str | None, background: bool) -> dict:
        if not background:
            return self._run_locked(action, commit)

        # The worker owns the same nonblocking lock as the CLI for the entire
        # operation. Acknowledge only after acquiring it and committing the start.
        ready: Future[dict] = Future()

        def run() -> None:
            try:
                self._run_locked(action, commit, ready)
            except Exception as exc:
                if not ready.done():
                    ready.set_exception(exc)
                elif not isinstance(exc, ServiceError):  # _failed already recorded and notified
                    logging.getLogger(__name__).exception("Service worker failed")

        Thread(target=run, name=f"service-{action}", daemon=False).start()
        return ready.result()

    def _run_locked(self, action: str, commit: str | None, ready: Future[dict] | None = None) -> dict:
        with agents.locked(self.home, "service"):
            prepare(self.root)
            if self.log.is_symlink() or (self.log.exists() and (
                    not self.log.is_file() or self.log.stat().st_nlink != 1)):
                raise ValueError("Invalid service log")
            with self.log.open("ab", buffering=0) as log:
                return self._apply(action, commit, log, ready)

    def _failed(self, action: str, release: Path | None, step: str, reason: str,
                recovery: tuple[str, dict] | None) -> ServiceError:
        message = f"{action} failed at {step}: {reason}"
        with self.store.transaction():
            self._record(action + "_failed", release=release.name if release else None, step=step, reason=reason)
            if recovery:
                kind, details = recovery
                self._record(kind, automatic=True, **details)
                if kind == "rollback_failed":
                    message += f" · automatic rollback failed at {details['step']}: {details['reason']}"
                elif details["release"]:
                    message += f" · automatically rolled back to {details['release']}"
                else:
                    message += " · no prior release, stopped"
        agents.notify(self.cfg, f"{self.cfg.name}: service needs you", message)
        return ServiceError(message)

    def _apply(self, action: str, commit: str | None, log: BinaryIO, ready: Future[dict] | None) -> dict:
        old = release = None
        previous = None
        switched = False
        warnings = []
        step = "prepare"
        if action == "deploy":
            requested = commit if commit and COMMIT.fullmatch(commit) else None
            started = self._record("deploy_started", requested_commit=requested)
        elif ready is not None:
            started = self._record(action + "_started")
        if ready is not None:
            ready.set_result({"state": "started", "action": action, "seq": started.seq})
        try:
            old = current(self.root)
            active = _latest(self.store, "service_deploy_succeeded", "service_rolled_back")
            previous = active.get("previous")
            if not launchd.job_installed(self.home, "service") or not self._job()[0]:
                raise ServiceError("run sm install-launchd to load the service job")
            if active.get("release") != (old.name if old else None):
                # The process may have been killed between switch and confirmation.
                # Never promote that candidate to the next rollback target.
                if action != "rollback":
                    raise ServiceError("unconfirmed current release, run sm service rollback")
                release = release_dir(self.root, active["release"]) if active.get("release") else None
                kind, result = self._recover(release, previous, log)
                if kind == "rollback_failed":
                    step = result["step"]
                    raise ServiceError(result["reason"])
                self._record(kind, **result)
                return {**result, "warnings": []}
            if action == "deploy":
                step = "commit"
                project = Project.from_config(self.cfg, self.home)
                sha = _revision(project, commit)
                if ready is not None:
                    self._record("deploy_target", commit=sha, commit_subject=_subject(project, sha))
                step = "checkout"
                candidate = self.root / "releases" / f"{sha}-{started.seq}"
                candidate.mkdir(mode=0o700)
                release = candidate
                _checkout(project, sha, release)
                step = "runbook"
                book = Runbook.read(release, self.runbook)
                # Reserve the snapshot before allowing the project to change any data.
                if Path(self.runbook) != Path(SNAPSHOT):
                    with (release / SNAPSHOT).open("xb") as snapshot:
                        snapshot.write((release / self.runbook).read_bytes())
                step = "build"
                log.write(f"\nBuilding {release.name}\n".encode())
                _run(book.build, release, book, log)
                for index, (command, blocking) in enumerate(book.pre_deploy, 1):
                    step = f"pre_deploy[{index}]"
                    try:
                        _run(command, release, book, log)
                    except (OSError, ServiceError) as exc:
                        if blocking:
                            raise
                        warnings.append(f"{step}: {_reason(exc)}")
                step = "runbook"
                if Runbook.read(release) != book:
                    raise ServiceError("the project changed the saved runbook")
            else:
                if old is None:
                    raise ServiceError("no current release")
                if action == "rollback" and not previous:
                    raise ServiceError("no previous release")
                release = release_dir(self.root, previous) if action == "rollback" else old
                step = "runbook"
                book = Runbook.read(release)
            if release != old:
                step = "switch"
                _switch(self.root, release)
                switched = True
            step = "restart"
            self._kick()
            step = "health"
            self._healthy(release, book, log)
            step = "record"
            result = {"release": release.name, "previous": old.name if switched and old else previous,
                      "warnings": warnings}
            kind = {"deploy": "deploy_succeeded", "rollback": "rolled_back", "restart": "restarted"}[action]
            self._record(kind, **result)
        except (Exception, KeyboardInterrupt) as exc:
            recovery = self._recover(old, previous, log) if switched else None
            raise self._failed(action, release, step, _reason(exc), recovery) from exc
        if action == "deploy":
            try:
                self._prune(release.name, result["previous"])
            except (OSError, ServiceError, ValueError) as exc:
                warnings.append(f"could not prune old releases: {_reason(exc)}")
        return result

    def _prune(self, active: str, previous: str | None) -> None:
        keep = {active}
        if previous:
            keep.add(previous)
        directory = self.root / "releases"
        if directory.resolve() != directory or current(self.root) != directory / active:
            raise ServiceError("Service directories changed during deploy")
        # Only remove directories created by recorded deploys. Never infer
        # ownership or age from a name, mtime or files written by the app.
        names = {p.name for p in directory.iterdir() if RELEASE.fullmatch(p.name)}
        if len(names) <= KEEP_RELEASES:
            return
        rows = self.store.query("""
            SELECT json_extract(payload, '$.release') AS release FROM events
            WHERE kind IN ('service_deploy_succeeded', 'service_deploy_failed') ORDER BY seq DESC
        """)
        for row in rows:
            name = row["release"]
            if name not in names or name in keep:
                continue
            path = directory / name
            if path.is_symlink() or not path.is_dir():
                continue
            if len(keep) < KEEP_RELEASES:
                keep.add(name)
            else:
                shutil.rmtree(path)
