"""Spend reports from an instance's event log, including partial weeks and legacy runs."""

from datetime import date
from pathlib import Path

import pytest

from shape_manipulator import agents, cli, config
from shape_manipulator.core import Caller, Core
from shape_manipulator.spend import report
from shape_manipulator.store import Store


@pytest.fixture
def db(tmp_path):
    store = Store(tmp_path / "state.db")
    yield store
    store.close()


def event(db, day, kind, subject="", **payload):
    return db.append(kind, actor="fixture", subject=subject, payload=payload,
                     ts=f"2026-11-{day:02}T12:00:00.000000Z")


def run(db, day, role, cost, subject="", **fields):
    event(db, day, "run_recorded", subject, role=role, cost_usd=cost, **fields)


def rows(output, heading):
    """Cells in a rendered table, keyed by the first column."""
    section = output.split(heading, 1)[1].strip().split("\n\n", 1)[0]
    return {cells[0]: cells[1:] for line in section.splitlines()[1:] if (cells := line.split())}


def test_daily_weekly_cost_and_weighted_cache_hit(db):
    run(db, 19, "shaper", 120)  # before the window, even when its ISO week is shown
    run(db, 20, "shaper", 1.25, input_tokens=10, cache_read_tokens=70, cache_write_tokens=20)
    run(db, 20, "shaper", 0.25)
    run(db, 22, "compactor", 2, input_tokens=100)
    run(db, 22, "implementer", 50, cache_read_tokens=500)
    run(db, 23, "chief", 4, input_tokens=5, cache_read_tokens=5)
    run(db, 23, "completion", None)
    run(db, 24, "chief", 2, run_id="run_dup")
    run(db, 24, "chief", 3, run_id="run_dup")  # the runs projection counts this run once
    run(db, 25, "compactor", 100)  # after the window
    db.set_cursor("shaper", 2)
    version = db.query_one("PRAGMA data_version")[0]

    daily = report(Path(db.path), 5, "day", today=date(2026, 11, 24))
    assert "6 runs, 1 missing cost" in daily
    assert "2026-11-19" not in daily and "implementer" not in daily
    daily_rows = rows(daily, "missing cost)")
    assert list(daily_rows) == [f"2026-11-{d}" for d in range(20, 25)]
    # Columns are chief, compactor, completion, shaper, total, merges, USD/merge, hit rate.
    assert daily_rows["2026-11-20"] == ["0.0000", "0.0000", "0.0000", "1.5000", "1.5000", "0", "—", "70.0%"]
    assert daily_rows["2026-11-21"][4:] == ["0.0000", "0", "—", "—"]
    assert daily_rows["2026-11-23"][:5] == ["4.0000", "0.0000", "—", "0.0000", "4.0000"]
    assert "No measured shaper context" in daily
    weekly = report(Path(db.path), 5, "week", today=date(2026, 11, 24))
    week_rows = rows(weekly, "missing cost)")
    assert week_rows["2026-11-16"] == ["0.0000", "2.0000", "0.0000", "1.5000", "3.5000", "0", "—", "35.0%"]
    assert week_rows["2026-11-23"] == ["7.0000", "0.0000", "—", "0.0000", "7.0000", "0", "—", "50.0%"]
    assert "█" in weekly and "▁" in weekly
    assert max(map(len, weekly.splitlines())) <= 100
    assert db.query_one("PRAGMA data_version")[0] == version and db.get_cursor("shaper") == 2
    db.rebuild_index()
    assert report(Path(db.path), 5, "week", today=date(2026, 11, 24)) == weekly


def test_merge_costs_by_size_and_period_efficiency(db):
    for packet, size in (("sa", "S"), ("sb", "S"), ("sc", "S"), ("ma", "M"), ("la", "L"), ("old", "M")):
        event(db, 19, "packet_proposed", packet, size=size)
        event(db, 19 if packet == "old" else 23, "packet_merged", packet)
    run(db, 19, "completion", 2, "sb")
    run(db, 22, "completion", 6, "sc")
    run(db, 23, "completion", 4, "sc")
    run(db, 23, "completion", 3, "ma")
    run(db, 23, "completion", 8, "la")
    run(db, 23, "implementer", 50, "sa")
    run(db, 23, "shaper", 5)
    out = report(Path(db.path), 2, "day", today=date(2026, 11, 23))
    assert rows(out, "subject is the packet.") == {
        "S": ["3", "12.0000", "4.0000", "2.0000"],
        "M": ["1", "3.0000", "3.0000", "3.0000"],
        "L": ["1", "8.0000", "8.0000", "8.0000"],
    }
    assert rows(out, "missing cost)")["2026-11-23"][-4:] == ["20.0000", "5", "4.0000", "—"]


def test_merge_in_a_period_with_no_run_still_has_lifetime_cost(db):
    event(db, 19, "packet_proposed", "p", size="S")
    run(db, 19, "completion", 2.5, "p")
    event(db, 20, "packet_merged", "p")
    out = report(Path(db.path), 1, "day", today=date(2026, 11, 20))
    assert "No data for Claude runs" in out
    assert rows(out, "subject is the packet.")["S"] == ["1", "2.5000", "2.5000", "2.5000"]


def test_sizes_replay_pre_window_state_and_compacted_pages(db):
    event(db, 18, "page_written", "index.md", content="é" * 512)
    event(db, 18, "page_written", "a.md", content="x" * 1024)
    event(db, 18, "item_added", "i")
    event(db, 18, "item_added", "j")
    event(db, 18, "item_held", "j")
    event(db, 18, "packet_proposed", "p", item_ids=["i"])
    event(db, 18, "run_failed", "p")
    event(db, 19, "tension_opened", "t")
    run(db, 20, "shaper", 4)
    event(db, 21, "packet_abandoned", "p")
    event(db, 21, "wiki_compacted", pages=[{"path": "a.md", "content": ""}, {"path": "b.md", "content": "abc"}])
    event(db, 21, "tension_resolved", "t")
    event(db, 23, "item_subsumed", "j")
    event(db, 23, "packet_proposed", "q", item_ids=["i"])
    event(db, 23, "packet_merged", "q")
    out = report(Path(db.path), 4, "day", today=date(2026, 11, 23))
    sizes = rows(out, "Open packets include blocked and failed work.")
    assert sizes["2026-11-20"] == ["4.0000", "2048", "2.0000", "1", "4.0000", "1", "4.0000", "1", "4.0000"]
    assert sizes["2026-11-21"] == ["0.0000", "1027", "0.0000", "2", "0.0000", "0", "—", "0", "—"]
    assert sizes["2026-11-22"] == sizes["2026-11-21"]
    assert sizes["2026-11-23"] == ["0.0000", "1027", "0.0000", "0", "—", "0", "—", "0", "—"]
    weekly = report(Path(db.path), 4, "week", today=date(2026, 11, 23))
    assert rows(weekly, "Open packets include blocked and failed work.")["2026-11-16"] == [
        "4.0000", "1027", "3.9883", "2", "2.0000", "0", "—", "0", "—",
    ]


def test_shaper_context_measurements_survive_restart_and_count_repeated_reads(db, tmp_path):
    core = Core(db)
    cfg = config.Config(db_path=Path(db.path))
    plan = agents.plan_shaper(cfg, tmp_path)
    shaper = Caller.for_role("shaper", plan.run_id)
    compactor = Caller.for_role("compactor")
    core.wiki_write(compactor, "index.md", "é", [])
    core.wiki_write(compactor, "a.md", "猫", [])
    event(db, 18, "item_added", "i")
    event(db, 18, "packet_proposed", "p")
    event(db, 18, "tension_opened", "t")
    first = core.shaper_context(shaper)
    core.wiki_read(shaper, "a.md")
    core.wiki_read(compactor, "a.md")
    core.wiki_read(Caller.for_role("shaper"), "a.md")
    core.wiki_read(Caller.for_role("shaper", "run_other"), "a.md")
    core.run_complete(shaper, "shaper", first["through_seq"])
    assert not core.shaper_context(shaper)["new_events"]
    core.wiki_read(shaper, "missing.md")
    core.wiki_read(shaper, "a.md")
    measures = db.events(kinds=["shaper_input_measured"])
    assert [(m.subject, m.payload["wiki_bytes"]) for m in measures] == [
        (plan.run_id, 2), (plan.run_id, 3), ("run_other", 3), (plan.run_id, 2), (plan.run_id, 0), (plan.run_id, 3),
    ]
    assert measures[0].payload == {"items": 1, "packets": 1, "tensions": 1, "events": 5, "wiki_bytes": 2}
    agents.record(db, plan, agents.RunResult(plan.run_id, 0, "", 1.0, {"cost_usd": 1.2345}))
    assert db.verify() == []
    recorded_day = date.fromisoformat(db.events(kinds=["run_recorded"])[0].ts[:10])
    output = report(Path(db.path), 1, "day", today=recorded_day)
    context_rows = rows(output, "including the index and repeated reads.")
    assert list(context_rows.values()) == [[plan.run_id, "1.2345", "2", "2", "2", "5", "10"]]


def test_cli_empty_and_invalid_window(capsys):
    assert cli.main(["init", "empty"]) == 0
    assert cli.main(["-i", "empty", "spend"]) == 0
    assert "No data." in capsys.readouterr().out
    assert cli.main(["-i", "empty", "spend", "--days", "0"]) == 2
    assert "--days must be positive" in capsys.readouterr().err
