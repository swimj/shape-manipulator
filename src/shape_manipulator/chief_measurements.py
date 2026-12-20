"""Content-free measurements from the hourly chief transcript pass."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime
from itertools import batched
from pathlib import Path

from . import config, inspection
from .store import Store, utc_iso


def _number(value) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def _tokens(usage: dict) -> dict:
    cache = usage.get("cache_creation")
    cache = cache if isinstance(cache, dict) else {}
    return {
        "uncached": _number(usage.get("input_tokens")),
        "output": _number(usage.get("output_tokens")),
        "reads": _number(usage.get("cache_read_input_tokens")),
        "writes": _number(usage.get("cache_creation_input_tokens")),
        "writes_5m": _number(cache.get("ephemeral_5m_input_tokens")),
        "writes_1h": _number(cache.get("ephemeral_1h_input_tokens")),
    }


def _content(content) -> tuple[int | None, int | None]:
    """Count the payload returned to Claude, excluding toolUseResult and block wrappers."""
    binary = 0
    if isinstance(content, list):
        texts = []
        for block in content:
            if not isinstance(block, dict):
                return None, None
            source = block.get("source")
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
            elif (isinstance(source, dict) and source.get("type") == "base64"
                  and isinstance(source.get("data"), str)):
                try:
                    binary += len(base64.b64decode(source["data"], validate=True))
                except ValueError:
                    return None, None
            else:
                return None, None
        content = "".join(texts)
    if not isinstance(content, str):
        return None, None
    try:
        size = binary + len(content.encode())
    except UnicodeEncodeError:
        return None, None
    if binary or not content.lstrip().startswith(("[", "{")):
        return size, None
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):
        return size, None
    if isinstance(value, list):
        return size, len(value)
    if isinstance(value, dict):
        for name in ("items", "result", "results", "events", "packets", "rows", "files", "pages"):
            if isinstance(value.get(name), list):
                return size, len(value[name])
    return size, None


class Measurements:
    def __init__(self, store: Store, cfg: config.Config, path: Path):
        self.store, self.cfg = store, cfg
        self.file_id = hashlib.sha256(bytes(path)).hexdigest()
        self.session = self.identifier(path.stem)
        cursor = store.query_one("SELECT * FROM chief_context_cursors WHERE transcript_id=?", (self.file_id,))
        self.offset = cursor["byte_offset"] if cursor else 0
        self.chief = cursor["chief_agent"] if cursor else None
        self.saw_call = bool(cursor and cursor["saw_call"])
        self.pending: dict[str, dict] = {}

    def identifier(self, value) -> str | None:
        name = inspection.public_identifier(self.cfg, value, r"[\w.+~-]{1,256}")
        return name if name != "[redacted]" else None

    def add(self, kind: str, key: str, **fields) -> None:
        identity = f"{kind}:{key}"
        previous = self.pending.get(identity)
        if previous is None:
            row = self.store.query_one("SELECT data FROM chief_context WHERE id=?", (identity,))
            previous = json.loads(row[0]) if row else None
        record = {"kind": kind, "id": key, **fields}
        if previous:
            if kind != "call":
                return
            # Merge split blocks even across polling intervals and copied histories.
            record = {**previous, "tokens": previous["tokens"].copy()}
            for name, value in fields["tokens"].items():
                if value is not None:
                    record["tokens"][name] = max(value, previous["tokens"][name] or 0)
            for name in ("model", "ts"):
                record[name] = previous[name] or fields[name]
            if record == previous:
                return
        self.pending[identity] = record

    def observe(self, row: dict, offset: int, stamp: datetime | None) -> None:
        kind = row.get("type")
        if kind == "agent-setting":
            self.chief = row.get("agentSetting") == "chief"
            return
        if kind not in ("user", "assistant", "system"):
            return
        source = row.get("entrypoint", "cli")
        if (row.get("isSidechain") or self.chief == 0 or
                not (source == "cli" or (source == "sdk-py" and self.chief))):
            return
        session = self.identifier(row.get("sessionId")) or self.session
        ts = utc_iso(stamp) if stamp else None
        uuid = self.identifier(row.get("uuid"))
        entry = uuid or f"{self.file_id}:{offset}"
        marker = uuid or (f"{session}:{ts}" if ts else entry)
        if kind == "system" and row.get("subtype") == "compact_boundary":
            meta = row.get("compactMetadata")
            trigger = meta.get("trigger") if isinstance(meta, dict) else None
            self.add("compact", marker, session=session, ts=ts,
                     trigger=trigger if trigger in ("manual", "auto") else None)
            return
        msg = row.get("message")
        if kind not in ("assistant", "user") or not isinstance(msg, dict):
            return
        blocks = msg.get("content")
        if kind == "assistant":
            if msg.get("model") == "<synthetic>":
                return
            key = self.identifier(msg.get("id")) or self.identifier(row.get("requestId")) or entry
            usage = msg.get("usage")
            self.add("call", key, session=session, ts=ts, model=self.identifier(msg.get("model")),
                     client="hosted" if source == "sdk-py" else "terminal",
                     first=not self.saw_call, tokens=_tokens(usage if isinstance(usage, dict) else {}))
            self.saw_call = True
        elif row.get("isCompactSummary"):
            self.add("summary", marker, session=session, ts=ts,
                     bytes=_content(blocks)[0])
        if not isinstance(blocks, list):
            return
        for i, block in enumerate(blocks):
            if not isinstance(block, dict):
                continue
            if kind == "assistant" and block.get("type") == "tool_use":
                tool = self.identifier(block.get("id"))
                if tool:
                    self.add("tool", tool, name=self.identifier(block.get("name")))
            elif kind == "user" and block.get("type") == "tool_result":
                tool = self.identifier(block.get("tool_use_id"))
                size, items = _content(block.get("content"))
                self.add("result", tool or f"{entry}:{i}", session=session, ts=ts, bytes=size, items=items)

    def save(self, offset: int) -> None:
        for batch in batched(self.pending.values(), 250):
            self.store.append("chief_context_measured", actor="system:chief-usage", subject="",
                              payload={"records": batch})
        self.store.conn.execute("INSERT OR REPLACE INTO chief_context_cursors VALUES (?, ?, ?, ?)",
                                (self.file_id, offset, self.chief, self.saw_call))
