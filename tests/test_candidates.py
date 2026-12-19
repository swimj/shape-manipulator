"""The private context backlog is shared across conversations and separate from work."""

from contextlib import closing

import pytest

from shape_manipulator import agents, config, projector
from shape_manipulator.core import Caller, Core, HandleError
from shape_manipulator.store import Store

CHIEF = Caller.for_role("chief")
SHAPER = Caller.for_role("shaper")
RESEARCH = Caller.for_role("research")


def test_candidate_lifecycle_upgrade_history_and_replay(tmp_path):
    path = tmp_path / "store.db"
    with closing(Store(path)) as old:
        Core(old).intake_add(CHIEF, "Existing intake")
        old.conn.execute("DROP TABLE context_candidates")
        old.conn.execute(f"PRAGMA user_version = {projector.INDEX_VERSION - 1}")
    with closing(Store(path)) as store:
        core = Core(store)
        assert core.item_list(CHIEF)["items"][0]["text"] == "Existing intake"
        assert core.candidate_list(CHIEF) == []
        a = core.candidate_add(CHIEF, "direction", "Try fewer reviews", "Delays", "Sync", ["hin_a"])["id"]
        b = core.candidate_add(CHIEF, "direction", "Batch reviews", "Interruptions", "Chat", ["b", "c"])["id"]
        core.candidate_edit(CHIEF, b, reason="Cost", prompted_by="Report", refs=["d"])
        core.candidate_merge(CHIEF, a, b)
        core.candidate_edit(CHIEF, a, change="Batch reviews weekly")
        core.candidate_review(CHIEF, a, "kept", "Wait a month")
        core.sync_schedule(CHIEF, outcome="held")
    with closing(Store(path)) as store:
        core = Core(store)
        kept, = core.candidate_list(CHIEF)
        assert kept["id"] == a and kept["reviewed_at"] and kept["note"] == "Wait a month"
        assert kept["change"] == "Batch reviews weekly"
        assert kept["evidence"] == [
            {"reason": "Delays", "prompted_by": "Sync", "refs": ["hin_a"]},
            {"reason": "Interruptions", "prompted_by": "Chat", "refs": ["b", "c"]},
            {"reason": "Cost", "prompted_by": "Report", "refs": ["d"]},
        ]
        duplicate, = core.candidate_list(CHIEF, id=b)
        assert duplicate["merged_into"] == a and duplicate["history"][-1]["kind"] == "candidate_merged"
        core.candidate_review(CHIEF, a, "adopted", "Agreed weekly cadence")
        c = core.candidate_add(CHIEF, "project", "Expand", "Growth", "Planning")["id"]
        core.candidate_review(CHIEF, c, "dropped", "Outside our scope")
        assert core.candidate_list(CHIEF) == []
        assert core.status(CHIEF)["context_candidates"] == {"count": 0, "open": []}
        rows = core.candidate_list(CHIEF, include_closed=True)
        assert [r["state"] for r in rows] == ["adopted", "merged", "dropped"]
        assert rows[-1]["note"] == "Outside our scope"
        history = core.candidate_list(CHIEF, id=a)[0]["history"]
        assert history[0]["payload"]["change"] == "Try fewer reviews"
        assert [e["payload"]["note"] for e in history[-2:]] == ["Wait a month", "Agreed weekly cadence"]
        assert store.verify() == []
        store.rebuild_index()
        assert core.candidate_list(CHIEF, include_closed=True) == rows


def test_invalid_candidate_actions_are_atomic():
    core = Core(Store(":memory:"))
    for bad in ({"change": " "}, {"reason": ""}, {"prompted_by": None}, {"refs": [""]}, {"target": "wiki"}):
        with pytest.raises(HandleError):
            core.candidate_add(CHIEF, **({"target": "project", "change": "x", "reason": "y", "prompted_by": "z"} | bad))
    assert core.store.max_seq() == 0
    a = core.candidate_add(CHIEF, "project", "A", "why", "chat")["id"]
    b = core.candidate_add(CHIEF, "direction", "B", "why", "chat")["id"]
    for duplicate in (a, b, "missing"):
        with pytest.raises(HandleError):
            core.candidate_merge(CHIEF, a, duplicate)
    for outcome in ("adopted", "dropped", "unknown"):
        with pytest.raises(HandleError):
            core.candidate_review(CHIEF, a, outcome)
    with pytest.raises(HandleError):
        core.candidate_edit(CHIEF, a, reason="no trigger")
    assert core.store.max_seq() == 2
    core.candidate_edit(CHIEF, b, target="project")
    core.candidate_review(CHIEF, a, "dropped", "done")
    with pytest.raises(HandleError):
        core.candidate_edit(CHIEF, a, change="again")
    with pytest.raises(HandleError):
        core.candidate_review(CHIEF, a, "kept")
    with pytest.raises(HandleError):
        core.candidate_merge(CHIEF, b, a)
    assert core.store.max_seq() == 4


def test_candidates_never_wake_or_feed_the_shaper(tmp_path, monkeypatch):
    core = Core(Store(":memory:"), instance_dir=tmp_path)
    cfg = config.Config(instance_dir=tmp_path)
    monkeypatch.setattr(agents, "wake_shaper", lambda *a: pytest.fail("unexpected wake"))

    def call(name, **kwargs):
        return agents.call_and_wake(core, cfg, CHIEF, name, kwargs)

    a, b = [call("candidate_add", change="Private", target="project", reason="why", prompted_by="chat")["id"]
            for _ in range(2)]
    call("candidate_edit", id=b, change="New")
    call("candidate_merge", id=a, duplicate_id=b)
    call("candidate_review", id=a, outcome="kept")
    assert not agents.has_work(core.store, "shaper")
    assert not agents.should_shape(core.store, cfg.policy)
    assert core.event_query(RESEARCH)["events"] == []
    assert len(core.event_query(CHIEF)["events"]) == 5
    for caller in (SHAPER, RESEARCH):
        assert "context_candidates" not in core.status(caller)
    assert core.item_list(CHIEF)["items"] == []
    shape = core.shaper_context(SHAPER)
    assert shape["new_events"] == shape["open_items"] == []
    assert shape["policy"]["pending_proposals"] == 0 and shape["policy"]["may_propose"]
    assert "Private" not in str(shape)
