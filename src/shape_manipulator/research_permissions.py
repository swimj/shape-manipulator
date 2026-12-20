"""The interactive Codex profile. Headless roles have no broad read grant."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

from . import browser_sites, diagnostics
from .core import HandleError

CONNECTION = "reads.json"
# Keep future files covered too, in particular short-lived assignment bearers,
# atomic config replacements and sessions opened while this one is running.
_BROWSER = (browser_sites.PROFILE, browser_sites.RUNTIME, browser_sites.RUNTIME + "/**")
_INSTANCE = (
    *_BROWSER,
    "config.toml", "tmp????????", diagnostics.TOKEN_FILE, "mcp-*.json", "runs/*.mcp.json",
    f"research-threads/*/{CONNECTION}", "research-threads/*/.codex",
)
_CODEX = ("auth.json", ".auth-*", ".credentials.json", "secrets", "config.toml", "tmp????????")
_CLAUDE = (".credentials.json", "settings*.json", "backups")
_PERSONAL = (
    ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker/config.json",
    ".git-credentials", ".gitconfig", ".netrc", ".npmrc", ".pypirc",
    ".claude.json", ".claude.json.*", ".mcp.json", ".cursor/mcp.json", "Library/Keychains",
    "Library/Application Support/Claude/claude_desktop_config.json",
)
_CONFIG = ("gh", "gcloud", "git/credentials", "git/config")
_PROJECT = (".mcp.json", ".env", ".env.local")
_OVERRIDES = (
    "GH_CONFIG_DIR", "CLOUDSDK_CONFIG", "AZURE_CONFIG_DIR", "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_CONFIG_FILE", "GOOGLE_APPLICATION_CREDENTIALS", "GIT_CONFIG_GLOBAL",
)


def browser_path(path: str) -> bool:
    return any(path.endswith("/" + name) for name in _BROWSER)


def _check_links(path: Path, *, runtime: bool = False) -> None:
    # A second name for a protected inode defeats path-based sandbox rules.
    # Inspect metadata only, never the credential contents.
    try:
        info = path.lstat()
    except FileNotFoundError:  # Rotating credentials and short-lived run files.
        return
    # Chrome creates process locks and socket aliases in a disposable
    # data directory. Still inspect every regular file for extra names.
    if runtime and stat.S_ISLNK(info.st_mode) and path.name in (
            "SingletonCookie", "SingletonLock", "SingletonSocket", "RunningChromeVersion"):
        return
    if stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
        raise HandleError(f"Linked research credential path: {path}. Remove the link and retry.")
    if stat.S_ISDIR(info.st_mode):
        runtime = runtime or path.as_posix().endswith("/" + browser_sites.RUNTIME)
        try:
            for child in path.iterdir():
                _check_links(child, runtime=runtime)
        except FileNotFoundError:
            pass


def filesystem(home: Path, root: Path) -> dict[str, str]:
    scratch = root / "tmp"
    if root.resolve() != root or scratch.resolve() != scratch or not scratch.is_dir():
        raise HandleError("Expected a private research scratch directory")
    # Code supplied by a project must never silently grant command approvals.
    for location in (root, root / "code"):
        rules_dir = location / ".codex/rules"
        if rules_dir.is_symlink() or any(rules_dir.glob("*.rules")):
            raise HandleError("Unexpected project command rules in the research thread")
    rules = {":root": "read", str(scratch): "write"}
    if sys.platform == "darwin":
        # Seatbelt compiles these basename denials without walking the disk.
        rules.update({f"/**/{name}": "deny" for name in (*_PROJECT, *_BROWSER)})
    user = Path.home().resolve()

    def protect(base: Path, names: tuple[str, ...], *, check: bool = True) -> None:
        if any(c in str(base) for c in "*?[]{}\\"):
            raise HandleError(f"Unexpected pattern in research credential directory: {base}")
        for name in names:
            path = base / name
            if scratch.is_relative_to(path):
                raise HandleError("Research scratch overlaps a protected directory")
            rules[str(path)] = "deny"
            if check and not name.endswith("/**"):
                for match in base.glob(name):
                    if match.parent.resolve() != match.parent:
                        raise HandleError(f"Linked research credential directory: {match.parent}")
                    _check_links(match)

    def locations(key: str, default: Path, names: tuple[str, ...]) -> Path:
        selected = Path(os.environ.get(key) or default).expanduser().resolve()
        # A throwaway SM_ROOT must not enumerate the user's live instances.
        protect(default, names, check=key != "SM_ROOT" or default == selected)
        if selected != default:
            protect(selected, names)
        return selected

    protect(user, _PERSONAL)
    locations("CODEX_HOME", user / ".codex", _CODEX)
    locations("CLAUDE_CONFIG_DIR", user / ".claude", _CLAUDE)
    locations("XDG_CONFIG_HOME", user / ".config", _CONFIG)
    for key in _OVERRIDES:
        if value := os.environ.get(key):
            path = Path(value).expanduser().resolve()
            if not path.name or any(c in path.name for c in "*?[]{}\\"):
                raise HandleError(f"Unexpected research credential path in {key}")
            if path != Path(os.devnull):
                protect(path.parent, (path.name,))
    siblings = tuple(f"*/{name}" for name in _INSTANCE)
    instances = locations("SM_ROOT", user / ".shape-manipulator", siblings)
    home = home.resolve()
    if home.parent != instances:
        protect(home.parent, siblings)
    protect(home, _INSTANCE)
    # Pin our own paths independently of the globs for other sessions.
    rules[str(root / CONNECTION)] = "deny"
    rules[str(root / ".codex")] = "deny"
    return rules
