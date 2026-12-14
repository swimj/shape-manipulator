"""Claude Code permissions for the interactive chief's Bash and Monitor tools."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import string
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .config import CHIEF_CONFIG_ENV, Config, chief_prefix_length

if TYPE_CHECKING:
    from .chief_reads import ReadScope

# No file-taking options, recursive symlink following, preprocessors or output files.
# rg can still use Claude's built-in read-only check. Never allow a blanket rg
# or git prefix. --pre runs a program and --output writes a file.
READ_FLAGS = {
    "ls": r"-[1AaCdfFghiklmnopqrsStux]+",
    "cat": r"-[benstuv]+",
    "head": r"-(?:n|[0-9]+)",
    "tail": r"-(?:n|f|[0-9]+)",
    "wc": r"-[clmw]+",
    "grep": r"-[EFGHhilnoqsvwx]+",
    "rg": r"-[Finsvw]+",
}
DIFF_FLAGS = ("--stat", "--name-only", "--name-status")
HISTORY_FLAGS = ("--oneline", *DIFF_FLAGS)
GIT_FLAGS = {"status": ("--short", "-s"), "log": HISTORY_FLAGS, "show": HISTORY_FLAGS, "diff": DIFF_FLAGS}
HISTORY = ("log", "show")


def _git_rules() -> Iterator[str]:
    # Claude's trailing " *" also matches the exact flag. Anchor each rule
    # to a vetted first argument. The hook must check the entire suffix.
    for git in ("git", "git -C current"):
        for command, flags in GIT_FLAGS.items():
            prefix = f"{git} {command}"
            yield f"Bash({prefix})"
            for flag in (*flags, "--"):
                yield f"Bash({prefix} {flag} *)"
            if command in HISTORY:
                yield f"Bash({prefix} -n *)"
                for digit in string.digits:
                    yield f"Bash({prefix} -{digit}*)"
            if command != "status":
                yield f"Bash({prefix} HEAD*)"
                # Claude recognizes plain Git reads with commit IDs on its
                # own, but requires explicit rules with -C current.
                if git == "git -C current":
                    for digit in string.digits + "abcdef":
                        yield f"Bash({prefix} {digit}*)"


ALLOW = [
    "Bash(sm *)", "Bash(pwd)",
    *(f"Bash({name} *)" for name in READ_FLAGS if name != "rg"),
    *_git_rules(),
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
    context["instance_prefix_length"] = chief_prefix_length(home.name)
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


@dataclass(frozen=True)
class Decision:
    action: Literal["ask", "deny"]
    reason: str
    outside_workspace: bool = False


def _unknown_flag(command: str, arg: str) -> Decision:
    flag = arg.partition("=")[0]
    return Decision("ask", f"The flag {flag!r} isn't on the chief's allow list for {command}.")


def _expansion(word: str) -> Decision | None:
    # shlex removes quotes. Avoid ambiguity over tilde expansion and
    # zsh's expansion of a leading '=' to an executable path.
    if word.startswith(("=", "~")):
        return Decision("ask", f"The shell can expand the leading {word[0]!r} in {word!r}.")
    return None


def _paths(event: dict, scope: ReadScope, paths: list[str], *, search: bool = False) -> Decision | None:
    home = scope.memory.parent.parent
    decision = None
    for path in paths or ["."]:
        if expansion := _expansion(path):
            decision = expansion
            continue
        target = Path(event["cwd"]) / path
        is_file = target.is_file()
        if is_file:
            for private in (home / "config.toml", home / "mcp-chief.json"):
                if private.exists() and target.samefile(private):
                    return Decision("deny", "The chief cannot read role credentials.")
            if target.stat().st_nlink > 1:
                decision = Decision("ask", f"The file {path!r} has hard links.")
                continue
        read = {**event, "tool_name": "Read", "tool_input": {"file_path": path}}
        if refusal := scope.refusal(read, "chief"):
            decision = Decision("ask", f"Cannot automatically read {path!r}. {refusal} {scope.describe('chief')}",
                                outside_workspace=not target.resolve().is_relative_to(scope.memory.parent))
        elif search and not is_file:
            # Directory traversal could open other hard links we didn't check.
            decision = Decision("ask", f"rg could follow unchecked hard links while searching {path!r}.")
    return decision


def _git(args: list[str], event: dict, scope: ReadScope) -> Decision | None:
    directory = "."
    if args[:2] == ["-C", "current"]:
        directory = "current"
        args = args[2:]
    if not args or args[0] not in GIT_FLAGS:
        if args and args[0] == "-C":
            return Decision("ask", "The chief can use -C only once, as git -C current.")
        if args and args[0].startswith("-"):
            return _unknown_flag("git", args[0])
        name = " ".join(["git", *args[:1]])
        return Decision("ask", f"The command {name!r} isn't on the chief's allow list.")

    command, *args = args
    paths = []
    paths_only = False
    words = iter(args)
    for arg in words:
        if not arg.startswith("-"):
            if not arg or ":" in arg:
                return Decision("ask", f"{arg!r} isn't a plain Git revision or path.")
            paths.append(arg)
            continue
        if paths_only:
            return Decision("ask", f"The Git path {arg!r} looks like an option.")
        if arg == "--":
            paths_only = True
        elif arg in GIT_FLAGS[command]:
            continue
        elif command in HISTORY and arg == "-n":
            count = next(words, "")
            if not re.fullmatch(r"[0-9]+", count):
                return Decision("ask", f"Expected a decimal count after git {command} -n, got {count!r}.")
        elif command in HISTORY and re.fullmatch(r"-[0-9]+", arg):
            continue
        else:
            return _unknown_flag(f"git {command}", arg)

    published = scope.published_root()
    if published is None:
        return Decision("ask", "The chief has no readable published checkout for Git.")
    if decision := _paths(event, scope, [directory]):
        return decision
    if not paths:
        return None
    # Git can interpret a revision as a path. Check both against the
    # command's actual working directory.
    cwd = Path(event["cwd"]) / directory
    if decision := _paths({**event, "cwd": str(cwd)}, scope, paths):
        return decision
    # Outside a worktree or with an outside operand, Git can perform a
    # recursive --no-index comparison even without that option.
    if command == "diff" and len(paths) > 1:
        if any(not (cwd / path).resolve().is_relative_to(published) for path in [".", *paths]):
            return Decision("ask", "Git can compare directories recursively outside the published checkout.")
    if directory == "current" and not args[0].startswith("-"):
        if command == "status" or not re.fullmatch(r"HEAD(?:[~^][0-9]*)*|[0-9a-f]{4,64}", args[0]):
            return Decision("ask", f"git -C current {command} needs approval with {args[0]!r} first. "
                            "Use -- before a path.")
    return None


def _simple(words: list[str], event: dict, scope: ReadScope) -> Decision | None:
    name, *args = words
    if expansion := _expansion(name):
        return expansion
    if name == "sm":
        if "handoff" in args:
            return Decision("ask", "sm handoff can read a body file and attachments.")
        for arg in args:
            if expansion := _expansion(arg):
                return expansion
        return None
    if name == "git":
        return _git(args, event, scope)
    if name == "pwd":
        if args and args[0].startswith("-"):
            return _unknown_flag(name, args[0])
        if args:
            return Decision("ask", "Only pwd without arguments is allowed automatically.")
        return _paths(event, scope, ["."])
    if name not in READ_FLAGS:
        return Decision("ask", f"The command {name!r} isn't on the chief's allow list.")

    if name in ("head", "tail") and len(args) >= 2 and args[0] == "-n" and args[1].isdigit():
        args = args[2:]
    paths = []
    for arg in args:
        if arg.startswith("-"):
            if not re.fullmatch(READ_FLAGS[name], arg):
                return _unknown_flag(name, arg)
        else:
            paths.append(arg)
    if name in ("grep", "rg") and paths:
        pattern, *paths = paths
        return _paths(event, scope, paths, search=name == "rg") or _expansion(pattern)
    return _paths(event, scope, paths, search=name == "rg")


def permission_decision(event: dict, scope: ReadScope) -> Decision | None:
    """Only ask or deny. Claude Code checks each part of an && chain independently."""
    command = event["tool_input"].get("command")
    if not isinstance(command, str) or not command.strip():
        return Decision("ask", "The shell command is missing or empty.")

    decision = None
    # Backslashes and other operators always ask. Splitting inside a quoted
    # string leaves an unmatched quote, which also asks.
    for part in command.split("&&"):
        if special := re.search(r"\|\||>>|<<|\$\(|[\x00-\x1f$&;|<>()`\\!*?\[\]{}#]", part):
            return Decision("ask", f"The shell syntax {special[0]!r} requires approval.")
        try:
            words = shlex.split(part)
        except ValueError:
            if "&&" in command:
                return Decision("ask", "The chief can only use && between complete commands, outside quotes.")
            return Decision("ask", "The shell command contains an unmatched quote.")
        if not words:
            return Decision("ask", "The && chain contains an empty command.")
        if issue := _simple(words, event, scope):
            if issue.action == "deny":
                return issue
            decision = decision or issue
    return decision
