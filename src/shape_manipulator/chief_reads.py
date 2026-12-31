"""Claude Code hooks for chief identity at startup and read scope at tool use."""

import json
import sqlite3
import stat
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from shape_manipulator.diagnostics import TOKEN_FILE
from shape_manipulator.store import open_reader

REX_UPLOADS = Path("~/Library/Application Support/rex/uploads")
PRIVATE_FILES = ("config.toml", "mcp-chief.json", "mcp-chief-host.json", TOKEN_FILE)


def active_worktree_path(db: Path, path: Path) -> Path | None:
    """Check the recorded checkout at the time of this read. Return its canonical target."""
    if not path.is_absolute() or ".." in path.parts:
        return None
    with closing(open_reader(db)) as conn:
        rows = conn.execute(
            "SELECT worktree FROM packets WHERE state IN ('running', 'blocked', 'pr_open', 'merge_blocked')"
            " AND worktree IS NOT NULL AND worktree != ''"
        )
        for (worktree,) in rows:
            root = Path(worktree)
            if not path.is_relative_to(root):
                continue
            # Dispatch records the canonical worktree. Never follow a replacement
            # symlink at that root, or a link inside it pointing at another checkout.
            target = path.resolve()
            if target.is_relative_to(root):
                parts = path.relative_to(root).parts + target.relative_to(root).parts
                if all(part.casefold() != ".git" for part in parts):
                    return target
    return None


def relative_glob(pattern: str) -> bool:
    path = Path(pattern)
    return bool(pattern) and not (path.is_absolute() or ".." in path.parts or pattern.startswith("~"))


def session_uploads(session_id: str | None, *, prepare: bool = False) -> Path | None:
    """Locate one session's upload folder without following symlinks. Only launch creates it."""
    if not isinstance(session_id, str):
        return None
    try:
        uid = str(UUID(session_id))
        if uid != session_id.lower():
            return None
    except ValueError:
        return None
    root = Path.home().resolve()
    for part in (".claude", "uploads", uid):
        root /= part
        if root.is_symlink():
            return None
        if prepare:
            root.mkdir(mode=0o700, exist_ok=True)
    return root


def rex_uploads_available() -> bool:
    """Rex owns this directory. Grant it only while every component is a real directory."""
    root = REX_UPLOADS.expanduser()
    return root.is_dir() and root.resolve() == root


def _upload_refusal(path: Path, root: Path, pattern: str | None) -> str | None:
    if not path.resolve().is_relative_to(root):
        return "A symlink takes the requested path outside the uploads folder."
    if pattern and not (path / pattern).resolve().is_relative_to(root):
        return "A symlink takes the glob pattern outside the uploads folder."
    return None


def _attachment_refusal(path: Path, search: bool) -> str | None:
    # Only directories and private regular files belong here. Check search
    # descendants too, since a hard link has no symlink target to resolve.
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return "The attachment path contains a symlink."
    if stat.S_ISDIR(info.st_mode):
        if search:
            for child in path.iterdir():
                if reason := _attachment_refusal(child, True):
                    return reason
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return "Attachments must be regular files without hard links."
    return None


@dataclass
class ReadScope:
    memory: Path
    chief_root: Path
    code: Path | None
    db: Path | None
    repo: Path | None
    rex_granted: bool
    handins_granted: bool = False
    hosted: bool = False
    notes: Path | None = None

    def relaunch(self, terminal: str) -> str:
        if self.hosted:
            from shape_manipulator.chief_launch import HOST_RELOAD

            return HOST_RELOAD
        return terminal

    def describe(self, agent: str) -> str:
        handins = (f" Hand-in attachments are readable under {self.memory.parent.parent / 'handins'}."
                   if self.handins_granted else "")
        if agent == "chief":
            workspace = f"The chief can read files under {self.chief_root}"
            attachments = "this session's Claude Code attachment folder"
            if self.rex_granted:
                attachments += " and the Rex uploads folder"
            return f"{workspace} and {attachments}.{handins}"
        if agent == "investigator":
            if self.published_root():
                return f"The investigator can read the published copy at {self.code} and recorded in-flight worktrees.{handins}"
            return ("The investigator can read recorded in-flight worktrees. "
                    f"This instance has no readable published copy.{handins}")
        return f"The {agent} has no file-read access in this session."

    def published_root(self) -> Path | None:
        try:
            if self.code and self.code.is_dir():
                published = self.code.resolve(strict=True)
                if published.parent == self.code.parent and published != self.memory.resolve():
                    return published
        except (OSError, RuntimeError):
            pass  # A missing or unresolvable publication grants no access.
        return None

    def refusal(self, event: dict, agent: str) -> str | None:
        tool = event["tool_name"]
        if tool.startswith("mcp__sm__project_"):
            return None if agent == "chief" else "Only the main chief can use project messages."
        if tool.startswith("mcp__sm__pr_land"):
            return None if agent == "chief" else "Only the main chief can manage landings."
        if tool == "mcp__sm__pr_read":
            return None if agent == "investigator" else "Only the investigator can call pr_read."
        # The interactive investigator shares the chief's role token.
        if tool.startswith("mcp__sm__service_"):
            if agent == "chief" or (agent == "investigator" and tool == "mcp__sm__service_logs"):
                return None
            return "Only the main chief can operate the service. Investigators can read service_logs."
        if agent not in ("chief", "investigator"):
            return "Only the main chief and the investigator can use file tools."
        if tool not in ("Read", "Grep", "Glob"):
            return "This hook accepts only Read, Grep, Glob and investigator PR reads."
        args = event["tool_input"]
        cwd = Path(event["cwd"])
        if not cwd.is_absolute():
            return "The working directory must be absolute to check this read."
        pattern = args["pattern"] if tool == "Glob" else args.get("glob")
        if (tool == "Glob" or pattern) and not relative_glob(pattern):
            return "Use a relative glob pattern with an explicit path. Empty, absolute, ~ and .. patterns are refused."
        path = cwd / Path(args["file_path"] if tool == "Read" else args.get("path", ".")).expanduser()
        if ".." in path.parts:
            return "The requested path contains a .. component. Use an explicit path inside a readable directory."

        # Resolving symlinks alone misses a hard link inside memory or an upload.
        home = self.memory.parent.parent
        for name in PRIVATE_FILES:
            private = home / name
            if private.is_file() and path.exists():
                if path.samefile(private):
                    return "Role credentials are private. Use config_view for public settings."
                if tool == "Grep" and path.is_dir() and private.stat().st_nlink > 1:
                    return "Cannot search directories while a credential file has multiple links."

        if agent == "chief" and tool == "Read" and path == self.notes:
            if path.resolve() == path and path.is_file() and path.stat().st_nlink == 1:
                return None
            return "Expected a regular private notes file without links."

        handins = home / "handins"
        if path.is_relative_to(handins):
            if not self.handins_granted:
                return "No hand-in attachment grant. " + self.relaunch(
                    "Check the handins directory and relaunch with sm chief --continue.")
            if path.resolve() != path or (pattern and (path / pattern).resolve() != path / pattern):
                return "The hand-in attachment path or pattern contains a symlink."
            return _attachment_refusal(path, tool in ("Grep", "Glob"))

        rex = REX_UPLOADS.expanduser()
        if path.is_relative_to(rex):
            if agent != "chief":
                return "Rex uploads are reserved for the main chief."
            if not rex_uploads_available():
                return ("The Rex uploads directory is missing or has a symlink in its path. " + self.relaunch(
                    "Relaunch with sm chief --continue once every component is a real directory."))
            if not self.rex_granted:
                return "This launch has no Rex uploads grant. " + self.relaunch(
                    "To load it, relaunch with sm chief --continue.")
            return _upload_refusal(path, rex, pattern)
        if path.is_relative_to(Path.home().resolve() / ".claude/uploads"):
            if agent != "chief":
                return "Chat attachments are reserved for the main chief."
            uploads = session_uploads(event.get("session_id"))
            if uploads is None or not path.is_relative_to(uploads):
                return "Claude Code uploads must be under this session's own symlink-free attachment folder."
            if self.hosted:
                if path.resolve() != path or (pattern and (path / pattern).resolve() != path / pattern):
                    return "The chat attachment path or pattern contains a symlink."
                return _attachment_refusal(path, tool in ("Grep", "Glob"))
            return _upload_refusal(path, uploads, pattern)

        if agent == "chief":
            root = self.chief_root
            if path.is_relative_to(root):
                if root.resolve(strict=True) == root and path.resolve().is_relative_to(root):
                    return None
                return "A symlink takes the requested path outside the chief's workspace."
        return self.code_refusal(path, agent, tool)

    def code_refusal(self, path: Path, agent: str, tool: str) -> str | None:
        published = self.published_root()
        if published and (path.is_relative_to(self.code) or path.is_relative_to(published)):
            if not path.resolve().is_relative_to(published):
                return "A symlink takes the requested path outside the published code copy."
            if agent == "investigator":
                return None
            if path.exists():
                return f"Ask the investigator to read this path in the published copy at {self.code}."
            return "The requested path is missing from the published copy."

        if self.db and self.db.is_file() and active_worktree_path(self.db, path) is not None:
            if agent == "investigator":
                return None
            if path.exists():
                return "Ask the investigator to read this in-flight worktree with its packet file tools."
            return "The requested path is missing from the recorded in-flight worktree."

        # Match both spellings for diagnostics only. Neither grants a checkout read.
        if self.repo:
            repo, candidate = self.repo, path
            if not candidate.is_relative_to(repo):
                repo, candidate = repo.resolve(), path.resolve()
            if candidate.is_relative_to(repo):
                return self.checkout_refusal(candidate.relative_to(repo), published, agent)

        if agent == "investigator" and path.is_relative_to(self.memory):
            return "Chief memory is private to the main chief."
        no_copy = agent == "chief" and self.chief_root == self.memory and not published
        if agent == "chief" and tool == "Read":
            # Name the requested folder without probing the file or following links.
            route = "use the paperclip in Chief" if self.hosted else "attach it through Claude Code"
            reason = (f"The chief has no access to the folder {str(path.parent)!r}. "
                      f"If this is an attachment, {route}. "
                      "If a new app uses this folder for uploads, ask to have it added to sm.")
        elif no_copy:
            reason = "This path is outside memory and attachments."
        else:
            return "The requested path falls outside the readable directories."
        if no_copy:
            reason += " This instance has no published code copy."
        return reason

    def checkout_refusal(self, relative: Path, published: Path | None, agent: str) -> str:
        if self.chief_root == self.memory.parent and agent == "chief":
            return f"The repo checkout is outside scope. Read project code through the published copy at {self.code}."
        if not published:
            return "The repo checkout is outside scope. This instance has no published code copy for the investigator."
        if agent == "investigator":
            return f"The repo checkout is outside scope. Read base code through {self.code}."
        counterpart = published / relative
        if counterpart.exists() and counterpart.resolve().is_relative_to(published):
            return f"The repo checkout is outside scope. Ask the investigator for the corresponding path in {self.code}."
        return "The repo checkout is outside scope. The investigator's published copy has no readable counterpart here."


def _missing_chief(event: dict, instance: str, scope: ReadScope) -> str:
    from shape_manipulator.chief_launch import SessionCheck, session_check

    reason = "Unrecognized agent. This session is missing sm's chief launch arguments (--agent chief and --agents). "
    session_id = event.get("session_id")
    try:
        session_id = str(UUID(session_id)) if isinstance(session_id, str) else None
    except ValueError:
        session_id = None
    check = SessionCheck("unknown")
    if not scope.hosted:
        reason += "It probably came from `claude attach` or a background resume. "
        if session_id:
            check = session_check(session_id, scope.memory.parent)
    return reason + check.recovery(session_id or "<session-id>", instance, hosted=scope.hosted)


def main(memory: str, grant: str, code: str = "", db: str = "", repo: str = "", rex_flag: str = "",
         instance: str = "", handins_flag: str = "", shell_flag: str = "", surface: str = "", notes: str = "") -> int:
    # Running sessions retain their launch arguments. Only an explicit workspace
    # grant (including its legacy spelling) permits chief reads beyond memory.
    root = Path(memory).parent if grant in ("workspace", "transition") else Path(memory)
    scope = ReadScope(Path(memory), root, Path(code) if code else None,
                      Path(db) if db else None, Path(repo) if repo else None, rex_flag == "--rex-uploads",
                      handins_flag == "--handins", surface == "--hosted", Path(notes) if notes else None)
    instance_name = instance or scope.memory.parent.parent.name
    agent = "unrecognized agent"
    try:
        event = json.load(sys.stdin)
        if event.get("hook_event_name") == "SessionStart":
            if event.get("agent_type") != "chief" and not event.get("agent_id"):
                warning = _missing_chief(event, instance_name, scope)
                print(json.dumps({"systemMessage": warning, "hookSpecificOutput": {
                    "hookEventName": "SessionStart", "additionalContext": warning}}))
            return 0
        if event.get("agent_type") == "chief":
            agent = "chief subagent" if event.get("agent_id") else "chief"
        # The standalone research run uses the legacy hook form with investigator as its main agent.
        elif event.get("agent_type") == "investigator" and (event.get("agent_id") or not instance):
            agent = "investigator"
        elif event.get("agent_id"):
            agent = "subagent"
        else:
            print(_missing_chief(event, instance_name, scope), file=sys.stderr)
            return 2
        if event["tool_name"] == "mcp__sm__status":
            # The server sees the same chief token for both agents.
            if agent == "chief":
                return 0
            if agent != "investigator":
                print("Only the main chief and the investigator can call status.", file=sys.stderr)
                return 2
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "allow",
                "updatedInput": {**event["tool_input"], "peek": True},
            }}))
            return 0
        if event["tool_name"] in ("Bash", "Monitor"):
            from shape_manipulator.chief_shell import permission_decision

            if agent != "chief":
                print("Only the main chief can use the shell.", file=sys.stderr)
                return 2
            # A running conversation can load an upgraded hook while retaining
            # launch settings that still grant writes to the live database.
            if shell_flag != "--scratch-shell":
                print(scope.relaunch("Relaunch with sm chief --continue to load the chief sandbox."), file=sys.stderr)
                return 2
            decision = permission_decision(event, scope)
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": decision.action,
                "permissionDecisionReason": decision.reason,
            }}))
            return 0
        reason = scope.refusal(event, agent)
        if reason is None:
            return 0
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        # Tool input and OS/database errors may contain sensitive paths or content.
        reason = "The hook could not verify the tool input or its read scope."
    print(reason, scope.describe(agent), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
