"""Chief-to-Chief delivery on one mini. Never nest the two stores' transactions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from . import chief_copy, chief_reads, config, handin_files, handins, inspection, projector
from .core import Caller, Core, HandleError, _handin_payload, _nonempty, _require, receive_handin
from .handin_files import Attachment
from .ids import new_id
from .store import Store, dumps


@contextmanager
def file_grant(home: Path, directories: list[str], session: str | None, scratch: Path | None):
    """Bind the private MCP client to this launch's extra directories and scratch."""
    allowed = (chief_reads.session_uploads(session), chief_reads.REX_UPLOADS.expanduser(), handin_files.root(home))
    roots = [str(path) for path in allowed if path and str(path) in directories]
    if scratch:
        roots.append(str(scratch / "work"))
    with tempfile.NamedTemporaryFile(dir=home / "locks", prefix="message-files-", mode="w") as grant:
        json.dump(roots, grant)
        grant.flush()
        yield Path(grant.name).name


def _roots(core: Core, caller: Caller) -> list[Path]:
    home = core.instance_dir.resolve()
    roots = [chief_copy.memory_dir(home)]
    if caller.file_grant:
        _require(bool(re.fullmatch(r"message-files-[a-z0-9_]+", caller.file_grant)), "Invalid attachment grant")
        with inspection.open_readonly(home / "locks" / caller.file_grant) as fd:
            roots.extend(map(Path, json.loads(os.read(fd, 65536))))
    else:
        roots.append(handin_files.root(home))
    return roots


def _read(path: Path, remaining: int, *, home: Path | None = None) -> bytes:
    # Pin every component, including the final file. In particular, a link in
    # writable memory or scratch must never turn into a credential read.
    with inspection.open_readonly(path) as fd:
        info = os.fstat(fd)
        if home:
            # A private file can itself point into a permitted directory.
            for name in chief_reads.PRIVATE_FILES:
                try:
                    private = (home / name).stat()
                except FileNotFoundError:
                    continue
                _require(not os.path.samestat(info, private), "Refused a private attachment")
        size = info.st_size
        handin_files.check_size(size, remaining, path.name)
        data = os.pread(fd, size + 1, 0)
        _require(len(data) == size, "Attachment changed while copying")
        return data


def _attachments(core: Core, caller: Caller, paths: list[str]) -> list[Attachment]:
    if not paths:
        return []
    handin_files.check_count(len(paths))
    roots = _roots(core, caller)
    current = chief_copy.current(core.instance_dir)
    files = []
    remaining = handin_files.MAX_TOTAL_BYTES
    for value in paths:
        path = Path(value)
        if core.project.get("repo_path") and path.is_relative_to(current):
            # Only sm's publication link may be traversed, to one of two fixed slots.
            slot = current.readlink()
            _require(slot in chief_copy.CHECKOUT_SLOTS, "Invalid published checkout")
            path = current.parent / slot / path.relative_to(current)
        else:
            _require(any(path.is_relative_to(root) for root in roots),
                     "Attachment outside this Chief's memory, hand-ins, published code, uploads or scratch")
        name = path.name.casefold()
        _require(".." not in path.parts and not any(part.casefold() == ".git" for part in path.parts)
                 and name not in chief_reads.PRIVATE_FILES and not name.startswith((".env", "mcp-"))
                 and not name.endswith(".mcp.json"),
                 "Refused private or unsafe attachment path")
        data = _read(path, remaining, home=core.instance_dir)
        remaining -= len(data)
        files.append(Attachment(path.name, data))
    return files


def _copies(home: Path, id: str, payload: dict) -> list[Attachment]:
    remaining = handin_files.MAX_TOTAL_BYTES
    files = []
    for entry in handin_files.describe(home, id, payload.get("attachments", [])):
        _require(not entry["removed"], "The saved attachment copy is unavailable")
        data = _read(Path(entry["path"]), remaining)
        _require(hashlib.sha256(data).hexdigest() == entry["sha256"], "The saved attachment copy changed")
        files.append(Attachment(entry["name"], data, entry["type"]))
        remaining -= len(data)
    return files


def projects(home: Path) -> list[str]:
    try:
        return [name for name in config.instances(include_unreadable=True)
                if name != home.name and not (config.root() / name).is_symlink()]
    except OSError:
        raise HandleError("Cannot list local sm instances") from None


def _destination(core: Core, name: str) -> tuple[Path, Path]:
    _require(name != core.instance_dir.name, "Cannot send a project message to itself")
    _require(name in projects(core.instance_dir), f"Unknown sm instance {name!r}. Use an exact name from project_list.")
    home = config.root().resolve() / name
    path = home / "config.toml"
    _require(not path.is_symlink(), "Recipient configuration unavailable")
    try:
        cfg = config.load(path)
    except (ValueError, TypeError, KeyError, AttributeError, SystemExit, OverflowError, RuntimeError):
        raise HandleError("Incompatible recipient configuration") from None
    _require(bool(cfg.tokens.get("chief")), "Incompatible recipient configuration")
    db = cfg.db_path
    _require(db.is_absolute() and not db.is_symlink() and db.is_file(), "Recipient database unavailable")
    _require(not db.samefile(core.store.path), "Cannot send a project message to itself")
    return home, db


def received(store: Store, id: str, origin: dict) -> bool:
    """Check at open and again under the recipient writer, including after review."""
    _require(store.query_one("PRAGMA user_version")[0] == projector.INDEX_VERSION,
             "Incompatible recipient database. Open the instance with the same sm version first.")
    row = store.query_one("""
        SELECT actor, kind, json_extract(payload, '$.project_message') AS origin
        FROM events WHERE subject=? AND kind IN ('handin_received','project_message_created')
    """, (id,))
    if not row:
        return False
    _require(row["actor"] == "system:project" and row["kind"] == "handin_received"
             and json.loads(row["origin"]) == origin, "Conflicting message receipt")
    return True


def _deliver(core: Core, id: str, payload: dict) -> None:
    origin = payload["project_message"]
    home, db = _destination(core, origin["recipient"])
    # Opening a peer must never initialize it, upgrade it or run its workers.
    with closing(Store(db, initialize=False)) as peer:
        if received(peer, id, origin):
            return
        files = _copies(core.instance_dir, id, payload)
        refs = [f"Reply to {origin['reply_to']}"] if origin["reply_to"] else []
        receive_handin(peer, payload["summary"], handins.PROJECT_LABEL + origin["sender"],
                       payload["body"].encode(), refs, [], instance_dir=home, attachments=files,
                       message_id=id, project_message=origin)


def _saved(store: Store, request_id: str) -> sqlite3.Row | None:
    return store.query_one("""
        SELECT m.id, m.delivered, e.payload FROM project_messages m JOIN events e ON e.seq=m.created_seq
        WHERE m.request_id=?
    """, (request_id,))


def _reserve(core: Core, caller: Caller, id: str, payload: dict, files: list[Attachment]) -> sqlite3.Row:
    """Stage the immutable local copy, then race only on the request key."""
    store, home = core.store, core.instance_dir
    with handin_files.transfer_resources() as resources:
        if files:
            tmp, metadata = resources.enter_context(handin_files.message_stage(store, home, id, files))
            payload["attachments"] = [dict(entry, sha256=hashlib.sha256(file.data).hexdigest())
                                      for entry, file in zip(metadata, files, strict=True)]
        with store.transaction():
            if existing := _saved(store, payload["request_id"]):
                return existing
            if files:
                resources.enter_context(handin_files.publish(home, id, tmp))
            store.append("project_message_created", actor=caller.actor, subject=id, payload=payload)
            saved = _saved(store, payload["request_id"])
            assert saved is not None and saved["id"] == id
            return saved


def _prepare(core: Core, caller: Caller, request_id: str, recipient: str | None, reply_to: str | None,
             summary: str | None, body: str | None, paths: list[str]) -> sqlite3.Row:
    home = core.instance_dir
    sender = home.name
    _require(home.resolve() == config.root().resolve() / sender and sender in config.instances(include_unreadable=True),
             "Sending requires a named sm instance under this mini's instance root")
    _require(isinstance(request_id, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id)),
             "Use a fresh request_id of 1–128 letters, digits, underscores or hyphens")
    existing = _saved(core.store, request_id)
    if not paths and all(v is None for v in (recipient, reply_to, summary, body)):
        if existing is None:
            raise HandleError("Unknown request_id. Supply the message to start a new send.")
        return existing
    _require((recipient is None) != (reply_to is None), "Supply exactly one of recipient or reply_to")
    thread_id = None
    if reply_to is not None:
        parent = core.handin_get(caller, reply_to).get("project_message")
        _require(parent is not None and parent["recipient"] == sender, "Can only reply to a received project message")
        recipient = parent["sender"]
        thread_id = parent["thread_id"]
    recipient = _nonempty(recipient, "recipient")
    _require(recipient.isprintable() and len(recipient) <= 255 and Path(recipient).name == recipient,
             "Expected an exact local project name")
    _handin_payload(_nonempty(summary, "summary"), handins.PROJECT_LABEL + sender,
                    _nonempty(body, "body").encode(), [], [])
    _require(isinstance(paths, list) and all(isinstance(p, str) for p in paths), "Expected a list of file paths")
    # Bind retries to the original arguments without storing the source paths.
    fingerprint = hashlib.sha256(dumps([recipient, reply_to, summary, body, paths]).encode()).hexdigest()
    if not existing:
        files = _attachments(core, caller, paths)
        id = new_id("hin")
        origin = {"sender": sender, "recipient": recipient, "reply_to": reply_to, "thread_id": thread_id or id}
        payload = {"request_id": request_id, "project_message": origin, "summary": summary, "body": body,
                   "fingerprint": fingerprint}
        existing = _reserve(core, caller, id, payload, files)
    _require(json.loads(existing["payload"])["fingerprint"] == fingerprint,
             "This request_id belongs to a different message. Use a fresh key for a new send.")
    return existing


def send(core: Core, caller: Caller, request_id: str, recipient: str | None, reply_to: str | None,
         summary: str | None, body: str | None, attachments: list[str] | None) -> dict:
    _require(not core.store.in_transaction, "Project delivery cannot run inside another write")
    try:
        saved = _prepare(core, caller, request_id, recipient, reply_to, summary, body, attachments or [])
    except HandleError:
        raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        reason = str(exc) if type(exc) is ValueError else "Check attachment access and the local store."
        raise HandleError(f"Could not prepare message. {reason}") from None
    id = saved["id"]
    payload = json.loads(saved["payload"])
    origin = payload["project_message"]
    _require(origin["sender"] == core.instance_dir.name, "The sending instance has changed")
    if not saved["delivered"]:
        error = None
        try:
            _deliver(core, id, payload)
        except HandleError as exc:
            error = str(exc)
        except (OSError, ValueError, sqlite3.Error):
            error = "Recipient or message files unavailable. Check access and the recipient database."
        # Another caller may already have confirmed the same receipt. Never
        # downgrade a confirmation, even when our own attempt failed.
        try:
            with core.store.transaction():
                if not core.store.query_one("SELECT 1 FROM project_messages WHERE id=? AND delivered=1", (id,)):
                    core.store.append("project_message_result", actor="system:project", subject=id,
                                      payload={"delivered": error is None, "error": error})
                else:
                    error = None
        except sqlite3.Error:
            error = "Could not save the delivery result locally."
        if error:
            raise HandleError(f"{error} Delivery unconfirmed for {id}. Retry with request_id={request_id}.")
    return {"id": id, "request_id": request_id, "delivered": True, **origin}


def history(core: Core, id: str | None) -> list[dict]:
    where = ("m.thread_id=(SELECT thread_id FROM project_messages WHERE id=?)" if id is not None
             else "m.request_id IS NOT NULL")
    order = "ASC" if id is not None else "DESC"
    detail = ", e.payload" if id is not None else ""
    rows = core.store.query(f"""
        SELECT m.*, e.ts, h.state, json_extract(e.payload, '$.summary') AS summary,
               json_extract(e.payload, '$.project_message') AS origin {detail}
        FROM project_messages m
        JOIN events e ON e.seq=m.created_seq LEFT JOIN handins h ON h.id=m.id
        WHERE {where} ORDER BY m.created_seq {order}
    """, (id,) if id is not None else ())
    _require(id is None or bool(rows), "Unknown local project message ID")
    results = []
    for row in rows:
        entry = {"id": row["id"], "ts": row["ts"], "summary": row["summary"], **json.loads(row["origin"])}
        if row["request_id"]:
            entry.update(request_id=row["request_id"], delivered=bool(row["delivered"]), error=row["error"])
        else:
            entry["state"] = row["state"]
        if id is not None:
            payload = json.loads(row["payload"])
            entry.update(body=payload["body"], attachments=handin_files.describe(
                core.instance_dir, row["id"], payload.get("attachments", [])))
        results.append(entry)
    return results
