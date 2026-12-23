"""Prepare the chief's workspace and publish a detached checkout for code reads."""

from __future__ import annotations

import shutil
import tempfile
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path

from .agents import locked
from .config import Config, LockBusy
from .dispatch import CommandError, Project, run_cmd

CHECKOUT_SLOTS = (Path(".checkout-a"), Path(".checkout-b"))


def current(home: Path) -> Path:
    return home.resolve() / "chief-code" / "current"


def memory_dir(home: Path) -> Path:
    return current(home).parent / "memory"


def launch_dir(home: Path, allow_bash: bool) -> Path:
    workspace = current(home).parent
    return workspace / ".shell" if allow_bash else workspace


def prepare_shell(home: Path, *, with_code: bool = False) -> None:
    """Keep relative paths stable without giving Claude the workspace as a write root."""
    cwd = launch_dir(home, True)
    with locked(home, "chief-copy", wait=True):
        _ensure_root(cwd.parent)
        _ensure_root(cwd)
        if with_code:
            # Claude skips missing grants at startup. An empty slot has no
            # .git directory, so _prepare replaces it on first publication.
            for slot in CHECKOUT_SLOTS:
                _ensure_root(cwd.parent / slot)
        for target in (memory_dir(home), current(home)):
            link = cwd / target.name
            expected = Path("..") / target.name
            if not link.is_symlink() and not link.exists():
                link.symlink_to(expected, target_is_directory=True)
            elif not link.is_symlink() or link.readlink() != expected:
                raise ValueError(f"Unexpected chief launch path: {link}")


def _ensure_root(root: Path) -> None:
    if root.is_symlink():
        raise ValueError(f"Chief workspace must be an instance-owned directory: {root}")
    root.mkdir(mode=0o700, exist_ok=True)


def prepare_memory(home: Path) -> Path | None:
    """Move legacy memory on launch. Return its import folder if both trees had content."""
    memory = memory_dir(home)
    legacy = home / "chief-memory"
    with locked(home, "chief-copy", wait=True):
        _ensure_root(memory.parent)
        for path in (memory, legacy):
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise ValueError(f"Chief memory must be an instance-owned directory: {path}")
        if not legacy.exists():
            memory.mkdir(mode=0o700, exist_ok=True)
        elif not memory.exists() or not any(memory.iterdir()):
            legacy.rename(memory)  # Atomic even when replacing an empty directory.
        elif not any(legacy.iterdir()):
            legacy.rmdir()
        else:
            imported = Path(tempfile.mkdtemp(prefix="imported-chief-memory-", dir=memory))
            try:
                legacy.rename(imported)
            except OSError:
                imported.rmdir()  # Discard the empty reservation so the next launch can retry.
                raise
            return imported
    return None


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


def _clone(path: Path, repo: Path) -> None:
    _remove(path)
    # This remote names Justin's local clone. Its local branches can lag the upstream origin.
    run_cmd(["git", "clone", "--shared", "--no-checkout", "--no-tags", "--origin", "codeline",
             "--", str(repo), str(path)])


def _prepare(path: Path, repo: Path, revision: str) -> None:
    checkout = [*_git(path), "checkout", "--detach", revision]
    if _clean_checkout(path):
        try:
            run_cmd(checkout, cwd=path)  # reuse the previous checkout and update only changed files
            return
        except CommandError:
            pass  # the source repo or its object store may have moved
    _clone(path, repo)
    run_cmd(checkout, cwd=path)


def private_checkout(path: Path, repo: Path, revision: str, *, fetch_missing: bool = False) -> None:
    """Borrow objects but keep a private index and refs, without any remote."""
    _clone(path, repo)
    run_cmd([*_git(path), "remote", "remove", "codeline"], cwd=path)
    if fetch_missing:
        # A merge can be newer than the local clone. Fetch into the private
        # object store, leaving the project's objects, refs and FETCH_HEAD alone.
        try:
            run_cmd([*_git(path), "cat-file", "-e", revision + "^{commit}"], cwd=path)
        except CommandError:
            url = run_cmd(["git", "remote", "get-url", "origin"], cwd=repo).rstrip("\n")
            try:
                run_cmd([*_git(path), "fetch", "--no-tags", "--no-write-fetch-head", "--", url, revision], cwd=repo)
            except CommandError:
                # The origin URL in Git's diagnostic can include credentials.
                raise CommandError(f"Could not fetch merge commit {revision} from origin") from None
    run_cmd([*_git(path), "checkout", "--detach", revision], cwd=path)


@contextmanager
def scratch(cfg: Config, home: Path, snapshot: dict[str, str] | None):
    """Keep build products out of the trusted workspace and every publication slot."""
    with tempfile.TemporaryDirectory(dir=home.resolve(), prefix=".chief-") as directory:
        root = Path(directory)
        for name in ("tmp", "cache"):
            (root / name).mkdir(mode=0o700)
        work = root / "work"
        if snapshot:
            # Use the launch SHA, even if another publisher has rotated current.
            private_checkout(work, Project.from_config(cfg, home).repo.resolve(), snapshot["commit"])
        else:
            work.mkdir(mode=0o700)
        yield root


def refresh(cfg: Config, home: Path, *, wait: bool = True, timings=None) -> dict[str, str]:
    """Swap the published link only after the new checkout succeeds. Keep the preceding copy
    until the next replacement so a read already in progress can finish."""
    project = Project.from_config(cfg, home)
    link = current(home)
    root = link.parent
    repo = project.repo.resolve()
    if root.is_relative_to(repo) or repo.is_relative_to(root):
        raise ValueError(f"The chief copy and repo_path must be separate directories: {root}, {repo}")
    with locked(home, "chief-copy", wait=wait):
        with timings.measure("fetch") if timings else nullcontext():
            revision = project.fetch_base()
        checked_at = datetime.now(UTC).isoformat(timespec="seconds")
        _ensure_root(root)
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
                active = slot
            except BaseException:
                _remove(pending)
                _remove(checkout)
                raise
        return {"path": str(link), "target": str(root / active), "ref": f"origin/{project.base}",
                "commit": revision, "checked_at": checked_at}


def _published_revision(cfg: Config, home: Path) -> str:
    try:
        return refresh(cfg, home, wait=False)["commit"]
    except LockBusy:
        link = current(home)
        slot = link.readlink() if link.is_symlink() else None
        if link.parent.is_symlink() or slot not in CHECKOUT_SLOTS or not _clean_checkout(link.parent / slot):
            raise CommandError(f"Refresh in progress with no usable published checkout at {link}") from None
        # Capture HEAD through the atomic publication. Both slots may be reused during the pass.
        return run_cmd([*_git(link), "rev-parse", "--verify", "HEAD^{commit}"], cwd=link).strip()


def prepare_shaper(cfg: Config, home: Path, *, dry_run: bool = False,
                   revision: str | None = None) -> tuple[Path, str | None]:
    """Pin the published commit for one pass. The caller holds the shaper lock."""
    checkout = home.resolve() / "shaper-code"
    repo = Project.from_config(cfg, home).repo.resolve()
    if checkout.is_symlink() or checkout.is_relative_to(repo) or repo.is_relative_to(checkout):
        raise ValueError(f"The shaper copy and repo_path must be separate directories: {checkout}, {repo}")
    if dry_run:
        return checkout, None
    revision = revision or _published_revision(cfg, home)
    _prepare(checkout, repo, revision)
    return checkout, revision
