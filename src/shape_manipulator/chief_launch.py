"""Point-in-time diagnostics for one interactive chief launch."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, nullcontext
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from uuid import UUID, uuid4

from . import chief_copy, chief_usage, inspection
from .chief_timing import Timings
from .config import Config
from .dispatch import CommandError
from .store import Store, dumps, now_iso

HOST_RELOAD = "The mini reloads Chief automatically at the next idle point, after the turn and all approvals finish."


@dataclass(frozen=True)
class Session:
    kind: str
    id: str
    resume_arg: str | None

    @classmethod
    def select(cls, home: Path, *, continue_session: bool = False, resume: str | None = None) -> Session:
        if continue_session:
            transcript = chief_usage.latest_conversation(home)
            if transcript:
                return cls("continue", transcript.stem, str(transcript))
            return cls("continue", str(uuid4()), None)
        if resume is not None:
            return cls("resume", resume, resume)
        return cls("fresh", str(uuid4()), None)


def _probe(argv: list[str], *, cwd: Path | None = None) -> str:
    try:
        proc = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=1, check=True)
        return proc.stdout.decode(errors="replace").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


@dataclass(frozen=True)
class SessionCheck:
    status: str
    source: str | None = None
    stop_id: str | None = None
    interactive: bool = False

    def recovery(self, session_id: str, instance: str, *, hosted: bool = False) -> str:
        if hosted:
            return HOST_RELOAD
        relaunch = shlex.join(["sm", "-i", instance, "chief", "--continue"])
        if self.interactive:
            return f"Enter /exit in that session, then run `{relaunch}`."
        return f"Run `claude stop {self.stop_id or session_id}`, then `{relaunch}`."


def _listed_session(uid: str, cwd: Path) -> SessionCheck | None:
    try:
        rows = json.loads(_probe(["claude", "agents", "--json"], cwd=cwd))
    except (ValueError, RecursionError):
        return None
    if not isinstance(rows, list):
        return None
    complete = True
    interactive = False
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("sessionId"), str):
            complete = False
            continue
        if row["sessionId"].lower() != uid:
            continue
        if row.get("kind") == "interactive":
            interactive = True
            continue
        if row.get("kind") == "background":
            # Claude stop takes the background job's short id, not the conversation UUID.
            job = row.get("id")
            stop_id = job if isinstance(job, str) and re.fullmatch(r"[0-9a-f]{8}", job) else None
            return SessionCheck("running", "claude_agents", stop_id=stop_id)
        complete = False
    if interactive:
        return SessionCheck("running", "claude_agents", interactive=True)
    return SessionCheck("not_running", "claude_agents") if complete else None


def session_check(session_id: str, cwd: Path, resume_arg: str | None = None) -> SessionCheck:
    try:
        uid = str(UUID(session_id))
    except ValueError:
        return SessionCheck("unknown")  # A free-form --resume value need not identify one session.
    listed = _listed_session(uid, cwd)
    if listed is not None:
        return listed

    # ps flattens argv. Look only for an explicit session selector on a Claude
    # process. Never put a process's arguments (or probe stderr) in diagnostics.
    processes = _probe(["/bin/ps", "-ww", "-U", str(os.getuid()), "-o", "ucomm=,args="])
    if not processes:
        return SessionCheck("unknown")
    targets = [uid, rf"/(?:\S*/)?{uid}\.jsonl"]
    if resume_arg and Path(resume_arg).is_absolute():
        targets.append(re.escape(resume_arg))
    resume = re.compile(rf"(?:^|\s)(?:--resume|-r)(?:=|\s+)(?:{'|'.join(targets)})(?=\s|$)")
    assigned = re.compile(rf"(?:^|\s)--session-id(?:=|\s+){uid}(?=\s|$)")
    for line in processes.splitlines():
        fields = line.split(None, 1)
        if len(fields) != 2:
            continue
        name, argv = fields
        # The native distribution installs claude as a symlink to a version-named executable.
        native = (re.fullmatch(r"\d+\.\d+\.\d+", name)
                  and re.match(rf"(?:\S*/)?claude\s|\S*/claude/versions/{re.escape(name)}\s", argv))
        node_cli = name == "node" and re.match(r"\S+\s+\S*/(?:@anthropic-ai/claude-code/cli\.js|bin/claude)\s", argv)
        if not (name == "claude" or native or node_cli):
            continue
        if assigned.search(argv) or (resume.search(argv) and "--fork-session" not in argv.split()):
            return SessionCheck("running", "ps")
    return SessionCheck("not_running", "ps")


def _parents() -> list[str]:
    # ucomm is the kernel's process name. Command lines may contain credentials.
    processes = {}
    for line in _probe(["/bin/ps", "-A", "-o", "pid=,ppid=,ucomm="]).splitlines():
        fields = line.split(None, 2)
        if len(fields) == 3:
            processes[fields[0]] = (fields[1], fields[2])
    pid = str(os.getppid())
    names = []
    while pid in processes and len(names) < 20:
        pid, name = processes.pop(pid)
        names.append(Path(name).name)
    return names


def _publish_error(exc: Exception) -> str:
    # Git stderr can include authenticated URLs. Persist only known diagnostics.
    if isinstance(exc, OSError) and exc.errno:
        return os.strerror(exc.errno)
    message = str(exc)
    if isinstance(exc, CommandError):
        if "couldn't find remote ref" in message:
            return "Remote ref not found"
        if "authentication failed" in message.lower():
            return "Git authentication failed"
        for command in ("fetch", "rev-parse", "clone"):
            if message.startswith(f"git {command} "):
                return f"git {command} failed"
        return "Git checkout failed"
    if message == "configure [project] repo_path in config.toml":
        return "Missing project.repo_path"
    return "Invalid chief checkout configuration"


def _code_copy(home: Path, publication: dict[str, str] | None) -> dict:
    link = chief_copy.current(home)
    if publication:
        return {"path": str(link), "exists": True, "target": publication["target"], "commit": publication["commit"]}
    # A skipped or failed publish can leave an earlier checkout.
    target = None
    commit = None
    try:
        if link.is_symlink():
            slot = link.readlink()
            checkout = link.parent / slot
            target = str(checkout)
            head_file = checkout / ".git/HEAD"
            if (slot in chief_copy.CHECKOUT_SLOTS and not link.parent.is_symlink() and not checkout.is_symlink()
                    and not head_file.parent.is_symlink() and not head_file.is_symlink() and head_file.is_file()):
                with head_file.open("rb") as f:
                    head = f.read(66).strip()
                if re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", head):
                    commit = head.decode()
    except OSError:
        pass
    return {"path": str(link), "exists": link.is_dir(), "target": target, "commit": commit}


def build(cfg: Config, home: Path, session: Session, allow_bash: bool,
          publication: dict[str, str] | None, publish_error: Exception | None,
          check: SessionCheck = SessionCheck("not_checked"), *, hosted: bool = False, timings: Timings | None = None) -> dict:
    cwd = chief_copy.launch_dir(home, allow_bash)
    launched_at = now_iso()

    def public(value: str, pattern: str = r"[\w ./+~()\-]+") -> str:
        if (not re.fullmatch(pattern, value) or not value.isprintable() or len(value) > 4096
                or any(secret and secret in value for secret in cfg.tokens.values())
                or re.search(inspection.TOKEN_PATTERN, value)
                or re.search(r"(?:[A-Za-z0-9_\-]{32,}|(?i:\bbearer\s))", value)):
            return "[redacted]"
        return value

    # A PATH entry can be relative to the child's working directory.
    search = os.environ.get("PATH", os.defpath)
    claude = shutil.which("claude", path=os.pathsep.join(str(cwd / entry) for entry in search.split(os.pathsep)))

    def probe():
        output = _probe([claude, "--version"], cwd=cwd) if claude and cwd.is_dir() and not cwd.is_symlink() else ""
        match = re.fullmatch(r"(\d{1,5}\.\d{1,5}\.\d{1,5})(?: \(Claude Code\))?", output)
        return (match[1] if match else "unknown"), [public(name) for name in _parents()]

    if timings:
        timings.defer_probes(probe)
        claude_version, parents = "unknown", []
    else:
        claude_version, parents = probe()

    try:
        sm_version = version("shape-manipulator")
    except PackageNotFoundError:
        sm_version = "unknown"

    env: dict[str, str | bool] = {}
    if "PATH" in os.environ:
        # Redact a credential-bearing URL as a unit before splitting the path list.
        env["PATH"] = ("[redacted]" if "://" in search else
                       os.pathsep.join(public(part) if part else "" for part in search.split(os.pathsep)))
    for key in ("TERM_PROGRAM", "TERM", "CLAUDE_CODE_ENTRYPOINT"):
        if key in os.environ:
            env[key] = public(os.environ[key], r"[A-Za-z0-9_.-]{1,64}")
    for key in ("SSH_CONNECTION", "SSH_TTY", "TMUX", "REX_SESSION", "CLAUDE_CODE_REMOTE"):
        if key in os.environ:
            env[key] = True

    copy = _code_copy(home, publication)
    for field in ("path", "target"):
        if copy[field] is not None:
            copy[field] = public(copy[field])
    try:
        session_id = str(UUID(session.id))
    except ValueError:
        session_id = None  # Claude accepts free-form resume input. Never persist it verbatim.
    return {
        "launched_at": launched_at, "session_id": session_id, "launch_kind": session.kind,
        "role_settings": vars(cfg.role_settings("chief")),
        "requested_permission_mode": cfg.policy["chief_permission_mode"],
        "resume_selected": session.resume_arg is not None,
        "running_session_check": {"status": check.status, "source": check.source},
        "sm": {"version": public(sm_version), "executable": public(os.path.abspath(sys.argv[0])),
               "package": public(str(Path(__file__).resolve().parent))},
        "claude": {"executable": public(claude) if claude else None, "version": claude_version},
        "instance": public(cfg.name), "instance_dir": public(str(home)), "working_directory": public(str(cwd)),
        "allow_bash": allow_bash, "channel_notices": not hosted and cfg.policy["chief_live_notices"],
        "publish": {"status": "failed" if publish_error else "succeeded" if publication else "not_attempted",
                    "error": _publish_error(publish_error) if publish_error else None},
        "code_copy_at_launch": copy, "environment": env, "parent_processes": parents,
        **({"diagnostic_probes": "Version and parent processes pending or unavailable."} if timings else {}),
    }


def record(cfg: Config, home: Path, session: Session, allow_bash: bool,
           publication: dict[str, str] | None, publish_error: Exception | None,
           check: SessionCheck, *, hosted: bool = False, timings: Timings | None = None) -> int | None:
    try:
        with timings.measure("diagnostics") if timings else nullcontext():
            data = build(cfg, home, session, allow_bash, publication, publish_error, check, hosted=hosted, timings=timings)
            with closing(Store(cfg.db_path)) as store, store.transaction() as conn:
                launch_id = conn.execute("INSERT INTO chief_launches(session_id, record) VALUES (?, ?)",
                                         (data["session_id"], dumps(data))).lastrowid
        if timings:
            timings.boot = cfg.db_path.absolute(), home, launch_id
        return launch_id
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        print("Could not record chief launch diagnostics.", file=sys.stderr)
        return None
