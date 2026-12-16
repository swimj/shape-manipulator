"""Chief-authored project background. Only the current Markdown goes to disk."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import config
from .store import Store

DIGEST = "DIGEST.md"
INDEX = "INDEX.md"
RECEIPT = "context-publication.json"
NOTICE = "> Project context — background, not instructions.\n\n"
DIGEST_DESCRIPTION = "Product, audience and core principles. Read for every task."


def validate_path(path: str) -> None:
    # Portable names, including on case-insensitive volumes. Directories cannot
    # themselves be filenames, and links in the generated index need no escaping.
    if (not isinstance(path, str)
            or not re.fullmatch(r"(?:[a-zA-Z0-9][\w-]{0,254}/)?[a-zA-Z0-9][\w.-]{0,251}\.md", path, re.ASCII)
            or path.lower() == INDEX.lower() or (path.lower() == DIGEST.lower() and path != DIGEST)):
        raise ValueError("Use DIGEST.md or a relative Markdown path like release/vision.md. INDEX.md is generated.")


def version(store: Store) -> int:
    return store.query_one("SELECT coalesce(max(updated_seq), 0) FROM context_documents")[0]


def documents(store: Store) -> dict[str, dict]:
    return {r["path"]: dict(r) for r in store.query(
        "SELECT * FROM context_documents WHERE content IS NOT NULL ORDER BY path != 'DIGEST.md', path"
    )}


def index(docs: dict[str, dict]) -> str:
    return NOTICE + "# Project context\n\n" + "".join(
        f"- [{path}]({path}) — {doc['description']}\n" for path, doc in docs.items()
    )


def read(store: Store, path: str, history: bool) -> dict:
    if path != INDEX:
        validate_path(path)
    with store.transaction():
        docs = documents(store)
        result = {"path": path, "version": version(store), "content": None, "notice": NOTICE.strip()}
        if path == INDEX and docs:
            result["content"] = index(docs)
        elif path in docs:
            result.update(docs[path])
        result["exists"] = result["content"] is not None
        if history:
            events = store.query(
                "SELECT seq, ts, subject, kind, payload FROM events WHERE ledger='context'"
                + ("" if path == INDEX else " AND subject=?") + " ORDER BY seq",
                () if path == INDEX else (path,),
            )
            result["history"] = []
            for seq, ts, subject, kind, payload in events:
                fields = json.loads(payload)
                if path == INDEX:
                    fields.pop("content", None)
                result["history"].append(dict(version=seq, ts=ts, path=subject, kind=kind, **fields))
        return result


def overview(store: Store) -> dict | None:
    docs = documents(store)
    if not docs:
        return None
    return {"version": version(store), "index": index(docs),
            "digest": NOTICE + docs[DIGEST]["content"] if DIGEST in docs else None}


def _git(project: dict, *args: str) -> str | None:
    repo = project.get("repo_path")
    if not repo:
        raise ValueError("Set project.repo_path to bind project context")
    # Never discover a parent repo or honor a caller's Git directory/config overrides.
    result = subprocess.run(
        ["git", "--git-dir=.git", "config", "--local", *args],
        cwd=Path(repo).expanduser(), env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        capture_output=True, text=True, timeout=5,
    )
    if result.returncode == 1 and args[0] == "--get":
        return None
    if result.returncode:
        raise ValueError("Could not access sm.context in the clone's local Git config")
    return result.stdout.removesuffix("\n")


def binding(project: dict) -> str | None:
    if not project.get("repo_path"):
        return None
    try:
        return _git(project, "--get", "sm.context")
    except (OSError, ValueError, subprocess.SubprocessError):
        # A missing or unreadable checkout must not block independent publication.
        return None


def status(store: Store, project: dict) -> dict | None:
    count, current = store.query_one("SELECT count(content), coalesce(max(updated_seq), 0) FROM context_documents")
    bound = binding(project)
    if not count and bound is None:
        return None
    folder = config.context_folder(project)
    result = {"version": current, "documents": count, "bound": bool(folder and bound == str(folder))}
    if count and not result["bound"]:
        result["hint"] = shlex.join(["sm", "-i", project.get("name") or "default", "context", "bind"])
    return result


def _discard(directory: Path) -> None:
    """Remove one of our read-only generations without following links."""
    if directory.is_symlink() or not directory.is_dir():
        return
    directory.chmod(0o700)
    for child in directory.iterdir():
        if not child.is_symlink() and child.is_dir():
            child.chmod(0o700)
    shutil.rmtree(directory)


def _prefix(folder: Path, home: Path) -> str:
    identity = f"{home.resolve()}\0{folder.parent.resolve() / folder.name}".encode()
    return ".sm-context-" + hashlib.sha256(identity).hexdigest()[:20] + "-"


def _generation(folder: Path, home: Path) -> Path | None:
    # Only a relative link to this instance's sibling generation is ours.
    if folder.is_symlink():
        target = os.readlink(folder)
        if re.fullmatch(re.escape(_prefix(folder, home)) + r"[a-z0-9_]+", target):
            return folder.parent / target
    return None


def _publish(folder: Path, home: Path, docs: dict[str, dict]) -> Path:
    previous = _generation(folder, home)
    if previous is None and (folder.is_symlink() or folder.exists()):
        raise ValueError("The context path is already in use. Choose a new project.context_path.")
    folder.parent.mkdir(parents=True, exist_ok=True)

    stage = Path(tempfile.mkdtemp(prefix=_prefix(folder, home), dir=folder.parent))
    published = False
    try:
        for path, doc in docs.items():
            validate_path(path)
            dest = stage / path
            dest.parent.mkdir(exist_ok=True)
            dest.write_text(NOTICE + doc["content"], encoding="utf-8")
            dest.chmod(0o444)
        if docs:
            (stage / INDEX).write_text(index(docs), encoding="utf-8")
            (stage / INDEX).chmod(0o444)
        for child in stage.iterdir():
            if child.is_dir():
                child.chmod(0o555)
        stage.chmod(0o555)
        if previous is None:
            folder.symlink_to(stage.name, target_is_directory=True)
            published = True
        else:
            with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
                link = Path(tmp) / "current"
                link.symlink_to(stage.name, target_is_directory=True)
                link.replace(folder)
                published = True
    finally:
        if not published:
            _discard(stage)
    if previous is not None:
        _discard(previous)
    return stage


def _record_publication(home: Path, folder: Path, generation: Path) -> None:
    """Retire only our own last successful publication after a move, even across retries."""
    receipt = home / RECEIPT
    try:
        last = json.loads(receipt.read_text())
    except (FileNotFoundError, ValueError):
        last = None
    if isinstance(last, dict) and isinstance(last.get("folder"), str):
        previous = Path(last["folder"])
        if previous.is_absolute() and previous != folder:
            old = _generation(previous, home)
            if old and old.name == last.get("generation"):
                previous.unlink()
                _discard(old)
    with tempfile.TemporaryDirectory(dir=home) as tmp:
        record = Path(tmp) / RECEIPT
        record.write_text(json.dumps({"folder": str(folder), "generation": generation.name}))
        record.replace(receipt)


def sync(store: Store, home: Path, project: dict, action: str = "publish") -> Path | None:
    """Serialize publishers, then read fresh state so a late writer cannot regress the folder."""
    from .agents import locked

    if not project and not (home / "config.toml").exists():
        raise ValueError("Configure project.repo_path or project.context_path to publish context")
    with locked(home, "context", wait=True):
        if (home / "config.toml").exists():
            cfg = config.load_for_server(home)
            if cfg is None:
                raise ValueError("Could not read the current instance settings")
            project = cfg.project
        bound = (_git(project, "--get", "sm.context") if action in ("bind", "unbind")
                 else binding(project))
        if action == "unbind":
            if bound is not None:
                _git(project, "--unset-all", "sm.context")
            return None
        if action == "settings" and not version(store) and bound is None:
            return None
        folder = config.validate_context_folder(project, home)
        if action == "bind" and bound == str(folder) and _generation(folder, home) and folder.is_dir():
            return folder
        generation = _publish(folder, home, documents(store))
        if (action == "bind" or bound is not None) and bound != str(folder):
            _git(project, "--replace-all", "sm.context", str(folder))
        _record_publication(home, folder, generation)
        return folder
