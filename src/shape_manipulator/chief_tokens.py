"""Read-only context and cost report for the main chief conversation."""

from __future__ import annotations

import json
from collections import defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from math import ceil
from pathlib import Path
from statistics import mean, median

from .chief_usage import estimate_cost
from .spend import table
from .store import open_reader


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


def report(path: Path, days: int, today: date | None = None) -> dict:
    today = today or datetime.now(UTC).date()
    start = today - timedelta(days=min(days, today.toordinal()) - 1)
    sessions = defaultdict(list)
    names = {}
    with closing(open_reader(path)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chief_context'").fetchone():
            for data, in db.execute("SELECT data FROM chief_context ORDER BY first_seq, position"):
                row = json.loads(data)
                if row["kind"] == "tool":
                    names[row["id"]] = row["name"]
                else:
                    sessions[row["session"]].append(row)

    # Resolve neighbors before applying the date filter, including across polls.
    rows = []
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
    for row in rows:
        stamp = row["ts"] or dates.get(row.get("next_call"))
        if not stamp:
            undated += 1
        elif since <= stamp[:10] <= through:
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
    return dict(start=since, through=through, summary=_summary(calls),
                undated=undated, tools=sorted(tools.values(), key=lambda t: -t["bytes"]),
                results=sorted(results, key=lambda r: (r["bytes"] is None, -(r["bytes"] or 0))),
                timeline=[r for r in window if r["kind"] != "result"])


def _show(n) -> str:
    return "unknown" if n is None else str(n)


def _usd(n) -> str:
    return "unknown" if n is None else f"${n:.6f}"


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
    if not report["timeline"] and not report["results"]:
        return "\n".join(lines + ["No measurements in range. The hourly record-chief job collects them."])
    if report["results"]:
        lines += ["", "Largest individual results", table(
            ("Tool", "Bytes", "Items", "Session", "Next call"),
            [(_show(r["name"]), _show(r["bytes"]), _show(r["items"]), _show(r["session"]), _show(r["next_call"]))
             for r in report["results"][:10]]), "", "Tools by measured volume", table(
            ("Tool", "Results", "Known bytes", "Unknown sizes"),
            [(_show(t["name"]), t["results"], t["bytes"], t["unknown_sizes"]) for t in report["tools"][:10]])]
    lines += ["", "Timeline · session starts, compactions and likely cache expiry (estimated USD)"]
    if not calls:
        lines.append("Use --calls for every model call or --json for all measurements.")
    if not calls and not any(r["kind"] == "compact" or r["first"] or r["expiry_gap_s"]
                             for r in report["timeline"]):
        lines.append("No starts, compactions or likely rewrites in range.")
    for r in report["timeline"]:
        when = f"{_show(r['ts'])}  {_show(r['session'])}"
        if r["kind"] == "compact":
            lines.append(f"{when}  compact {_show(r['trigger'])}  input {_show(r['before'])} → {_show(r['after'])}"
                         f"  pre-lookup {_show(r['start_input'])}  summary {_show(r['summary_bytes'])} bytes")
            for i, step in enumerate(r["refill"], 1):
                tools = ", ".join(f"{_show(t['name'])} {_show(t['bytes'])} bytes" for t in step["results"])
                label = "rapid refill" if r["rapid"] else "refill"
                lines.append(f"  {label} +{i}  {step['call']}  input {_show(step['input'])}  {tools}".rstrip())
            continue
        if r["first"]:
            lines.append(f"{when}  session start  pre-lookup input {_show(r['start_input'])}")
        if r["expiry_gap_s"]:
            lines.append(f"{when}  likely expiry after {r['expiry_gap_s']}s  {r['id']}  "
                         f"writes {_show(r['writes'])} tokens {_usd(r['estimated_write_usd'])}  "
                         f"call {_usd(r['estimated_usd'])}")
        if calls:
            lines.append(f"{when}  {r['id']}  {_show(r['model'])}  input {_show(r['input'])}  "
                         f"uncached {_show(r['uncached'])}  read {_show(r['reads'])}  "
                         f"write 5m {_show(r['writes_5m'])}  1h {_show(r['writes_1h'])}  "
                         f"output {_show(r['output'])}  {_usd(r['estimated_usd'])}")
    return "\n".join(lines)
