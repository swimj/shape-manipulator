"""Transcript steps shared by the readable run log and the Mac snapshot's bounded tail."""

import json
import os
from pathlib import Path
from typing import Any, TextIO

from .store import now_iso

PREFIX = {"agent": "agent: ", "command": "$ ", "edit": "edit: ", "error": "error: ", "steer": "shaper steer: ",
          "chief_steer": "Justin via chief: ", "revision": "revised by shaper after go: "}
ENTRY_LIMIT = 20
TEXT_LIMIT = 240
TAIL_BYTES = 64 * 1024  # room for started/completed pairs and multi-byte text


def _short(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= TEXT_LIMIT else line[:TEXT_LIMIT - 1] + "…"


class RunActivity:
    def __init__(self, log: TextIO, feed_path: Path | None, cwd: Path):
        self.log = log
        self.feed_path = feed_path
        self.cwd = cwd

    def record(self, kind: str, text: str, *, item_id: str | None = None) -> None:
        if not text.strip():
            return
        self.log.write(PREFIX[kind] + text + "\n")
        self.log.flush()
        if self.feed_path is not None:
            entry = {"ts": now_iso(), "kind": kind, "text": _short(text)}
            if item_id:
                entry["item_id"] = item_id
            with self.feed_path.open("a", encoding="utf-8") as feed:
                feed.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def item(self, item: dict[str, Any], *, started: bool = False) -> None:
        kind = item.get("type")
        if kind in ("commandExecution", "command_execution"):
            command = item.get("command")
            if isinstance(command, list):
                command = " ".join(command)
            if command:
                code = item.get("exitCode", item.get("exit_code"))
                self.record("command", command if code is None else f"{command}  (exit {code})", item_id=item.get("id"))
        elif not started and kind in ("agentMessage", "agent_message"):
            self.record("agent", str(item.get("text") or "").strip())
        elif not started and kind in ("fileChange", "file_change"):
            paths = [c["path"].removeprefix(str(self.cwd) + "/") for c in item.get("changes") or []
                     if isinstance(c, dict) and isinstance(c.get("path"), str)]
            self.record("edit", ", ".join(paths))

    def error(self, error: Any) -> None:
        message = error.get("message") if isinstance(error, dict) else error
        self.record("error", str(message or "Run failed"))


def recent_activity(runs_dir: Path, run_id: str | None) -> list[dict]:
    if not run_id or Path(run_id).name != run_id:
        return []
    try:
        with (runs_dir / f"{run_id}.activity.jsonl").open("rb") as feed:
            end = feed.seek(0, os.SEEK_END)
            start = max(0, end - TAIL_BYTES)
            feed.seek(start)
            lines = feed.read(end - start).split(b"\n")
    except (OSError, ValueError):
        return []
    entries = []
    seen = set()
    # Ignore a split first record and a last record the dispatcher is still writing.
    complete = lines[1:-1] if start else lines[:-1]
    for line in reversed(complete):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if (isinstance(entry, dict) and isinstance(entry.get("ts"), str)
                and isinstance(entry.get("kind"), str) and entry["kind"] in PREFIX
                and isinstance(entry.get("text"), str)):
            # Show a running command immediately, then its result in place of the start.
            item_id = entry.get("item_id")
            if isinstance(item_id, str):
                if item_id in seen:
                    continue
                seen.add(item_id)
            entries.append({"ts": entry["ts"], "kind": entry["kind"], "text": _short(entry["text"])})
            if len(entries) == ENTRY_LIMIT:
                break
    return entries[::-1]
