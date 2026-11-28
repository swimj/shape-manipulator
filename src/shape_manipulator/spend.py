"""Terminal spend trends from recorded runs and period-end control state."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import mean, median

from . import projector
from .core import PACKET_SIZES
from .store import Event, open_reader


@dataclass
class Period:
    start: date
    through: date
    costs: dict[str, float | None] = field(default_factory=dict)
    input_tokens: int = 0  # includes cache reads and writes
    cache_reads: int = 0
    merges: int = 0

    @property
    def total(self) -> float | None:
        return known_sum(self.costs.values()) if self.costs else 0.0

    @property
    def hit_rate(self) -> float | None:
        return self.cache_reads / self.input_tokens if self.input_tokens else None


def known_sum(values: Iterable[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def period_start(day: date, by: str) -> date:
    return day - timedelta(days=day.weekday()) if by == "week" else day


def period_sizes(db: sqlite3.Connection, periods: list[Period]) -> Iterator[tuple[int, int, int, int]]:
    """Replay once, including the opening balance from before the reporting window."""
    events = iter(db.execute("""
        SELECT * FROM events WHERE ledger IN ('intake','shaping','decision','dispatch','completion','wiki')
        AND kind != 'rebuild_diffed' ORDER BY seq
    """))
    row = next(events, None)
    with closing(sqlite3.connect(":memory:")) as scratch:
        scratch.executescript(projector.INDEX_SCHEMA)
        for period in periods:
            cutoff = period.through.isoformat()
            while row and row["ts"][:10] <= cutoff:
                projector.apply(scratch, Event.from_row(row))
                row = next(events, None)
            yield scratch.execute("""
                SELECT (SELECT coalesce(sum(length(CAST(content AS BLOB))),0) FROM wiki_pages),
                       (SELECT count(*) FROM items WHERE state IN ('open','held')),
                       (SELECT count(*) FROM packets WHERE state NOT IN ('merged','rejected','abandoned')),
                       (SELECT count(*) FROM tensions WHERE state='open')
            """).fetchone()


def table(headers: Sequence[str], rows: Iterable[Sequence]) -> str:
    data = [headers, *(tuple(map(str, row)) for row in rows)]
    widths = [max(map(len, column)) for column in zip(*data, strict=True)]
    lines = []
    for label, *cells in data:
        numbers = [cell.rjust(width) for cell, width in zip(cells, widths[1:], strict=True)]
        lines.append("  ".join([label.ljust(widths[0]), *numbers]))
    return "\n".join(lines)


def money(value: float | None) -> str:
    return f"{value:.4f}" if value is not None else "—"


def per(cost: float | None, units: float) -> str:
    return money(cost / units) if cost is not None and units else "—"


def spark(values: list[float | None], ceiling: float | None = None) -> str:
    scale = ceiling or max((v for v in values if v is not None), default=0) or 1
    return "".join("·" if v is None else "▁▂▃▄▅▆▇█"[round(7 * v / scale)] for v in values)


def trends(periods: list[Period], roles: list[str]) -> str:
    # Average adjacent periods for a long window so its full history fits on one line.
    step = (len(periods) + 39) // 40

    def spend_row(label, values, total):
        points = []
        for i in range(0, len(values), step):
            group = [v for v in values[i:i + step] if v is not None]
            points.append(mean(group) if group else None)
        return label, money(total), spark(points)

    rows = []
    for role in roles:
        total = known_sum(p.costs[role] for p in periods if role in p.costs)
        rows.append(spend_row(role, [p.costs.get(role, 0.0) for p in periods], total))
    total = known_sum(p.total for p in periods if p.costs)
    rows.append(spend_row("Total", [p.total for p in periods], total))

    def cache_rate(group):
        tokens = sum(p.input_tokens for p in group)
        return sum(p.cache_reads for p in group) / tokens if tokens else None

    hits = [cache_rate(periods[i:i + step]) for i in range(0, len(periods), step)]
    window_hit = cache_rate(periods)
    rows.append(("Cache hit", f"{window_hit:.1%}" if window_hit is not None else "—", spark(hits, ceiling=1)))
    caption = "Trends, oldest first. Each spend row has its own scale."
    if step > 1:
        caption += f" Up to {step} periods per mark."
    return caption + "\n" + table(("Series", "Window", "Trend"), rows)


def role_table(periods: list[Period], roles: list[str], date_label: str) -> str:
    rows = []
    for p in periods:
        costs = [money(p.costs.get(role, 0.0)) for role in roles]
        hit = f"{p.hit_rate:.1%}" if p.hit_rate is not None else "—"
        rows.append((p.start, *costs, money(p.total), p.merges, per(p.total, p.merges), hit))
    return table((date_label, *roles, "Total", "Merged", "$/merge", "Cache hit"), rows)


def size_table(periods, sizes, date_label: str) -> str:
    rows = []
    for p, (wiki, items, packets, tensions) in zip(periods, sizes, strict=True):
        rows.append((p.start, money(p.total), wiki, per(p.total, wiki / 1024), items, per(p.total, items),
                     packets, per(p.total, packets), tensions, per(p.total, tensions)))
    return table((date_label, "USD", "Wiki B", "$/KiB", "Intake", "$/item", "Packets", "$/pkt", "Tensions", "$/ten"), rows)


def report(path: Path, days: int, by: str, *, today: date | None = None) -> str:
    today = today or datetime.now(UTC).date()
    first = date.fromordinal(max(1, today.toordinal() - days + 1))
    bounds = (first.isoformat(), today.isoformat())
    title = f"Claude spend (USD)   {first} through {today} UTC   by {by}"
    with closing(open_reader(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        runs = db.execute("""
            SELECT substr(e.ts,1,10) AS day, role, cost_usd, input_tokens, cache_read_tokens, cache_write_tokens
            FROM runs r JOIN events e ON e.seq=r.recorded_seq
            WHERE r.role != 'implementer' AND substr(e.ts,1,10) BETWEEN ? AND ? ORDER BY e.seq
        """, bounds).fetchall()
        merges = db.execute("""
            WITH merges AS (
                SELECT subject, min(substr(ts,1,10)) AS day FROM events
                WHERE kind='packet_merged' GROUP BY subject HAVING day BETWEEN ? AND ?
            )
            SELECT m.day, p.size, coalesce(sum(r.cost_usd),0) FROM merges m
            JOIN packets p ON p.id=m.subject
            LEFT JOIN runs r ON r.subject=m.subject AND r.role != 'implementer'
            GROUP BY m.subject
        """, bounds).fetchall()
        if not runs and not merges:
            return f"{title}\nNo data. No Claude runs recorded in this window."

        buckets = {}
        start = period_start(first, by)
        step = timedelta(days=7 if by == "week" else 1)
        while start <= today:
            buckets[start] = Period(start, min(start + step - timedelta(days=1), today))
            start += step
        for r in runs:
            period = buckets[period_start(date.fromisoformat(r["day"]), by)]
            role = r["role"]
            period.costs[role] = known_sum((period.costs.get(role), r["cost_usd"]))
            period.cache_reads += r["cache_read_tokens"] or 0
            period.input_tokens += sum(r[k] or 0 for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens"))

        packet_costs = defaultdict(list)
        for merged, size, cost in merges:
            buckets[period_start(date.fromisoformat(merged), by)].merges += 1
            packet_costs[size].append(cost)

        periods = list(buckets.values())
        sizes = list(period_sizes(db, periods))
        contexts = db.execute("""
            SELECT substr(e.ts,1,10), r.run_id, r.cost_usd,
                   sum(json_extract(m.payload,'$.items')), sum(json_extract(m.payload,'$.packets')),
                   sum(json_extract(m.payload,'$.tensions')), sum(json_extract(m.payload,'$.events')),
                   sum(json_extract(m.payload,'$.wiki_bytes'))
            FROM runs r JOIN events e ON e.seq=r.recorded_seq
            JOIN events m ON m.subject=r.run_id AND m.kind='shaper_input_measured'
            WHERE r.role='shaper' AND substr(e.ts,1,10) BETWEEN ? AND ?
            GROUP BY r.run_id ORDER BY e.seq
        """, bounds).fetchall()

    roles = sorted({r["role"] for r in runs})
    date_label = "Week of" if by == "week" else "Day"
    missing = sum(r["cost_usd"] is None for r in runs)
    if not runs:
        title += "\nNo data for Claude runs recorded in this window."
    groups = []
    for size in PACKET_SIZES:
        costs = packet_costs[size]
        groups.append((size, len(costs), money(sum(costs)), money(mean(costs)) if costs else "—",
                       money(median(costs)) if costs else "—"))
    context_table = "No measured shaper context in this window."
    if contexts:
        rows = [(day, run, money(cost), *("—" if n is None else n for n in counts))
                for day, run, cost, *counts in contexts]
        context_table = ("Counts returned entries and UTF-8 wiki content bytes, including the index and repeated reads.\n"
                         + table(("Day", "Run", "USD", "Items", "Packets", "Tensions", "Events", "Wiki B"), rows))

    return "\n\n".join([
        title,
        trends(periods, roles),
        f"Recorded spend by role   ({len(runs)} runs, {missing} missing cost)\n" + role_table(periods, roles, date_label),
        "$/merge divides each period's recorded Claude spend by its merged packet count.\n"
        "Cache hit divides cache-read tokens by input + cache-read + cache-write tokens.",
        "Packets merged in the window\n"
        "Counts all merges. Sums lifetime recorded Claude costs whose run subject is the packet.\n"
        + table(("Size", "Count", "Total USD", "Mean USD", "Median USD"), groups),
        "Spend and period-end sizes\n"
        "Intake includes open and held items. Open packets include blocked and failed work.\n"
        + size_table(periods, sizes, date_label),
        "Shaper cost and context by run\n" + context_table,
    ])
