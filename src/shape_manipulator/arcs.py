"""One project plan, plus durable homes for ideas and shelved work. Call mutations under the store write lock."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import TYPE_CHECKING

from . import release_visions
from .ids import new_id

if TYPE_CHECKING:
    from .store import Store

PLAN_FIELDS = {"in_scope", "out_of_scope", "stages", "current"}
LINK_FIELDS = ("vision", "vision_path", "coverage")
# Read the same membership before a release in the projector and on every policy check.
PACED_PACKET = """(execution='attached' OR hands_on) AND stop_reason IS NOT 'check_in'
    AND stop_reason IS NOT 'handback' AND state IN
    ('approved','queued','running','blocked','pr_open','merge_blocked','proposed','discuss')"""
RESERVED = {"side", "after", "current", "later", "open", "start"}


def read(db: sqlite3.Connection) -> tuple[dict | None, int]:
    row = db.execute("SELECT plan, seq FROM project_arc").fetchone()
    return (json.loads(row[0]), row[1]) if row else (None, 0)


def check_version(db: sqlite3.Connection, seq: int) -> dict:
    from .core import HandleError

    plan, revision = read(db)
    if not plan or type(seq) is not int or revision != seq:
        raise HandleError("The arc or its inventory changed. Read arc_get again before deciding.")
    return plan


def later(plan: dict) -> list[str]:
    keys = [stage["id"] for stage in plan["stages"]]
    return keys[keys.index(plan["current"]) + 1:]


def future(plan: dict) -> set[str]:
    return {"after", *later(plan)}


def shelf_placement(plan: dict | None, place: str | None) -> dict:
    from .core import HandleError

    if place is None:
        return {"place": None}
    if not plan:
        raise HandleError("No active arc. Shelve without a place.")
    if not isinstance(place, str) or place not in future(plan):
        raise HandleError("Shelved work needs a later stage ID or after. Check arc_get for the current order.")
    return {"arc_id": plan["id"], "place": place}


def placement(plan: dict | None, place: str | None) -> dict:
    """Resolve relative names once, in the event. Never infer a new home during replay."""
    from .core import HandleError

    if plan is None:
        if place is None or place == "open":
            return {}
        raise HandleError("No active arc. Omit place for ordinary intake.")
    if place is None or place == "current":
        place = plan["current"]
    if place not in (plan["current"], "side", *future(plan)):
        raise HandleError("Use current, a later stage ID, after or side. Check arc_get for the current order.")
    return {"arc_id": plan["id"], "place": place, "saved": place not in ("side", plan["current"])}


def capture(db: sqlite3.Connection, place: str | None = None) -> dict:
    plan, _ = read(db)
    return placement(plan, place)


def pacing(db: sqlite3.Connection, limit: int | str, *, excluding: str | None = None) -> dict:
    """One attention budget per active arc. A proposal reserves its place until a decision."""
    active = [{"start_seq": seq, "title": short(title)}
              for seq, title in db.execute("SELECT seq, title FROM hands_on_sessions ORDER BY seq")]
    pending = []
    for handle, title, state in db.execute(f"""
        SELECT handle, substr(title,1,121), state FROM packets WHERE {PACED_PACKET} AND id IS NOT ? ORDER BY created_seq
    """, (excluding,)):
        group = pending if state in ("proposed", "discuss") else active
        group.append({"handle": handle, "title": short(title), "state": state})
    return {"limit": limit, "active": active, "pending": pending,
            "may_propose": limit == "none" or len(active) + len(pending) < limit}


def pace(db: sqlite3.Connection, dest: dict, hands_on: bool | None, limit: int | str) -> dict:
    if not dest or hands_on is None:
        return dest
    saved = dest["saved"] or (hands_on and not pacing(db, limit)["may_propose"])
    return {**dest, "saved": saved, "hands_on": hands_on}


def _with_goal(db: sqlite3.Connection, fields: dict, old: dict | None) -> dict:
    from .core import HandleError

    choices = release_visions.choices(db)
    coverage = fields.get("coverage")
    if fields.keys() & LINK_FIELDS:
        if coverage not in ("delivers", "part"):
            raise HandleError("Choose coverage 'delivers' for the whole release vision or 'part' with a short goal")
        if not choices:
            raise HandleError("No release vision found. Supply a goal without coverage.")
        if len(choices) > 1 and "vision" not in fields:
            raise HandleError("Name the release vision from arc_get.release_visions")
        matches = [v for v in choices if ("vision" not in fields or v["name"] == fields["vision"])
                   and ("vision_path" not in fields or v["path"] == fields["vision_path"])]
        if len(matches) != 1:
            raise HandleError("Choose a current vision and vision_path from arc_get.release_visions")
        fields = {**fields, "vision": matches[0]["name"], "vision_path": matches[0]["path"]}
        if not release_visions.body(db, fields):
            raise HandleError("The release vision is empty or duplicated in this document. Ask Justin which applies.")
        if coverage == "delivers":
            if "goal" in fields:
                raise HandleError("Omit goal when the arc delivers the release vision")
            return fields
    elif choices and not (old and "vision" not in old and fields.get("goal") == old["goal"]):
        raise HandleError("Choose coverage 'delivers' for the whole release vision (omit goal) "
                          "or 'part' with a short goal. See arc_get.release_visions.")
    if not isinstance(fields.get("goal"), str) or not fields["goal"].strip():
        raise HandleError("goal must be nonempty text")
    if coverage == "part" and len(fields["goal"]) > 400:
        raise HandleError("Keep the part this arc covers to 400 characters")
    return fields


def _plan(db: sqlite3.Connection, fields: dict | None, old: dict | None) -> dict:
    from .core import HandleError

    if (not isinstance(fields, dict) or not PLAN_FIELDS <= fields.keys()
            or fields.keys() - PLAN_FIELDS - {*LINK_FIELDS, "goal"}):
        raise HandleError("Supply the full plan with in_scope, out_of_scope, stages, current and goal or coverage")
    fields = _with_goal(db, fields, old)
    for key in ("in_scope", "out_of_scope"):
        if not isinstance(fields[key], str) or not fields[key].strip():
            raise HandleError(f"{key} must be nonempty text")
    stages = fields["stages"]
    if not isinstance(stages, list) or not stages:
        raise HandleError("Supply at least one stage")
    keys = set()
    for stage in stages:
        if (not isinstance(stage, dict) or set(stage) != {"id", "name"}
                or not isinstance(stage["name"], str) or not stage["name"].strip()
                or not isinstance(stage["id"], str) or not re.fullmatch("[a-z][a-z0-9_-]{0,39}", stage["id"])
                or stage["id"] in RESERVED or stage["id"] in keys):
            raise HandleError("Give each stage a name and unique stable lowercase ID (1–40 letters, digits, "
                              "hyphens or underscores, starting with a letter). Avoid reserved place names.")
        keys.add(stage["id"])
    if not isinstance(fields["current"], str) or fields["current"] not in keys:
        raise HandleError("current must be a stage ID in this plan")
    # Carry only private bookkeeping through an edit. A new link supersedes the old goal.
    metadata = ({k: old[k] for k in ("id", "progress", "unknowns")} if old else
                {"id": new_id("arc"), "progress": "", "unknowns": ""})
    return {**metadata, **fields}


def write(store: Store, actor: str, action: str, seq: int, plan: dict | None,
          moves: dict[str, str | None] | None, limit: int | str) -> dict:
    """Reconcile saved homes (including live early attempts) with the confirmed plan."""
    from .core import HandleError

    if action == "create":
        old, _ = read(store.conn)
        if old:
            raise HandleError("An arc is already active. Edit or replace it explicitly.")
    else:
        old = check_version(store.conn, seq)
    if action in ("create", "replace", "edit"):
        new = _plan(store.conn, plan, old if action == "edit" else None)
    elif action == "advance" and plan is None:
        remaining = later(old)
        if not remaining:
            raise HandleError("Already at the last stage. Ask Justin whether to finish.")
        new = {**old, "current": remaining[0]}
    elif action == "finish" and plan is None:
        new = None
    else:
        raise HandleError("Use create, edit or replace with a plan, or advance or finish without one")
    if old and new and old["current"] != new["current"]:
        new.update(progress="", unknowns="")

    # No placement is guessed for a lost home, even if its key appears in a replacement.
    if moves is None:
        moves = {}
    if not isinstance(moves, dict) or not all(isinstance(k, str) for k in moves):
        raise HandleError("moves must map item or packet IDs to destinations")
    retained = new if action != "replace" else None
    remaining = future(retained) | {"side"} if retained else set()
    missing, changes = [], {}
    for item, home, state, hands_on in store.query(
            "SELECT id, place, state, hands_on FROM items WHERE save_on_return=1 ORDER BY created_seq"):
        if item in moves:
            if not isinstance(moves[item], str):
                raise HandleError("Supply a place for each idea. Only shelved packets can have a null place.")
            dest = placement(new, moves[item])
        elif home in remaining or (retained and home == old["current"] == retained["current"]):
            continue
        elif retained and home == retained["current"]:
            dest = placement(new, "current")
        else:
            missing.append(item)
            continue
        if state == "saved" and hands_on:
            dest = pace(store.conn, dest, True, limit)
        if state == "open" and dest.get("saved"):
            dest["start"] = True  # Redirect an early start's fallback without cancelling it.
        changes[item] = dest

    # Arrival clears the place and queues a cue. A replacement has no arrivals.
    arriving = "after" if action == "finish" else retained and retained["current"]
    shelves = {}
    for packet, home in store.query("""
            SELECT id, shelf_place FROM packets WHERE state='shelved' AND shelf_place IS NOT NULL
            ORDER BY shelved_seq"""):
        if packet in moves:
            shelves[packet] = shelf_placement(new, moves[packet])
        elif home == arriving:
            shelves[packet] = {"place": None, "arrived": home}
        elif home not in remaining:
            missing.append(packet)
    if missing:
        raise HandleError("Show Justin the affected ideas and shelved packets in arc_get. Supply moves for "
                          + ", ".join(missing))
    if moves.keys() - changes.keys() - shelves.keys():
        raise HandleError("Only saved ideas, early attempts and placed shelved packets can move here. Check arc_get.")
    subject = (new or old)["id"]
    event = store.append("arc_changed", actor=actor, subject=subject, payload={"action": action, "plan": new})
    for item, dest in changes.items():
        event = store.append("item_moved", actor=actor, subject=item, payload={**dest, "plan_change": True})
    for packet, dest in shelves.items():
        event = store.append("shelf_moved", actor=actor, subject=packet, payload={**dest, "plan_change": True})
    return {"id": subject, "seq": event.seq, "current": new and new["current"]}


def short(value: str, limit: int = 120) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def goal_view(db: sqlite3.Connection, plan: dict, *, full: bool = False) -> dict:
    """Resolve for display only. Never pass this result to an event writer."""
    result = {}
    if "vision" in plan:
        result.update({k: plan[k] if full else short(plan[k]) for k in LINK_FIELDS})
        body = release_visions.body(db, plan)
        if body is None:
            result["vision_issue"] = "Vision renamed or removed. Ask which vision applies."
        elif not body:
            result["vision_issue"] = "Vision empty or duplicated. Ask which vision applies."
        elif plan["coverage"] == "delivers":
            result["goal"] = body if full else short(body)
        elif full:
            result["vision_text"] = body
    elif (db.execute("PRAGMA user_version").fetchone()[0] >= 53  # Hooks may read before upgrade.
          and db.execute("SELECT 1 FROM release_visions LIMIT 1").fetchone()):
        result["vision_issue"] = "Ask which vision this arc delivers or covers in part."
    if "goal" in plan:
        result["goal"] = plan["goal"] if full else short(plan["goal"])
    return result


def summary(db: sqlite3.Connection, plan: dict) -> dict:
    stage = next(s for s in plan["stages"] if s["id"] == plan["current"])
    return {**goal_view(db, plan), "current": stage["id"], "stage": short(stage["name"]),
            "progress": short(plan["progress"]), "unknowns": short(plan["unknowns"]),
            "last_stage": not later(plan)}


def inventory(store: Store, *, preview: bool = False) -> list[dict]:
    rows = store.query("""SELECT id, place, state, hands_on, substr(text,1,121) AS text FROM items
                          WHERE save_on_return=1 AND (?=0 OR state='saved')
                          ORDER BY created_seq LIMIT ?""", (preview, 9 if preview else -1))
    return [{"id": row["id"], "place": row["place"], "state": row["state"], "text": short(row["text"]),
             **({"hands_on": bool(row["hands_on"])} if row["hands_on"] is not None else {})} for row in rows]


def shelved(store: Store) -> list[dict]:
    rows = store.query("""SELECT id, handle, substr(title,1,121), shelf_place, substr(shelve_reason,1,121)
                          FROM packets WHERE state='shelved' ORDER BY shelved_seq""")
    return [{"id": pid, "handle": handle, "title": short(title), "state": "shelved",
             "place": place, "reason": short(reason)} for pid, handle, title, place, reason in rows]


def shaping(store: Store, plan: dict) -> dict:
    # Never inject the full inventory, bodies, or notes into a routine pass.
    saved = inventory(store, preview=True)
    names = {stage["id"]: stage["name"] for stage in plan["stages"]}
    return {**summary(store.conn, plan), "in_scope": short(plan["in_scope"]), "out_of_scope": short(plan["out_of_scope"]),
            "next": [{"id": key, "name": short(names[key], 60)} for key in later(plan)[:4]],
            "saved": saved[:8], "more_saved": len(saved) > 8}
