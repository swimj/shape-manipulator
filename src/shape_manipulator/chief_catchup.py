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

from . import chief_events, config
from .chief_digest import digest

# Leave ample room for interpreter startup and stdout before Claude's one-second timeout.
BUDGET = 0.45
WRITE_TOOLS = {"packet_decide", "tension_resolve", "guidance_add", "intake_add", "item_drop", "item_complete",
               "handoff_control", "packet_shelve", "packet_move_shelved", "packet_drop_shelved",
               "handin_accept", "fast_track", "lesson_decide", "item_move", "item_attention", "item_append"}
POST_TOOL_MATCHER = ("^(ScheduleWakeup|mcp__sm__(" +
                     "|".join(sorted(WRITE_TOOLS | {"status", "packet_get", "service_status"})) + "))$")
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


def _remember_write(db: sqlite3.Connection, session: str, tool: str, result: dict) -> None:
    # A fast track returns the proposal sequence. A resolution can create several
    # items. Only use the exact IDs in the response, never the surrounding range.
    seqs = set()
    if tool not in ("fast_track", "lesson_decide"):
        seqs.add(result.get("seq"))
    items = result.get("follow_up_ids", []) if tool == "tension_resolve" else []
    if tool in ("fast_track", "lesson_decide") and result.get("item_id") and not result.get("already_decided"):
        items = [result["item_id"]]
    for item in items:
        row = db.execute("SELECT created_seq FROM items WHERE id=?", (item,)).fetchone()
        if row:
            seqs.add(row[0])
    chief_events.remember(db, session, seqs)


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
    if not event["tool_name"].startswith("mcp__sm__"):
        return
    tool = event["tool_name"].removeprefix("mcp__sm__")
    if tool in WRITE_TOOLS:
        _remember_write(db, session, tool, result)
        return
    if tool == "packet_get":
        chief_events.remember(db, session, {r["finished_seq"] for r in result.get("pr_feedback", [])})
        return
    if tool == "service_status":
        outcomes = (result.get("last_action"), result.get("last_event"))
        chief_events.remember(db, session, {r["seq"] for r in outcomes
                                            if r and r["kind"] in chief_events.SERVICE_OUTCOMES})
        return
    if tool != "status":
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
    # Start existing conversations at their pre-upgrade point. A status read
    # may advance ordinary notices past actions still due on the next prompt.
    db.execute("""INSERT OR IGNORE INTO chief_action_cursors(session_id, through_seq)
                  SELECT ?, coalesce((SELECT through_seq FROM chief_catchups WHERE session_id=?),0)""",
               (session, session))
    db.execute("""INSERT INTO chief_catchups(session_id, through_seq, status_after) VALUES (?, ?, ?)
                  ON CONFLICT(session_id) DO UPDATE SET through_seq=max(through_seq,excluded.through_seq),
                      status_after=excluded.status_after""", (session, 0 if following else through, following))
    if not following:
        db.execute("""DELETE FROM chief_notice_receipts WHERE session_id=? AND seq<=?
                      AND seq<=(SELECT through_seq FROM chief_action_cursors WHERE session_id=?)""",
                   (session, through, session))


def _prompt(db: sqlite3.Connection, event: dict, session: str, actions_only: bool, home: Path) -> str:
    path = Path(event["transcript_path"])
    if not path.is_absolute() or path.name != session + ".jsonl":
        return ""
    row = db.execute("""SELECT c.*, coalesce(a.through_seq,c.through_seq) AS actions_after, a.pending_only
                        FROM chief_catchups c LEFT JOIN chief_action_cursors a USING(session_id)
                        WHERE session_id=?""", (session,)).fetchone()
    if row and row["timer_hash"] == _hash(event["prompt"]):
        db.execute("UPDATE chief_catchups SET timer_hash=NULL WHERE session_id=?", (session,))
        return ""
    after = row["through_seq"] if row else 0
    actions_after = row["actions_after"] if row else 0
    pending = row and row["pending_seq"]
    received = pending and _received(path, row)
    if received:
        actions_after = max(actions_after, pending)
        if not row["pending_only"]:
            after = max(after, pending)
    through = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    cfg = None
    if (version >= 49 and db.execute("SELECT 1 FROM project_arc").fetchone()
            or version >= 52 and db.execute(
                "SELECT 1 FROM packets WHERE state='shelved' AND shelf_due_seq IS NOT NULL LIMIT 1").fetchone()):
        cfg = config.load_for_server(home)
    claims = {}
    content = digest(db, after, through, session, actions_after=actions_after, actions_only=actions_only,
                     claims=claims, retry=bool(pending and not received), cfg=cfg)
    # Only the original chat can retry a staged but undelivered suggestion.
    if version >= 49 and received:
        db.execute("UPDATE chief_arc_notices SET session_id=NULL WHERE session_id=?", (session,))
    for kind, seq in claims.items():
        db.execute("""INSERT INTO chief_arc_notices(kind, seq, session_id) VALUES (?, ?, ?)
                      ON CONFLICT(kind) DO UPDATE SET seq=excluded.seq, session_id=excluded.session_id""",
                   (kind, seq, session))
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
    if content or pending:
        db.execute("""INSERT INTO chief_action_cursors(session_id, through_seq, pending_only) VALUES (?, ?, ?)
                      ON CONFLICT(session_id) DO UPDATE SET through_seq=excluded.through_seq,
                          pending_only=excluded.pending_only""", (session, actions_after, actions_only))
        db.execute("DELETE FROM chief_notice_receipts WHERE session_id=? AND seq<=?", (session, min(after, actions_after)))
    return content


def hook(path: Path, event: dict, *, actions_only: bool = False, home: Path | None = None) -> str:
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
            content = _prompt(db, event, session, actions_only, home or path.parent)
            if time.monotonic() >= deadline:
                raise TimeoutError
            return content
    return ""


def main() -> None:
    try:
        args = sys.argv[2:]
        home = Path(args[0]) if args and args[0] != "--actions-only" else None
        if content := hook(Path(sys.argv[1]), json.load(sys.stdin), actions_only="--actions-only" in args, home=home):
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                    "additionalContext": content}}), flush=True)
    except Exception:
        # A malformed hook, unavailable database or failed read must never
        # block the prompt or leak event text, paths or tool output to stderr.
        pass


if __name__ == "__main__":
    main()
