"""Bound chief MCP output after role checks, before MCP renders the result."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
from collections import OrderedDict
from dataclasses import replace
from typing import Any

from .core import Caller, Core, HandleError
from .read_limits import DEFAULT_ROWS, MAX_ROWS, PAGE_BYTES, STATUS_SNAPSHOTS

LISTS = {
    "candidate_list": "candidates", "reference_list": "references", "command_history": "commands",
    "lesson_list": "lessons", "lesson_proposal_list": "proposals", "tension_list": "tensions",
    "followup_list": "followups", "diagnostic_list": "diagnostics",
    "project_list": "projects", "project_history": "messages",
}
SEQUENCED = {"event_query": "events", "item_list": "items", "packet_list": "packets"}
PAGED_READS = {
    *LISTS, *SEQUENCED, "deployment_status", "arc_get", "status", "config_view", "research_get",
    "research_thread_servers", "pr_read", "pr_checks", "chief_launch", "handin_get",
    "packet_get", "item_get", "tension_get", "wiki_read", "context_read", "service_status", "handoff_run",
}
MORE = "Repeat with the same arguments and next_after as after."


def size(value: Any) -> int:
    # Cover both the SDK's indented UTF-8 text and JSON clients that escape Unicode.
    return len(json.dumps(value, indent=2))


def fragment(record: dict, start: int, offset: int, stamp: str, following: int | None = None,
             **metadata: Any) -> dict:
    """Keep ordinary long text readable. Nested or multiple large fields travel as JSON slices."""
    raw = json.dumps(record, ensure_ascii=False)
    version = hashlib.sha256(raw.encode()).hexdigest()[:16]
    if stamp and stamp != version:
        raise HandleError("Record changed while paging. Start the read again.")
    field = max((k for k, v in record.items() if isinstance(v, str)),
                key=lambda k: size(record[k]), default=None)
    base = dict(record)
    text = base.pop(field) if field else ""
    if not field or size(base) > PAGE_BYTES // 4 or "truncated" in base:
        field, text, base = "fragment_json", raw, {}
    if offset >= len(text):
        raise HandleError("after is past the end of the record")
    page = {**base, **metadata, "field": field, "offset": offset, "total_chars": len(text),
            "truncated": [field], "continue": MORE, "next_after": following}
    if field == "fragment_json":
        page["join"] = "Concatenate fragment_json in order to recover this record."
    # Allow for the cursor, key and escaping inside this JSON string.
    length = min(PAGE_BYTES, len(text) - offset)
    while size({**page, field: text[offset:offset + length]}) > PAGE_BYTES - 256:
        length //= 2
        if not length:
            raise HandleError("Record metadata exceeds page budget")
    end = offset + length
    page[field] = text[offset:end]
    if end < len(text):
        page["next_after"] = f"{start}:{end}:{version}"
    return page


def rows_page(key: str, rows: list[dict], limit: int, start: int, offset: int, stamp: str,
              *, positions: list[int] | None = None, **metadata: Any) -> dict:
    """A cursor names either the last complete row or a position inside the next row."""
    total = metadata.pop("total", len(rows))
    following = metadata.pop("next_after", None)
    if positions is None:
        rows = rows[start:start + limit]
        positions = list(range(start + 1, start + len(rows) + 1))
        if start + len(rows) < total:
            following = positions[-1]
    if offset and not rows:
        raise HandleError("Row disappeared while paging. Start the read again.")
    page = {key: [], **metadata, "total": total, "next_after": following}
    if not offset and size({**page, key: rows}) <= PAGE_BYTES - 256:
        page[key] = rows
    else:
        for index, row in enumerate(rows):
            if offset or size({**page, key: [*page[key], row]}) > PAGE_BYTES - 256:
                if index == 0:
                    resume = positions[0] if len(rows) > 1 else following
                    return fragment(row, start, offset, stamp, resume, **metadata, total=total,
                                    collection=key, row_after=start)
                page["next_after"] = positions[index - 1]
                break
            page[key].append(row)
    if page["next_after"] is not None:
        page["continue"] = MORE
    return page


def digest_pages(digest: dict) -> list[dict]:
    """Keep whole requests together. Split a single huge value only when unavoidable."""
    pages = []
    current = {}
    budget = PAGE_BYTES - 512
    for key, value in digest.items():
        if key == "through_seq":
            continue
        if size({**current, key: value}) <= budget:
            current[key] = value
            continue
        if current:
            pages.append(current)
            current = {}
        if size({key: value}) <= budget:
            current[key] = value
            continue
        # A long queue can span pages. Keep its order and use the usual group name.
        rows = value if isinstance(value, list) else [value]
        for row in rows:
            piece = {key: [row] if isinstance(value, list) else row}
            if size(piece) > budget:
                if current:
                    pages.append(current)
                    current = {}
                offset = 0
                while True:
                    chunk = fragment(piece, 0, offset, "")
                    pages.append(chunk)
                    if chunk["next_after"] is None:
                        break
                    offset += len(chunk[chunk["field"]])
            else:
                if size({key: [*current.get(key, []), row]}) > budget:
                    pages.append(current)
                    current = {}
                current.setdefault(key, []).append(row)
    if current:
        pages.append(current)
    return pages


class ChiefPages:
    def __init__(self):
        # A continuation must never acknowledge notices again or contact an app again.
        self._digests: OrderedDict[str, list[dict]] = OrderedDict()
        self._lock = threading.Lock()

    def _snapshot(self, core: Core, caller: Caller, name: str, args: dict, after: int | str) -> dict:
        if after != 0:
            token, _, position = str(after).partition(":")
            with self._lock:
                pages = self._digests.get(name + token)
            if not pages or not re.fullmatch(r"[0-9]{1,18}", position) or int(position) >= len(pages):
                if name == "deployment_status":
                    raise HandleError("Deployment page unavailable. Start a fresh check.")
                raise HandleError("Status page unavailable. Retry from your last since_seq or 0.")
            return pages[int(position)]

        digest = core.call(caller, name, **args)
        if name == "deployment_status" and "packets" in digest:
            rows = digest.pop("packets")
            pages = []
            start, offset, stamp = 0, 0, ""
            while True:
                page = rows_page("packets", rows, DEFAULT_ROWS, start, offset, stamp, **digest)
                pages.append(page)
                cursor = page["next_after"]
                if cursor is None:
                    break
                if isinstance(cursor, str):
                    pos, skip, stamp = cursor.split(":")
                    start, offset = int(pos), int(skip)
                else:
                    start, offset, stamp = cursor, 0, ""
            if len(pages) == 1:
                return pages[0]
        else:
            if size(digest) <= PAGE_BYTES:
                return digest
            pages = digest_pages(digest)
        token = secrets.token_hex(16)
        for index, page in enumerate(pages, 1):
            if "through_seq" in digest:
                page["through_seq"] = digest["through_seq"]
            page.update(page=index, total_pages=len(pages), next_after=None)
            if index < len(pages):
                page["next_after"] = f"{token}:{index}"
                page["continue"] = MORE
        with self._lock:
            self._digests[name + token] = pages
            if len(self._digests) > STATUS_SNAPSHOTS:
                self._digests.popitem(last=False)
        return pages[0]

    def read(self, core: Core, caller: Caller, name: str, args: dict) -> Any:
        args = args.copy()
        actions = name == "pr_checks" and args.get("id") is None
        if actions and (args.get("log") or args.get("search") is not None):
            # Completed logs have their own byte cursor over the redacted stream.
            return core.call(caller, name, **args)
        after = args.pop("after", 0)
        if caller.role != "chief" and not actions:
            if name in SEQUENCED:
                args["after"] = after
            elif after:
                raise HandleError("after is only available on chief pages")
            if name in LISTS and name not in ("command_history", "followup_list"):
                args.pop("limit", None)
            return core.call(caller, name, **args)

        caller = replace(caller, paged=True)
        if name in ("status", "deployment_status"):
            return self._snapshot(core, caller, name, args, after)
        start, offset, stamp = after, 0, ""
        if isinstance(after, str):
            match = re.fullmatch(r"([0-9]{1,19}):([0-9]{1,18}):([a-f0-9]{16})", after)
            if not match:
                raise HandleError("Pass the returned next_after as after")
            start, offset, stamp = int(match[1]), int(match[2]), match[3]
        if not 0 <= start < 2**63:
            raise HandleError("after must be nonnegative and within SQLite range")
        if name in LISTS:
            limit = args.pop("limit", DEFAULT_ROWS)
            if not 1 <= limit <= MAX_ROWS:
                raise HandleError(f"limit must be between 1 and {MAX_ROWS}")
            rows = core.call(caller, name, **args)
            return rows_page(LISTS[name], rows, limit, start, offset, stamp)
        if name in SEQUENCED and args.get("payload_seq") is None:
            result = core.call(caller, name, after=start, **args)
            key = SEQUENCED[name]
            rows = result.pop(key)
            if name == "event_query":
                positions = [row["seq"] for row in rows]
                for event in rows:
                    if event.get("payload_truncated"):
                        event["continue"] = "Call event_query with payload_seq set to this seq."
            else:
                positions = result.pop("_positions")
            return rows_page(key, rows, args.get("limit", DEFAULT_ROWS), start, offset, stamp,
                             positions=positions, **result)
        record = core.call(caller, name, **args)
        if not after and size(record) <= PAGE_BYTES:
            return record
        return fragment(record, 0, offset or start, stamp)
