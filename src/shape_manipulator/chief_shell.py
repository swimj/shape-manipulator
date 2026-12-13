"""Claude Code permissions for the interactive chief's Bash and Monitor tools."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from .config import CHIEF_CONFIG_ENV, Config

if TYPE_CHECKING:
    from .chief_reads import ReadScope

# No file-taking options, recursive symlink following, preprocessors or output files.
# rg can still use Claude's built-in read-only check. Never allow a blanket rg
# or git prefix: --pre runs a program and --output writes a file.
READ_FLAGS = {
    "ls": r"-[1AaCdfFghiklmnopqrsStux]+",
    "cat": r"-[benstuv]+",
    "head": r"-(?:n|[0-9]+)",
    "tail": r"-(?:n|f|[0-9]+)",
    "wc": r"-[clmw]+",
    "grep": r"-[EFGHhilnoqsvwx]+",
    "rg": r"-[Finsvw]+",
}
GIT_READS = {("git", *prefix, command) for prefix in ((), ("-C", "current"))
             for command in ("status", "log", "diff", "show")}
ALLOW = [
    "Bash(sm *)", "Bash(pwd)",
    *(f"Bash({name} *)" for name in READ_FLAGS if name != "rg"),
    *(f"Bash({' '.join(args)})" for args in sorted(GIT_READS)),
]


def configure(settings: dict, cfg: Config, home: Path, guard: str, endpoint: str | None) -> None:
    from . import chief_config, chief_copy, chief_reads, command_log, handin_files, inspection

    # Interactive Claude otherwise starts in Auto and may approve unmatched commands.
    settings["permissions"].update(defaultMode="default", allow=ALLOW)
    settings["permissions"].setdefault("deny", []).extend([
        "Bash(sm mcp-config *)", "Bash(sm * mcp-config *)",
    ])
    settings["hooks"]["PreToolUse"].append(
        {"matcher": "^(Bash|Monitor)$", "hooks": [{"type": "command", "command": guard}]})

    # sm inside the sandbox gets only public launch settings. Never expose the
    # instance's private TOML, role tokens, harness argv or notification command.
    db = str(cfg.db_path.resolve())
    public = inspection.public_settings(cfg, home)
    context = {key: public[key] for key in ("server", "project", "policy", "routes")}
    # Use the same absolute path as the sandbox even if the public display
    # redacts punctuation in the file name.
    context["server"]["db_path"] = db
    context["routes"].pop("default")
    context["implementer"] = {k: v for k, v in public["implementer"].items() if v is not None}
    settings["env"].update(SM_HOME=str(home), GIT_OPTIONAL_LOCKS="0", GIT_CEILING_DIRECTORIES=str(home))
    settings["env"][CHIEF_CONFIG_ENV] = json.dumps(context)

    # blockReadsOutsideWorkingDirectories also hides the user's home from
    # sandboxed commands. Reopen the installed runtime and the files used by
    # sm status, which opens SQLite in WAL mode and logs its run.
    log = str(home / command_log.FILENAME)
    writable = [db, db + "-wal", db + "-shm", db + "-journal", db + ".chief-wake", log, log + ".1"]
    readable = [str(Path(sys.prefix).resolve()), str(Path(sys.base_prefix).resolve()),
                str(Path(__file__).resolve().parent), str(home / "locks"),
                str(home / "runs/*.log"), str(home / "runs/*.activity.jsonl"), *writable]
    if sm := shutil.which("sm"):
        readable.append(sm)
    # Keep attachment trees write-protected even if a read grant was skipped.
    protected = ["~/.claude/uploads", str(chief_reads.REX_UPLOADS), str(handin_files.root(home))]
    if repo := cfg.project.get("repo_path"):
        # The published clone borrows its objects from the codeline.
        checkout = Path(repo).expanduser().resolve()
        readable.append(str(checkout / ".git/objects"))
        protected.append(str(checkout))
    protected.append(str(Path(cfg.project.get("worktree_root") or home / "worktrees").expanduser().resolve()))
    workspace = chief_copy.current(home).parent
    checkouts = [str(workspace / path) for path in (*chief_copy.CHECKOUT_SLOTS, "current")]
    private = [str((home / "config.toml").resolve()), str(home / "mcp-chief.json"),
               str(home.parent / "*/config.toml"), str(home.parent / "*/mcp-*.json"),
               str(home.parent / "*/runs/*.mcp.json")]
    if endpoint:
        settings["env"][chief_config.SOCKET_ENV] = endpoint
        readable.append(endpoint)
    settings["sandbox"] = {
        "enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
        "autoAllowBashIfSandboxed": False,
        "network": {"allowUnixSockets": [endpoint] if endpoint else []},
        "filesystem": {"allowRead": readable, "allowWrite": writable, "denyWrite": [*protected, *checkouts, *private],
                       "denyRead": private if repo else [*private, *checkouts]},
    }


def permission_decision(event: dict, scope: ReadScope) -> str | None:
    """Only defer simple literal commands to Claude's own permission checks.

    This hook can request approval, never grant it. Don't try to interpret
    expansions, redirections or compound shell syntax as file names.
    """
    command = event["tool_input"].get("command")
    if not isinstance(command, str) or re.search(r"[\x00-\x1f$&;|<>()`\\!*?\[\]{}#]", command):
        return "ask"
    try:
        words = shlex.split(command)
    except ValueError:
        return "ask"
    if not words:
        return "ask"
    name, *args = words
    if name == "sm":
        # handoff takes arbitrary --body-file and --attach paths.
        return "ask" if "handoff" in args else None
    if tuple(words) in GIT_READS:
        if scope.published_root() is None:
            return "ask"
        args = ["current" if "-C" in args else "."]
    elif name not in READ_FLAGS and words != ["pwd"]:
        return "ask"

    if name in ("head", "tail") and len(args) >= 2 and args[0] == "-n" and args[1].isdigit():
        args = args[2:]
    paths = []
    for arg in args:
        if arg.startswith("-"):
            if not re.fullmatch(READ_FLAGS[name], arg):
                return "ask"
        else:
            paths.append(arg)
    if name in ("grep", "rg"):
        paths = paths[1:]  # literal search pattern
    home = scope.memory.parent.parent
    decision = None
    for path in paths or ["."]:
        # shlex removes quotes. Avoid ambiguity over tilde expansion and
        # zsh's expansion of a leading '=' to an executable path.
        if path.startswith(("=", "~")):
            decision = "ask"
            continue
        target = Path(event["cwd"]) / path
        if target.is_file():
            for private in (home / "config.toml", home / "mcp-chief.json"):
                if private.exists() and target.samefile(private):
                    return "deny"
            if target.stat().st_nlink > 1:
                decision = "ask"
        elif name == "rg":
            # Directory traversal could open other hard links we didn't check.
            decision = "ask"
        read = {**event, "tool_name": "Read", "tool_input": {"file_path": path}}
        if scope.refusal(read, "chief"):
            decision = "ask"
    return decision
