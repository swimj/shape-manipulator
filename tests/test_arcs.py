"""Stage placement stays independent of shaping, delivery, and dated revisits."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from shape_manipulator import agents, chief_catchup, chief_digest, cli, client_phone, config, overview, projector
from shape_manipulator.core import Caller, Core, HandleError, receive_handin
from shape_manipulator.store import Store, utc_iso
from test_chief_catchup import prompt, receipt, submit
from test_mcp_server import TOKENS, call, free_port, payload, serving

CHIEF = Caller.for_role("chief")
HOSTED = Caller("chief", "human:chief", hosted=True)
SHAPER = Caller.for_role("shaper")
PLAN = {
    "goal": "Let a family share photos",
    "in_scope": "Albums and links",
    "out_of_scope": "Editing",
    "stages": [{"id": "pick", "name": "Choose photos"}, {"id": "send", "name": "Sharing"},
               {"id": "print", "name": "Print on paper"}],
    "current": "pick",
}


def seed_arc(store):
    """Exercise existing clients with a current plan and one future idea."""
    core = Core(store)
    core.arc_write(CHIEF, "create", plan=PLAN)
    core.intake_add(CHIEF, "Expire shared links", place="send")


@pytest.fixture
def core(tmp_path):
    with closing(Store(tmp_path / "state.db")) as store:
        core = Core(store)
        core.arc_write(CHIEF, "create", plan=PLAN)
        yield core
        assert store.verify() == []
        before = core.arc_get(CHIEF)
        store.rebuild_index()
        assert core.arc_get(CHIEF) == before


def change(core, action, **kwargs):
    return core.arc_write(CHIEF, action, core.arc_get(CHIEF)["seq"], **kwargs)


def add(core, place, text="Keep quality"):
    return core.intake_add(CHIEF, text, place=place)["id"]


def propose(core, idea, **options):
    return core.packet_propose(SHAPER, "Share", "S", "Do this", [idea], "Small", **options)


def test_saved_never_matures_or_wakes_and_keeps_original_words(core):
    store = core.store
    source = add(core, "send", "  Share the original\nwith my family. ")
    other = add(core, "after", "Maybe animation")
    core.item_append(HOSTED, source, "Send as a link")
    core.item_append(CHIEF, source, "Expire the link")
    core.item_label(CHIEF, source, add=["Family"])
    later = datetime.now(UTC) + timedelta(days=365)
    core.clock = lambda: later
    assert not agents.should_shape(store, core.policy, now=later)
    assert not agents.has_work(store, "shaper", now=later)
    assert core.item_list(CHIEF)["items"] == []
    assert core.item_list(CHIEF, place="later", label="family")["items"][0]["id"] == source
    assert core.item_list(CHIEF, state="saved", place="after")["items"][0]["id"] == other
    assert core.item_list(CHIEF, state="open")["total"] == 0
    assert core.status(CHIEF)["held_items"] == []
    assert core.status(CHIEF)["items"] == {"open": 0, "held": 0, "in_packet": 0, "saved": 2}
    for explicit in (False, True):
        if explicit:
            core.request_shape(CHIEF)
            assert agents.should_shape(store, core.policy, now=later)
        page = core.shaper_context(SHAPER)
        assert not page["open_items"] and not page["open_tensions"] and not page["held_not_due"]
        assert not any(e["subject"] in (source, other) for e in page["new_events"])
        assert [i["id"] for i in page["arc"]["saved"]] == [source, other]
        assert "Expire the link" not in str(page)
        core.run_complete(SHAPER, "shaper", page["through_seq"])
        assert not agents.should_shape(store, core.policy, now=later)
        assert not agents.has_work(store, "shaper", now=later)
    item = core.item_get(SHAPER, source)
    assert item["text"] == "  Share the original\nwith my family. "
    assert item["additions"] == ["Send as a link", "Expire the link"]
    assert item["state"] == "saved" and item["place"] == "send" and item["revisit_at"] is None
    assert not store.events(kinds=["item_held", "item_revisit_due"])
    with pytest.raises(HandleError, match="early_reason"):
        propose(core, source)
    with pytest.raises(HandleError):
        core.item_hold(SHAPER, source, "Wait")
    with pytest.raises(HandleError):
        core.tension_open(SHAPER, "How?", "Question", [source])
    work = add(core, "current")
    with pytest.raises(HandleError):
        core.item_subsume(SHAPER, work, source, "Same thing")
    packet = propose(core, work)
    with pytest.raises(HandleError):
        core.packet_revise(SHAPER, packet["id"], "Extra", "Small", item_ids=[source])
    with pytest.raises(HandleError, match="unfinished"):
        propose(core, source, early_reason="Cheap", builds_on=packet["handle"])


def test_advance_is_atomic_fresh_and_eligible_even_after_a_requested_pass(core):
    a, b, c, d = [add(core, place) for place in ("send", "send", "print", "after")]
    seq = core.arc_get(CHIEF)["seq"]
    core.item_append(HOSTED, a, "No downsampling")
    with pytest.raises(HandleError, match="changed"):
        core.arc_write(CHIEF, "advance", seq)
    preview = core.arc_get(CHIEF)
    e = add(core, "send", "New since preview")
    with pytest.raises(HandleError, match="changed"):
        core.arc_write(HOSTED, "advance", preview["seq"])
    core.request_shape(CHIEF)
    before = core.shaper_context(SHAPER)
    core.run_complete(SHAPER, "shaper", before["through_seq"])
    assert not agents.should_shape(core.store, core.policy)
    change(core, "advance", moves={b: "print", e: "after"})
    assert agents.should_shape(core.store, core.policy, attempted_through=before["through_seq"])
    page = core.shaper_context(SHAPER)
    only, = page["open_items"]
    assert only["id"] == a and only["eligible"] and only["additions"] == ["No downsampling"]
    assert page["arc"]["current"] == "send"
    assert [i["id"] for i in core.item_list(CHIEF, place="print")["items"]] == [b, c]
    assert [i["id"] for i in core.item_list(CHIEF, place="after")["items"]] == [d, e]
    core.run_complete(SHAPER, "shaper", page["through_seq"])
    assert not agents.should_shape(core.store, core.policy, now=datetime.now(UTC) + timedelta(days=3))
    propose(core, a)
    change(core, "advance")
    assert core.status(CHIEF)["arc"]["last_stage"]
    with pytest.raises(HandleError, match="last stage"):
        change(core, "advance")
    assert {i["id"] for i in core.shaper_context(SHAPER)["open_items"]} == {b, c}


def test_quiet_writes_and_release_during_a_pass(core, tmp_path, monkeypatch):
    cfg = config.Config(instance_dir=tmp_path, db_path=Path(core.store.path))
    cfg.policy["shape_on_request"] = True
    ticks = []
    monkeypatch.setattr(agents, "trigger_tick", lambda path, role: ticks.append(role))

    def call(name, **args):
        return agents.call_and_wake(core, cfg, CHIEF, name, args)

    idea = call("intake_add", text="Share the album", place="send")["id"]
    call("item_append", id=idea, text="With the whole family")
    before = call("arc_get", brief=True)
    assert "saved" not in before and before["arc"]["current"] == "pick"
    seq = call("arc_progress", seq=before["seq"], progress="Albums work", unknowns="Offline?")["seq"]
    assert ticks == []
    pass_start = core.shaper_context(SHAPER)["through_seq"]
    call("arc_write", action="advance", seq=seq)
    assert ticks == ["shaper"]
    core.run_complete(SHAPER, "shaper", pass_start)
    assert agents.should_shape(core.store, cfg.policy, attempted_through=pass_start)
    assert core.shaper_context(SHAPER)["open_items"][0]["id"] == idea


def test_edit_skipping_a_stage_needs_directions_for_its_ideas(core):
    skipped, arriving = add(core, "send"), add(core, "print")
    plan = {**PLAN, "current": "print"}
    with pytest.raises(HandleError, match=skipped):
        change(core, "edit", plan=plan)
    assert core.item_get(CHIEF, arriving)["state"] == "saved"
    change(core, "edit", plan=plan, moves={skipped: "after"})
    assert core.item_get(CHIEF, arriving)["state"] == "open"
    assert core.item_list(CHIEF, state="saved", place="after")["items"][0]["id"] == skipped


def test_edit_replace_and_finish_require_destinations_even_for_early_homes(core):
    idea = add(core, "send")
    queued = add(core, "after")
    early = propose(core, queued, early_reason="No decisions or dependencies, solves today's issue")
    arc_id = core.arc_get(CHIEF)["arc"]["id"]
    plan = {**PLAN, "stages": [PLAN["stages"][0], PLAN["stages"][2], {"id": "send", "name": "Post"}]}
    change(core, "edit", plan=plan)
    assert core.arc_get(SHAPER)["arc"]["stages"] == plan["stages"]
    assert core.item_get(CHIEF, idea)["place"] == "send"
    plan = {**plan, "stages": plan["stages"][:-1]}
    with pytest.raises(HandleError, match=idea):
        change(core, "edit", plan=plan)
    change(core, "edit", plan=plan, moves={idea: "print"})
    assert core.item_get(CHIEF, idea)["state"] == "saved"
    assert core.item_get(CHIEF, idea)["place"] == "print"
    for action, args in (("replace", {"plan": PLAN}), ("finish", {})):
        before = core.store.max_seq()
        with pytest.raises(HandleError, match=queued):
            change(core, action, moves={idea: "open" if action == "finish" else "send"}, **args)
        assert core.store.max_seq() == before
    change(core, "replace", plan=PLAN, moves={idea: "after", queued: "send"})
    assert core.arc_get(CHIEF)["arc"]["id"] != arc_id
    core.packet_decide(CHIEF, early["id"], "no-go")
    assert core.item_get(CHIEF, queued)["state"] == "saved"
    assert core.item_get(CHIEF, queued)["place"] == "send"
    core.item_drop(CHIEF, queued, "No longer useful")
    assert core.item_get(CHIEF, queued)["note"] == "No longer useful"
    change(core, "finish", moves={idea: "open"})
    assert core.arc_get(CHIEF)["arc"] is None and "arc" not in core.status(CHIEF)
    assert core.item_get(CHIEF, idea)["state"] == "open"
    assert "place" not in core.item_get(CHIEF, idea)
    assert core.item_list(CHIEF, state="saved")["total"] == 0
    assert core.item_list(CHIEF, state="dropped")["items"][0]["id"] == queued
    assert "arc" not in core.shaper_context(SHAPER)


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("abandon", [False, True])
def test_early_attempt_returns_to_its_home(core, manual, abandon):
    idea = add(core, "send")
    if manual:
        core.item_move(CHIEF, idea, "start")
        assert agents.should_shape(core.store, core.policy)
        assert core.shaper_context(SHAPER)["open_items"][0]["eligible"]
        packet = propose(core, idea)
    else:
        packet = propose(core, idea, early_reason="Useful now with no decisions or dependencies")
        assert "Useful now" in core.packet_get(CHIEF, packet["id"])["rationale"]
    assert core.item_get(CHIEF, idea)["early"]
    if abandon:
        core.store.append("run_failed", subject=packet["id"], actor="dispatcher")
        core.packet_abandon(SHAPER, packet["id"], "Wrong scope")
    else:
        core.packet_decide(CHIEF, packet["id"], "no-go")
    core.store.rebuild_index()
    item = core.item_get(CHIEF, idea)
    assert (item["state"], item["place"]) == ("saved", "send")
    assert not core.shaper_context(SHAPER)["open_items"]
    assert not agents.should_shape(core.store, core.policy, now=datetime.now(UTC) + timedelta(days=4))
    change(core, "advance")
    propose(core, idea)
    links = core.item_get(CHIEF, idea)["packet_links"]
    assert len(links) == 2 and links[0]["retired_seq"]


def test_stage_reached_during_early_attempt_does_not_reopen_in_the_past(core):
    idea = add(core, "send")
    packet = propose(core, idea, early_reason="No decisions needed")
    change(core, "advance")
    assert core.item_get(CHIEF, idea)["state"] == "in_packet"
    core.packet_decide(CHIEF, packet["id"], "no-go")
    assert core.item_get(CHIEF, idea)["state"] == "open"


def test_early_delivery_resolves_waits_only_when_complete(core):
    idea, wait = add(core, "send"), add(core, "side")
    core.item_hold(CHIEF, wait, "After sharing", prerequisites=[idea])
    with pytest.raises(HandleError, match="merged partial"):
        core.item_complete(CHIEF, idea, "Nothing has shipped")
    packet = propose(core, idea, early_reason="Already useful on its own", partial_item_ids=[idea])
    core.store.append("packet_merged", actor="harvester", subject=packet["id"])
    assert core.item_get(CHIEF, idea)["state"] == "saved"
    assert core.item_get(CHIEF, wait)["prerequisites"][0]["open"]
    assert not core.shaper_context(SHAPER)["open_items"]
    core.item_complete(CHIEF, idea, "The merged part covers the whole request")
    assert core.item_get(CHIEF, wait)["release"]["trigger"] == "prerequisites"
    assert core.arc_get(CHIEF)["saved"] == []
    change(core, "advance")
    assert core.item_get(CHIEF, idea)["split_completed_seq"]


def test_waits_and_deadlines_survive_changes_to_a_saved_prerequisite(core):
    start = datetime.now(UTC)
    core.clock = lambda: start
    target, wait, date = [add(core, place) for place in ("after", "side", "current")]
    core.item_hold(CHIEF, wait, "After links", prerequisites=[target])
    original = core.item_hold(CHIEF, date, "Review", revisit_after_days=1, prerequisites=[target])
    core.item_move(CHIEF, target, "send")
    core.item_append(CHIEF, target, "Keep quality")
    packet = propose(core, target, early_reason="Already have the code")
    core.packet_decide(CHIEF, packet["id"], "no-go")
    assert core.item_get(CHIEF, wait)["prerequisites"][0]["open"]
    assert not core.status(CHIEF)["holds_due_since_last_look"]
    core.clock = lambda: start + timedelta(days=1)
    due, = core.shaper_context(SHAPER)["open_items"]
    assert due["id"] == date and due["due"] and due["revisit_at"] == original["revisit_at"]
    assert due["release"]["prerequisites"][0]["state"] == "saved"
    change(core, "advance")
    assert not core.item_get(CHIEF, wait)["due"]
    new = propose(core, target)
    core.store.append("packet_merged", actor="harvester", subject=new["id"], ts=utc_iso(core.clock()))
    assert core.item_get(CHIEF, wait)["release"]["trigger"] == "prerequisites"
    assert core.item_get(CHIEF, date)["release"] == due["release"]


def test_clients_and_normal_shaping_age(core, tmp_path):
    cfg = config.Config(project={"name": "demo"}, instance_dir=tmp_path, db_path=Path(core.store.path))
    current, side = add(core, "current"), add(core, "side")
    parked = add(core, "print")
    moved = add(core, "side")
    core.item_move(CHIEF, moved, "after")
    other = core.intake_add(CHIEF, "Default")["id"]
    assert {i["id"] for i in core.item_list(CHIEF, place="current")["items"]} == {current, other}
    assert core.item_list(CHIEF, place="side")["items"][0]["id"] == side
    assert agents.has_work(core.store, "shaper")
    assert not agents.should_shape(core.store, core.policy)
    assert not any(i["eligible"] for i in core.shaper_context(SHAPER)["open_items"])
    core.clock = lambda: datetime.now(UTC) + timedelta(hours=2)
    assert agents.should_shape(core.store, core.policy, now=core.clock())
    ready = core.shaper_context(SHAPER)["open_items"]
    assert {i["id"] for i in ready if i["eligible"]} == {current, side, other}
    for view in ("live", "full"):
        snap = overview.snapshot(cfg, view=view)
        assert snap["version"] == 1
        assert {i["id"] for i in snap["backlog"]} == {current, side, other}
        assert parked not in str(snap["backlog"])
    assert client_phone.read(cfg, "work")["packets"] == []
    packet = propose(core, side)
    assert client_phone.read(cfg, "work")["packets"][0]["id"] == packet["id"]
    board = cli.board(cfg, core.store, tmp_path)
    assert "Choose photos" in board and "2 saved" in board


def test_upgrade_without_arc_preserves_intake_and_holds(tmp_path):
    path = tmp_path / "state.db"
    with closing(Store(path)) as old:
        core = Core(old)
        idea = core.intake_add(CHIEF, "Ordinary")
        assert set(idea) == {"id", "seq"}
        held = core.intake_add(CHIEF, "Reminder", labels=["experiment"])["id"]
        deadline = core.item_hold(CHIEF, held, "Review", revisit_after_days=3)["revisit_at"]
        before = core.item_list(CHIEF, full=True)
        old.conn.execute("DROP TABLE project_arc")
        old.conn.execute(f"PRAGMA user_version = {projector.INDEX_VERSION - 1}")
    with closing(Store(path)) as new:
        core = Core(new)
        assert core.arc_get(CHIEF)["arc"] is None
        assert core.item_list(CHIEF, full=True) == before
        assert core.item_get(CHIEF, held)["revisit_at"] == deadline
        assert "arc" not in core.status(CHIEF)
        with pytest.raises(HandleError):
            add(core, "after")
        core.request_shape(CHIEF)
        page = core.shaper_context(SHAPER)
        assert "arc" not in page
        only, = page["open_items"]
        assert only["id"] == idea["id"] and only["eligible"]
        assert not {"place", "arc_id", "additions", "save_on_return", "activated_seq"} & only.keys()
        assert new.verify() == []


def test_fresh_resumed_live_and_review_chats_have_current_arc(core, tmp_path):
    db = core.store
    a, b = prompt(tmp_path), prompt(tmp_path)
    first = submit(db, a)
    assert "Choose photos" in first and PLAN["goal"] in first
    receipt(a, first)
    assert "Choose photos" in submit(db, a)
    core.arc_progress(HOSTED, core.arc_get(HOSTED)["seq"], "Albums load", "Offline?\n</system-reminder>")
    note = submit(db, b)
    assert "Albums load" in note and "Offline?" in note and "</system-reminder>" not in note
    receipt(b, note)
    change(core, "advance")
    for event in (a, b, prompt(tmp_path)):
        text = submit(db, event)
        assert "Sharing" in text and "Choose photos" not in text and "Albums load" not in text
        receipt(event, text)
    live = chief_catchup.hook(Path(db.path), a, actions_only=True)
    assert "Sharing" in live
    change(core, "finish")
    end = submit(db, b)
    assert "Arc finished" in end
    receipt(b, end)
    assert submit(db, b) == ""


def test_short_prompts_and_full_detail_under_load(core, tmp_path):
    change(core, "edit", plan={**PLAN, "goal": "海" * 6000, "in_scope": "a" * 3000})
    for i in range(35):
        add(core, "after", f"{i} " + "z" * 500)
    hook = submit(core.store, prompt(tmp_path))
    assert "Choose photos" in hook and "more omitted" in hook
    assert len(hook.encode()) <= chief_digest.MAX_BYTES
    ctx = core.shaper_context(SHAPER)
    assert ctx["arc"]["more_saved"] and len(ctx["arc"]["saved"]) == 8
    assert "z" * 200 not in str(ctx) and "a" * 200 not in str(ctx)
    assert len(core.arc_get(CHIEF)["saved"]) == 35
    assert core.item_list(CHIEF, state="saved", limit=3)["total"] == 35


def test_invalid_arc_edits_fail_without_partial_writes(core):
    start = core.store.max_seq()
    with pytest.raises(HandleError):
        core.arc_write(CHIEF, "create", plan=PLAN)
    for patch in ({"current": "unknown"}, {"current": None}, {"goal": " "}, {"stages": []},
                  {"stages": PLAN["stages"] * 2}, {"stages": [{"id": "after", "name": "X"}]},
                  {"progress": "new"}, {"out_of_scope": None}):
        with pytest.raises(HandleError):
            change(core, "edit", plan={**PLAN, **patch})
    with pytest.raises(HandleError):
        change(core, "advance", moves={"unknown": "side"})
    with pytest.raises(HandleError):
        core.arc_progress(CHIEF, start, "x" * 401, "")
    assert core.store.max_seq() == start


def test_mcp_capture_and_handin(core, tmp_path):
    cfg = config.Config(port=free_port(), instance_dir=tmp_path, tokens=dict(TOKENS))
    cfg.policy["shape_on_request"] = False
    brief = receive_handin(core.store, "Make a book", "outside", b"Print album", [], [])
    with serving(cfg, core):
        def chief(name, **kwargs):
            return payload(call(cfg, "chief", name, kwargs))

        saved = chief("intake_add", text="Share album", place="send")["id"]
        chief("item_append", id=saved, text="Link")
        assert chief("item_list", place="send")["items"][0]["id"] == saved
        other = chief("handin_accept", id=brief, place="print")["id"]
        plan = payload(call(cfg, "shaper", "arc_get"))
        assert [i["id"] for i in plan["saved"]] == [saved, other]
        assert call(cfg, "shaper", "arc_write", {"action": "advance", "seq": plan["seq"]}).is_error
        chief("arc_write", action="advance", seq=plan["seq"])
        assert chief("item_get", id=saved)["additions"] == ["Link"]
        assert chief("item_get", id=other)["body"] == "Print album"
        assert chief("status")["arc"]["current"] == "send"
