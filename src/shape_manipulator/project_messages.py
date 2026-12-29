"""Chief-to-Chief delivery on one mini. Never nest the two stores' transactions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import chief_copy, chief_reads, config, handin_files, handins, inspection, projector
from .core import (
    Caller, Core, HandleError, _handin_payload, _nonempty, _require, queue_research, receive_handin, research_payload,
)
from .handin_files import Attachment
from .ids import new_id
from .store import Event, Store, dumps

ANSWER_WINDOW = timedelta(days=1)
WAITING = "Automatic answers are off. Your question is waiting for Justin in the receiving project's Inbox."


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


def _destination(core: Core, name: str) -> tuple[Path, config.Config]:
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
    return home, cfg


def received(store: Store, id: str, origin: dict) -> bool:
    """Check at open and again under the recipient writer, including after review."""
    _require(store.query_one("PRAGMA user_version")[0] == projector.INDEX_VERSION,
             "Incompatible recipient database. Open the instance with the same sm version first.")
    row = store.query_one("""
        SELECT actor, kind, json_extract(payload, '$.project_message') AS origin
        FROM events WHERE subject=? AND kind IN ('handin_received','project_message_created')
    """, (id,))
    if not row:
        if "answer" in origin:
            # Don't disclose a result to a replacement instance with the same name.
            parent = store.query_one("""
                SELECT json_extract(e.payload,'$.project_message') AS origin
                FROM project_messages m JOIN events e ON e.seq=m.created_seq
                WHERE m.id=? AND m.request_id IS NOT NULL AND m.question_state IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM project_messages a WHERE a.answer_for=m.id)
            """, (origin["reply_to"],))
            _require(parent and json.loads(parent["origin"]) == {
                "sender": origin["recipient"], "recipient": origin["sender"], "question": True,
                "thread_id": origin["thread_id"], "reply_to": None,
            }, "No matching project question at the destination")
        return False
    _require(row["actor"] == "system:project" and row["kind"] == "handin_received"
             and json.loads(row["origin"]) == origin, "Conflicting message receipt")
    return True


def _deliver(core: Core, id: str, payload: dict, *, check_only: bool = False) -> None:
    origin = payload["project_message"]
    _require(not core.store.in_transaction, "Project delivery cannot run inside another write")
    _require(origin["sender"] == core.instance_dir.name, "The sending instance has changed")
    home, cfg = _destination(core, origin["recipient"])
    # Opening a peer must never initialize it, upgrade it or run its workers.
    with closing(Store(cfg.db_path, initialize=False, timeout=0.25 if "answer" in origin else 5)) as peer:
        if received(peer, id, origin):
            return
        _require(not check_only, "Answer delivery window expired")
        files = _copies(core.instance_dir, id, payload)
        refs = [f"Reply to {origin['reply_to']}"] if origin["reply_to"] else []
        receive_handin(peer, payload["summary"], handins.PROJECT_LABEL + origin["sender"],
                       payload["body"].encode(), refs, [], instance_dir=home, attachments=files,
                       message_id=id, project_message=origin, project_config=cfg)
        if origin.get("question") and not cfg.policy["auto_answer_questions"]:
            # The opt-out reply is ready now. The minute job covers a lost return trip.
            deliver_answers(peer, home, question_id=id)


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
             summary: str | None, body: str | None, paths: list[str], question: bool) -> sqlite3.Row:
    home = core.instance_dir
    sender = home.name
    _require(home.resolve() == config.root().resolve() / sender and sender in config.instances(include_unreadable=True),
             "Sending requires a named sm instance under this mini's instance root")
    _require(isinstance(request_id, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id)),
             "Use a fresh request_id of 1–128 letters, digits, underscores or hyphens")
    existing = _saved(core.store, request_id)
    _require(type(question) is bool, "question must be true or false")
    if not question and not paths and all(v is None for v in (recipient, reply_to, summary, body)):
        if existing is None:
            raise HandleError("Unknown request_id. Supply the message to start a new send.")
        return existing
    _require((recipient is None) != (reply_to is None), "Supply exactly one of recipient or reply_to")
    _require(not (question and reply_to is not None), "Ask a question in a new thread with recipient")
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
    args = [recipient, reply_to, summary, body, paths]
    if question:
        _question(summary, body)
        args.append(True)  # Preserve the fingerprint of ordinary sends, including saved retries.
    fingerprint = hashlib.sha256(dumps(args).encode()).hexdigest()
    if not existing:
        files = _attachments(core, caller, paths)
        id = new_id("hin")
        origin = {"sender": sender, "recipient": recipient, "reply_to": reply_to, "thread_id": thread_id or id}
        if question:
            origin["question"] = True
        payload = {"request_id": request_id, "project_message": origin, "summary": summary, "body": body,
                   "fingerprint": fingerprint}
        existing = _reserve(core, caller, id, payload, files)
    _require(json.loads(existing["payload"])["fingerprint"] == fingerprint,
             "This request_id belongs to a different message. Use a fresh key for a new send.")
    return existing


def send(core: Core, caller: Caller, request_id: str, recipient: str | None, reply_to: str | None,
         summary: str | None, body: str | None, attachments: list[str] | None, question: bool) -> dict:
    _require(not core.store.in_transaction, "Project delivery cannot run inside another write")
    try:
        saved = _prepare(core, caller, request_id, recipient, reply_to, summary, body, attachments or [], question)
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
        error = _attempt(core, id, payload)
        if error:
            raise HandleError(f"{error} Delivery unconfirmed for {id}. Retry with request_id={request_id}.")
    return {"id": id, "request_id": request_id, "delivered": True, **origin}


def _attempt(core: Core, id: str, payload: dict, *, expired: bool = False) -> str | None:
    error = None
    try:
        _deliver(core, id, payload, check_only=expired)
    except HandleError as exc:
        error = str(exc)
    except (OSError, ValueError, sqlite3.Error):
        error = "Recipient or message files unavailable. Check access and the recipient database."
    # Another caller may already have confirmed the same receipt. Never
    # downgrade a confirmation, even when our own attempt failed.
    try:
        with core.store.transaction():
            row = core.store.query_one("SELECT delivered, error FROM project_messages WHERE id=?", (id,))
            if row["delivered"]:
                return None
            result = {"delivered": error is None, "error": error}
            if error and expired:
                result.update(exhausted=True, error="Answer delivery unconfirmed after 24 hours. Automatic retries stopped.")
            elif error and error == row["error"]:
                return error
            core.store.append("project_message_result", actor="system:project", subject=id, payload=result)
    except sqlite3.Error:
        return "Could not save the delivery result locally."
    return error


def _question(summary: str, body: str) -> dict:
    return research_payload(body if summary == body else f"{summary}\n\n{body}")


def receive_question(store: Store, receipt: Event, cfg: config.Config) -> None:
    """Part of accepting a new receipt. Admission never launches an agent or contacts the sender."""
    origin = receipt.payload["project_message"]
    _require(receipt.actor == "system:project" and origin["reply_to"] is None and "answer" not in origin
             and origin["thread_id"] == receipt.subject and origin["recipient"] == cfg.instance_dir.name,
             "Expected a new question for this project")
    if not cfg.policy["auto_answer_questions"]:
        save_answer(store, receipt.subject, "waiting", WAITING)
        return
    question = _question(receipt.payload["summary"], receipt.payload["body"])
    question.update(message_id=receipt.subject, agent=cfg.policy["research_agent"])
    queue_research(store, "system:project", question)


def save_answer(store: Store, question_id: str, state: str, body: str) -> None:
    """Freeze the only return message in the transaction deciding the question's outcome."""
    row = store.query_one(f"""
        SELECT project_message, pinned, referenced_by, attachments FROM {handins.WITH_SOURCE} WHERE id=?
    """, (question_id,))
    parent = json.loads(row["project_message"])
    _require(parent.get("question") is True and parent["thread_id"] == question_id and not parent["reply_to"],
             "Expected a received project question")
    origin = {"sender": parent["recipient"], "recipient": parent["sender"], "thread_id": question_id,
              "reply_to": question_id, "answer": state}
    # The colon keeps this key outside the Chief's request_id namespace.
    payload = {"request_id": "answer:" + question_id, "project_message": origin,
               "summary": handins.ANSWER_LABELS[state], "body": body}
    if state == "answered" and row["attachments"]:
        files = {"attachments": json.loads(row["attachments"]), "referenced_by": json.loads(row["referenced_by"])}
        if deadline := handin_files.cleanup_deadline(datetime.now(UTC), state, row["pinned"], files):
            payload["attachment_cleanup_at"] = deadline
    store.append("project_message_created", actor="system:project", subject=new_id("hin"), payload=payload)


def deliver_answers(store: Store, home: Path, *, question_id: str | None = None) -> None:
    """Retry frozen replies only. At expiry check for a lost confirmation without sending again."""
    core = Core(store, instance_dir=home)
    for row in store.query("""
        SELECT m.id, e.payload, e.ts FROM project_messages m JOIN events e ON e.seq=m.created_seq
        WHERE m.answer_for IS NOT NULL AND m.delivered=0 AND m.exhausted_seq IS NULL
          AND (? IS NULL OR m.answer_for=?) ORDER BY m.created_seq
    """, (question_id, question_id)):
        expired = datetime.now(UTC) >= datetime.fromisoformat(row["ts"]) + ANSWER_WINDOW
        _attempt(core, row["id"], json.loads(row["payload"]), expired=expired)


def question_status(store: Store, last_look: int, *, all_answers: bool = False) -> list[dict]:
    """Keep waiting questions and delivery problems visible across research cursor advances."""
    rows = store.query("""
        SELECT q.id, q.question_state AS state, json_extract(e.payload,'$.project_message.sender') AS sender,
               json_extract(e.payload,'$.project_message.recipient') AS recipient,
               json_extract(e.payload,'$.summary') AS summary, json_extract(e.payload,'$.body') AS question,
               r.id AS research_id, a.id AS answer_id, json_extract(reply.payload,'$.body') AS answer,
               CASE WHEN a.exhausted_seq IS NOT NULL THEN 'failed' WHEN a.delivered THEN 'delivered'
                    WHEN a.id IS NOT NULL THEN 'retrying' WHEN q.delivered THEN 'waiting' ELSE 'unconfirmed' END AS delivery,
               coalesce(a.error, q.error) AS error,
               coalesce(a.exhausted_seq, a.created_seq, q.created_seq)>? AS new_since_last_look
        FROM project_messages q JOIN events e ON e.seq=q.created_seq
        LEFT JOIN research_questions r ON r.message_id=q.id
        LEFT JOIN project_messages a ON a.answer_for=q.id LEFT JOIN events reply ON reply.seq=a.created_seq
        WHERE q.question_state IS NOT NULL AND (? OR q.question_state='waiting' OR a.delivered=0 OR a.created_seq>?)
        ORDER BY coalesce(a.exhausted_seq, a.created_seq, q.created_seq) DESC
    """, (last_look, all_answers, last_look))
    return [dict(row, new_since_last_look=bool(row["new_since_last_look"])) for row in rows]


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
        if row["question_state"]:
            entry["question_state"] = row["question_state"]
        if row["request_id"]:
            entry.update(delivered=bool(row["delivered"]), error=row["error"])
            if row["answer_for"]:
                entry["retries_stopped"] = bool(row["exhausted_seq"])
            else:
                entry["request_id"] = row["request_id"]
        else:
            entry["state"] = row["state"]
        if id is not None:
            payload = json.loads(row["payload"])
            entry.update(body=payload["body"], attachments=handin_files.describe(
                core.instance_dir, row["id"], payload.get("attachments", [])))
        results.append(entry)
    return results
