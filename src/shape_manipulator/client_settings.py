"""Journal a public settings save around the atomic replace and optional server restart."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from starlette.background import BackgroundTasks

from . import client_timing, config, inspection, launchd, server_restart, settings_batch
from .client_store import ClientStore, WriteRefused, WriteRequest
from .store import dumps


def _identity(path: Path) -> list:
    # Rename preserves the staged inode. Compare content too, so a subsequent
    # edit in place or a reused inode cannot be mistaken for our replacement.
    with path.open("rb") as file:
        info = os.fstat(file.fileno())
        return [info.st_dev, info.st_ino, hashlib.file_digest(file, "sha256").hexdigest()]


def _recover(registry: ClientStore, req: WriteRequest, path: Path, receipt: dict) -> tuple[int, dict]:
    if "after" not in receipt:
        return receipt["status"], receipt["body"]

    # Lost the owner between journaling the intent and recording the save.
    # No follow-on action could have started yet. Never execute one on retry.
    current = _identity(path)
    body = receipt["body"]
    if current == receipt["after"]:
        status = 200
    else:
        status = 409
        known = current == receipt["before"]
        body = {"error": "save_interrupted" if known else "save_unknown",
                "saved": False if known else None, "restart": body["restart"]}
    registry.record_settings(req, {"status": status, "body": body})
    return status, body


def save(registry: ClientStore, digest: bytes, req: WriteRequest, home: Path, data: dict, *,
         replay_only: bool = False,
         background: BackgroundTasks | None = None) -> tuple[int, dict]:
    path = (home / "config.toml").resolve()
    restart = data.get("restart", False)
    body = {"saved": True, "restart": "not_started" if restart else "not_requested"}

    def admit(staged: Path) -> None:
        # Validation can include slow provider calls. Check the live grant at
        # the last boundary before replacement, even for an unchanged save.
        intent = {"before": _identity(path), "after": _identity(staged), "body": body}
        if registry.request(digest, req, admit=True, settings=intent):
            raise WriteRefused(409, "request_conflict")

    with config.lock_config_directory(path.parent, wait=False):
        if prior := registry.request(digest, req):
            return _recover(registry, req, path, json.loads(prior["settings"]))
        if replay_only:
            # Reserve the ID under the same lock as admission, before validation
            # or staging. Even a late original can only read this result.
            missed = {"error": "request_not_received"}
            registry.request(digest, req, admit=True, settings={"status": 409, "body": missed})
            return 409, missed
        try:
            with config.edit_locked_config(path, before_save=admit) as doc:
                cfg = config.from_document(home / "config.toml", doc.unwrap())
                if not cfg.db_path.is_file():
                    raise WriteRefused(503, "project_unavailable")
                if inspection.client_public(data, cfg) != data:
                    raise WriteRefused(400, "invalid_request")
                view = settings_batch.confirmed_view(cfg, home, data["revision"])
                try:
                    edits = settings_batch.parse_batch(dumps(data["edits"]), cfg, view)
                    body["changed"], warning = settings_batch.stage_public(doc, cfg, home, edits)
                    if warning:
                        body["warning"] = warning
                    if body["changed"]:
                        body["notification"] = "not_started"
                    settings_batch.finalize(doc, home, edits)
                except ValueError:
                    raise WriteRefused(400, "invalid_request") from None
        except (settings_batch.StaleRevision, WriteRefused) as exc:
            if isinstance(exc, settings_batch.StaleRevision):
                status, error = 409, "stale_revision"
            elif exc.error == "invalid_request":
                status, error = exc.status, exc.error
            else:
                raise
            rejected = {"error": error}
            registry.request(digest, req, admit=True, settings={"status": status, "body": rejected})
            return status, rejected

        # Make the save independently discoverable before any external effect.
        # If the process dies, report uncertainty instead of repeating a restart.
        if body["changed"]:
            body["notification"] = "unknown"
        if restart:
            body["restart"] = "unknown"
        registry.record_settings(req, {"status": 200, "body": body})

    def notify():
        try:
            ok = settings_batch.notify_change(home, context="project.context_path" in edits)
        except (Exception, SystemExit):
            ok = False
        return "succeeded" if ok else "failed"

    if body["changed"]:
        if background is not None and not restart:
            def finish():
                result = {**body, "notification": notify()}
                registry.record_settings(req, {"status": 200, "body": result})

            background.add_task(finish)
            # The journal retains "unknown" until the task finishes, even
            # if the process exits before sending the response.
            return 200, {**body, "notification": "pending"}
        body["notification"] = notify()
    if restart:
        try:
            managed = home.resolve()
            with client_timing.measure("sm"):
                ok = launchd.job_installed(managed, "serve") and server_restart.restart_servers([managed], quiet=True) == 0
        except (Exception, SystemExit):
            ok = False
        body["restart"] = "succeeded" if ok else "failed"
    registry.record_settings(req, {"status": 200, "body": body})
    return 200, body
