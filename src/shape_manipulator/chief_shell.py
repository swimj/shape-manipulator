"""Required sandbox and main-agent Bash/Monitor policy for both chief clients."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from . import chief_config, chief_copy, chief_reads, command_log, handin_files
from .config import Config
from .dispatch import run_cmd

if TYPE_CHECKING:
    from .chief_reads import ReadScope

ALLOWED_DOMAINS = ("pypi.org", "files.pythonhosted.org")


def _interpreter_links() -> list[Path]:
    """Collect the link names Seatbelt checks on the way to sm's Python."""
    executable = Path(sys.executable)
    if not executable.is_absolute() or not executable.is_file():
        return []
    # A link target can itself contain a directory link (uv's minor-version
    # alias). Expand components in order, including .. relative to each link.
    pending = list(reversed(executable.parts))
    path = Path()
    links = []
    while pending:
        part = pending.pop()
        path = path.parent if part == ".." else path / part
        if path.is_symlink():
            # Bound the walk even if an upgrade changes the links mid-launch.
            if len(links) >= 40:
                return []
            links.append(path)
            pending.extend(reversed(path.readlink().parts))
            path = path.parent
    return links


def configure(settings: dict, cfg: Config, home: Path, guard: str) -> None:
    # No Bash(*) rule that could also approve an unsandboxed call.
    permissions = settings["permissions"]
    permissions.setdefault("deny", []).extend([
        "Bash(sm mcp-config *)", "Bash(sm * mcp-config *)",
        "Bash(git push *)", "Bash(git commit *)",
    ])
    settings["hooks"]["PreToolUse"].append(
        {"matcher": "^(Bash|Monitor)$", "hooks": [{"type": "command", "command": guard, "onFailure": "block"}]})

    # Claude grants writes to its cwd and additionalDirectories. A deny on
    # the workspace would also override the memory grant, so launch inside
    # a denied child and leave the workspace outside every write root.
    memory = chief_copy.memory_dir(home)
    workspace = memory.parent
    directories = permissions.setdefault("additionalDirectories", [])
    directories.append(str(memory))
    # additionalDirectories already grants the exact directory. Never add
    # its spelling as a sandbox pattern if it could match other instances.
    memory_writes = [] if any(c in str(memory) for c in "*?[") else [str(memory)]
    checkouts = [str(workspace / path) for path in (*chief_copy.CHECKOUT_SLOTS, "current")]
    db = str(cfg.db_path.resolve())
    log = str(home / command_log.FILENAME)
    worktrees = Path(cfg.project.get("worktree_root") or home / "worktrees").expanduser().resolve()
    private = [
        *(str(home / name) for name in chief_reads.PRIVATE_FILES), str(home / "mcp-*.json"),
        *(str(home.parent / "*" / name) for name in chief_reads.PRIVATE_FILES), str(home.parent / "*/mcp-*.json"),
        str(home.parent / "*/runs/*.mcp.json"), str(home / "runs/*.mcp.json"),
        "~/.claude.json", "~/.gitconfig", "~/.config/git/config", "~/.git-credentials", "~/.config/gh", "~/.netrc",
    ]
    for name in chief_reads.PRIVATE_FILES:
        if (home / name).is_symlink():
            private.append(str((home / name).resolve()))
    state = [db, db + "-wal", db + "-shm", db + "-journal", db + ".chief-wake", log, log + ".1"]
    if cfg.service_runbook:
        state.append(str(home / "service"))
    # The macOS runtime also prevents replacing a denied path's ancestors.
    # Pin the memory directory itself while allowing its notes to be removed.
    protected = [
        str(chief_copy.launch_dir(home, True)), str(memory / ".claude"), *checkouts, *private, *state,
        str(home / "runs"), str(home / "locks"),
        str(home / "shaper-code"), str(worktrees),
        "~/.claude/uploads", str(chief_reads.REX_UPLOADS), str(handin_files.root(home)),
    ]
    prefixes = (Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve())
    readable = [str(prefix) for prefix in prefixes]
    for link in _interpreter_links():
        if not any(link.is_relative_to(root) for root in prefixes) and not any(c in str(link) for c in "*?["):
            readable.append(str(link))
    readable.extend([str(Path(__file__).resolve().parent), str(home / "runs/*.log"), str(home / "runs/*.activity.jsonl")])
    for tool in ("sm", "uv"):
        if executable := shutil.which(tool):
            readable.extend([executable, str(Path(executable).resolve())])
    if repo := cfg.project.get("repo_path"):
        # Claude resolves current at startup. Grant both fixed paths to the
        # file tools and sandbox, keeping all of them in denyWrite above.
        directories.extend(checkouts)
        readable.extend(checkouts)
        # Both detached clones borrow only the codeline's object store.
        checkout = Path(repo).expanduser().resolve()
        git_dir = checkout / ".git"
        if git_dir.is_file():
            git_dir = Path(run_cmd(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                  cwd=checkout).strip()).resolve()
            protected.append(str(git_dir))
        readable.append(str(git_dir / "objects"))
        protected.append(str(checkout))
    else:
        private.extend(checkouts)

    env = settings["env"]
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_CEILING_DIRECTORIES=str(home), GIT_TERMINAL_PROMPT="0")
    # The sandbox inherits the parent's environment, including exported tokens.
    secrets = {key for key, value in os.environ.items() if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
               and (re.search(r"TOKEN|SECRET|PASSWORD|CREDENTIAL|API_KEY|PRIVATE_KEY|ACCESS_KEY|SSH_AUTH_SOCK", key, re.I)
                    or any(token and token in value for token in cfg.tokens.values()))}
    settings["sandbox"] = {
        "enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
        "autoAllowBashIfSandboxed": True, "excludedCommands": [],
        "credentials": {"envVars": [{"name": key, "mode": "deny"} for key in sorted(secrets)]},
        "network": {
            "allowUnixSockets": [],
            "allowedDomains": list(ALLOWED_DOMAINS),
            "deniedDomains": ["github.com", "*.github.com"],
        },
        "filesystem": {
            "allowRead": list(dict.fromkeys(readable)), "allowWrite": memory_writes,
            "denyWrite": protected, "denyRead": [*private, *state],
        },
    }


def bind_resources(settings: dict, endpoint: str | None, scratch: Path | None) -> None:
    """Add the private paths allocated for just this boot."""
    env = settings["env"]
    sandbox = settings["sandbox"]
    fs = sandbox["filesystem"]
    if endpoint:
        sandbox["network"]["allowUnixSockets"].append(endpoint)
        env[chief_config.SOCKET_ENV] = endpoint
        fs["allowRead"].append(endpoint)
    if scratch:
        fs["allowRead"].append(str(scratch))
        fs["allowWrite"].extend(str(scratch / name) for name in ("work", "tmp", "cache"))
        fs["denyWrite"].append(str(scratch / "work/.git"))
        env["SM_CHIEF_SCRATCH"] = str(scratch / "work")
        # Export in the shell itself. Claude sets its own TMPDIR and trusted
        # hooks and MCP servers must never load caches writable by project code.
        shell_env = {"TMPDIR": scratch / "tmp", "GIT_CONFIG_GLOBAL": "/dev/null",
                     "XDG_CACHE_HOME": scratch / "cache", "XDG_DATA_HOME": scratch / "cache/data",
                     "XDG_CONFIG_HOME": scratch / "cache/config",
                     "UV_CACHE_DIR": scratch / "cache/uv", "PIP_CACHE_DIR": scratch / "cache/pip"}
        exports = [f"export {key}={shlex.quote(str(path))}" for key, path in shell_env.items()]
        # uv can discover sm's interpreter without scanning the user's home.
        python_bin = Path(sys.base_prefix).resolve() / "bin"
        exports.append(f'export PATH="$PATH":{shlex.quote(str(python_bin))}')
        write_env = shlex.join(["printf", "%s\\n", *exports]) + ' >> "$CLAUDE_ENV_FILE"'
        settings["hooks"]["SessionStart"][0]["hooks"].append({"type": "command", "command": write_env})


@dataclass(frozen=True)
class Decision:
    action: Literal["allow", "ask", "deny"]
    reason: str


def network_decision(args: dict) -> Decision | None:
    # Auto mode refuses undeclared hosts. Each allowed_domains grant can cover
    # indirect connections, so check the grant itself, never the command text.
    domains = args.get("allowed_domains", [])
    if not isinstance(domains, list) or not all(isinstance(d, str) and d and d.isprintable() for d in domains):
        return Decision("deny", "Invalid sandbox host list.")
    extra = [domain for domain in domains if domain not in ALLOWED_DOMAINS]
    if extra:
        return Decision("ask", f"Allow this command to reach {', '.join(extra)} outside the sandbox allowlist?")
    return None


_CREDENTIALS = Decision("deny", "The chief cannot read role credentials.")
_GIT_WRITES = {
    "add", "am", "apply", "checkout", "cherry-pick", "clean", "commit", "commit-tree", "fetch", "gc",
    "merge", "mv", "pull", "push", "rebase", "receive-pack", "reset", "restore", "revert", "rm", "send-pack",
    "switch", "update-index", "update-ref",
}


def _git_action(args: list[str], cwd: Path) -> tuple[str, Path]:
    words = iter(args)
    for word in words:
        if word == "-C":
            cwd /= next(words, "")
        elif word.startswith("-C"):
            cwd /= word[2:]
        elif word in ("-c", "--git-dir", "--work-tree", "--namespace", "--config-env"):
            next(words, None)
        elif not word.startswith("-"):
            return word, cwd
    return "", cwd


def _commands(command: str) -> Iterator[list[str]]:
    """Recognize obvious mistakes for a useful refusal, never as containment."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    words = []
    try:
        for word in lexer:
            if re.fullmatch(r"[;&|()<>\n]+", word):
                if words:
                    yield words
                    words = []
            else:
                words.append(word)
    except ValueError:
        pass  # Shell constructs outside shlex's grammar still run under the same sandbox.
    if words:
        yield words


def permission_decision(event: dict, scope: ReadScope) -> Decision:
    args = event["tool_input"]
    if args.get("dangerouslyDisableSandbox"):
        return Decision("deny", "The chief shell requires the sandbox.")
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        return Decision("deny", "The shell command is missing or empty.")

    home = scope.memory.parent.parent
    private = tuple(home / name for name in chief_reads.PRIVATE_FILES)
    # Path-based sandbox denials can't distinguish another name for the
    # same inode. Fail closed for every program, including interpreters.
    for path in private:
        if path.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
            return _CREDENTIALS

    for words in _commands(command):
        while words and (words[0] in ("env", "command", "exec", "time", "!") or
                         re.match(r"^[A-Za-z_]\w*=", words[0])):
            words = words[1:]
        if not words:
            continue
        name, rest = Path(words[0]).name, words[1:]
        if name == "sm":
            _, rest = chief_config.split_instance(rest)
            if rest[:1] == ["mcp-config"]:
                return _CREDENTIALS
            if rest and rest[0] not in ("--version", "--help", "-h") and not chief_config.readable(rest):
                return Decision("deny", "Use the chief's MCP tools for decisions and settings changes.")
        cwd = Path(event["cwd"])
        if name == "git":
            action, cwd = _git_action(rest, cwd)
            if action in _GIT_WRITES:
                return Decision("deny", "The chief uses Git for inspection. Code changes go through packets.")
        for word in words:
            if word and len(os.fsencode(word)) < 1024 and (cwd / word).resolve() in private:
                return _CREDENTIALS

    # Keep refusals above the ask. Even a classifier approval must still prompt.
    if decision := network_decision(args):
        return decision
    # Claude's sandbox auto-allow alone misses Monitor and some Bash syntax.
    return Decision("allow", "Run in the required chief sandbox.")
