"""The handles: every MCP tool as a plain function with a role check.

Each write handle validates against the current index, then appends events.
No handle edits index tables directly; the projector does that.
"""

from __future__ import annotations

import functools
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Callable

from .config import DEFAULT_POLICY, ROLES
from .ids import new_id
from .store import Store

ALL_ROLES = ROLES
ACTIVE_PACKET_STATES = ("proposed", "discuss", "approved", "queued", "running", "pr_open")
IN_FLIGHT_STATES = ("approved", "queued", "running", "pr_open")
AWAITING_DECISION_STATES = ("proposed",)
PACKET_SIZES = ("S", "M", "L")
DECISIONS = {"go": "packet_go", "no_go": "packet_no_go", "discuss": "packet_discuss"}
JSON_COLUMNS = {"refs", "item_ids", "wiki_refs", "source_seqs", "completion", "wiki_delta"}


class RoleError(PermissionError):
    """The caller's role may not call this handle."""


class HandleError(ValueError):
    """The call is well-formed but not valid against current state."""


@dataclass(frozen=True)
class Caller:
    role: str
    actor: str

    @classmethod
    def for_role(cls, role: str, run_id: str | None = None) -> Caller:
        if role not in ALL_ROLES:
            raise RoleError(f"unknown role {role!r}")
        if role == "front":
            return cls(role, "human:front-door")
        return cls(role, f"{role}:{run_id or 'manual'}")


@dataclass(frozen=True)
class HandleSpec:
    name: str
    roles: tuple[str, ...]
    writes: bool


HANDLES: dict[str, HandleSpec] = {}


def handle(*roles: str, writes: bool = False) -> Callable:
    for r in roles:
        assert r in ALL_ROLES, r

    def decorate(fn: Callable) -> Callable:
        spec = HandleSpec(fn.__name__, tuple(roles), writes)
        HANDLES[fn.__name__] = spec

        @functools.wraps(fn)
        def wrapper(self: Core, caller: Caller, *args: Any, **kwargs: Any) -> Any:
            if caller.role not in spec.roles:
                raise RoleError(
                    f"role {caller.role!r} may not call {spec.name}; allowed: {', '.join(spec.roles)}"
                )
            return fn(self, caller, *args, **kwargs)

        wrapper.spec = spec  # type: ignore[attr-defined]
        return wrapper

    return decorate


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for k in JSON_COLUMNS & out.keys():
        out[k] = json.loads(out[k]) if out[k] is not None else None
    return out


def _rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [_row(r) for r in rows]  # type: ignore[misc]


def _require(cond: bool, message: str) -> None:
    if not cond:
        raise HandleError(message)


def _nonempty(value: str | None, name: str) -> str:
    _require(isinstance(value, str) and value.strip() != "", f"{name} must be a non-empty string")
    return value  # type: ignore[return-value]


def _placeholders(values: tuple | list) -> str:
    return ",".join("?" * len(values))


class Core:
    def __init__(
        self,
        store: Store,
        *,
        policy: dict[str, Any] | None = None,
        default_project: str = "default",
        clock: Callable[[], datetime] | None = None,
    ):
        self.store = store
        self.policy = {**DEFAULT_POLICY, **(policy or {})}
        self.default_project = default_project
        self.clock = clock or (lambda: datetime.now(UTC))

    def call(self, caller: Caller, name: str, **kwargs: Any) -> Any:
        """Dispatch a handle by name (used by the MCP layer and the CLI)."""
        if name not in HANDLES:
            raise HandleError(f"unknown handle {name!r}")
        return getattr(self, name)(caller, **kwargs)

    # -- lookups ---------------------------------------------------------------

    def _packet(self, packet_id: str) -> dict[str, Any]:
        p = _row(self.store.query_one("SELECT * FROM packets WHERE id = ?", (packet_id,)))
        _require(p is not None, f"no packet {packet_id!r}")
        return p  # type: ignore[return-value]

    def _item(self, item_id: str) -> dict[str, Any]:
        i = _row(self.store.query_one("SELECT * FROM items WHERE id = ?", (item_id,)))
        _require(i is not None, f"no item {item_id!r}")
        return i  # type: ignore[return-value]

    def _tension(self, tension_id: str) -> dict[str, Any]:
        t = _row(self.store.query_one("SELECT * FROM tensions WHERE id = ?", (tension_id,)))
        _require(t is not None, f"no tension {tension_id!r}")
        return t  # type: ignore[return-value]

    def _items_project(self, item_ids: list[str], *, states: tuple[str, ...] | None) -> str:
        _require(isinstance(item_ids, list) and len(item_ids) > 0, "item_ids must be a non-empty list")
        _require(len(set(item_ids)) == len(item_ids), "item_ids has duplicates")
        items = [self._item(i) for i in item_ids]
        projects = {i["project"] for i in items}
        _require(len(projects) == 1, f"items span several projects: {sorted(projects)}")
        if states:
            bad = [f"{i['id']} ({i['state']})" for i in items if i["state"] not in states]
            _require(not bad, f"items must be {'/'.join(states)}; not: {', '.join(bad)}")
        return projects.pop()

    def _where_project(self, project: str | None, sql: str, params: list) -> tuple[str, list]:
        if project is not None:
            sql += " AND project = ?"
            params.append(project)
        return sql, params

    def _packets(self, states: tuple[str, ...], project: str | None) -> list[dict[str, Any]]:
        sql, params = self._where_project(
            project, f"SELECT * FROM packets WHERE state IN ({_placeholders(states)})", list(states)
        )
        return _rows(self.store.query(sql + " ORDER BY created_seq", params))

    def _open_tensions(self, project: str | None) -> list[dict[str, Any]]:
        sql, params = self._where_project(project, "SELECT * FROM tensions WHERE state = 'open'", [])
        return _rows(self.store.query(sql + " ORDER BY created_seq", params))

    def _event_ts(self, seq: int) -> str | None:
        row = self.store.query_one("SELECT ts FROM events WHERE seq = ?", (seq,))
        return row[0] if row else None

    def _age_hours(self, seq: int) -> float | None:
        ts = self._event_ts(seq)
        if ts is None:
            return None
        then = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        return round((self.clock() - then).total_seconds() / 3600, 2)

    @staticmethod
    def _summary(p: dict[str, Any]) -> dict[str, Any]:
        keys = ("id", "project", "title", "size", "state", "item_ids", "pr_url", "decision_note", "failure")
        return {k: p.get(k) for k in keys}

    # -- front door -----------------------------------------------------------

    @handle("front", writes=True)
    def intake_add(
        self, caller: Caller, text: str, project: str | None = None, refs: list[str] | None = None
    ) -> dict[str, Any]:
        _nonempty(text, "text")
        refs = refs or []
        _require(isinstance(refs, list) and all(isinstance(r, str) for r in refs), "refs must be a list of strings")
        item_id = new_id("itm")
        ev = self.store.append(
            "item_added",
            actor=caller.actor,
            subject=item_id,
            project=project or self.default_project,
            payload={"text": text, "refs": refs},
        )
        return {"id": item_id, "seq": ev.seq, "project": ev.project}

    @handle("front", "shaper")
    def status(self, caller: Caller, project: str | None = None) -> dict[str, Any]:
        cursor_role = f"{caller.role}:status"
        cursor_project = project or ""
        last_look = self.store.get_cursor(cursor_role, cursor_project)
        completions = [
            {
                "seq": e.seq,
                "packet_id": e.subject,
                "project": e.project,
                "pr_url": e.payload.get("pr_url"),
                "summary": (e.payload.get("completion") or {}).get("summary")
                if isinstance(e.payload.get("completion"), dict)
                else None,
            }
            for e in self.store.events(after=last_look, project=project, kinds=["packet_merged"])
        ]
        through = self.store.max_seq()
        self.store.set_cursor(cursor_role, cursor_project, through)

        def count(state: str) -> int:
            sql, params = self._where_project(project, "SELECT COUNT(*) FROM items WHERE state = ?", [state])
            return int(self.store.query_one(sql, params)[0])  # type: ignore[index]

        return {
            "project": project,
            "awaiting_decision": [self._summary(p) for p in self._packets(AWAITING_DECISION_STATES, project)],
            "in_discussion": [self._summary(p) for p in self._packets(("discuss",), project)],
            "open_tensions": [
                {k: t[k] for k in ("id", "project", "title", "item_ids")} for t in self._open_tensions(project)
            ],
            "in_flight": [self._summary(p) for p in self._packets(IN_FLIGHT_STATES, project)],
            "failed": [self._summary(p) for p in self._packets(("failed",), project)],
            "completions_since_last_look": completions,
            "items": {"open": count("open"), "held": count("held"), "in_packet": count("in_packet")},
            "through_seq": through,
        }

    @handle("front", "shaper", "compactor")
    def packet_get(self, caller: Caller, id: str) -> dict[str, Any]:
        p = self._packet(id)
        p["items"] = [
            {k: i[k] for k in ("id", "text", "state", "refs")}
            for i in _rows(
                self.store.query(
                    f"SELECT * FROM items WHERE id IN ({_placeholders(p['item_ids'])})", p["item_ids"]
                )
            )
        ]
        return p

    @handle("front", "shaper", "compactor")
    def packet_list(
        self, caller: Caller, state: str | None = None, project: str | None = None
    ) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM packets WHERE 1=1", []
        if state is not None:
            sql += " AND state = ?"
            params.append(state)
        sql, params = self._where_project(project, sql, params)
        return [self._summary(p) for p in _rows(self.store.query(sql + " ORDER BY created_seq", params))]

    @handle("front", writes=True)
    def packet_decide(self, caller: Caller, id: str, decision: str, note: str | None = None) -> dict[str, Any]:
        decision = decision.replace("-", "_").lower() if isinstance(decision, str) else decision
        _require(decision in DECISIONS, f"decision must be one of {sorted(DECISIONS)}")
        p = self._packet(id)
        _require(p["state"] == "proposed", f"packet {id} is {p['state']}; only proposed packets can be decided")
        ev = self.store.append(
            DECISIONS[decision], actor=caller.actor, subject=id, project=p["project"], payload={"note": note}
        )
        return {"id": id, "state": self._packet(id)["state"], "seq": ev.seq}

    @handle("front", "shaper", writes=True)
    def tension_resolve(self, caller: Caller, id: str, resolution: str) -> dict[str, Any]:
        _nonempty(resolution, "resolution")
        t = self._tension(id)
        _require(t["state"] == "open", f"tension {id} is already resolved")
        ev = self.store.append(
            "tension_resolved", actor=caller.actor, subject=id, project=t["project"],
            payload={"resolution": resolution},
        )
        return {"id": id, "state": "resolved", "seq": ev.seq}

    @handle("front", writes=True)
    def intervention_log(
        self, caller: Caller, packet_id: str, what_happened: str, why_premature: str
    ) -> dict[str, Any]:
        _nonempty(what_happened, "what_happened")
        _nonempty(why_premature, "why_premature")
        p = self._packet(packet_id)
        ev = self.store.append(
            "premature_delegation", actor=caller.actor, subject=packet_id, project=p["project"],
            payload={"what_happened": what_happened, "why_premature": why_premature},
        )
        return {"seq": ev.seq}

    @handle("front", writes=True)
    def request_shape(self, caller: Caller, project: str | None = None) -> dict[str, Any]:
        ev = self.store.append("shape_requested", actor=caller.actor, subject=project or "", project=project or "")
        return {"seq": ev.seq}

    @handle("front", writes=True)
    def request_compact(self, caller: Caller) -> dict[str, Any]:
        ev = self.store.append("compact_requested", actor=caller.actor, subject="", project="")
        return {"seq": ev.seq}

    # -- shaper ---------------------------------------------------------------

    @handle("shaper")
    def shaper_context(self, caller: Caller, project: str | None = None) -> dict[str, Any]:
        cursor = self.store.get_cursor("shaper", project or "")
        through = self.store.max_seq()
        sql, params = self._where_project(
            project, "SELECT * FROM items WHERE state IN ('open', 'held')", []
        )
        items = _rows(self.store.query(sql + " ORDER BY created_seq", params))
        for item in items:
            item["age_hours"] = self._age_hours(item["created_seq"])
            item["idle_hours"] = self._age_hours(item["updated_seq"])
        sql, params = self._where_project(project, "SELECT * FROM interventions WHERE 1=1", [])
        interventions = _rows(self.store.query(sql + " ORDER BY seq DESC LIMIT 20", params))
        awaiting = len(self._packets(AWAITING_DECISION_STATES + ("discuss",), None))
        return {
            "project": project,
            "cursor": cursor,
            "through_seq": through,
            "new_events": [e.as_dict() for e in self.store.events(after=cursor, through=through, project=project)],
            "open_items": items,
            "packets": self._packets(ACTIVE_PACKET_STATES, project),
            "open_tensions": self._open_tensions(project),
            "wiki_index": self._wiki_page("index.md"),
            "recent_interventions": interventions,
            "policy": {
                "build_bias_hours": self.policy["build_bias_hours"],
                "max_pending_proposals": self.policy["max_pending_proposals"],
                "pending_proposals": awaiting,
                "may_propose": awaiting < self.policy["max_pending_proposals"],
            },
        }

    @handle("shaper", writes=True)
    def packet_propose(
        self,
        caller: Caller,
        title: str,
        size: str,
        body_md: str,
        item_ids: list[str],
        rationale: str,
        wiki_refs: list[str] | None = None,
    ) -> dict[str, Any]:
        _nonempty(title, "title")
        _nonempty(body_md, "body_md")
        _nonempty(rationale, "rationale")
        _require(size in PACKET_SIZES, f"size must be one of {PACKET_SIZES}")
        project = self._items_project(item_ids, states=("open", "held"))
        awaiting = len(self._packets(AWAITING_DECISION_STATES + ("discuss",), None))
        limit = self.policy["max_pending_proposals"]
        _require(
            awaiting < limit,
            f"{awaiting} packets already await a decision (max_pending_proposals={limit}); "
            "open tensions, hold or subsume instead",
        )
        packet_id = new_id("pkt")
        ev = self.store.append(
            "packet_proposed",
            actor=caller.actor,
            subject=packet_id,
            project=project,
            payload={
                "title": title,
                "size": size,
                "body_md": body_md,
                "item_ids": item_ids,
                "rationale": rationale,
                "wiki_refs": wiki_refs or [],
            },
        )
        return {"id": packet_id, "seq": ev.seq, "project": project}

    @handle("shaper", writes=True)
    def packet_revise(self, caller: Caller, id: str, body_md: str, rationale: str) -> dict[str, Any]:
        _nonempty(body_md, "body_md")
        _nonempty(rationale, "rationale")
        p = self._packet(id)
        _require(p["state"] == "discuss", f"packet {id} is {p['state']}; only packets in discuss can be revised")
        ev = self.store.append(
            "packet_revised", actor=caller.actor, subject=id, project=p["project"],
            payload={"body_md": body_md, "rationale": rationale},
        )
        return {"id": id, "state": "proposed", "seq": ev.seq}

    @handle("shaper", writes=True)
    def tension_open(
        self, caller: Caller, title: str, body: str, item_ids: list[str], project: str | None = None
    ) -> dict[str, Any]:
        _nonempty(title, "title")
        _nonempty(body, "body")
        if item_ids:
            project = self._items_project(item_ids, states=None)
        tension_id = new_id("ten")
        ev = self.store.append(
            "tension_opened",
            actor=caller.actor,
            subject=tension_id,
            project=project or self.default_project,
            payload={"title": title, "body": body, "item_ids": item_ids or []},
        )
        return {"id": tension_id, "seq": ev.seq, "project": ev.project}

    @handle("shaper", writes=True)
    def item_hold(self, caller: Caller, id: str, reason: str) -> dict[str, Any]:
        _nonempty(reason, "reason")
        item = self._item(id)
        _require(item["state"] in ("open", "held"), f"item {id} is {item['state']}; only open items can be held")
        ev = self.store.append(
            "item_held", actor=caller.actor, subject=id, project=item["project"], payload={"reason": reason}
        )
        return {"id": id, "state": "held", "seq": ev.seq}

    @handle("shaper", writes=True)
    def item_subsume(self, caller: Caller, id: str, by: str, rationale: str) -> dict[str, Any]:
        _nonempty(rationale, "rationale")
        _require(id != by, "an item cannot subsume itself")
        item, newer = self._item(id), self._item(by)
        _require(item["state"] in ("open", "held"), f"item {id} is {item['state']}; only open or held items can be subsumed")
        _require(newer["state"] != "subsumed", f"item {by} is itself subsumed")
        _require(item["project"] == newer["project"], "items belong to different projects")
        ev = self.store.append(
            "item_subsumed", actor=caller.actor, subject=id, project=item["project"],
            payload={"by": by, "rationale": rationale},
        )
        return {"id": id, "state": "subsumed", "seq": ev.seq}

    @handle("shaper", "compactor", writes=True)
    def run_complete(
        self, caller: Caller, role: str, through_seq: int, project: str | None = None
    ) -> dict[str, Any]:
        _require(role == caller.role, f"a {caller.role} run can only complete its own cursor, not {role!r}")
        _require(isinstance(through_seq, int) and through_seq >= 0, "through_seq must be a non-negative int")
        _require(through_seq <= self.store.max_seq(), f"through_seq {through_seq} is past the end of the log")
        current = self.store.get_cursor(role, project or "")
        _require(through_seq >= current, f"cursor is already at {current}; cursors only move forward")
        self.store.set_cursor(role, project or "", through_seq)
        return {"role": role, "project": project, "last_seq": through_seq}

    # -- wiki -----------------------------------------------------------------

    def _wiki_page(self, path: str) -> dict[str, Any] | None:
        return _row(self.store.query_one("SELECT * FROM wiki_pages WHERE path = ?", (path,)))

    @handle("front", "shaper", "compactor", "implementer")
    def wiki_read(self, caller: Caller, path: str | None = None) -> dict[str, Any]:
        path = path or "index.md"
        page = self._wiki_page(path)
        if page is None:
            pages = [r[0] for r in self.store.query("SELECT path FROM wiki_pages ORDER BY path")]
            return {"path": path, "content": None, "exists": False, "pages": pages}
        return {**page, "exists": True}

    @handle("compactor")
    def wiki_pending(self, caller: Caller) -> list[dict[str, Any]]:
        return _rows(self.store.query("SELECT * FROM pending_deltas ORDER BY seq"))

    @handle("compactor", writes=True)
    def wiki_write(self, caller: Caller, path: str, content: str, source_seqs: list[int]) -> dict[str, Any]:
        _nonempty(path, "path")
        _require(
            path.endswith(".md") and not path.startswith("/") and ".." not in path.split("/"),
            "path must be a relative .md path with no '..'",
        )
        _require(isinstance(content, str), "content must be a string")
        _require(
            isinstance(source_seqs, list) and all(isinstance(s, int) for s in source_seqs),
            "source_seqs must be a list of event seqs",
        )
        ev = self.store.append(
            "page_written", actor=caller.actor, subject=path, project="",
            payload={"content": content, "source_seqs": source_seqs},
        )
        return {"path": path, "seq": ev.seq}

    @handle("compactor", writes=True)
    def wiki_mark_ingested(self, caller: Caller, seqs: list[int]) -> dict[str, Any]:
        _require(isinstance(seqs, list) and len(seqs) > 0, "seqs must be a non-empty list")
        pending = {r[0] for r in self.store.query("SELECT seq FROM pending_deltas")}
        missing = [s for s in seqs if s not in pending]
        _require(not missing, f"not pending: {missing}")
        ev = self.store.append(
            "deltas_ingested", actor=caller.actor, subject="", project="", payload={"seqs": seqs}
        )
        return {"seq": ev.seq, "ingested": seqs}
