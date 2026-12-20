"""Read-only context and cost report for the main chief conversation."""

from __future__ import annotations

import json
from collections import defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from math import ceil, fsum
from pathlib import Path
from statistics import mean, median

from . import chief_limits
from .chief_usage import estimate_cost
from .spend import table
from .store import open_reader, utc_iso

LARGE_WRITE = 20_000
REPEAT_SECONDS = 10


def _price(call: dict) -> None:
    tokens = call.pop("tokens")
    call.update(tokens)
    writes, short, hour = tokens["writes"], tokens["writes_5m"], tokens["writes_1h"]
    if writes is None and short is not None and hour is not None:
        writes = call["writes"] = short + hour
    if writes is not None:
        if writes == 0 and not short and not hour:
            short = hour = 0
        elif short is not None and hour is None:
            hour = writes - short
        elif hour is not None and short is None:
            short = writes - hour
        if short is None or hour is None or min(short, hour) < 0 or short + hour != writes:
            short = hour = None
    call.update(writes_5m=short, writes_1h=hour, input=None, estimated_usd=None, estimated_write_usd=None)
    if None not in (tokens["uncached"], tokens["reads"], writes):
        call["input"] = tokens["uncached"] + tokens["reads"] + writes
    if hour is not None and writes is not None and call["model"]:
        counts = dict(cache_write_tokens=writes, hour_write_tokens=hour)
        call["estimated_write_usd"] = estimate_cost(call["model"], dict(
            **counts, input_tokens=0, output_tokens=0, cache_read_tokens=0))
        if call["input"] is not None and tokens["output"] is not None:
            call["estimated_usd"] = estimate_cost(call["model"], dict(
                **counts, input_tokens=tokens["uncached"], output_tokens=tokens["output"],
                cache_read_tokens=tokens["reads"]))


def _lifetime(call: dict) -> str | None:
    short, hour = call["writes_5m"], call["writes_1h"]
    if None in (short, hour) or not call["writes"]:
        return None
    if short and hour:
        return "mixed"
    return "5m" if short else "1h"


def _switch(previous: dict | None, call: dict) -> dict | None:
    if not previous or not call["model"] or call["model"] != previous["model"]:
        return None
    before, after = previous["cache_lifetime"], call["cache_lifetime"]
    if {before, after} != {"5m", "1h"}:
        return None
    gap = None
    if previous["ts"] and call["ts"]:
        gap = (datetime.fromisoformat(call["ts"]) - datetime.fromisoformat(previous["ts"])).total_seconds()
    # Treat reads as a cached prefix and writes as the interval following it.
    repeat = None
    if (gap is not None and 0 <= gap <= REPEAT_SECONDS
            and previous["reads"] is not None and call["reads"] is not None):
        start = max(previous["reads"], call["reads"])
        end = min(previous["reads"] + previous["writes"], call["reads"] + call["writes"])
        if end - start >= LARGE_WRITE:
            repeat = dict(tokens=call["writes"], estimated_write_usd=call["estimated_write_usd"])
    return {"from": before, "to": after, "gap_s": gap, "second_write": repeat}


def _expiry(previous: dict | None, call: dict) -> int | None:
    """Return idle seconds for a likely rewrite, never infer the server's actual cause."""
    if not previous or not call["model"] or call["model"] != previous["model"]:
        return None
    if None in (previous["ts"], call["ts"], previous["reads"], previous["writes"],
                call["reads"], call["writes"]):
        return None
    gap = int((datetime.fromisoformat(call["ts"]) - datetime.fromisoformat(previous["ts"])).total_seconds())
    lost = previous["reads"] + previous["writes"] - call["reads"]
    if lost <= 0 or call["writes"] < lost:
        return None
    if gap >= 3600 or (gap >= 300 and previous["writes_5m"]
                       and (previous["writes_1h"] == 0 or lost <= previous["writes_5m"])):
        return gap
    return None


def _session(rows: list[dict]) -> None:
    previous = boundary = compact = None
    pending = []
    for row in rows:
        kind = row["kind"]
        if kind == "result":
            row["next_call"] = None
            pending.append(row)
        elif kind == "summary" and boundary:
            boundary["summary_bytes"] = row["bytes"]
        elif kind == "compact":
            row.update(before=previous["input"] if previous else None, after=None, start_input=None,
                       summary_bytes=None, refill=[], rapid=None)
            previous, boundary, pending, compact = None, row, [], None
        elif kind == "call":
            _price(row)
            row["cache_lifetime"] = _lifetime(row)
            row["lifetime_switch"] = _switch(previous, row)
            row["expiry_gap_s"] = _expiry(previous, row)
            row["result_ids"] = [r["id"] for r in pending]
            for result in pending:
                result["next_call"] = row["id"]
            row["start_input"] = row["input"] if row["first"] and not pending and not boundary else None
            if boundary:
                row["first"] = False
                boundary["next_call"] = row["id"]
                boundary["after"] = row["input"]
                if not pending:
                    boundary["start_input"] = row["input"]
                compact, boundary = boundary, None
            elif compact:
                compact["refill"].append(dict(call=row["id"], input=row["input"], results=[
                    dict(id=r["id"], name=r["name"], bytes=r["bytes"]) for r in pending]))
                if compact["after"] is not None and row["input"] is not None:
                    if row["input"] - compact["after"] >= 20_000:
                        compact["rapid"] = True
                if len(compact["refill"]) == 2:
                    if compact["after"] is not None and all(s["input"] is not None for s in compact["refill"]):
                        compact["rapid"] = bool(compact["rapid"])
                    compact = None
            previous, pending = row, []


def _summary(calls: list[dict]) -> dict:
    measured = [c for c in calls if c["input"] is not None]
    sizes = sorted(c["input"] for c in measured)
    costs = [c["estimated_usd"] for c in calls if c["estimated_usd"] is not None]
    total = sum(sizes)
    return dict(calls=len(calls), measured=len(sizes), priced=len(costs),
                median_input=median(sizes) if sizes else None,
                p90_input=sizes[ceil(.9 * len(sizes)) - 1] if sizes else None,
                cache_hit_share=sum(c["reads"] for c in measured) / total if total else None,
                estimated_usd_per_call=mean(costs) if costs else None)


def _rewrite_period(calls: list[dict]) -> dict:
    unpriced = sum(c["estimated_usd"] is None for c in calls)
    cost = None if unpriced or not calls else fsum(c["estimated_usd"] for c in calls)
    expiries = [c for c in calls if c["expiry_gap_s"] is not None]
    large = [c for c in expiries if c["writes"] >= LARGE_WRITE]
    by_limit = {state: sum(c["limit_state"] == state for c in large)
                for state in ("at_limit", "not_at_limit", "unknown")}

    def totals(group: list[dict]) -> dict:
        missing = sum(c["estimated_write_usd"] is None for c in group)
        write_cost = None if missing else fsum(c["estimated_write_usd"] for c in group)
        return dict(count=len(group), tokens=sum(c["writes"] for c in group),
                    unpriced=missing, estimated_write_usd=write_cost,
                    cost_share=write_cost / cost if cost and write_cost is not None else None)

    return dict(estimated_chief_usd=cost, unpriced_calls=unpriced, smaller=len(expiries) - len(large), by_limit=by_limit,
                total=totals(large), gap_5m_to_1h=totals([c for c in large if c["expiry_gap_s"] < 3600]),
                gap_1h_plus=totals([c for c in large if c["expiry_gap_s"] >= 3600]))


def _rewrites(calls: list[dict]) -> dict:
    days = defaultdict(list)
    for call in calls:
        days[call["ts"][:10]].append(call)
    return dict(min_tokens=LARGE_WRITE, repeat_window_s=REPEAT_SECONDS, range=_rewrite_period(calls),
                daily={day: _rewrite_period(group) for day, group in days.items()})


def _limit_rows(db, start: date, today: date) -> list[dict]:
    # Include evidence still fresh at midnight. Log order breaks timestamp ties.
    midnight = datetime.combine(start, datetime.min.time(), UTC)
    earliest = midnight - chief_limits.MAX_AGE if start > date.min else midnight
    rows = []
    latest = {}
    for stamp, client, raw in db.execute(
        "SELECT ts, subject, payload FROM events WHERE kind=? AND ts>=? AND substr(ts,1,10)<=? ORDER BY ts, seq",
        (chief_limits.EVENT, utc_iso(earliest), today.isoformat()),
    ):
        at = datetime.fromisoformat(stamp)
        reading = json.loads(raw)
        until = chief_limits.expires(at, reading)
        state, near = chief_limits.classify(reading) if until > at else ("unknown", None)
        if client in latest:
            previous = latest[client]
            previous["valid_until"] = min(previous["valid_until"], stamp)
        row = dict(kind="limit", ts=stamp, client=client, **reading,
                   limit_state=state, near_limit=near, valid_until=utc_iso(max(at, until)))
        latest[client] = row
        rows.append(row)
    return rows


def report(path: Path, days: int, today: date | None = None) -> dict:
    today = today or datetime.now(UTC).date()
    start = today - timedelta(days=min(days, today.toordinal()) - 1)
    sessions = defaultdict(list)
    names = {}
    with closing(open_reader(path)) as db:
        db.execute("BEGIN")
        rows = _limit_rows(db, start, today)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chief_context'").fetchone():
            for data, in db.execute("SELECT data FROM chief_context ORDER BY first_seq, position"):
                row = json.loads(data)
                if row["kind"] == "tool":
                    names[row["id"]] = row["name"]
                else:
                    sessions[row["session"]].append(row)

    # Resolve neighbors before applying the date filter, including across polls.
    for session in sessions.values():
        for row in session:
            if row["kind"] == "result":
                row["name"] = names.get(row["id"])
        _session(session)
        rows.extend(r for r in session if r["kind"] != "summary")
    rows.sort(key=lambda r: r["ts"] or "")
    dates = {r["id"]: r["ts"] for r in rows if r["kind"] == "call"}
    window = []
    undated = 0
    since, through = start.isoformat(), today.isoformat()
    initial = {client: {"limit_state": "unknown"} for client in ("terminal", "hosted")}
    active = {}
    for row in rows:
        stamp = row["ts"] or dates.get(row.get("next_call"))
        if not stamp:
            undated += 1
            continue
        if row["kind"] == "limit":
            active[row["client"]] = row
            if stamp[:10] < since and row["valid_until"] > since + "T00:00:00.000000Z":
                initial[row["client"]] = row
        if since <= stamp[:10] <= through:
            if row["kind"] == "call":
                limit = active.get(row.get("client"))
                if limit and stamp < limit["valid_until"]:
                    row.update(limit_state=limit["limit_state"], near_limit=limit["near_limit"])
                else:
                    row.update(limit_state="unknown", near_limit=None)
            window.append(row)
    calls = [r for r in window if r["kind"] == "call"]
    results = [r for r in window if r["kind"] == "result"]
    tools = {}
    for r in results:
        tool = tools.setdefault(r["name"], dict(name=r["name"], results=0, bytes=0, unknown_sizes=0))
        tool["results"] += 1
        if r["bytes"] is None:
            tool["unknown_sizes"] += 1
        else:
            tool["bytes"] += r["bytes"]
    return dict(start=since, through=through, summary=_summary(calls), rewrites=_rewrites(calls),
                limits=dict(initial=initial, max_age_s=int(chief_limits.MAX_AGE.total_seconds()),
                            near_percent=chief_limits.NEAR),
                undated=undated, tools=sorted(tools.values(), key=lambda t: -t["bytes"]),
                results=sorted(results, key=lambda r: (r["bytes"] is None, -(r["bytes"] or 0))),
                timeline=[r for r in window if r["kind"] != "result"])


def _show(n) -> str:
    return "unknown" if n is None else str(n)


def _usd(n) -> str:
    return "unknown" if n is None else f"${n:.6f}"


def _rewrite_lines(rewrites: dict) -> list[str]:
    period = rewrites["range"]
    lines = ["", f"Large likely cache rewrites · at least {rewrites['min_tokens']:,} tokens · "
             f"{period['smaller']} smaller left out",
             "Share is estimated write cost divided by total estimated chief cost. Causes are unknown."]
    if period["unpriced_calls"]:
        lines.append(f"{period['unpriced_calls']} unpriced calls. Affected totals and shares are unknown.")
    if not period["total"]["count"]:
        lines.append("No large likely cache rewrites in range.")
        return lines
    rows = []
    for label, data in [("Range", period), *rewrites["daily"].items()]:
        for key, gap in (("total", "All"), ("gap_5m_to_1h", "5m–<1h"), ("gap_1h_plus", "≥1h")):
            group = data[key]
            if key != "total" and not group["count"] and label != "Range":
                continue
            share = group["cost_share"]
            prefix = ("",) * 6
            if key == "total":
                counts = data["by_limit"]
                prefix = (label, _usd(data["estimated_chief_usd"]), data["smaller"],
                          counts["at_limit"], counts["not_at_limit"], counts["unknown"])
            rows.append((*prefix, gap, group["count"], f"{group['tokens']:,}",
                         _usd(group["estimated_write_usd"]), "unknown" if share is None else f"{share:.1%}"))
    lines.append(table(("UTC", "Chief USD", "Smaller", "At limit", "Not at limit", "Unknown",
                        "Gap", "Count", "Tokens", "Write USD", "Share"), rows))
    return lines


def _limit_label(row: dict) -> str:
    if row["near_limit"]:
        return "near limit" if row["limit_state"] == "not_at_limit" else "near limit in one window · overall unknown"
    return row["limit_state"].replace("_", " ")


def _limit_line(row: dict) -> str:
    def reset(stamp):
        return " resets " + datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m-%d %H:%M:%SZ") if stamp else ""

    def details(window):
        percentage = window.get("used_percentage")
        used = f" {percentage:g}%" if percentage is not None else ""
        status = " " + window["status"] if "status" in window else ""
        return used + status + reset(window.get("resets_at"))

    labels = {"five_hour": "5h", "seven_day": "7d"}
    lines = [f"{row['ts']}  {row['client']}  Claude usage · {_limit_label(row)}  valid until {row['valid_until']}"]
    parts = []
    primary = row.get("rate_limit_type", "status")
    window = row["windows"].get(primary, {})
    if any(key in row and row[key] != window.get(key) for key in ("status", "used_percentage", "resets_at")):
        parts.append(labels.get(primary, primary) + details(row))
    for key, window in row["windows"].items():
        parts.append(labels.get(key, key) + details(window))
    if parts:
        lines.append("  " + "  ".join(parts))
    parts = []
    if "overage_status" in row or "overage_resets_at" in row:
        parts.append("overage " + row.get("overage_status", "unknown") + reset(row.get("overage_resets_at")))
    credits = {True: "in use (reported)", False: "not in use (reported)", None: "unknown"}
    parts.append("usage credits " + credits[row.get("is_using_overage")])
    lines.append("  " + "  ".join(parts))
    return "\n".join(lines)


def render(report: dict, calls: bool = False) -> str:
    s = report["summary"]
    hit = s["cache_hit_share"]
    share = "unknown" if hit is None else f"{hit:.1%}"
    lines = [
        f"Chief · {report['start']} through {report['through']} UTC · {s['calls']} calls",
        f"Input tokens ({s['measured']} measured)   median {_show(s['median_input'])}   "
        f"p90 {_show(s['p90_input'])}   cache hits {share}",
        f"Estimated USD/call {_usd(s['estimated_usd_per_call'])} ({s['priced']} priced)",
        "Input includes cache reads and writes. Instruction, tool definition and summary tokens unknown.",
    ]
    if report["undated"]:
        lines.append(f"Time unknown for {report['undated']} records outside the date filter.")
    initial = [r for r in report["limits"]["initial"].values() if "ts" in r]
    if initial or any(r["kind"] == "limit" for r in report["timeline"]):
        lines.append(f"Claude usage by client · near at {report['limits']['near_percent']}% or a warning · "
                     f"unknown after a reset or {report['limits']['max_age_s'] // 60} minutes.")
        lines.extend("At range start · " + _limit_line(r) for r in initial)
    else:
        lines.append("Claude usage limit unknown throughout this range.")
    lines += _rewrite_lines(report["rewrites"])
    if not report["timeline"] and not report["results"]:
        return "\n".join(lines + ["No measurements in range. The hourly record-chief job collects them."])
    if report["results"]:
        lines += ["", "Largest individual results", table(
            ("Tool", "Bytes", "Items", "Session", "Next call"),
            [(_show(r["name"]), _show(r["bytes"]), _show(r["items"]), _show(r["session"]), _show(r["next_call"]))
             for r in report["results"][:10]]), "", "Tools by measured volume", table(
            ("Tool", "Results", "Known bytes", "Unknown sizes"),
            [(_show(t["name"]), t["results"], t["bytes"], t["unknown_sizes"]) for t in report["tools"][:10]])]
    lines += ["", "Timeline · Claude usage, session starts, compactions, lifetime switches and likely cache expiry (estimated USD)"]
    if not calls:
        lines.append("Use --calls for every model call or --json for all measurements.")
    if not calls and not any(r["kind"] != "call" or r["first"] or r["expiry_gap_s"] or r["lifetime_switch"]
                             for r in report["timeline"]):
        lines.append("No limit changes, starts, compactions, switches or likely rewrites in range.")
    for r in report["timeline"]:
        if r["kind"] == "limit":
            lines.append(_limit_line(r))
            continue
        when = f"{_show(r['ts'])}  {_show(r['session'])}"
        if r["kind"] == "compact":
            lines.append(f"{when}  compact {_show(r['trigger'])}  input {_show(r['before'])} → {_show(r['after'])}"
                         f"  pre-lookup {_show(r['start_input'])}  summary {_show(r['summary_bytes'])} bytes")
            for i, step in enumerate(r["refill"], 1):
                tools = ", ".join(f"{_show(t['name'])} {_show(t['bytes'])} bytes" for t in step["results"])
                label = "rapid refill" if r["rapid"] else "refill"
                lines.append(f"  {label} +{i}  {step['call']}  input {_show(step['input'])}  {tools}".rstrip())
            continue
        limit = f"  {r.get('client', 'Claude usage')} · {_limit_label(r)}"
        if r["first"]:
            lines.append(f"{when}  session start  pre-lookup input {_show(r['start_input'])}")
        if switch := r["lifetime_switch"]:
            line = f"{when}  cache lifetime {switch['from']} → {switch['to']}  {r['id']}"
            if second := switch["second_write"]:
                line += (f"  likely second write after {switch['gap_s']:g}s  "
                         f"{second['tokens']} tokens {_usd(second['estimated_write_usd'])}")
            lines.append(line + limit)
        if r["expiry_gap_s"]:
            lines.append(f"{when}  likely expiry after {r['expiry_gap_s']}s  {r['id']}  "
                         f"writes {_show(r['writes'])} tokens {_usd(r['estimated_write_usd'])}  "
                         f"call {_usd(r['estimated_usd'])}{limit}")
        if calls:
            lines.append(f"{when}  {r['id']}  {_show(r['model'])}  input {_show(r['input'])}  "
                         f"uncached {_show(r['uncached'])}  read {_show(r['reads'])}  "
                         f"write 5m {_show(r['writes_5m'])}  1h {_show(r['writes_1h'])}  "
                         f"output {_show(r['output'])}  {_usd(r['estimated_usd'])}{limit}")
    return "\n".join(lines)
