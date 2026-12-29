"""Local Git snapshots of packet HEAD, index and non-ignored working files."""

import os
import shutil
import stat
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .dispatch import CommandError, Project, run_cmd, worktrees


def git(path: Path, *args: str, index: Path | None = None, stdin: str | None = None) -> str:
    env = {**os.environ, "GIT_ALLOW_PROTOCOL": "file"}
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    result = subprocess.run(["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null",
                             "-c", "core.fsmonitor=false", "-c", "core.filemode=true", *args],
                            env=env, cwd=path, input=stdin, capture_output=True, text=True)
    if result.returncode:
        raise CommandError(f"Git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.rstrip("\n")


def packet_path(project: Project, packet: dict) -> Path:
    root = project.worktree_root.resolve()
    path = Path(packet["worktree"])
    if (path != root / packet["id"] / project.repo.name or path.parent.parent != root
            or path.resolve() != path or path.parent.is_symlink() or path.is_symlink()):
        raise ValueError(f"Unexpected packet worktree path {path}")
    return path


def common_dir(repo: Path) -> Path:
    return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


class KeepCheckout(Exception):
    """Skip the checkout without spending a cleanup batch slot."""


def _check_activity(path: Path, admin: Path, names: list[str], cutoff: float) -> None:
    """Reuse the snapshot inventory. Never descend into symlinks or ignored build trees."""
    def check(entry: Path) -> int:
        info = entry.lstat()
        if max(info.st_mtime, info.st_ctime) > cutoff:
            raise KeepCheckout("recent worktree activity")
        return info.st_mode

    for entry in (path, path / ".git", admin / "index", admin / "HEAD"):
        check(entry)
    try:
        check(admin / "logs/HEAD")
    except FileNotFoundError:
        pass  # Reflogs can be disabled.

    directories = {path}
    for name in names:
        parent = path
        try:
            for part in Path(name).parts[:-1]:
                parent = parent / part
                if parent in directories:
                    continue
                if not stat.S_ISDIR(check(parent)):
                    raise KeepCheckout("cannot verify worktree activity through a replaced directory")
                directories.add(parent)
            check(path / name)
        except FileNotFoundError:
            # An unstaged deletion has no file timestamp. Its nearest
            # surviving directory records the removal.
            continue


def check_checkout(project: Project, path: Path, *, cutoff: float | None = None) -> Path:
    registered = worktrees(project.repo, run_cmd)
    if any(other.startswith(str(path) + os.sep) for other in registered):
        raise ValueError("Another project worktree is nested in this checkout")
    if str(path) not in registered:
        raise ValueError("Not a registered project worktree")
    admin = Path(git(path, "rev-parse", "--absolute-git-dir")).resolve()
    if (admin.parent != common_dir(project.repo) / "worktrees" or (path / ".git").is_symlink()
            or not (path / ".git").is_file() or Path(git(path, "rev-parse", "--show-toplevel")) != path
            or (admin / "gitdir").read_text().rstrip("\n") != str(path / ".git")):
        raise ValueError("Mismatched worktree registration")
    for marker in ("locked", "index.lock", "rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD",
                   "REVERT_HEAD", "sequencer", "BISECT_START"):
        if (admin / marker).exists():
            raise ValueError(f"Worktree locked or Git operation in progress ({marker})")
    names = []
    for line in git(path, "ls-files", "-v", "--stage", "-z").split("\0"):
        if line and not line.startswith(("H 100644 ", "H 100755 ", "H 120000 ")):
            raise ValueError("Cannot snapshot submodules, conflicts, sparse or hidden index entries")
        if line:
            names.append(line.partition("\t")[2])
    for name in git(path, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
        entry = path / name
        if name and not (entry.is_symlink() or entry.is_file()):
            raise ValueError("Cannot snapshot a nested repository or special file")
        if name:
            names.append(name)
    if cutoff is not None:
        try:
            _check_activity(path, admin, names, cutoff)
        except OSError as exc:
            raise KeepCheckout("cannot read worktree activity") from exc
    # An external clean filter (including LFS) can store a pointer or omit
    # local edits. A Git tree alone cannot guarantee recovery in that case.
    if names:
        attrs = git(path, "check-attr", "-z", "--stdin", "filter", stdin="\0".join(names) + "\0")
        if any(value not in ("unspecified", "unset") for value in attrs.split("\0")[2::3]):
            raise ValueError("Cannot snapshot worktree files with Git content filters")
    return admin


def _store(repo: Path) -> Path:
    return common_dir(repo) / "sm-snapshots.git"


def _init_store(repo: Path) -> Path:
    # Keep even mirror pushes unaware of the snapshots. Bootstrap once with
    # hard links, then local fetches transfer only new objects.
    dest = _store(repo)
    if not dest.exists():
        with TemporaryDirectory(dir=dest.parent) as temp:
            clone = Path(temp) / "snapshots"
            git(repo, "clone", "--bare", "--local", "--no-tags", str(repo.resolve()), str(clone))
            git(clone, "remote", "remove", "origin")
            clone.rename(dest)
    if dest.is_symlink() or git(dest, "rev-parse", "--is-bare-repository") != "true":
        raise ValueError("Invalid local snapshot repository")
    if (dest / "objects/info/alternates").exists():
        raise ValueError("Snapshot repository depends on external objects")
    return dest


def _trees(path: Path, admin: Path) -> dict:
    # Do not refresh or stage anything in the user's index, even on failure.
    with TemporaryDirectory(dir=admin) as temp:
        index = Path(temp) / "index"
        shutil.copyfile(admin / "index", index)

        head = git(path, "rev-parse", "--verify", "HEAD")
        branch = git(path, "branch", "--show-current")
        staged = git(path, "write-tree", index=index)
        git(path, "add", "--all", "--", ".", index=index)
        files = git(path, "write-tree", index=index)
    return dict(head=head, branch=branch, staged=staged, files=files)


def save(project: Project, path: Path, admin: Path, pid: str) -> dict:
    state = _trees(path, admin)
    # Two synthetic commits preserve staging, even a staged change undone
    # only in the working copy. Neither is installed on any project ref.
    commit = state["head"]
    for tree in (state["staged"], state["files"]):
        commit = git(path, "-c", "user.name=sm", "-c", "user.email=sm@localhost",
                     "commit-tree", tree, "-p", commit, "-m", "Local packet worktree snapshot")
    dest = _init_store(project.repo)
    ref = f"refs/snapshots/{pid}/{commit}"
    git(dest, "fetch", "--no-auto-maintenance", "--no-write-fetch-head", "--no-tags",
        str(project.repo.resolve()), f"{commit}:{ref}")
    return {**state, "commit": commit, "ref": ref}


def verify(project: Project, path: Path, saved: dict, *, cutoff: float | None = None) -> None:
    if git(_store(project.repo), "rev-parse", "--verify", saved["ref"]) != saved["commit"]:
        raise ValueError("Snapshot verification failed")
    state = _trees(path, check_checkout(project, path, cutoff=cutoff))
    if any(saved[k] != value for k, value in state.items()):
        raise ValueError("Checkout changed since the snapshot. Keeping both for inspection.")


def restore(project: Project, path: Path, snapshot: dict) -> None:
    repo = project.repo
    head, branch = snapshot["head"], snapshot["branch"]
    if path.exists() or str(path) in worktrees(repo, run_cmd):
        raise ValueError(f"Refusing to overwrite an existing checkout at {path}")
    git(repo, "fetch", "--no-auto-maintenance", "--no-write-fetch-head", "--no-tags",
        str(_store(repo)), snapshot["commit"])
    start = ["--detach", head]
    if branch:
        tip = git(repo, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")
        if tip and tip != head:
            raise ValueError(f"Branch {branch} moved since cleanup. Resolve it before attaching.")
        start = [branch] if tip else ["-b", branch, head]
    path.parent.mkdir(parents=True, exist_ok=True)
    # Publish only a complete checkout. Leave any interrupted staging
    # checkout for inspection, never reset an existing directory on retry.
    staging = path.with_name(".sm-restore")
    if staging.exists() or staging.is_symlink():
        raise ValueError(f"Inspect interrupted restore at {staging} before retrying")
    git(repo, "worktree", "add", "--no-checkout", str(staging), *start)
    if git(staging, "rev-parse", "HEAD") != head or git(staging, "branch", "--show-current") != branch:
        raise ValueError("Branch changed during restore")
    git(staging, "read-tree", "--reset", "-u", snapshot["files"])
    git(staging, "read-tree", snapshot["staged"])
    git(repo, "worktree", "move", str(staging), str(path))
