"""All readers agree about who has the next move on a blocked hand-off."""

import pytest

from shape_manipulator import chief_events, cli, config
from shape_manipulator.core import Caller, Core
from shape_manipulator.overview import heartbeat, snapshot
from shape_manipulator.store import Store

CHIEF = Caller.for_role("chief")
SHAPER = Caller.for_role("shaper")
PASSING = "Answered · being passed on"
LANE = "Answered · waiting for lane"
PID = "pkt_aa"


@pytest.fixture
def work(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo", port=8799)
    store = Store(cfg.db_path)
    try:
        empty = heartbeat(cfg)["needs_you"]
        store.append("packet_proposed", actor="shaper", subject=PID, payload={"handle": "aa", "title": "Export data"})
        yield cfg, Core(store), empty
    finally:
        store.close()


def stop(core, *, parent=False):
    details = {"stop_reason": "parent_closed"} if parent else {"thread_id": "thread", "worktree": "/tmp/code"}
    seq = core.store.append("run_blocked", actor="dispatcher", subject=PID,
                            payload={"question": "Continue?", **details}).seq
    return seq, core.tension_open(SHAPER, "Continue?", packet_id=PID)["id"]


def check(work, seq, *, label=None, issue=None):
    cfg, core, empty = work
    packet, = snapshot(cfg, view="live")["packets"]
    assert packet["state"] == "blocked" and packet["blocked_seq"] == seq
    assert packet["reply_queued"] == int(bool(label))
    assert packet.get("reply_label") == label and packet.get("reply_issue") == issue
    current = core.packet_get(CHIEF, PID, view="current")
    assert current["question"] == "Continue?" and current["blocked_seq"] == seq
    assert current["reply_queued"] is bool(label)
    assert current.get("reply_label") == label and current.get("reply_issue") == issue
    assert (heartbeat(cfg)["needs_you"] == empty) == bool(label)
    page = chief_events.notice_page(cfg, 0, 100, waiting_only=True)
    assert [row["kind"] for row in page["attention"]] == (["reply"] if issue else [])
    assert page["waiting_seqs"] == [n["seq"] for n in page["notices"]] == ([] if label else [seq])
    for full in (True, False):
        digest = core.status(CHIEF, peek=True, full=full)
        assert not digest["blocked" if label else "awaiting_resume"]
        entry, = digest["awaiting_resume" if label else "blocked"]
        assert entry["id"] == PID and entry.get("reply_label") == label
        assert (entry.get("reply_issue") or entry.get("reply_deferred")) == issue
    board = cli.board(cfg, core.store, core.instance_dir)
    assert board.count("Export data") == 1
    if label:
        assert "Queued" in board and label in board and "Needs you" not in board
    else:
        assert "Needs you" in board and "Answered ·" not in board
    if issue:
        assert issue in board
    if label or issue:
        assert "answer the shaper" not in board


def record(core, run_id, code):
    core.store.append("run_recorded", actor=f"shaper:{run_id}", subject="",
                      payload={"role": "shaper", "run_id": run_id, "exit_code": code})


def test_only_current_answer_queues_until_resume(work):
    _, core, _ = work
    _, earlier = stop(core)
    seq, current = stop(core)
    other = core.tension_open(SHAPER, "Other", "Which color?")["id"]
    for tid in (other, earlier):
        core.tension_resolve(CHIEF, tid, "Blue")
        check(work, seq)
    running = Caller.for_role("shaper", "earlier")
    core.shaper_context(running)
    core.tension_resolve(CHIEF, current, "Yes")
    check(work, seq, label=PASSING)
    core.shaper_context(running)  # A reread cannot extend the initial pass.
    record(core, "earlier", 1)
    check(work, seq, label=PASSING)
    core.run_reply(SHAPER, current)
    check(work, seq, label=LANE)
    core.store.append("run_resumed", actor="dispatcher", subject=PID)
    assert not core.status(CHIEF)["awaiting_resume"]
    again, _ = stop(core)
    check(work, again)


@pytest.mark.parametrize("outcome", ["deferred", "failed", "skipped", "no_cursor"])
def test_unhandled_answer_needs_attention(work, outcome):
    _, core, _ = work
    seq, tid = stop(core)
    core.tension_resolve(CHIEF, tid, "Include charts")
    shaper = Caller.for_role("shaper", "one")
    context = core.shaper_context(shaper)
    check(work, seq, label=PASSING)
    if outcome == "deferred":
        issue = "Charts change the approved goal."
        core.run_reply_defer(shaper, tid, issue)
    elif outcome == "failed":
        issue = "The shaper run failed before acting on your answer."
    else:
        issue = "The shaper finished without acting on your answer."
    if outcome in ("deferred", "skipped"):
        core.run_complete(shaper, "shaper", context["through_seq"])
        check(work, seq, issue=issue)
    record(core, "one", int(outcome == "failed"))
    check(work, seq, issue=issue)
    if outcome != "deferred":
        core.run_reply(Caller.for_role("shaper", "two"), tid)
        check(work, seq, label=LANE)


def test_closed_parent_queues_once_until_restack(work):
    cfg, core, _ = work
    seq, tid = stop(core, parent=True)
    check(work, seq)
    core.tension_resolve(CHIEF, tid, "Keep it")
    check(work, seq, label=PASSING)
    core.restack_onto_base(SHAPER, tid)
    packet, = snapshot(cfg)["packets"]
    assert packet["state"] == "approved" and not packet["reply_queued"]


def test_before_upgrade_without_intake_reads(work):
    cfg, core, empty = work
    _, tid = stop(core)
    core.tension_resolve(CHIEF, tid, "Yes")
    core.store.conn.execute("DROP TABLE shaper_intake_reads")
    core.store.conn.execute("PRAGMA user_version=33")
    packet, = snapshot(cfg)["packets"]
    assert packet["reply_label"] == PASSING
    assert heartbeat(cfg)["needs_you"] == empty
    assert not chief_events.notice_page(cfg, 0, 10)["waiting_seqs"]


def test_before_upgrade_without_stop_links(work):
    cfg, core, empty = work
    stop(core)
    core.store.conn.execute("DROP TABLE packet_amendments")
    core.store.conn.execute("ALTER TABLE packets DROP COLUMN blocked_seq")
    core.store.conn.execute("PRAGMA user_version=6")
    packet, = snapshot(cfg)["packets"]
    assert "reply_queued" not in packet and packet["state"] == "blocked"
    assert heartbeat(cfg)["needs_you"] != empty
