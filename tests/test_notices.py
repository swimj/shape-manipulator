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
        assert page(52) == {"through_seq": 53, "has_more": False, "notices": [],
                            "waiting_seqs": [], "actionable_seqs": [], "attention": [], "needs_you": []}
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


def test_first_sync_pages_only_current_requests(store, capsys):
    def add(kind, packet="pkt_aa", **payload):
        return store.append(kind, subject=packet, actor="test", payload=payload).seq

    proposed = add("packet_proposed", handle="aa")
    add("packet_revised")
    for _ in range(210):
        add("sync_due", "")
    add("packet_proposed", "pkt_bb", handle="bb")
    add("packet_go", "pkt_bb")
    add("packet_proposed", "pkt_cc", handle="cc", go_on_clear=True)
    flag = add("packet_flagged", "pkt_cc")
    add("packet_proposed", "pkt_dd", handle="dd", go_on_clear=True)

    def seed(after):
        assert cli.main(["notices", "--waiting", "--after", str(after), "--limit", "1", "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    first = seed(0)
    assert first["waiting_seqs"] == [proposed, flag]
    assert first["has_more"] and [n["seq"] for n in first["notices"]] == [proposed]
    second = seed(first["through_seq"])
    assert [n["seq"] for n in second["notices"]] == [flag]
    assert not second["has_more"] and second["through_seq"] == store.max_seq()

    # Decisions generate no new rows, but retire rows already on disk.
    add("packet_go")
    add("packet_no_go", "pkt_cc")
    page = chief_events.notice_page(config.load(), second["through_seq"], 10)
    assert page["notices"] == page["waiting_seqs"] == []
    reproposal = add("packet_reproposed_after_go")
    assert seed(0)["waiting_seqs"] == [reproposal]
    add("packet_discuss")
    assert seed(0)["waiting_seqs"] == []  # waiting on the shaper
    add("packet_revised")
    assert seed(0)["waiting_seqs"] == [reproposal]


def test_waiting_requests_match_exact_stop_plan_and_feedback_turn(store):
    def add(kind, **payload):
        return store.append(kind, subject="pkt_aa", actor="test", payload=payload).seq

    def waiting(*expected):
        page = chief_events.notice_page(config.load(), 0, 10, waiting_only=True)
        assert page["waiting_seqs"] == [n["seq"] for n in page["notices"]] == list(expected)
        assert all(n["class"] == "needs_reply" for n in page["notices"])

    add("packet_proposed", handle="aa", execution="handoff")
    stop = add("run_blocked", question="Same question")
    waiting(stop)
    add("packet_amended", blocked_seq=stop)
    waiting()
    add("run_resumed")
    waiting()
    again = add("run_blocked", question="Same question")
    waiting(again)
    add("run_resumed")
    waiting()
    add("pr_opened", pr_url="https://example.org/1")
    feedback = add("pr_feedback_finished", reason="Question")
    waiting(feedback)
    add("pr_feedback_requested", job={"kind": "feedback"})
    waiting()
    another = add("pr_feedback_finished", reason="Question")
    add("pr_merge_blocked")
    waiting(another)
    add("packet_merged")
    waiting()

    store.append("packet_proposed", subject="pkt_bb", actor="test", payload={"handle": "bb", "execution": "attached"})
    plan = store.append("run_blocked", subject="pkt_bb", actor="test", payload={"stop_reason": "plan_ready"})
    waiting(plan.seq)
    store.append("run_joined", subject="pkt_bb", actor="test")
    waiting()


def test_banner_metadata_is_current_and_inbox_only(store):
    def add(kind, packet="pkt_aa", **payload):
        return store.append(kind, subject=packet, actor="test", payload=payload).seq

    def page(after=0):
        return chief_events.notice_page(config.load(), after, 100)

    proposal = add("packet_proposed", handle="aa")
    add("packet_discuss")
    add("packet_revised")
    add("packet_revised")
    assert page()["notices"][1]["decision_seq"] == proposal
    assert "decision_seq" not in page()["notices"][2]
    add("packet_go")
    add("packet_proposed", "pkt_bb", handle="bb", builds_on="pkt_aa", execution="attached")
    add("packet_go", "pkt_bb")
    last = add("run_failed", reason="private")
    issue, = page(last)["attention"]
    assert issue["packet_id"] == "pkt_bb" and issue["kind"] == "parent"
    stop = add("run_blocked", "pkt_bb", stop_reason="parent_closed")
    issue, = page(stop)["attention"]
    assert issue["kind"] == "stop" and issue["key"] == str(stop)
    add("run_blocked", "pkt_bb", stop_reason="plan_ready")
    assert page(stop)["attention"] == [] and page(stop)["notices"][0]["execution"] == "attached"
    add("pr_opened", "pkt_bb")
    add("pr_restack_pending", "pkt_bb", attention=True, note="private")
    assert page()["attention"][0]["kind"] == "restack"
    merge = add("pr_merge_blocked", "pkt_bb")
    add("sync_scheduled", "", next_at="now")
    due = add("sync_due", "", next_at="now")
    assert page(due)["actionable_seqs"] == [last, merge, due]
    assert chief_events.notice_page(config.load(), 0, 1)["actionable_seqs"] == [last, merge, due]
    assert all(n["actionable"] for n in page()["notices"][-2:])
    add("packet_merged", "pkt_bb")
    add("sync_held", "", next_at="later")
    assert not any(n["actionable"] for n in page()["notices"][-3:-1])
    assert page()["actionable_seqs"] == [last]
    add("run_started")
    assert page()["actionable_seqs"] == []
    again = add("run_failed")
    assert page()["actionable_seqs"] == [again]
    assert "private" not in json.dumps(page())


def test_merges_history_is_read_only_and_replayable(store, tmp_path, capsys):
    def page(*args):
        assert cli.main(["merges", "--json", "--limit", "10", *args]) == 0
        return json.loads(capsys.readouterr().out)

    def merge(handle, **fields):
        packet = "pkt_" + handle
        store.append("packet_proposed", subject=packet, actor="shaper", payload={"handle": handle, "title": handle})
        return store.append("packet_merged", subject=packet, actor="harvest",
                            payload={"completion": {"summary": handle, **fields}, "pr_url": "https://example.org/1"})

    store.set_cursor("chief", 1)
    oldest = merge("aa")
    for handle in "bcdefghijk":
        merge(handle * 2, attention_reason="")
    latest = merge("mm", blurb="Read the whole paragraph.", attention_reason="Check the export.", changes=["private"])
    with store.transaction():
        merge("nn")
        first = page()
        assert first["through_seq"] == latest.seq and first["has_more"]
        assert len(first["entries"]) == 10
        assert first["entries"][0] == dict(seq=latest.seq, ts=latest.ts, kind="packet_merged", packet_id="pkt_mm",
                                            handle="mm", title="mm", summary="mm", blurb="Read the whole paragraph.",
                                            attention_reason="Check the export.", pr_url="https://example.org/1")
        assert first["entries"][1]["attention_reason"] == ""
    second = page("--before", str(first["entries"][-1]["seq"]))
    assert not second["has_more"] and [e["summary"] for e in second["entries"]] == ["bb", "aa"]
    assert "attention_reason" not in second["entries"][-1] and "blurb" not in second["entries"][-1]
    assert [e["summary"] for e in page("--after", str(latest.seq))["entries"]] == ["nn"]
    assert store.get_cursor("chief") == 1 and store.max_seq() == latest.seq + 2
    assert not (tmp_path / "commands.jsonl").exists()
    assert cli.main(["merges", "--before", "-1"]) == 2
    assert cli.main(["merges", "--limit", "501"]) == 2
    assert store.verify() == []
    store.rebuild_index()
    assert page("--before", str(oldest.seq + 1))["entries"] == second["entries"][-1:]


def test_inbox_snapshot_is_independent_of_arrivals_and_chief(store):
    def add(kind, subject, **payload):
        return store.append(kind, subject=subject, actor="test", payload=payload).seq

    def current():
        page = chief_events.notice_page(config.load(), store.max_seq(), 1, waiting_only=True)
        assert page["notices"] == []
        return {row["seq"]: row for row in page["needs_you"]}

    proposal = add("packet_proposed", "pkt_aa", handle="aa", execution="handoff")
    assert list(current()) == [proposal]
    add("packet_go", "pkt_aa")
    stop = add("run_blocked", "pkt_aa", question="Continue?")
    add("tension_opened", "ten_stop", packet_id="pkt_aa", blocked_seq=stop, title="Same question")
    question = add("tension_opened", "ten_new", title="Scope", body="What about mobile?")
    brief = add("handin_received", "hin_1", summary="**Untrusted**", source="Outside", body="private")
    add("handin_received", "hin_2")
    add("handin_received", "hin_3")
    rows = current()
    assert len(rows) == 5 and rows[stop]["kind"] == "run_blocked"
    assert rows[question]["detail"] == "What about mobile?"
    assert rows[brief]["title"] == "**Untrusted**" and rows[brief]["detail"] == "Outside"
    assert "private" not in json.dumps(rows)
    assert not chief_events.notices(store, stop, store.max_seq())
    add("tension_resolved", "ten_new")
    add("tension_resolved", "ten_stop")
    add("item_added", "itm_1", handin_id="hin_1")
    add("handin_referenced", "hin_2")
    add("handin_dismissed", "hin_3")
    assert not current()

    failed = add("run_failed", "pkt_aa")
    add("packet_proposed", "pkt_bb", handle="bb")
    merge = add("pr_merge_blocked", "pkt_bb")
    add("sync_scheduled", "", next_at="now")
    due = add("sync_due", "", next_at="now")
    service = add("service_deploy_failed", "service", reason="private")
    for _ in range(210):
        add("research_finished", "q-1", state="answered")
    seed = chief_events.notice_page(config.load(), 0, 1, waiting_only=True)
    assert seed["notices"] == [] and {n["seq"] for n in seed["needs_you"]} == {failed, merge, due, service}
    assert "private" not in json.dumps(seed)
    add("run_started", "pkt_aa")
    add("packet_merged", "pkt_bb")
    add("sync_held", "", next_at="later")
    add("service_deploy_succeeded", "service")
    assert not current()
