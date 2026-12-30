"""Compare hand-offs by their route at kickoff, including all later implementer runs."""

import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path

from .feedback_reply import REWORK_DELIVERIES
from .spend import table
from .store import open_reader


METRICS = (("input_tokens", "Input"), ("output_tokens", "Output"), ("cache_tokens", "Cache"),
           ("blocked_stops", "Blocked"), ("pr_feedback_turns", "PR turns"),
           ("check_fix_turns", "Check fixes"), ("steers", "Steers"))


def report(path: Path, since: date) -> dict:
    # Aggregate runs and interventions separately so joining them cannot multiply either count.
    with closing(open_reader(path)) as db:
        db.row_factory = sqlite3.Row
        version = db.execute("PRAGMA user_version").fetchone()[0]
        choice = "p.implementer" if version >= 33 else "'{}'"
        route = "p.route" if version >= 34 else "NULL"
        rows = db.execute(f"""
            WITH starts AS (
                SELECT subject, min(seq) AS seq FROM events
                WHERE kind IN ('run_started', 'run_failed') GROUP BY subject
            ), cohort AS (
                SELECT p.id, p.handle, p.title, p.size, p.state, {choice} AS implementer, {route} AS packet_route,
                       e.ts AS started_at, json_extract(e.payload, '$.requested_implementer') AS requested,
                       json_extract(e.payload, '$.applied_route') AS applied_route,
                       json_extract(e.payload, '$.model') AS model,
                       json_extract(e.payload, '$.reasoning_effort') AS reasoning_effort
                FROM starts JOIN events e USING (seq) JOIN packets p ON p.id=starts.subject
                WHERE p.execution='handoff' AND e.ts >= ?
            ), usage AS (
                SELECT subject, sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens,
                       sum(coalesce(cache_read_tokens,0) + coalesce(cache_write_tokens,0))
                           FILTER (WHERE cache_read_tokens IS NOT NULL OR cache_write_tokens IS NOT NULL) AS cache_tokens
                FROM runs JOIN cohort ON cohort.id=runs.subject WHERE role='implementer' GROUP BY subject
            ), interventions AS (
                SELECT subject, sum(kind='run_blocked') AS stops, sum(kind='run_steer_requested') AS steers,
                       sum(kind='pr_check_fix_delivered') AS check_fixes
                FROM events JOIN cohort ON cohort.id=events.subject
                WHERE kind IN ('run_blocked', 'run_steer_requested', 'pr_check_fix_delivered') GROUP BY subject
            ), revisions AS (
                SELECT subject, count(*) AS feedback
                FROM {REWORK_DELIVERIES} d JOIN cohort ON cohort.id=d.subject GROUP BY subject
            )
            SELECT cohort.*, input_tokens, output_tokens, cache_tokens, coalesce(stops,0) AS blocked_stops,
                   coalesce(feedback,0) AS pr_feedback_turns, coalesce(check_fixes,0) AS check_fix_turns,
                   coalesce(steers,0) AS steers
            FROM cohort LEFT JOIN usage ON usage.subject=cohort.id
            LEFT JOIN interventions ON interventions.subject=cohort.id
            LEFT JOIN revisions ON revisions.subject=cohort.id ORDER BY started_at, handle
        """, (since.isoformat(),)).fetchall()

    handoffs = []
    totals = {}
    for record in rows:
        row = dict(record)
        legacy_choice = row.pop("implementer")
        request = row.pop("requested")
        requested = json.loads(request or legacy_choice)
        packet_route = row.pop("packet_route")
        applied = row.pop("applied_route")
        model, effort = row["model"], row["reasoning_effort"]
        label = f"{model}/{effort}"
        # Named kickoffs recorded both fields. Earlier ones recorded neither.
        if applied or request is None:
            name = applied or packet_route or ("pinned" if requested else "default")
            if any(row.get(k) != v for k, v in requested.items()):
                name = "default"
            label = f"{name} · {label}"
        route = label if model and effort else "unverified"
        row.update(settings=route, requested=requested)
        handoffs.append(row)
        group = totals.setdefault(route, {"settings": route, "handoffs": 0, "outcomes": Counter()})
        group["handoffs"] += 1
        group["outcomes"][row["state"]] += 1
        for key, _ in METRICS:
            if row[key] is None:
                group.setdefault(key, None)
            else:
                group[key] = (group.get(key) or 0) + row[key]
    return {"since": since.isoformat(), "handoffs": handoffs, "totals": [totals[k] for k in sorted(totals)]}


def render(report: dict) -> str:
    title = f"Hand-offs since {report['since']} UTC"
    if not report["handoffs"]:
        return f"{title}\nNo hand-offs in this window."

    def metrics(row):
        return [row[key] if row[key] is not None else "—" for key, _ in METRICS]

    labels = [label for _, label in METRICS]
    packets = table(("Handle", "Size", "Settings", *labels, "State", "Title"),
                    ((p["handle"], p["size"], p["settings"], *metrics(p), p["state"], p["title"])
                     for p in report["handoffs"]))
    totals = table(("Settings", "Hand-offs", *labels, "Outcomes"),
                   ((g["settings"], g["handoffs"], *metrics(g),
                     ", ".join(f"{count} {state}" for state, count in sorted(g["outcomes"].items())))
                    for g in report["totals"]))
    return f"{title}\n{packets}\n\nTotals by settings\n{totals}"
