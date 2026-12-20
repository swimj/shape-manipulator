"""Routine chief lookups on a populated instance."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from shape_manipulator import research_threads
from shape_manipulator.core import Caller, Core, HandleError, receive_handin
from shape_manipulator.store import Store

CHIEF = Caller.for_role("chief")
SHAPER = Caller.for_role("shaper")
RESEARCH = Caller.for_role("research")
LONG = "Details about the proposed change. " * 25
BRIEF = "## Goal\n" + LONG


def packet(core, title):
    item = core.intake_add(CHIEF, LONG)["id"]
    pid = f"pkt_{core.store.max_seq():026d}"  # Reproducible handle lengths for the size check.
    core.store.append("packet_proposed", actor=SHAPER.actor, subject=pid,
                      payload={"title": title, "body_md": BRIEF, "item_ids": [item]})
    return pid


def populated():
    now = datetime(2026, 12, 19, tzinfo=UTC)
    core = Core(Store(":memory:"), clock=lambda: now)
    store = core.store
    merged = []
    for n in range(250):
        pid = packet(core, f"Finish work on feature number {n}")
        store.append("packet_merged", actor="harvester", subject=pid,
                     payload={"pr_url": f"https://example.org/pr/{n}", "completion": {"summary": LONG}})
        merged.append(pid)
    core.status(CHIEF)
    expected = {}
    for group, kind, fields in [
        ("awaiting_decision", None, {}),
        ("in_discussion", "packet_flagged", {"note": LONG}),
        ("blocked", "run_blocked", {"question": LONG}),
        ("ready_for_you", "run_blocked", {"question": LONG, "stop_reason": "plan_ready"}),
        ("failed", "run_failed", {"reason": LONG}),
        ("merge_blocked", "pr_merge_blocked", {"reason": LONG, "pr_url": "https://example.org/pr/251"}),
    ]:
        pid = packet(core, group)
        expected[group] = pid
        if kind:
            store.append(kind, actor="dispatcher", subject=pid, payload=fields)
    items = []
    for n in range(24):
        item = core.intake_add(CHIEF, f"Idea {n}. " + LONG, labels=["design"], refs=["source"])["id"]
        items.append(item)
        if n % 2:
            core.item_hold(SHAPER, item, "Waiting for launch. " * 6, 1 if n == 1 else 10)
    expected["open_tensions"] = core.tension_open(SHAPER, "What now?", LONG, [items[0]])["id"]
    expected["handin_inbox"] = receive_handin(store, "Outside idea", "local", LONG.encode(), [], [])
    lesson = core.intervention_log(CHIEF, expected["failed"], LONG, LONG)["id"]
    proposal = core.lesson_propose(Caller.for_role("reviewer"), lesson, "drop", LONG, LONG)
    core.sync_schedule(CHIEF, at=(now + timedelta(hours=1)).isoformat())
    now += timedelta(days=1)
    return core, expected, items, merged, proposal["proposal_id"]


def test_routine_sizes_and_attention():
    core, expected, items, _, proposal = populated()
    status = core.status(CHIEF)
    sizes = {key: len(json.dumps(value)) for key, value in [
        ("status", status), ("item_list", core.item_list(CHIEF)), ("packet_list", core.packet_list(CHIEF))]}
    print(sizes)
    for group, identifier in expected.items():
        assert [entry["id"] for entry in status[group]] == [identifier]
    assert status["sync"]["due"]
    assert status["lesson_proposals"][0]["proposal_id"] == proposal
    assert status["holds_due_since_last_look"][0]["id"] == items[1]
    assert max(sizes.values()) < 10_000
    assert status["items"]["held"] == 12
    assert status["held_items"] == [{"id": items[1], "labels": ["design"], "due": True}]
    assert core.status(CHIEF)["held_items"] == status["held_items"]
    assert len(core.status(CHIEF, peek=True, full=True)["held_items"]) == 12
    assert core.tension_get(CHIEF, expected["open_tensions"])["body"] == LONG
    for group, field in [("blocked", "question"), ("ready_for_you", "plan"), ("failed", "failure"),
                         ("in_discussion", "review_note"), ("merge_blocked", "failure")]:
        entry, = status[group]
        assert entry["truncated"] == [field] and entry[field].endswith("…")
        assert core.packet_get(CHIEF, entry["handle"])["question" if field == "plan" else field] == LONG


def test_attention_is_never_paged_or_dropped_to_fit():
    core = Core(Store(":memory:"))
    ids = [packet(core, LONG) for _ in range(60)]
    status = core.status(CHIEF)
    assert len(json.dumps(status)) > 10_000
    assert [row["id"] for row in status["awaiting_decision"]] == ids
    assert all(row["truncated"] == ["title"] for row in status["awaiting_decision"])


def test_list_pages():
    core, expected, items, merged, _ = populated()
    packets = core.packet_list(CHIEF)
    assert packets["finished_counts"] == {"merged": len(merged), "abandoned": 0, "dismissed": 0, "rejected": 0}
    assert packets["total"] == 6 and packets["next_after"] is None
    for method, key, filters, ids in [
        (core.item_list, "items", {}, items),
        (core.item_list, "items", {"state": "held", "label": "DESIGN", "full": True}, items[1::2]),
        (core.packet_list, "packets", {}, list(expected.values())[:6]),
        (core.packet_list, "packets", {"state": "merged"}, merged),
    ]:
        after, seen = 0, []
        while True:
            page = method(CHIEF, after=after, limit=5, **filters)
            assert page["total"] == len(ids)
            assert len(page[key]) <= 5
            seen.extend(row["id"] for row in page[key])
            if page["next_after"] is None:
                break
            assert after < page["next_after"]
            after = page["next_after"]
        assert seen == ids
        for invalid in ({"limit": 0}, {"limit": 51}, {"after": -1}, {"after": 2**63}):
            with pytest.raises(HandleError):
                method(CHIEF, **invalid)


def test_detail_and_shaping_inputs():
    core = Core(Store(":memory:"))
    item = core.intake_add(CHIEF, LONG, refs=["a"], labels=["attached"])["id"]
    assert core.shaper_context(SHAPER)["open_items"][0]["text"] == LONG
    assert core.item_list(SHAPER)["items"][0]["refs"] == ["a"]
    for caller in (CHIEF, RESEARCH):
        entry, = core.item_list(caller)["items"]
        assert entry == {"id": item, "text": LONG[:119] + "…", "state": "open",
                         "labels": ["attached"], "truncated": ["text"]}
        assert core.item_get(caller, item)["text"] == core.item_list(caller, full=True)["items"][0]["text"] == LONG

    pid = core.packet_propose(SHAPER, title="Review", size="M", body_md=BRIEF, rationale="why",
                              execution="attached", item_ids=[item])["id"]
    detail = core.packet_get(CHIEF, pid, full=True)
    assert detail["items"][0]["text"] == LONG and detail["items"][0]["packet_links"][0]["packet_id"] == pid
    assert detail == core.packet_get(SHAPER, pid) == research_threads.references(core, CHIEF, [pid])[0]["record"]
    for caller in (CHIEF, RESEARCH):
        packet_view = core.packet_get(caller, detail["handle"])
        assert packet_view["body_md"] == BRIEF
        assert packet_view["items"] == [{**entry, "state": "in_packet"}]


def test_current_packet_size_and_queries():
    core = Core(Store(":memory:"))
    pid = packet(core, "Export reports")
    worktree = f"/Users/justin/.shape-manipulator/demo/worktrees/{pid}/reporting"
    url = "https://github.com/example/reporting/pull/123"
    for kind, state, fields in [
        ("run_started", "running", {"worktree": worktree, "model": "gpt-6.3-astra", "merge_policy": "review"}),
        ("run_blocked", "blocked", {"question": LONG}),
        ("run_failed", "failed", {"reason": LONG}),
        ("pr_opened", "pr_open", {"pr_url": url, "pr_state": "OPEN"}),
    ]:
        core.store.append(kind, actor="dispatcher", subject=pid, payload=fields)
        detail = core.packet_get(CHIEF, pid)
        assert core.packet_get(CHIEF, pid, view="full") == detail
        queries = []
        core.store.conn.set_trace_callback(queries.append)
        try:
            current = core.packet_get(CHIEF, detail["handle"], view="current")
        finally:
            core.store.conn.set_trace_callback(None)
        sql = " ".join(queries).lower()
        assert "from packets" in sql
        for omitted in ("kickoff_guidance", "run_steers", "pr_feedback", "from events", "from items", "body_md"):
            assert omitted not in sql
        assert len(json.dumps(current, indent=2)) <= 2048
        assert current["state"] == state and current["worktree"] == worktree
        assert current["id"] == pid and current["route"] == "default" and current["execution"] == "handoff"
        assert "packet_get" in current["more"]
        assert not {"body_md", "items", "rationale", "guidance", "steers", "amendments", "pr_feedback"} & current.keys()
        if state in ("blocked", "failed"):
            field = "question" if state == "blocked" else "failure"
            assert current["truncated"] == [field] and current[field].endswith("…")
            assert detail[field] == LONG
        if state == "pr_open":
            assert current["pr_url"] == url and current["pr_state"] == "OPEN"
            assert "question" not in current and "failure" not in current

    core.store.append("run_failed", actor="harvester", subject=pid,
                      payload={"reason": f"all PRs closed without merging: {url}"})
    assert core.packet_get(CHIEF, pid, view="current")["pr_state"] == "CLOSED"


@pytest.mark.parametrize("outcome", [
    {"summary": "Exported reports."},
    {"summary": "Exported reports.", "changes": [LONG * 3], "decisions": ["CSV"],
     "follow_ups": ["Add PDF"], "attention_reason": "PDF is missing."},
])
def test_current_packet_keeps_recorded_outcome_after_compaction(outcome):
    core = Core(Store(":memory:"))
    pid = packet(core, "Export")
    core.store.append("pr_opened", actor="dispatcher", subject=pid, payload={"pr_state": "OPEN"})
    merge = core.store.append("packet_merged", actor="harvester", subject=pid,
                              payload={"pr_url": "url", "completion": {**outcome, "prs": ["url"]}})
    core.store.append("deltas_ingested", actor="compactor", subject="", payload={"seqs": [merge.seq]})
    core.store.append("pr_feedback_finished", actor="dispatcher", subject=pid,
                      payload={"merged": True, "outcome": "answered", "reply": LONG})
    current = core.packet_get(CHIEF, pid, view="current")
    assert current["completion"] == outcome
    assert current["pr_url"] == "url" and current["pr_state"] == "MERGED"
    assert "pr_feedback" not in current and "feedback_reply" not in current
    assert core.packet_get(CHIEF, pid)["pr_feedback"][0]["reply"] == LONG


def test_shortened_notices_are_recoverable_after_another_decision():
    now = datetime(2026, 12, 19, tzinfo=UTC)
    core = Core(Store(":memory:"), clock=lambda: now)
    pid = packet(core, "Export")
    note = LONG * 5
    app = Caller("chief", "human:app")
    core.packet_decide(app, pid, "defer", note)
    core.packet_decide(CHIEF, pid, "go", "Changed")
    core.store.append("pr_feedback_finished", actor="dispatcher", subject=pid,
                      payload={"outcome": "answered", "reply": note})
    core.store.append("packet_merged", actor="harvester", subject=pid,
                      payload={"completion": {"summary": note}})
    item = core.intake_add(CHIEF, LONG)["id"]
    core.item_hold(SHAPER, item, note, 1)
    now += timedelta(days=1)
    peek = core.status(CHIEF, peek=True)
    assert core.status(CHIEF, notice_seq=peek["holds_due_since_last_look"][0]["notice_seq"])["reason"] == note
    assert not core.store.events(kinds=["item_revisit_due"])
    core.status(RESEARCH)
    digest = core.status(CHIEF)
    core.item_hold(SHAPER, item, "Different reason", 3)
    core.store.rebuild_index()
    seen = core.status(CHIEF)
    core.packet_decide(app, packet(core, "Next"), "go")
    for key, field in [("holds_due_since_last_look", "reason"), ("app_actions_since_last_look", "note"),
                       ("completions_since_last_look", "summary"), ("pr_feedback_since_last_look", "reply")]:
        assert seen[key] == []
        entry, = digest[key]
        assert field in entry["truncated"] and entry[field] == peek[key][0][field]
        if field == "reply":
            exchange, = core.packet_get(CHIEF, entry["handle"])["pr_feedback"]
            assert exchange["finished_seq"] == entry["finished_seq"] and exchange["reply"] == note
        else:
            assert core.status(CHIEF, notice_seq=entry["notice_seq"])[field] == note
            if field != "summary":
                with pytest.raises(HandleError):
                    core.status(RESEARCH, notice_seq=entry["notice_seq"])
    assert len(core.status(CHIEF)["app_actions_since_last_look"]) == 1


def test_conversation_checkpoints_are_independent_of_role_cursors():
    now = datetime(2026, 12, 19, tzinfo=UTC)
    store = Store(":memory:")
    core = Core(store, clock=lambda: now)
    hosted = Caller("chief", CHIEF.actor, hosted=True)
    pid = packet(core, "Export")
    waiting = packet(core, "Import")
    item = core.intake_add(CHIEF, "Later")["id"]
    core.item_hold(CHIEF, item, "Wait", 1)
    start = core.status(CHIEF)["through_seq"]
    other = core.status(hosted)["through_seq"]
    cursors = dict(store.query("SELECT * FROM cursors"))

    core.packet_decide(Caller("chief", "human:app"), pid, "go")
    store.append("pr_feedback_finished", actor="dispatcher", subject=pid,
                 payload={"outcome": "answered", "reply": "Ready"})
    store.append("packet_merged", actor="harvester", subject=pid, payload={"pr_url": "url"})
    store.append("research_asked", actor=CHIEF.actor, subject="q-1", payload={"question": "Why?"})
    store.append("research_started", actor="sm:research", subject="q-1", payload={"run_id": "run-1"})
    store.append("research_finished", actor="sm:research", subject="q-1", payload={"state": "answered"})
    handin = receive_handin(store, "Findings", "local", b"Outside", [], [])
    now += timedelta(days=1)

    with pytest.raises(HandleError, match="past the newest"):
        core.status(CHIEF, since_seq=store.max_seq() + 1)
    for invalid in (-1, True, "1"):
        with pytest.raises(HandleError):
            core.status(CHIEF, since_seq=invalid)
    with pytest.raises(HandleError, match="notice_seq"):
        core.status(CHIEF, since_seq=0, notice_seq=1)
    core.status(CHIEF, since_seq=start, peek=True)
    assert not store.events(kinds=["item_revisit_due"])
    first = core.status(CHIEF, since_seq=start)
    assert dict(store.query("SELECT * FROM cursors")) == cursors
    plain = core.status(CHIEF)
    second = core.status(hosted, since_seq=other)
    assert len(store.events(kinds=["item_revisit_due"])) == 1
    for caller, digest in [(CHIEF, first), (hosted, second)]:
        again = core.status(caller, since_seq=digest["through_seq"])
        assert again["through_seq"] == digest["through_seq"]
        for key in ("holds_due_since_last_look", "app_actions_since_last_look",
                    "completions_since_last_look", "pr_feedback_since_last_look"):
            assert len(digest[key]) == 1 and digest[key] == plain[key] and not again[key]
        assert digest["research"]["answered"] == plain["research"]["answered"]
        assert digest["research"]["answered"][0]["id"] == "q-1" and not again["research"]["answered"]
        assert digest["handin_inbox"][0]["new_since_last_look"]
        assert again["handin_inbox"][0]["id"] == handin and not again["handin_inbox"][0]["new_since_last_look"]
        assert again["awaiting_decision"][0]["id"] == waiting and again["held_items"][0]["id"] == item


def test_merge_during_digest_is_covered_by_next_check(monkeypatch):
    core = Core(Store(":memory:"))
    pid = packet(core, "Export")
    start = core.status(CHIEF)["through_seq"]
    stats = core._run_stats

    def merge_while_reading():
        core.store.append("packet_merged", actor="harvester", subject=pid, payload={"pr_url": "url"})
        return stats()

    with monkeypatch.context() as patch:
        patch.setattr(core, "_run_stats", merge_while_reading)
        first = core.status(CHIEF, since_seq=start)
    second = core.status(CHIEF, since_seq=first["through_seq"])
    entry, = first["completions_since_last_look"] + second["completions_since_last_look"]
    assert entry["packet_id"] == pid


def test_concurrent_checkpoints_record_only_one_due_event(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Barrier

    now = datetime(2026, 12, 19, tzinfo=UTC)
    db = tmp_path / "state.db"
    with closing(Store(db)) as terminal, closing(Store(db)) as hosted:
        core = Core(terminal, clock=lambda: now)
        item = core.intake_add(CHIEF, "Check after launch")["id"]
        core.item_hold(CHIEF, item, "Wait", 1)
        point = terminal.max_seq()
        now += timedelta(days=1)
        ready = Barrier(2)

        def check(store):
            ready.wait(timeout=5)
            return Core(store, clock=lambda: now).status(CHIEF, since_seq=point)

        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(check, (terminal, hosted))
        release, = terminal.events(kinds=["item_revisit_due"])
        assert release.seq == first["through_seq"] == second["through_seq"]
        assert first["holds_due_since_last_look"] == second["holds_due_since_last_look"]
        assert first["holds_due_since_last_look"][0]["id"] == item
        assert not terminal.query("SELECT * FROM cursors")
