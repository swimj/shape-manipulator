"""Catch-up and live chief notices over the same committed events."""

import json

import pytest

from shape_manipulator import chief_events, cli, config
from shape_manipulator.store import Store


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo", port=8799)
    db = Store(cfg.db_path)
    try:
        yield db
    finally:
        db.close()


def test_notice_selection_and_live_grouping(store):
    def add(kind, subject="pkt_aa", **payload):
        return store.append(kind, subject=subject, actor="shaper:run_1", payload=payload)

    add("packet_proposed", handle="aa", title="Review", execution="handoff")
    add("run_started")
    add("run_steering_opened")
    add("run_steering_closed")
    add("run_blocked", question="private")
    opened = add("pr_opened", pr_url="https://example.org/1")
    add("pr_feedback_finished")
    add("pr_feedback_finished", reason="private")
    add("pr_feedback_finished", result="new-head")
    add("packet_merged")
    add("packet_proposed", "pkt_bb", handle="bb", execution="attached")
    add("run_blocked", "pkt_bb", stop_reason="parent_closed")
    add("run_blocked", "pkt_bb", stop_reason="plan_ready")
    add("run_failed", "pkt_bb", reason="private")
    add("packet_proposed", "pkt_cc", handle="cc", go_on_clear=True)
    add("packet_flagged", "pkt_cc")
    add("packet_proposed", "pkt_dd", handle="dd")
    add("packet_revised", "pkt_dd")
    add("packet_revised_after_go", "pkt_dd")
    add("packet_reproposed_after_go", "pkt_dd")
    add("run_recorded", "", role="shaper", run_id="run_1")
    add("research_finished", "q-1", state="answered")
    add("sync_due", "")
    page = chief_events.notice_page(config.load(), 0, 100)
    assert page["through_seq"] == store.max_seq() and not page["has_more"]
    assert "private" not in json.dumps(page)
    rows = page["notices"]
    assert [n["kind"] for n in rows if n["class"] == "needs_reply"] == [
        "packet_proposed", "run_blocked", "pr_feedback_finished", "packet_proposed",
        "run_blocked", "packet_flagged", "packet_proposed", "packet_reproposed_after_go",
    ]
    assert [n["kind"] for n in rows if n["class"] == "update"] == [
        "pr_opened", "pr_feedback_finished", "packet_merged", "run_failed",
        "packet_revised", "packet_revised_after_go", "research_finished", "sync_due",
    ]
    assert rows[2] == dict(seq=opened.seq, ts=opened.ts, kind="pr_opened", project="demo",
                           packet_id="pkt_aa", handle="aa", title="Review", line="PR opened",
                           **{"class": "update"})
    assert rows[-1]["packet_id"] is None
    assert not chief_events.wakes_chief("pr_opened", opened.payload)
    assert chief_events.notices(store, 0, store.max_seq()) == [
        "sm event. Sync due.",
        "sm event. Hand-off blocked on a question: aa.",
        "sm event. PR feedback needs you: aa.",
        "sm event. Packet merged: aa.",
        "sm event. Attached plan ready for you: bb.",
        "sm event. Awaiting decision: cc, dd.",
        "sm event. Research answered: q-1.",
    ]


def test_read_only_pages_cross_silent_events(store, capsys, tmp_path):
    def page(after):
        assert cli.main(["notices", "--after", str(after), "--limit", "1", "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    store.set_cursor("chief", 1)
    store.append("sync_due", subject="", actor="clock")
    for _ in range(50):
        store.append("item_added", subject="itm_1", actor="chief")
    store.append("sync_due", subject="", actor="clock")
    store.append("item_added", subject="itm_2", actor="chief")
    with store.transaction():
        store.append("sync_due", subject="", actor="clock")
        first = page(0)
        assert first == page(0) and first["has_more"]
        assert first["through_seq"] == 51 and first["notices"][0]["seq"] == 1
        second = page(first["through_seq"])
        assert second["through_seq"] == 53 and not second["has_more"]
        assert [n["seq"] for n in second["notices"]] == [52]
        assert page(52) == {"through_seq": 53, "has_more": False, "notices": []}
    assert store.max_seq() == 54 and store.get_cursor("chief") == 1
    assert not (tmp_path / "commands.jsonl").exists()
    assert cli.main(["notices", "--after", "-1"]) == 2
    assert cli.main(["notices", "--limit", "501"]) == 2


def test_feedback_catch_up_survives_later_join(store):
    def add(kind, **payload):
        return store.append(kind, subject="pkt_aa", actor="harvest", payload=payload)

    proposal = add("packet_proposed", handle="aa", execution="handoff")
    add("run_blocked", question="")
    addressed = add("pr_feedback_finished", result="head")
    add("run_joined")
    add("pr_feedback_finished", reason="after join")
    page = chief_events.notice_page(config.load(), proposal.seq, 10)
    assert [row["seq"] for row in page["notices"]] == [addressed.seq]
    assert chief_events.notices(store, addressed.seq - 1, store.max_seq()) == []
