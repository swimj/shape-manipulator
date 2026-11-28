"""Publish a complete detached checkout for readers in a long-lived chief session."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

from .agents import locked
from .config import Config
from .dispatch import CommandError, Project, run_cmd

CHECKOUT_SLOTS = (Path(".checkout-a"), Path(".checkout-b"))


def current(home: Path) -> Path:
    return home.resolve() / "chief-code" / "current"


def _remove(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)


def _git(path: Path) -> list[str]:
    # Always target this slot's private HEAD, index and working directory.
    return ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            f"--git-dir={path / '.git'}", f"--work-tree={path}"]


def _clean_checkout(path: Path, revision: str | None = None) -> bool:
    git_dir = path / ".git"
    if path.is_symlink() or git_dir.is_symlink() or not git_dir.is_dir() or (git_dir / "commondir").exists():
        return False
    try:
        head = (git_dir / "HEAD").read_text().strip()
        if head.startswith("ref:") or (revision is not None and head != revision):
            return False
        return not run_cmd([*_git(path), "--no-optional-locks", "status", "--porcelain",
                            "--ignored", "--untracked-files=all"], cwd=path)
    except (CommandError, OSError, UnicodeError):
        return False


def _prepare(path: Path, repo: Path, revision: str) -> None:
    checkout = [*_git(path), "checkout", "--detach", revision]
    if _clean_checkout(path):
        try:
            run_cmd(checkout, cwd=path)  # reuse the previous checkout and update only changed files
            return
        except CommandError:
            pass  # the source repo or its object store may have moved
    _remove(path)
    # This remote names Justin's local clone. Its local branches can lag the upstream origin.
    run_cmd(["git", "clone", "--shared", "--no-checkout", "--no-tags", "--origin", "codeline",
             "--", str(repo), str(path)])
    run_cmd(checkout, cwd=path)


def refresh(cfg: Config, home: Path, *, wait: bool = True) -> dict[str, str]:
    """Swap the published link only after the new checkout succeeds. Keep the preceding copy
    until the next replacement so a read already in progress can finish."""
    if not cfg.project.get("transition"):
        raise ValueError("Chief code access requires transition mode")
    project = Project.from_config(cfg, home)
    link = current(home)
    root = link.parent
    repo = project.repo.resolve()
    if root.is_relative_to(repo) or repo.is_relative_to(root):
        raise ValueError(f"The chief copy and repo_path must be separate directories: {root}, {repo}")
    with locked(home, "chief-copy", wait=wait):
        revision = project.fetch_base()
        checked_at = datetime.now(UTC).isoformat(timespec="seconds")
        if root.is_symlink() or (root.exists() and not root.is_dir()):
            _remove(root)
        root.mkdir(mode=0o700, exist_ok=True)
        active = link.readlink() if link.is_symlink() else None
        if active not in CHECKOUT_SLOTS or not _clean_checkout(root / active, revision):
            slot = CHECKOUT_SLOTS[1] if active == CHECKOUT_SLOTS[0] else CHECKOUT_SLOTS[0]
            checkout = root / slot
            pending = root / ".publishing"
            _remove(pending)
            try:
                _prepare(checkout, repo, revision)
                pending.symlink_to(slot, target_is_directory=True)
                if link.is_dir() and not link.is_symlink():
                    _remove(link)  # repair a broken publication
                pending.replace(link)
            except BaseException:
                _remove(pending)
                _remove(checkout)
                raise
        return {"path": str(link), "ref": f"origin/{project.base}", "commit": revision, "checked_at": checked_at}
