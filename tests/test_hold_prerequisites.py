"""Work-based intake revisits, snapshots and wake cursors."""

from datetime import UTC, datetime, timedelta

import pytest

from shape_manipulator import agents, config, harvest
from shape_manipulator.core import Caller, Core, HandleError
from shape_manipulator.store import Store, dumps, utc_iso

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


def test_sequential_parts_wake_once_each_and_only_completion_releases_item_wait(core):
    idea, target, packet_wait = add(core), add(core, "Export and import"), add(core)
    store = core.store
    core.item_hold(SHAPER, idea, "After both directions", prerequisites=[target])
    core.request_shape(CHIEF)
    initial = core.shaper_context(SHAPER)
    first = propose(core, target, partial=True)
    core.item_hold(SHAPER, packet_wait, "After export", prerequisites=[first["id"]])
    core.run_complete(SHAPER, "shaper", initial["through_seq"])
    merge(core, first)
    assert not core.item_get(CHIEF, idea)["due"]
    assert core.item_get(CHIEF, packet_wait)["due"]
    core.item_drop(CHIEF, packet_wait, "Checked export")
    store.append("run_recorded", actor="shaper:r", subject="", ts=utc_iso(START), payload={"role": "shaper"})
    assert not agents.should_shape(store, core.policy, now=START)
    core.clock = lambda: START + timedelta(minutes=core.policy["shaper_min_spacing_minutes"])
    assert agents.should_shape(store, core.policy, now=core.clock())
    context = core.shaper_context(SHAPER)
    returned, = context["open_items"]
    assert returned["id"] == target and returned["eligible"] and context["held_not_due"] == 1
    assert returned["packet_links"][0]["state"] == "merged"
    assert not context["packets"] and not context["linked_items"]
    core.run_complete(SHAPER, "shaper", context["through_seq"])
    assert not agents.should_shape(store, core.policy, now=START + timedelta(days=1))

    second = propose(core, target, partial=True)
    linked, = core.shaper_context(SHAPER)["linked_items"]
    assert [(p["state"], p["retired_seq"]) for p in linked["packet_links"]] == [
        ("merged", second["seq"]), ("proposed", None)]
    merge(core, second)
    assert agents.should_shape(store, core.policy, now=core.clock())
    assert not core.item_get(CHIEF, idea)["due"]
    core.item_complete(SHAPER, target, "Both directions shipped")
    store.rebuild_index()
    due, = core.shaper_context(SHAPER)["open_items"]
    assert due["id"] == idea and due["release"]["trigger"] == "prerequisites"
    work, = due["release"]["prerequisites"]
    assert not work["open"] and work["outcome"] == "merged"
    assert [p["id"] for p in work["packets"]] == [first["id"], second["id"]]


@pytest.mark.parametrize("end", ["safety_net", "drop"])
def test_late_direct_merge_wakes_an_already_open_split_without_releasing_wait(core, end):
    target, waiting = add(core), add(core)
    hold = core.item_hold(SHAPER, waiting, "Wait for all parts", prerequisites=[target])
    packet = propose(core, target, partial=True)
    core.store.append("run_failed", actor="dispatcher", subject=packet["id"])
    core.run_complete(SHAPER, "shaper", core.shaper_context(SHAPER)["through_seq"])
    merge(core, packet)  # PR already merged when harvest first sees it.
    assert agents.should_shape(core.store, core.policy, now=START)
    assert not core.item_get(CHIEF, waiting)["due"]
    if end == "drop":
        core.item_drop(CHIEF, target, "No more work planned")
        release = core.item_get(CHIEF, waiting)["release"]
        assert release["prerequisites"][0]["outcome"] == "dropped without merge"
    else:
        core.clock = lambda: datetime.fromisoformat(hold["revisit_at"])
        core.item_complete(SHAPER, target, "Covered after all")
        release = core.item_get(CHIEF, waiting)["release"]
        assert release["trigger"] == "safety_net" and release["prerequisites"][0]["open"]
    assert len(core.store.events(kinds=["item_revisit_due"])) == 1


def test_split_and_reopened_intake_keep_delivered_parts(core):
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
    assert not core.item_get(SHAPER, idea)["due"]
    core.item_complete(CHIEF, target, "The retry and additional work cover the original request")
    notice, = core.status(CHIEF)["holds_due_since_last_look"]
    work, = notice["release"]["prerequisites"]
    assert [p["id"] for p in work["packets"]] == [second["id"], retry["id"], extra["id"]]
    assert work["outcome"] == "merged"


def test_upgrade_preserves_finished_split_and_released_wait_but_versions_in_flight_outcomes(tmp_path):
    core = Core(Store(tmp_path / "old.db"), clock=lambda: START)
    finished, waiting, pending = add(core), add(core), add(core)
    old = propose(core, finished, partial=True)
    live = propose(core, pending, partial=True)
    hold = core.item_hold(SHAPER, waiting, "After delivery", prerequisites=[finished])
    store = core.store
    # Import historical rows directly so the current event writer cannot version them.
    release = {"trigger": "prerequisites", "prerequisites": [
        {"kind": "item", "id": finished, "state": "in_packet", "open": False, "outcome": "merged"}]}
    with store.transaction() as db:
        db.execute("PRAGMA user_version = 46")
        merged = db.execute("INSERT INTO events(ts, ledger, kind, actor, subject, payload) "
                            "VALUES (?, 'completion', 'packet_merged', 'harvester', ?, '{}')",
                            (utc_iso(START), old["id"])).lastrowid
        db.execute("INSERT INTO events(ts, ledger, kind, actor, subject, payload) "
                   "VALUES (?, 'shaping', 'item_revisit_due', 'system:holds', ?, ?)",
                   (utc_iso(START), waiting, dumps({"hold_seq": hold["seq"], "release": release})))
    history = store.events()
    store.close()
    core.store = upgraded = Store(store.path)
    try:
        assert upgraded.events() == history
        assert core.item_get(CHIEF, finished)["split_completed_seq"] == merged
        assert core.item_get(CHIEF, waiting)["release"] == release
        upgraded.append("run_joined", actor="human:attach", subject=old["id"])
        assert core.item_hold(SHAPER, add(core), "After delivery", prerequisites=[finished])["due"]
        merge(core, live)
        upgraded.rebuild_index()
        assert core.item_get(CHIEF, finished)["state"] == "in_packet"
        assert core.item_get(CHIEF, pending)["state"] == "open"
        assert core.item_get(CHIEF, waiting)["release"] == release
        assert len(upgraded.events(kinds=["item_revisit_due"])) == 2
        assert upgraded.verify() == []
    finally:
        upgraded.close()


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


def test_completed_split_no_longer_waits_on_shared_failed_attempt(core):
    a, b = add(core), add(core)
    shared = propose(core, a, b, partial=True)
    delivered = propose(core, b, partial=True)
    core.store.append("run_failed", actor="dispatcher", subject=shared["id"])
    merge(core, delivered)
    with pytest.raises(HandleError, match="circular wait"):
        core.item_hold(CHIEF, a, "After B", prerequisites=[b])
    core.item_complete(SHAPER, b, "The merged work covers B")
    hold = core.item_hold(CHIEF, a, "After B", prerequisites=[b])
    assert hold["due"]
    work, = hold["release"]["prerequisites"]
    assert work["outcome"] == "merged" and [p["id"] for p in work["packets"]] == [delivered["id"]]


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


@pytest.mark.parametrize("recovery, ending", [("pr_opened", "packet_merged"), ("run_joined", "run_failed")])
def test_recovered_retired_part_before_and_after_completion(core, recovery, ending):
    target, waiting, later = add(core), add(core), add(core)
    old = propose(core, target, partial=True)
    store = core.store
    store.append("run_failed", actor="dispatcher", subject=old["id"])
    replacement = propose(core, target, partial=True)
    core.item_hold(SHAPER, waiting, "Wait", prerequisites=[target])
    merge(core, replacement)
    store.append(recovery, actor="human", subject=old["id"])
    assert core.item_get(CHIEF, target)["packet_id"] == old["id"]
    with pytest.raises(HandleError, match="live"):
        core.item_complete(CHIEF, target, "Too soon")
    store.append("run_failed", actor="harvester", subject=old["id"])
    assert not core.item_get(CHIEF, waiting)["due"]
    done = core.item_complete(CHIEF, target, "Replacement includes everything")
    frozen = core.item_get(CHIEF, waiting)["release"]
    assert frozen["prerequisites"][0]["outcome"] == "merged"
    store.append(recovery, actor="human", subject=old["id"])
    assert core.item_get(CHIEF, waiting)["release"] == frozen
    assert not core.item_hold(SHAPER, later, "Wait for recovery", prerequisites=[target])["due"]
    with pytest.raises(HandleError, match="already complete"):
        propose(core, target, partial=True)
    linked, = core.shaper_context(SHAPER)["linked_items"]
    assert linked["split_completed_seq"] == done["seq"]
    store.append(ending, actor="harvester", subject=old["id"])
    store.rebuild_index()
    final = core.item_get(CHIEF, target)
    assert final["state"] == "in_packet" and final["split_completed_seq"] == done["seq"]
    assert core.item_get(CHIEF, later)["release"]["prerequisites"][0]["outcome"] == "merged"
    assert core.item_get(CHIEF, waiting)["release"] == frozen
    assert len(store.events(kinds=["item_revisit_due"])) == 2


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
