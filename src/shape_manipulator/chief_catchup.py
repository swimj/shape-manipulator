"""Fail-open Claude Code command hook. No model, server, or shared status reads."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
from contextlib import closing
from pathlib import Path
from uuid import UUID

from . import chief_events
from .chief_digest import digest

# Leave ample room for interpreter startup and stdout before Claude's one-second timeout.
BUDGET = 0.45
AUTOMATED = ("<task-notification>", "<channel ", "<teammate-message", "<tick>", "[sm timed check]")


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _received(path: Path, row: sqlite3.Row) -> bool:
    """Claude writes accepted additionalContext as a typed attachment in both clients."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return False
        file.seek(row["byte_offset"])
        # An image can precede the receipt. Skip large JSONL rows in pieces,
        # never parse the user's text, inline uploads, tools, or API request log.
        limit = min(info.st_size, file.tell() + 64 * 1024 * 1024)
        at_start = True
        while file.tell() < limit:
            chunk = file.readline(64 * 1024)
            if not chunk:
                break
            whole, at_start = at_start and chunk.endswith(b"\n"), chunk.endswith(b"\n")
            if not whole or b'"hook_additional_context"' not in chunk:
                continue
            try:
                record = json.loads(chunk)
            except ValueError:
                continue
            if (not isinstance(record, dict) or record.get("type") != "attachment"
                    or record.get("sessionId") != row["session_id"] or record.get("isSidechain")):
                continue
            attachment = record.get("attachment")
            if (isinstance(attachment, dict) and attachment.get("type") == "hook_additional_context"
                    and attachment.get("hookEvent") == "UserPromptSubmit"
                    and isinstance(attachment.get("content"), list)
                    and any(isinstance(text, str) and _hash(text) == row["context_hash"]
                            for text in attachment["content"])):
                return True
    return False


def _tool(db: sqlite3.Connection, event: dict, session: str) -> None:
    args = event["tool_input"]
    if event["tool_name"] == "ScheduleWakeup":
        # The runtime resubmits exactly this prompt, without a source field.
        timer = None if args.get("stop") else _hash(args["prompt"])
        db.execute("""INSERT INTO chief_catchups(session_id, timer_hash) VALUES (?, ?)
                      ON CONFLICT(session_id) DO UPDATE SET timer_hash=excluded.timer_hash""", (session, timer))
        return
    if args.get("peek") or args.get("notice_seq") is not None:
        return
    result = event["tool_response"]
    if isinstance(result, str):
        result = json.loads(result)
    if event["tool_name"] == "mcp__sm__packet_get":
        chief_events.remember(db, session, {r["finished_seq"] for r in result.get("pr_feedback", [])})
        return
    if event["tool_name"] == "mcp__sm__service_status":
        outcomes = (result.get("last_action"), result.get("last_event"))
        chief_events.remember(db, session, {r["seq"] for r in outcomes
                                            if r and r["kind"] in chief_events.SERVICE_OUTCOMES})
        return
    if event["tool_name"] != "mcp__sm__status":
        return
    through = result.get("through_seq")
    newest = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
    if type(through) is not int or not 0 <= through <= newest:
        return
    # A frozen status is acknowledged only after following the entire chain.
    after = args.get("after")
    if after:
        prior = db.execute("SELECT status_after FROM chief_catchups WHERE session_id=?", (session,)).fetchone()
        if not prior or prior[0] != after:
            return
    following = result.get("next_after")
    db.execute("""INSERT INTO chief_catchups(session_id, through_seq, status_after) VALUES (?, ?, ?)
                  ON CONFLICT(session_id) DO UPDATE SET through_seq=max(through_seq,excluded.through_seq),
                      status_after=excluded.status_after""", (session, 0 if following else through, following))
    if not following:
        db.execute("DELETE FROM chief_notice_receipts WHERE session_id=? AND seq<=?", (session, through))


def _prompt(db: sqlite3.Connection, event: dict, session: str) -> str:
    path = Path(event["transcript_path"])
    if not path.is_absolute() or path.name != session + ".jsonl":
        return ""
    row = db.execute("SELECT * FROM chief_catchups WHERE session_id=?", (session,)).fetchone()
    if row and row["timer_hash"] == _hash(event["prompt"]):
        db.execute("UPDATE chief_catchups SET timer_hash=NULL WHERE session_id=?", (session,))
        return ""
    after = row["through_seq"] if row else 0
    pending = row and row["pending_seq"]
    if pending and pending > after and _received(path, row):
        after = pending
    through = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
    content = digest(db, after, through, session)
    if content:
        try:
            offset = path.stat().st_size
        except FileNotFoundError:  # First prompt in a new conversation.
            offset = 0
        # Staging isn't acknowledgement. If interrupted here, if stdout is
        # discarded, or if Claude blocks the prompt, the gap is still due.
        db.execute("""INSERT INTO chief_catchups(session_id, through_seq, pending_seq, byte_offset, context_hash)
                      VALUES (?, ?, ?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET
                      through_seq=excluded.through_seq, pending_seq=excluded.pending_seq,
                      byte_offset=excluded.byte_offset, context_hash=excluded.context_hash""",
                   (session, after, through, offset, _hash(content)))
    elif pending:
        db.execute("""UPDATE chief_catchups SET through_seq=?, pending_seq=NULL,
                      byte_offset=NULL, context_hash=NULL WHERE session_id=?""", (after, session))
    if pending and after >= pending:
        db.execute("DELETE FROM chief_notice_receipts WHERE session_id=? AND seq<=?", (session, after))
    return content


def hook(path: Path, event: dict) -> str:
    if event.get("agent_type") != "chief" or event.get("agent_id"):
        return ""
    name = event["hook_event_name"]
    if name == "UserPromptSubmit" and event["prompt"].lstrip().startswith(AUTOMATED):
        return ""
    session = str(UUID(event["session_id"]))
    deadline = time.monotonic() + BUDGET
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0.05)) as db, db:
        db.row_factory = sqlite3.Row
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        db.execute("BEGIN")
        if name == "PostToolUse":
            _tool(db, event, session)
        elif name == "UserPromptSubmit":
            content = _prompt(db, event, session)
            if time.monotonic() >= deadline:
                raise TimeoutError
            return content
    return ""


def main() -> None:
    try:
        if content := hook(Path(sys.argv[1]), json.load(sys.stdin)):
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                    "additionalContext": content}}), flush=True)
    except Exception:
        # A malformed hook, unavailable database or failed read must never
        # block the prompt or leak event text, paths or tool output to stderr.
        pass


if __name__ == "__main__":
    main()
