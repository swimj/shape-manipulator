"""Milestone 1: the event log and projector.

The key property: any event sequence, applied incrementally as it is appended,
produces exactly the index that a full replay of the log produces.
"""

from __future__ import annotations

import sqlite3

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from shape_manipulator import projector
from shape_manipulator.ids import new_id, ulid
from shape_manipulator.store import KIND_TO_LEDGER, LEDGER_KINDS, Store

# Small id pools so random events collide with each other's subjects.
CANDIDATES = [f"cand_{i}" for i in range(3)]
ITEMS = [f"itm_{i}" for i in range(6)]
PACKETS = [f"pkt_{i}" for i in range(4)]
TENSIONS = [f"ten_{i}" for i in range(3)]
PAGES = ["index.md", "decisions.md", "architecture/core.md"]

text = st.text(max_size=20)
# Payload values sometimes have the wrong type: the projector must tolerate them.
junk = st.one_of(st.none(), st.integers(), st.booleans(), text, st.lists(st.integers(), max_size=3))
seqs = st.lists(st.integers(min_value=1, max_value=60), max_size=4)


def payload_for(kind: str) -> st.SearchStrategy[dict]:
    p = {
        "candidate_added": st.fixed_dictionaries({"target": text, "change": text, "evidence": junk}),
        "candidate_edited": st.fixed_dictionaries({"target": text, "change": text, "evidence": junk}),
        "candidate_reviewed": st.fixed_dictionaries({"outcome": text, "note": text}),
        "candidate_merged": st.fixed_dictionaries({"duplicate_id": st.sampled_from(CANDIDATES)}),
        "item_added": st.fixed_dictionaries({"text": text, "refs": st.lists(text, max_size=2)},
                                            optional={"labels": st.lists(text, max_size=2)}),
        "item_labels_changed": st.fixed_dictionaries({"added": st.lists(text, max_size=2), "removed": st.lists(text, max_size=2)}),
        "packet_proposed": st.fixed_dictionaries(
            {
                "title": text,
                "size": st.sampled_from(["S", "M", "L"]),
                "body_md": text,
                "item_ids": st.lists(st.sampled_from(ITEMS), max_size=3, unique=True),
                "rationale": text,
                "execution": st.sampled_from(["handoff", "attached", "bogus"]),
                "urgent": st.booleans(),
                "go_on_clear": st.booleans(),
            },
            optional={"supersedes": st.sampled_from(PACKETS),
                      "partial_item_ids": st.lists(st.sampled_from(ITEMS), max_size=3)},
        ),
        "packet_revised": st.fixed_dictionaries({"body_md": text, "rationale": text},
                                                optional={"added_item_ids": st.lists(st.sampled_from(ITEMS), max_size=3),
                                                          "partial_item_ids": st.lists(st.sampled_from(ITEMS), max_size=3)}),
        "tension_opened": st.fixed_dictionaries(
            {"title": text, "body": text, "item_ids": st.lists(st.sampled_from(ITEMS), max_size=2),
             "packet_id": st.sampled_from(PACKETS), "blocked_seq": st.integers(1, 60), "suggested_reply": text}
        ),
        "tension_resolved": st.fixed_dictionaries({"resolution": text}),
        "item_held": st.fixed_dictionaries({"reason": text}, optional={
            "revisit_at": st.just("2026-12-10T00:00:00.000000Z"),
            "revisit_kind": st.sampled_from(["interval", "explicit", "safety_net"]),
            "prerequisites": st.lists(st.one_of(
                st.fixed_dictionaries({"kind": st.just("packet"), "id": st.sampled_from(PACKETS)}),
                st.fixed_dictionaries({"kind": st.just("item"), "id": st.sampled_from(ITEMS)})), max_size=3),
        }),
        "hold_review_requested": st.fixed_dictionaries({"hold_seqs": seqs, "explicit_seqs": seqs}),
        "item_revisit_due": st.fixed_dictionaries({"hold_seq": st.integers(1, 60)}),
        "item_subsumed": st.fixed_dictionaries({"by": st.sampled_from(ITEMS), "rationale": text}),
        "item_dropped": st.fixed_dictionaries({"reason": text}),
        "item_completed": st.fixed_dictionaries({"reason": text, "merge_seq": st.integers(1, 60)}),
        "packet_go": st.fixed_dictionaries({"note": st.one_of(st.none(), text)}),
        "packet_reprioritized": st.one_of(st.fixed_dictionaries({"urgent": st.booleans()}),
                                          st.fixed_dictionaries({"before": st.sampled_from(PACKETS)},
                                                                optional={"action": st.just("before")}),
                                          st.fixed_dictionaries({"action": st.sampled_from(["urgent", "not-urgent", "run-next"])})),
        "packet_no_go": st.fixed_dictionaries({"note": st.one_of(st.none(), text)}),
        "packet_discuss": st.fixed_dictionaries({"note": st.one_of(st.none(), text)}),
        "packet_dismissed": st.fixed_dictionaries({"note": text}),
        "run_started": st.fixed_dictionaries({"run_id": text, "branch": text},
                                             optional={"worktree": text, "thread_id": text, "guidance_seqs": seqs}),
        "guidance_added": st.fixed_dictionaries({"message": text}),
        "guidance_edited": st.fixed_dictionaries({"seq": st.integers(1, 60), "message": text}),
        "guidance_withdrawn": st.fixed_dictionaries({"seq": st.integers(1, 60)}),
        "kickoff_guidance_status": st.fixed_dictionaries({"run_id": text, "status": text, "reason": text}),
        "run_blocked": st.fixed_dictionaries({"question": text, "thread_id": text, "turn_id": text}),
        "run_resumed": st.fixed_dictionaries({"run_id": text}),
        "run_steering_opened": st.fixed_dictionaries({"run_id": text, "turn_id": text}),
        "run_steering_closed": st.fixed_dictionaries({"run_id": text}),
        "run_steer_requested": st.fixed_dictionaries({"run_id": text, "thread_id": text, "turn_id": text, "message": text}),
        "run_steer_sending": st.fixed_dictionaries({"steer_seq": st.integers(1, 60)}),
        "run_steer_result": st.fixed_dictionaries({"steer_seq": st.integers(1, 60), "reason": text,
                                                  "status": st.sampled_from(["delivered", "undeliverable", "unconfirmed"])}),
        "packet_amended": st.fixed_dictionaries({"blocked_seq": st.integers(1, 60), "tension_id": text,
                                                 "run_id": text, "answer": text, "reply": text}),
        "pr_opened": st.fixed_dictionaries({"pr_url": text, "branch": st.one_of(st.none(), text)}),
        "pr_landing_approved": st.fixed_dictionaries({
            "base": st.just("main"),
            "prs": st.lists(st.fixed_dictionaries({"id": st.sampled_from(PACKETS), "pr_url": text,
                                                    "head": text, "branch": text}), max_size=3),
        }),
        "pr_landing_progress": st.fixed_dictionaries({
            "approval_seq": st.integers(1, 60), "reason": text,
            "stage": st.sampled_from(["waiting", "landing", "submitted", "confirmed", "resolving", "fixing", "needs_you"]),
        }),
        "pr_landing_cancelled": st.fixed_dictionaries({"approval_seq": st.integers(1, 60)}),
        "pr_checks_changed": st.fixed_dictionaries({"head": text, "failed": st.lists(text, max_size=2),
                                                    "pending": st.booleans(), "passed": st.booleans()}),
        "pr_check_fix_requested": st.fixed_dictionaries({"job": st.fixed_dictionaries({"kind": st.just("check_fix")})}),
        "pr_check_fix_sending": st.fixed_dictionaries({"job": st.fixed_dictionaries({"lease": text})}),
        "pr_check_fix_finished": st.fixed_dictionaries({"head": text, "outcome": text, "reply": text, "reason": text}),
        "run_failed": st.fixed_dictionaries({"reason": text}),
        "packet_abandoned": st.fixed_dictionaries({"reason": text}),
        "packet_merged": st.fixed_dictionaries(
            {
                "pr_url": text,
                "completion": st.one_of(st.dictionaries(text, text, max_size=2), junk),
                "wiki_delta": st.lists(
                    st.fixed_dictionaries({"page": st.sampled_from(PAGES), "change": text}), max_size=2
                ),
            }
        ),
        "context_written": st.fixed_dictionaries({"content": text, "description": text}),
        "page_written": st.fixed_dictionaries({"content": text, "source_seqs": seqs}),
        "deltas_ingested": st.fixed_dictionaries({"seqs": st.one_of(seqs, junk)}),
        "premature_delegation": st.fixed_dictionaries({"what_happened": text, "why_premature": text}),
        "lesson_edited": st.fixed_dictionaries({"lesson_id": st.integers(1, 60)},
                                               optional={"what_happened": text, "why_premature": text}),
        "lesson_integrated": st.fixed_dictionaries({"lesson_id": st.integers(1, 60), "note": text}),
        "lesson_dropped": st.fixed_dictionaries({"lesson_id": st.integers(1, 60), "note": text}),
        "gap_reported": st.fixed_dictionaries({"missing": text, "found_at": text}),
        "packet_cleared": st.fixed_dictionaries({"note": text}),
        "packet_flagged": st.fixed_dictionaries({"note": text}),
        "run_recorded": st.fixed_dictionaries({
            "run_id": st.sampled_from(["run_a", "run_b"]), "role": text,
            "cost_usd": st.one_of(st.floats(allow_nan=False, allow_infinity=False), junk),
            "input_tokens": st.one_of(st.integers(), junk), "exit_code": st.one_of(st.integers(), junk),
        }),
    }.get(kind, st.just({}))
    # Occasionally add or replace keys with junk.
    return st.one_of(p, p.flatmap(lambda d: st.dictionaries(st.sampled_from(sorted(d) or ["x"]), junk).map(lambda j: {**d, **j})))


def subject_for(kind: str) -> st.SearchStrategy[str]:
    if kind.startswith("candidate_"):
        return st.sampled_from(CANDIDATES)
    if kind.startswith("item_"):
        return st.sampled_from(ITEMS)
    if kind.startswith("tension"):
        return st.sampled_from(TENSIONS)
    if kind in ("page_written", "page_deleted", "gap_reported", "context_written", "context_deleted"):
        return st.sampled_from(PAGES)
    if kind in ("shape_requested", "compact_requested", "deltas_ingested", "rebuild_diffed"):
        return st.sampled_from(["", "alpha"])
    return st.sampled_from(PACKETS)


event_strategy = st.sampled_from(sorted(KIND_TO_LEDGER)).flatmap(
    lambda kind: st.tuples(st.just(kind), subject_for(kind), payload_for(kind))
)


def fill(store: Store, events: list[tuple]) -> set[int]:
    supplied = set()
    for kind, subject, payload in events:
        # The two stores in the replay tests receive the same events, including their timestamps.
        event = store.append(kind, actor="test", subject=subject, payload=payload, ts="2026-11-27T00:00:00.000000Z")
        supplied.add(event.seq)
    return supplied


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(event_strategy, max_size=60))
def test_incremental_projection_equals_full_replay(events):
    store = Store(":memory:")
    supplied = fill(store, events)
    assert store.verify() == []

    # A work outcome can record a revisit in the same transaction. Replay
    # must apply that exact log once, without generating another release.
    logged = store.events()
    assert all(e.kind == "item_revisit_due" for e in logged if e.seq not in supplied)
    before = projector.snapshot(store.conn)
    assert store.rebuild_index() == len(logged)
    assert store.events() == logged
    assert projector.snapshot(store.conn) == before


@settings(max_examples=100, deadline=None)
@given(st.lists(event_strategy, max_size=40), st.lists(event_strategy, max_size=40))
def test_rebuild_midway_then_continue(first, second):
    """Rebuilding partway through must not change what later events produce."""
    a, b = Store(":memory:"), Store(":memory:")
    fill(a, first)
    fill(b, first)
    b.rebuild_index()
    fill(a, second)
    fill(b, second)
    assert projector.snapshot(a.conn) == projector.snapshot(b.conn)
    assert b.verify() == []


def test_incomplete_landing_events_do_not_authorize_part_of_a_stack():
    store = Store(":memory:")
    parent = {"id": "parent", "pr_url": "https://gh/o/p/pull/1", "branch": "topic", "head": "a" * 40}
    fill(store, [
        ("packet_proposed", "parent", {}),
        ("packet_proposed", "child", {"builds_on": "parent"}),
        ("pr_landing_approved", "child", {}),
        ("pr_landing_approved", "child", {"base": "main", "prs": [parent, {"id": "child"}]}),
        ("pr_landing_approved", "missing", {"base": "main", "prs": [parent, {**parent, "id": "missing"}]}),
        ("pr_landing_progress", "parent", {}),
        ("pr_landing_cancelled", "child", {}),
    ])
    assert not store.query("SELECT id FROM packets WHERE landing IS NOT NULL")
    assert store.verify() == []


def test_every_kind_has_a_projector_handler():
    for kinds in LEDGER_KINDS.values():
        for kind in kinds:
            assert kind in projector._HANDLERS, kind


def test_events_are_append_only(tmp_path):
    store = Store(tmp_path / "state.db")
    store.append("item_added", actor="t", subject="itm_1", payload={"text": "x"})
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("UPDATE events SET kind = 'x'")
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("DELETE FROM events")


def test_page_deleted_removes_only_its_subject_on_replay():
    store = Store(":memory:")
    fill(store, [("page_written", "index.md", {"content": "Topics"}),
                 ("page_written", "log.md", {"content": "Obsolete"}),
                 ("page_deleted", "log.md", {}), ("page_deleted", "log.md", {})])
    assert dict(store.query("SELECT path, content FROM wiki_pages")) == {"index.md": "Topics"}
    assert store.verify() == []
    store.rebuild_index()
    assert dict(store.query("SELECT path, content FROM wiki_pages")) == {"index.md": "Topics"}


def test_wal_mode_on_file_db(tmp_path):
    store = Store(tmp_path / "state.db")
    assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_unknown_kind_rejected():
    store = Store(":memory:")
    with pytest.raises(ValueError):
        store.append("item_deleted", actor="t", subject="itm_1")
    assert store.max_seq() == 0


def test_failed_transaction_rolls_back_event_and_index():
    store = Store(":memory:")
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.append("item_added", actor="t", subject="itm_1", payload={"text": "x"})
            raise RuntimeError("boom")
    assert store.max_seq() == 0
    assert store.query("SELECT * FROM items") == []


def test_projection_basics():
    store = Store(":memory:")
    store.append("item_added", actor="t", subject="itm_a", payload={"text": "a"})
    store.append("item_added", actor="t", subject="itm_b", payload={"text": "b"})
    store.append(
        "packet_proposed",
        actor="t",
        subject="pkt_1",
        payload={"title": "T", "size": "S", "body_md": "B", "item_ids": ["itm_a", "itm_b"], "rationale": "r"},
    )
    rows = {r["id"]: r for r in store.query("SELECT * FROM items")}
    assert rows["itm_a"]["state"] == "in_packet" and rows["itm_a"]["packet_id"] == "pkt_1"

    store.append("packet_no_go", actor="t", subject="pkt_1", payload={"note": "later"})
    rows = {r["id"]: r for r in store.query("SELECT * FROM items")}
    assert rows["itm_a"]["state"] == "open" and rows["itm_a"]["packet_id"] is None
    assert store.query_one("SELECT state FROM packets WHERE id='pkt_1'")[0] == "rejected"

    merged = store.append(
        "packet_merged", actor="t", subject="pkt_1", payload={"wiki_delta": [{"page": "x"}]}
    )
    assert store.query_one("SELECT seq FROM pending_deltas")[0] == merged.seq
    store.append("deltas_ingested", actor="t", subject="", payload={"seqs": [merged.seq]})
    assert store.query("SELECT * FROM pending_deltas") == []


def test_replay_preserves_approval_event_sequences():
    store = Store(":memory:")
    fill(store, [
        ("packet_proposed", "pkt_regular", {}),
        ("packet_proposed", "pkt_fast", {"urgent": True, "go_on_clear": True}),
        ("packet_proposed", "pkt_flagged", {"urgent": True, "go_on_clear": True}),
    ])
    cleared = store.append("packet_cleared", actor="shaper", subject="pkt_fast")
    go = store.append("packet_go", actor="chief", subject="pkt_regular")
    fill(store, [
        ("packet_queued", "pkt_fast", {}),
        ("packet_queued", "pkt_regular", {}),
        ("packet_flagged", "pkt_flagged", {}),
        ("packet_revised", "pkt_flagged", {}),
        ("packet_cleared", "pkt_flagged", {}),
    ])
    store.rebuild_index()
    assert dict(store.query("SELECT id, approved_seq FROM packets")) == {
        "pkt_regular": go.seq, "pkt_fast": cleared.seq, "pkt_flagged": None,
    }


def test_replay_preserves_running_thread_and_resumed_turn_start():
    store = Store(":memory:")
    store.append("packet_proposed", actor="shaper", subject="p")
    started = store.append("run_started", actor="dispatcher", subject="p",
                           payload={"run_id": "r1", "worktree": "/wt", "thread_id": "t"})
    fields = "SELECT run_id, run_started_at, worktree, thread_id FROM packets"
    store.rebuild_index()
    assert tuple(store.query_one(fields)) == ("r1", started.ts, "/wt", "t")
    store.append("run_blocked", actor="dispatcher", subject="p")
    resumed = store.append("run_resumed", actor="dispatcher", subject="p", payload={"run_id": "r2"})
    assert store.verify() == []
    store.rebuild_index()
    assert tuple(store.query_one(fields)) == ("r2", resumed.ts, "/wt", "t")


@pytest.mark.parametrize("stop", ["run_blocked", "run_failed"])
def test_replay_abandonment_then_reproposal(stop):
    store = Store(":memory:")
    fill(store, [
        ("item_added", "itm_a", {"text": "a"}),
        ("packet_proposed", "pkt_old", {"item_ids": ["itm_a"]}),
        ("packet_go", "pkt_old", {}),
        ("run_started", "pkt_old", {"branch": "original", "worktree": "/wt"}),
        (stop, "pkt_old", {}),
        ("packet_abandoned", "pkt_old", {"reason": "Changed acceptance"}),
    ])
    store.rebuild_index()
    item = store.query_one("SELECT state, packet_id FROM items WHERE id = 'itm_a'")
    assert tuple(item) == ("open", None)
    store.append("packet_proposed", actor="shaper", subject="pkt_new",
                 payload={"item_ids": ["itm_a"], "supersedes": "pkt_old"})
    assert store.verify() == []
    store.rebuild_index()
    assert tuple(store.query_one("SELECT state, failure, branch, worktree FROM packets WHERE id = 'pkt_old'")) == (
        "abandoned", "Changed acceptance", "original", "/wt",
    )
    assert tuple(store.query_one("SELECT state, supersedes FROM packets WHERE id = 'pkt_new'")) == ("proposed", "pkt_old")
    assert tuple(store.query_one("SELECT state, packet_id FROM items WHERE id = 'itm_a'")) == ("in_packet", "pkt_new")


def test_cursors():
    store = Store(":memory:")
    assert store.get_cursor("shaper") == 0
    store.set_cursor("shaper", 7)
    store.set_cursor("shaper", 9)
    assert store.get_cursor("shaper") == 9
    assert store.get_cursor("compactor") == 0


def test_ids():
    a = new_id("itm")
    assert a.startswith("itm_") and len(a) == 30
    assert ulid(1) < ulid(2)  # time-ordered
    with pytest.raises(ValueError):
        new_id("xyz")


def test_out_of_range_seq_does_not_break_projection():
    """Found by hypothesis: a seq past SQLite's INTEGER range used to crash the projector."""
    store = Store(":memory:")
    store.append("deltas_ingested", actor="t", subject="", payload={"seqs": [2**63, -1, True]})
    assert store.verify() == []



def test_competing_chains_follow_parent_rank_across_replay(tmp_path):
    from shape_manipulator.config import Config
    from shape_manipulator.dispatch import next_packet
    from shape_manipulator.overview import snapshot

    cfg = Config(db_path=tmp_path / "queue.db")
    store = Store(cfg.db_path)

    def record(kind, pid, **payload):
        store.append(kind, actor="test", subject=pid, payload=payload)

    for pid, parent in (("left", None), ("right", None), ("other", None),
                        ("left_child", "left"), ("right_child", "right")):
        record("packet_proposed", pid, builds_on=parent)
        record("packet_go", pid)
    record("packet_reprioritized", "right", before="left")
    record("pr_opened", "right", branch="review")
    record("packet_merged", "left")
    assert next_packet(store)["id"] == "right_child"
    record("packet_reprioritized", "other", before="right_child")
    record("packet_merged", "right")
    store.rebuild_index()
    assert next_packet(store)["id"] == "other"
    assert [p["id"] for p in snapshot(cfg)["packets"] if p["state"] == "approved"] == [
        "other", "right_child", "left_child"]
    record("packet_queued", "left_child")
    assert next_packet(store)["id"] == "left_child"
    assert store.verify() == []


def test_upgrade_keeps_legacy_run_next_order_but_only_fast_lane_can_bypass(tmp_path):
    from shape_manipulator.config import Config
    from shape_manipulator.core import Caller, Core
    from shape_manipulator.dispatch import next_packet
    from shape_manipulator.overview import snapshot

    cfg = Config(db_path=tmp_path / "queue.db")
    store = Store(cfg.db_path)
    for pid in ("busy", "ordinary", "app", "chief", "moved", "cleared", "fast", "cancelled"):
        fast = pid in ("fast", "cancelled")
        store.append("packet_proposed", actor="chief" if fast else "shaper", subject=pid,
                     payload={"urgent": fast, "go_on_clear": fast})
        store.append("packet_cleared" if fast else "packet_go", actor="test", subject=pid)
    store.append("run_started", actor="dispatcher", subject="busy")
    for pid in ("chief", "app", "cleared"):
        store.append("packet_reprioritized", actor=f"human:{pid}", subject=pid, payload={"urgent": True})
    for pid in ("cleared", "cancelled"):
        store.append("packet_reprioritized", actor="human:app", subject=pid, payload={"urgent": False})
    store.append("packet_reprioritized", actor="human:chief", subject="moved", payload={"before": "chief"})
    high = store.max_seq()
    store.conn.execute("ALTER TABLE packets DROP COLUMN queue_front")
    store.conn.execute("PRAGMA user_version=54")
    store.close()
    assert len(snapshot(cfg)["packets"]) == 8  # read-only client before the first writer

    store = Store(cfg.db_path)
    assert store.max_seq() == high and store.verify() == []
    assert next_packet(store)["id"] == "fast"
    store.append("run_started", actor="dispatcher", subject="fast")
    assert next_packet(store) is None
    approvals = [p for p in snapshot(cfg)["packets"] if p["state"] == "approved"]
    assert [p["id"] for p in approvals] == ["app", "moved", "chief", "ordinary", "cleared", "cancelled"]
    assert all(not p["urgent"] for p in approvals)
    core, chief = Core(store), Caller.for_role("chief")
    core.packet_prioritize(chief, "ordinary", run_next=True)
    core.packet_prioritize(chief, "chief", urgent=True)
    store.rebuild_index()
    assert next_packet(store)["id"] == "chief"
    core.packet_prioritize(chief, "chief", urgent=False)
    assert next_packet(store) is None
    store.append("run_blocked", actor="dispatcher", subject="busy")
    assert next_packet(store)["id"] == "ordinary" and store.verify() == []


def test_old_index_version_rebuilds_on_open(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    store.append("item_added", actor="t", subject="itm_1", payload={"text": "x"})
    original = store.append("packet_proposed", actor="t", subject="pkt_old", payload={"item_ids": ["itm_1"]})
    store.append("packet_discuss", actor="t", subject="pkt_old")
    revision = store.append("packet_revised", actor="t", subject="pkt_old", payload={"body_md": "legacy edit"})
    intervention = store.append("premature_delegation", actor="human:chief", subject="pkt_old",
                                payload={"what_happened": "redid packaging", "why_premature": "signing was unsettled"})
    store.conn.execute("PRAGMA user_version = 0")
    store.conn.execute("DROP TABLE item_packets")
    store.conn.execute("DROP TABLE items")
    store.conn.execute("DROP TABLE interventions")
    store.close()
    reopened = Store(path)
    assert tuple(reopened.query_one("SELECT text, labels FROM items WHERE id = 'itm_1'")) == ("x", "[]")
    assert tuple(reopened.query_one("SELECT item_id, packet_id, created_seq, partial FROM item_packets")) == (
        "itm_1", "pkt_old", original.seq, 0)
    assert tuple(reopened.query_one("SELECT body_md, item_ids, revised_seq FROM packets")) == (
        "legacy edit", '["itm_1"]', revision.seq,
    )
    assert tuple(reopened.query_one("SELECT seq, packet_id, what_happened, why_premature, state FROM interventions")) == (
        intervention.seq, "pkt_old", "redid packaging", "signing was unsettled", "active",
    )
    assert reopened.verify() == []


def test_existing_steers_remain_readable_across_guidance_upgrade(tmp_path):
    from shape_manipulator.config import Config
    from shape_manipulator.overview import snapshot

    cfg = Config(db_path=tmp_path / "old.db")
    store = Store(cfg.db_path)
    store.append("packet_proposed", actor="shaper", subject="p")
    store.append("run_started", actor="dispatcher", subject="p", payload={"run_id": "r", "thread_id": "t"})
    store.append("run_steering_opened", actor="dispatcher", subject="p", payload={"run_id": "r", "turn_id": "turn"})
    request = store.append("run_steer_requested", actor="human:chief", subject="p",
                           payload={"run_id": "r", "thread_id": "t", "turn_id": "turn", "message": "Legacy"})
    store.append("run_steer_result", actor="human:chief", subject="p", payload={"steer_seq": request.seq, "status": "delivered"})
    store.append("run_steering_closed", actor="dispatcher", subject="p", payload={"run_id": "r"})
    store.conn.execute("DROP TABLE kickoff_guidance")
    store.conn.execute("ALTER TABLE packets DROP COLUMN awaiting_turn")
    store.conn.execute("PRAGMA user_version=40")
    store.close()

    before = snapshot(cfg)
    assert "guidance" not in before["packets"][0]
    rebuilt = Store(cfg.db_path)
    after = snapshot(cfg)
    assert before["recent_steers"] == after["recent_steers"]
    assert after["packets"][0]["guidance"] == [{"seq": request.seq, "actor": "human:chief", "message": "Legacy",
                                                "delivery": "steer", "status": "steered", "reason": None}]
    assert rebuilt.verify() == []
    rebuilt.close()


def test_research_agent_before_and_after_version_37_replay(tmp_path):
    from shape_manipulator.config import Config
    from shape_manipulator.overview import snapshot

    cfg = Config(db_path=tmp_path / "old.db")
    store = Store(cfg.db_path)
    store.append("research_asked", actor="human:chief", subject="q-1", payload={"question": "Legacy?"})
    store.append("run_recorded", actor="research:one", subject="q-1", payload={"role": "research", "run_id": "one"})
    store.conn.execute("ALTER TABLE research_questions DROP COLUMN agent")
    store.conn.execute("ALTER TABLE runs DROP COLUMN agent")
    store.conn.execute("PRAGMA user_version=37")
    store.close()

    assert snapshot(cfg)["runs"][0]["role"] == "research"
    rebuilt = Store(cfg.db_path)
    assert rebuilt.query_one("SELECT agent FROM research_questions")[0] == "claude"
    assert snapshot(cfg)["runs"][0]["agent"] == "claude"
    assert rebuilt.verify() == []
    rebuilt.close()


def test_route_snapshot_before_and_after_version_33_replay(tmp_path):
    from shape_manipulator.config import Config
    from shape_manipulator.overview import snapshot

    cfg = Config(db_path=tmp_path / "old.db")
    light = {"model": "sol", "reasoning_effort": "high"}
    store = Store(cfg.db_path)
    store.append("packet_proposed", actor="shaper", subject="match", payload={"implementer": light})
    store.append("packet_proposed", actor="shaper", subject="unmatched", payload={"implementer": {"model": "other"}})
    store.append("packet_proposed", actor="shaper", subject="chief")
    store.append("packet_go", actor="human:chief", subject="chief", payload={"implementer": light})
    store.conn.execute("ALTER TABLE packets DROP COLUMN route")
    store.conn.execute("PRAGMA user_version=33")
    store.close()

    before = snapshot(cfg)["packets"]
    assert {p["id"]: (p["model"], p["reasoning_effort"]) for p in before} == {
        "match": ("sol", "high"), "unmatched": ("other", "medium"), "chief": ("sol", "high")}
    assert all("route" not in p and p["guide_warning"] for p in before)
    rebuilt = Store(cfg.db_path)
    assert snapshot(cfg)["packets"] == before
    assert rebuilt.verify() == []
    rebuilt.close()


def test_dependency_readers_before_and_after_old_index_replay(tmp_path):
    from shape_manipulator.config import Config
    from shape_manipulator.overview import heartbeat, snapshot

    cfg = Config(db_path=tmp_path / "old.db")
    store = Store(cfg.db_path)
    store.append("packet_proposed", actor="shaper", subject="pkt_legacy")
    store.append("packet_revised", actor="shaper", subject="pkt_legacy", payload={"body_md": "legacy brief"})
    store.conn.execute("DROP INDEX packets_parent")
    for column in ("builds_on", "base_branch", "base_commit", "pr_state", "queue_seq", "implementer"):
        store.conn.execute(f"ALTER TABLE packets DROP COLUMN {column}")
    store.conn.execute("PRAGMA user_version=19")
    store.close()
    before = heartbeat(cfg)
    packet, = snapshot(cfg)["packets"]
    assert "builds_on" not in packet and packet["body_md"] == "legacy brief"
    rebuilt = Store(cfg.db_path)
    assert rebuilt.query_one("SELECT implementer FROM packets")[0] == "{}"
    packet, = snapshot(cfg)["packets"]
    assert packet["builds_on"] is None and packet["waiting_on"] is None
    assert heartbeat(cfg) == before and rebuilt.verify() == []
    rebuilt.close()
