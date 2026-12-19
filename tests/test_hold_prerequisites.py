"""Work-based intake revisits, snapshots and wake cursors."""

from datetime import UTC, datetime, timedelta

import pytest

from shape_manipulator import agents, config, harvest
from shape_manipulator.core import Caller, Core, HandleError
from shape_manipulator.store import Store, utc_iso

CHIEF, SHAPER = Caller.for_role("chief"), Caller.for_role("shaper")
APP = Caller("chief", "human:app")
START = datetime(2031, 1, 1, tzinfo=UTC)


@pytest.fixture
def core(tmp_path):
    store = Store(tmp_path / "state.db")
    yield Core(store, clock=lambda: START)
    assert store.verify() == []
    store.close()


def add(core, name="Follow up"):
    return core.intake_add(CHIEF, name)["id"]


def propose(core, *items, partial=False, **kwargs):
    items = list(items) or [add(core, "Build it")]
    return core.packet_propose(SHAPER, "Build it", "S", "Goal", items, "Needed",
                               partial_item_ids=items if partial else None, **kwargs)


def merge(core, packet):
    core.store.append("packet_merged", actor="harvester", subject=packet["id"], ts=utc_iso(core.clock()))


def test_two_packets_wake_once_after_spacing_and_survive_replay(core):
    first, second, idea = propose(core), propose(core), add(core)
    store = core.store
    hold = core.item_hold(SHAPER, idea, "After both", prerequisites=[first["handle"].upper(), second["id"]])
    assert hold["revisit_at"] == utc_iso(START + timedelta(days=30))
    assert hold["revisit_kind"] == "safety_net" and not hold["due"]
    assert store.events(kinds=["item_held"])[0].payload["prerequisites"] == [
        {"kind": "packet", "id": p["id"]} for p in (first, second)]
    merge(core, first)
    assert not agents.should_shape(store, core.policy, now=START)
    before = core.shaper_context(SHAPER)
    assert before["held_not_due"] == 1 and before["open_items"] == []
    assert not any(e["subject"] == idea for e in before["new_events"])
    assert [p["state"] for p in core.item_get(CHIEF, idea)["prerequisites"]] == ["merged", "proposed"]
    store.rebuild_index()

    # The final merge comes from a different process while a pass is running.
    other = Store(store.path)
    try:
        recorded, _ = harvest._record_pr_outcome(other, {**second, "state": "proposed"}, "packet_merged",
                                                 "harvester", {"pr_url": "https://example.org/2"}, 1)
        assert recorded
    finally:
        other.close()
    core.run_complete(SHAPER, "shaper", before["through_seq"])
    store.append("run_recorded", actor="shaper:r", subject="", ts=utc_iso(START), payload={"role": "shaper"})
    assert not agents.should_shape(store, core.policy, now=START)
    later = START + timedelta(minutes=core.policy["shaper_min_spacing_minutes"])
    core.clock = lambda: later
    seq = store.max_seq()
    assert agents.should_shape(store, core.policy, now=later)
    preview, = core.status(CHIEF, peek=True)["holds_due_since_last_look"]
    assert store.max_seq() == seq
    assert preview["release"]["trigger"] == "prerequisites"
    assert [p["outcome"] for p in preview["release"]["prerequisites"]] == ["merged", "merged"]
    context = core.shaper_context(SHAPER)
    due, = context["open_items"]
    assert due["id"] == idea and due["due"] and due["state"] == "held"
    assert due["release"] == preview["release"] and context["held_not_due"] == 0
    assert any(e["kind"] == "item_revisit_due" for e in context["new_events"])
    assert agents.should_shape(store, core.policy, now=later)
    core.run_complete(SHAPER, "shaper", context["through_seq"])
    assert not agents.should_shape(store, core.policy, now=later + timedelta(days=31))
    store.rebuild_index()
    assert core.shaper_context(SHAPER)["open_items"][0]["release"] == preview["release"]
    assert core.status(CHIEF, peek=True)["holds_due_since_last_look"] == [preview]
    assert core.status(CHIEF)["holds_due_since_last_look"] == [preview]
    assert core.status(CHIEF)["holds_due_since_last_look"] == []
    event, = store.events(kinds=["item_revisit_due"])
    assert event.payload["hold_seq"] == hold["seq"] and event.payload["release"] == preview["release"]


@pytest.mark.parametrize("outcome", ["no-go", "abandoned", "dismissed", "dropped"])
def test_non_merge_endings_and_failure(core, outcome):
    idea, target = add(core), add(core)
    if outcome == "dropped":
        core.item_hold(CHIEF, idea, "After decision", prerequisites=[target])
        core.item_drop(CHIEF, target, "Unneeded")
    else:
        packet = propose(core, target)
        core.item_hold(CHIEF, idea, "After decision", prerequisites=[packet["handle"]])
        if outcome == "no-go":
            core.packet_decide(APP, packet["id"], "no-go")
        else:
            core.store.append("run_failed", actor="dispatcher", subject=packet["id"])
            assert not agents.should_shape(core.store, core.policy, now=START)
            assert not core.status(CHIEF)["holds_due_since_last_look"]
            if outcome == "abandoned":
                core.packet_abandon(SHAPER, packet["id"], "Wrong approach")
            else:
                core.packet_dismiss(APP, packet["id"], "Closed on purpose")
    notice, = core.status(CHIEF)["holds_due_since_last_look"]
    result, = notice["release"]["prerequisites"]
    assert outcome in result["outcome"] and "without merge" in result["outcome"]
    assert not result["open"]
    assert agents.should_shape(core.store, core.policy, now=START)


def test_split_and_reopened_intake_follow_only_current_attempts(core):
    idea, target = add(core), add(core)
    core.item_hold(SHAPER, idea, "After the whole feature", prerequisites=[target])
    first, second = [propose(core, target, partial=True) for _ in range(2)]
    merge(core, second)
    work, = core.item_get(CHIEF, idea)["prerequisites"]
    assert work["open"] and [p["state"] for p in work["packets"]] == ["proposed", "merged"]
    core.packet_decide(CHIEF, first["id"], "no-go")
    work, = core.item_list(CHIEF, "held", full=True)["items"][0]["prerequisites"]
    assert work["open"] and work["state"] == "open"
    assert work["packets"][0]["outcome"] == "no-go without merge"
    assert not core.status(CHIEF)["holds_due_since_last_look"]
    retry, extra = [propose(core, target, partial=True) for _ in range(2)]
    merge(core, retry)
    assert not core.item_get(SHAPER, idea)["due"]
    merge(core, extra)
    notice, = core.status(CHIEF)["holds_due_since_last_look"]
    work, = notice["release"]["prerequisites"]
    assert [p["id"] for p in work["packets"]] == [retry["id"], extra["id"]]
    assert work["outcome"] == "merged"


@pytest.mark.parametrize("split", [False, True])
def test_item_after_dismissal_depends_on_whether_it_returned_to_intake(core, split):
    idea, target = add(core), add(core)
    packet = propose(core, target, partial=split)
    core.item_hold(SHAPER, idea, "Wait", prerequisites=[target])
    core.store.append("run_failed", actor="dispatcher", subject=packet["id"])
    core.packet_dismiss(CHIEF, packet["id"], "Closed")
    view = core.item_get(CHIEF, idea)
    assert view["due"] is not split
    if not split:
        assert view["prerequisites"][0]["packets"][0]["outcome"] == "dismissed without merge"


def test_fold_chain_follows_successor_and_releases_immediately(core):
    idea, a, b, c = [add(core) for _ in range(4)]
    core.item_subsume(SHAPER, a, b, "Overlaps")
    core.item_subsume(SHAPER, b, c, "One delivery")
    core.item_drop(CHIEF, c, "No longer relevant")
    held = core.item_hold(SHAPER, idea, "After decision", prerequisites=[a])
    assert held["due"] and held["release"]["trigger"] == "prerequisites"
    work, = held["prerequisites"]
    assert work["id"] == a and work["outcome"] == "dropped without merge"
    assert [i["id"] for i in work["folded_into"]] == [b, c]
    assert len(core.store.events(kinds=["item_revisit_due"])) == 1


def test_unknown_duplicate_and_cyclic_waits_are_atomic_and_name_the_loop(core):
    a, b, c, old = [add(core) for _ in range(4)]
    core.item_subsume(SHAPER, old, b, "Newer")
    core.item_hold(CHIEF, a, "After B", prerequisites=[old])
    core.item_hold(SHAPER, b, "After C", prerequisites=[c])
    packet = propose(core)
    start = core.store.max_seq()
    for invalid in (["itm_missing"], ["XX-missing"], [packet["handle"], packet["id"]], [None], "abc"):
        with pytest.raises(HandleError, match="prerequisite"):
            core.item_hold(SHAPER, c, "Invalid", prerequisites=invalid)
    with pytest.raises(HandleError, match=f"{c} -> {c}"):
        core.item_hold(SHAPER, c, "Myself", prerequisites=[c])
    with pytest.raises(HandleError, match=f"{c} -> {a} -> {old} -> {b} -> {c}"):
        core.item_hold(CHIEF, c, "After A", prerequisites=[a])
    assert core.store.max_seq() == start
    # A new hold retires the old edge and date.
    core.item_hold(CHIEF, a, "Pause")
    assert core.item_get(CHIEF, a)["prerequisites"] == []
    assert core.item_hold(CHIEF, c, "After A", prerequisites=[a])["revisit_kind"] == "safety_net"


def test_cycle_through_current_packet_membership_and_parent(core):
    a, b, other = add(core), add(core), add(core)
    packet = propose(core, a, b, partial=True)
    child = propose(core, builds_on=packet["handle"])
    core.store.append("run_failed", actor="dispatcher", subject=packet["id"])
    # A failed split can return items to intake while the packet is recoverable.
    for ref in [packet["handle"], b, child["id"]]:
        with pytest.raises(HandleError) as error:
            core.item_hold(CHIEF, a, "After the packet", prerequisites=[ref])
        assert a in str(error.value) and packet["handle"] in str(error.value)
    core.item_hold(SHAPER, a, "After other work", prerequisites=[other])
    with pytest.raises(HandleError) as error:
        core.item_hold(SHAPER, other, "After B", prerequisites=[b])
    assert all(node in str(error.value) for node in (a, b, other, packet["id"]))
    propose(core, b)  # Retire that attempt for B.
    core.item_hold(SHAPER, other, "After B", prerequisites=[b])


def test_later_fold_can_form_a_loop_but_date_still_works(core):
    a, b = add(core), add(core)
    core.item_hold(SHAPER, a, "After B", prerequisites=[b])
    core.item_subsume(SHAPER, b, a, "Part of A")
    assert not core.item_get(CHIEF, a)["due"]
    core.clock = lambda: START + timedelta(days=30)
    due, = core.shaper_context(SHAPER)["open_items"]
    assert due["release"]["trigger"] == "safety_net"
    assert due["release"]["prerequisites"][0]["folded_into"][0]["id"] == a


def test_safety_net_captures_open_state_once_and_rehold_replaces_every_link(core):
    idea, p, q = add(core), propose(core), propose(core)
    core.policy["hold_safety_net_days"] = 4
    hold = core.item_hold(CHIEF, idea, "Original", prerequisites=[p["id"], q["id"]])
    assert hold["revisit_at"] == utc_iso(START + timedelta(days=4))
    core.policy["hold_safety_net_days"] = 8
    merge(core, q)
    core.store.append("run_failed", actor="dispatcher", subject=p["id"])
    assert not agents.should_shape(core.store, core.policy, now=START + timedelta(days=3))
    core.clock = lambda: START + timedelta(days=4)
    assert agents.should_shape(core.store, core.policy, now=core.clock())
    due, = core.shaper_context(SHAPER)["open_items"]
    assert due["release"]["trigger"] == "safety_net"
    current, done = due["release"]["prerequisites"]
    assert current["state"] == "failed" and current["open"]
    assert done["state"] == "merged" and not done["open"]
    core.store.append("run_joined", actor="human:attach", subject=p["id"])
    core.store.rebuild_index()
    view = core.item_get(CHIEF, idea)
    assert view["prerequisites"][0]["state"] == "running" and view["release"] == due["release"]
    next_work = add(core)
    replacement = core.item_hold(SHAPER, idea, "New reason", prerequisites=[next_work])
    assert replacement["revisit_at"] == utc_iso(core.clock() + timedelta(days=8))
    merge(core, p)
    assert not core.item_get(CHIEF, idea)["due"]
    core.item_drop(CHIEF, next_work, "Unneeded")
    first, second = core.status(CHIEF)["holds_due_since_last_look"]
    assert first["reason"] == "Original" and first["release"] == due["release"]
    assert second["reason"] == "New reason" and second["release"]["trigger"] == "prerequisites"
    assert len(core.store.events(kinds=["item_revisit_due"])) == 2


@pytest.mark.parametrize("date", [{"revisit_after_days": 2}, {"revisit_at": "2031-01-02T19:00:00-05:00"}])
def test_chief_date_wins_even_when_all_prerequisites_resolve(core, date):
    idea, p = add(core), propose(core)
    hold = core.item_hold(CHIEF, idea, "Justin's deadline", prerequisites=[p["id"]], **date)
    assert hold["revisit_kind"] == "explicit" and hold["revisit_at"] == utc_iso(START + timedelta(days=2))
    merge(core, p)
    assert not agents.should_shape(core.store, core.policy, now=START + timedelta(days=1))
    assert core.shaper_context(SHAPER)["held_not_due"] == 1
    assert not core.status(CHIEF)["holds_due_since_last_look"]
    core.clock = lambda: START + timedelta(days=2)
    assert core.item_get(CHIEF, idea)["due"]
    notice, = core.status(CHIEF)["holds_due_since_last_look"]
    assert notice["release"]["trigger"] == "explicit"
    assert notice["release"]["prerequisites"][0]["outcome"] == "merged"


def test_invalid_dates_cannot_overwrite_an_existing_hold(core):
    idea, p = add(core), propose(core)
    core.item_hold(SHAPER, idea, "Wait", prerequisites=[p["id"]])
    future = "2032-01-01T00:00:00Z"
    for role, kwargs in [(SHAPER, {"revisit_at": future}), (CHIEF, {"revisit_at": "2032-01-01"}),
                         (CHIEF, {"revisit_at": utc_iso(START)}),
                         (CHIEF, {"revisit_at": future, "revisit_after_days": 2})]:
        with pytest.raises(HandleError, match="revisit_at"):
            core.item_hold(role, idea, "Wrong", **kwargs)
    assert core.item_get(CHIEF, idea)["prerequisites"][0]["id"] == p["id"]


def test_late_recovery_does_not_repark_or_overwrite_release(core):
    idea, target = add(core), add(core)
    old = propose(core, target, partial=True)
    core.store.append("run_failed", actor="dispatcher", subject=old["id"])
    replacement = propose(core, target)
    core.item_hold(SHAPER, idea, "Wait", prerequisites=[target])
    merge(core, replacement)
    # The late PR arrives before either role has a chance to read.
    core.store.append("pr_opened", actor="human:link", subject=old["id"])
    core.store.rebuild_index()
    later, = core.shaper_context(SHAPER)["open_items"]
    assert later["due"] and later["prerequisites"][0]["open"]
    assert later["release"]["prerequisites"][0]["outcome"] == "merged"
    core.item_drop(CHIEF, idea, "No need")
    assert core.store.query("SELECT * FROM hold_prerequisites") == []
    notice, = core.status(CHIEF)["holds_due_since_last_look"]
    assert notice["release"] == later["release"]


@pytest.mark.parametrize("day, trigger", [(29, "prerequisites"), (31, "safety_net")])
def test_first_condition_wins_between_checks(core, day, trigger):
    idea, work = add(core), propose(core)
    core.item_hold(SHAPER, idea, "Wait", prerequisites=[work["id"]])
    core.clock = lambda: START + timedelta(days=day)
    merge(core, work)
    core.clock = lambda: START + timedelta(days=32)
    due, = core.shaper_context(SHAPER)["open_items"]
    assert due["release"]["trigger"] == trigger
    assert due["release"]["prerequisites"][0]["state"] == ("merged" if day == 29 else "proposed")
    assert due["prerequisites"][0]["state"] == "merged"
    assert len(core.store.events(kinds=["item_revisit_due"])) == 1


def test_legacy_hold_and_old_due_event_replay_without_another_signal(core):
    idea = add(core)
    payload = {"reason": "Original", "revisit_at": utc_iso(START)}
    held = core.store.append("item_held", actor=SHAPER.actor, subject=idea, payload=payload)
    core.store.append("item_revisit_due", actor="system:clock", subject=idea, payload={**payload, "hold_seq": held.seq})
    core.store.rebuild_index()
    notice, = core.status(CHIEF)["holds_due_since_last_look"]
    assert notice == {"id": idea, "text": "Follow up", **payload}
    context = core.shaper_context(SHAPER)
    due, = context["open_items"]
    assert due["due"] and due["revisit_kind"] == "interval" and not due["prerequisites"]
    core.run_complete(SHAPER, "shaper", context["through_seq"])
    assert not agents.should_shape(core.store, core.policy, now=START)


@pytest.mark.parametrize("invalid", [0, -1, True, 1.2, "30"])
def test_safety_net_policy_requires_positive_whole_days(tmp_path, invalid):
    path = tmp_path / "config.toml"
    config.init(path)
    with config.edit_config(path) as doc:
        doc["policy"]["hold_safety_net_days"] = invalid
    with pytest.raises(ValueError, match="hold_safety_net_days"):
        config.load(path)
