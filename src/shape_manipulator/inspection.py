"""Bounded, read-only views of an instance for the chief."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from . import config
from .store import Store

MAX_EVENTS = 50
PAYLOAD_BYTES = 2048
MAX_LINES = 200
ARTIFACT_BYTES = 16 * 1024


def public_config(home: Path) -> dict:
    from .launchd import job_templates

    cfg = config.load(home / "config.toml")

    def public_text(value: Any, pattern: str = r"[\w./+~-]+") -> str | None:
        if value is None:
            return None
        if (not isinstance(value, str) or len(value) > 1024 or not re.fullmatch(pattern, value)
                or any(token and token in value for token in cfg.tokens.values())
                or re.search(r"(?<!\w)(?:gh[pousr]_|github_pat_|sk[-_]|xox[baprs]-|AKIA)[A-Za-z0-9_-]{12,}", value)):
            return "[redacted]"
        return value

    def agent(argv: list[str]) -> dict:
        # Commands can carry credentials in environment assignments, headers, URLs or scripts.
        executable = Path(argv[0]).name if argv and isinstance(argv[0], str) else ""
        if executable not in ("claude", "codex"):
            return {"harness": "custom"}
        result = {"harness": executable}
        if executable == "codex":
            if "app-server" in argv:
                result["harness"] = "codex app-server"
            elif "exec" in argv:
                result["harness"] = "codex exec"
        for i, arg in enumerate(argv):
            flag, sep, value = arg.partition("=")
            field = {"--model": "model", "-m": "model", "--effort": "reasoning_effort",
                     "--service-tier": "service_tier"}.get(flag)
            if field and (sep or i + 1 < len(argv)):
                result[field] = public_text(value if sep else argv[i + 1])
        return result

    local_path = r"[\w ./+~()-]+"
    repo_slug = r"[\w.-]+/[\w.-]+"
    agents = {role: agent(cfg.agents[role]) for role in config.DEFAULT_AGENTS}
    agents["chief"] = agent(["claude", *config.JUDGMENT_MODEL])
    policy = {}
    for key, default in config.DEFAULT_POLICY.items():
        if type(default) in (int, float, bool):
            value = cfg.policy[key]
            policy[key] = value if type(value) in (int, float, bool) else "[redacted]"
    policy["notify_command_configured"] = bool(cfg.policy.get("notify_command"))
    policy["lesson_issue_repo"] = public_text(cfg.policy["lesson_issue_repo"], repo_slug)
    settings = config.ImplementerSettings(cfg.implementer)
    return {
        "server": {"host": public_text(cfg.host, r"[\w.:\[\]-]+"), "port": cfg.port,
                   "db_path": public_text(str(cfg.db_path), local_path)},
        "project": {"name": public_text(cfg.name, local_path), "merge_policy": cfg.merge_policy,
                    "base_branch": public_text(cfg.base_branch), "transition": bool(cfg.project.get("transition")),
                    "github": public_text(cfg.project.get("github"), repo_slug),
                    "repo_path": public_text(cfg.project.get("repo_path"), local_path),
                    "worktree_root": public_text(cfg.project.get("worktree_root") or str(home / "worktrees"), local_path)},
        "agents": agents,
        "implementer": {key: public_text(settings.values.get(key)) for key in config.IMPLEMENTER_KEYS},
        "implementer_overrides": {
            key: {"until": until.isoformat(), "pinned": public_text(settings.pins.get(key))}
            for key, until in settings.expiries.items()
        },
        "policy": policy,
        "timer_seconds": {role: job["StartInterval"] for role, job in job_templates(cfg).items()
                          if "StartInterval" in job},
    }


def event_page(store: Store, kinds: list[str], subject: str | None, after: int, limit: int) -> dict:
    # Limit what leaves SQLite even when a single wiki event contains an entire rebuild.
    sql = """SELECT seq, ts, kind,
                    CASE WHEN length(actor)>512 THEN substr(actor,1,512)||'…' ELSE actor END AS actor,
                    CASE WHEN length(subject)>1024 THEN substr(subject,1,1024)||'…' ELSE subject END AS subject,
                    substr(CAST(payload AS BLOB),1,?) AS payload FROM events WHERE seq > ?"""
    params: list[Any] = [PAYLOAD_BYTES + 1, after]
    if kinds:
        sql += " AND kind IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(kinds))
    if subject is not None:
        sql += " AND subject = coalesce((SELECT id FROM packets WHERE handle = ?), ?)"
        params.extend([subject.lower(), subject])
    rows = store.query(sql + " ORDER BY seq LIMIT ?", [*params, limit + 1])
    events = []
    for row in rows[:limit]:
        event = dict(row)
        raw = event["payload"]
        if len(raw) > PAYLOAD_BYTES:
            event["payload"] = {"preview_json": raw[:PAYLOAD_BYTES].decode("utf-8", errors="ignore")}
            event["payload_truncated"] = True
        else:
            event["payload"] = json.loads(raw)
        events.append(event)
    return {"events": events, "next_after": events[-1]["seq"] if len(rows) > limit else None}


def _read_artifact(directory: int, run_id: str, suffix: str, *,
                   tail_lines: int | None = None) -> tuple[str | list[str] | None, bool]:
    if not isinstance(run_id, str) or not re.fullmatch(r"run_[0-9A-HJKMNP-TV-Z]{26}", run_id):
        return None, False
    try:
        fd = os.open(run_id + suffix, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return None, False
            size = info.st_size
            if tail_lines is None:
                if size <= ARTIFACT_BYTES:
                    return os.pread(fd, size, 0).decode("utf-8", errors="replace"), False
                # The PR target and merge instruction are at the end of the kickoff.
                half = ARTIFACT_BYTES // 2
                excerpt = os.pread(fd, half, 0) + b"\n[... omitted ...]\n" + os.pread(fd, half, size - half)
                return excerpt.decode("utf-8", errors="replace"), True
            tail = os.pread(fd, ARTIFACT_BYTES, max(0, size - ARTIFACT_BYTES))
            lines = tail.decode("utf-8", errors="replace").splitlines()
            return lines[-tail_lines:], size > ARTIFACT_BYTES or len(lines) > tail_lines
        finally:
            os.close(fd)
    except OSError:
        return None, False


def handoff_run(store: Store, home: Path, packet: dict, lines: int) -> dict:
    view = {"packet_id": packet["id"], "execution": packet["execution"], "run_id": packet["run_id"],
            "instructions_run_id": None, "instructions": None, "log_tail": None,
            "instructions_truncated": False, "log_truncated": False}
    if packet["execution"] != "handoff":
        return view
    # A failed thread/start can leave a run log and run_recorded without a run_started.
    latest = store.query_one(
        "SELECT json_extract(payload,'$.run_id') FROM events WHERE subject=? AND (kind IN ('run_started','run_resumed')"
        " OR (kind='run_recorded' AND json_extract(payload,'$.role')='implementer')) ORDER BY seq DESC LIMIT 1",
        (packet["id"],))
    job = packet.get("restack_job") or {}
    if job.get("stage") == "agent":
        view["run_id"] = job["run_id"]
    elif latest:
        view["run_id"] = latest[0]
    if not view["run_id"]:
        return view
    kickoff = store.query_one(
        "SELECT json_extract(payload,'$.run_id') FROM events WHERE subject=? AND kind='run_started'"
        " AND json_extract(payload,'$.resumed') IS NOT 1 ORDER BY seq DESC LIMIT 1", (packet["id"],))
    view["instructions_run_id"] = kickoff[0] if kickoff else None
    try:
        directory = os.open(home / "runs", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return view
    try:
        if kickoff:
            view["instructions"], view["instructions_truncated"] = _read_artifact(directory, kickoff[0], ".kickoff.txt")
        view["log_tail"], view["log_truncated"] = _read_artifact(directory, view["run_id"], ".log", tail_lines=lines)
    finally:
        os.close(directory)
    return view
