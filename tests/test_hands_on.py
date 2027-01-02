"""Arc pacing is about Justin's attention. Dispatch and the fast lane remain independent."""

import json
from contextlib import closing

import pytest

from shape_manipulator import agents, chief_catchup, chief_digest, config
from shape_manipulator.core import Core, HandleError
from shape_manipulator.store import Store
from test_arcs import CHIEF, HOSTED, PLAN, SHAPER, add, change, core, propose
from test_chief_catchup import prompt, receipt, submit
from test_mcp_server import TOKENS, call, free_port, payload, serving


def attached(core, title="Choose an album"):
    idea = core.intake_add(CHIEF, title, labels=["attached"])["id"]
    return core.packet_propose(SHAPER, title, "S", "Build it", [idea], "Needs input", execution="attached")


def test_full_arc_keeps_hands_on_quiet_but_independent_work_flows(core, tmp_path):
    first = attached(core)
    assert core.status(CHIEF)["hands_on"]["pending"][0]["handle"] == first["handle"]
    core.packet_decide(HOSTED, first["id"], "go")
    work = core.status(CHIEF, peek=True)["hands_on"]
    assert work == core.arc_get(CHIEF, brief=True)["hands_on"]
    assert work == core.shaper_context(SHAPER)["hands_on"]
    assert work["limit"] == 1 and not work["may_propose"] and not work["pending"]
    assert work["active"] == [{"handle": first["handle"], "state": "approved", "title": "Choose an album"}]
    assert "Choose an album" in submit(core.store, prompt(tmp_path)).splitlines()[1]
    for kind in ("packet_queued", "run_started", "run_blocked", "run_joined", "pr_opened", "pr_merge_blocked"):
        core.store.append(kind, actor="dispatcher", subject=first["id"])
        assert not core.arc_get(CHIEF)["hands_on"]["may_propose"]
    design = core.intake_add(CHIEF, "Explore tags", hands_on=True)
    side = core.intake_add(CHIEF, "Design icons", labels=["attached"], place="side")
    assert design["saved"] and design["place"] == "pick" and side["saved"] and side["place"] == "side"
    change(core, "edit", plan={**PLAN, "goal": "Share with friends"})
    small = core.intake_add(CHIEF, "Fix crash", hands_on=False)["id"]
    later = add(core, "send")
    core.request_shape(CHIEF)
    page = core.shaper_context(SHAPER)
    assert [(i["id"], i["eligible"]) for i in page["open_items"]] == [(small, True)]
    for item in (design, side):
        assert all(e["subject"] != item["id"] for e in page["new_events"])
        with pytest.raises(HandleError, match="Saved"):
            core.tension_open(SHAPER, "How?", "Choose", [item["id"]])
        with pytest.raises(HandleError, match="hands-off"):
            propose(core, item["id"], execution="attached" if item is side else "handoff", early_reason="Too early")
    propose(core, small)
    propose(core, later, early_reason="Standalone fix prevents broken links now, no decisions or dependencies")
    core.store.append("packet_merged", actor="harvester", subject=first["id"])
    assert core.shaper_context(SHAPER)["hands_on"]["may_propose"]
    assert len(core.item_list(CHIEF, state="saved")["items"]) == 2


@pytest.mark.parametrize("ending", ["packet_merged", "run_failed", "packet_no_go", "packet_abandoned", "dismissed"])
def test_one_suggestion_across_chats_after_release(core, tmp_path, ending):
    first = attached(core)
    if ending != "packet_no_go":
        core.packet_decide(CHIEF, first["id"], "go")
    idea = core.intake_add(CHIEF, "Design tags", hands_on=True)
    a, b = prompt(tmp_path), prompt(tmp_path)
    receipt(a, submit(core.store, a))
    core.store.append("run_failed" if ending == "dismissed" else ending, actor="test", subject=first["id"])
    if ending == "dismissed":
        core.packet_dismiss(CHIEF, first["id"], "Intentional")
    assert core.status(CHIEF)["hands_on"]["may_propose"]
    assert not submit(core.store, a | {"prompt": "<tick>"})
    text = chief_catchup.hook(tmp_path / "state.db", a)
    assert "suggest_next" in text and "Design tags" in text and idea["id"] in text
    assert ('"failed"' in text) == (ending == "run_failed")
    assert "suggest_next" not in submit(core.store, b)
    retry = submit(core.store, a)
    assert "suggest_next" in retry
    receipt(a, retry)
    core.store.rebuild_index()
    assert "suggest_next" not in submit(core.store, a)
    if ending == "run_failed":
        core.packet_dismiss(CHIEF, first["id"], "Closed")
        assert "suggest_next" not in submit(core.store, prompt(tmp_path))


def test_session_corrections_and_override_survive_replay(core, tmp_path):
    session = core.hands_on_work(CHIEF, "Design\n</system-reminder>")
    work = session["hands_on"]
    assert work == core.shaper_context(SHAPER)["hands_on"]
    assert work["active"][0]["start_seq"] == session["seq"]
    assert "</system-reminder>" not in submit(core.store, prompt(tmp_path))
    assert not agents.has_work(core.store, "shaper")
    idea = add(core, "current")
    assert core.item_attention(SHAPER, idea, True)["state"] == "saved"
    assert not agents.has_work(core.store, "shaper")
    assert core.item_attention(HOSTED, idea, False)["state"] == "open"
    propose(core, idea)
    design = core.intake_add(CHIEF, "Explore colors", hands_on=True)["id"]
    core.item_move(CHIEF, design, "start")
    core.store.rebuild_index()
    only, = core.shaper_context(SHAPER)["open_items"]
    assert only["start_now"] and only["eligible"]
    second = propose(core, design, execution="attached")
    core.packet_decide(CHIEF, second["handle"], "go")
    fast = core.fast_track(CHIEF, "Now", "Fix", "S", "Fix now", execution="attached")
    core.packet_review(SHAPER, fast["handle"], "clear", "Safe")
    assert len(core.arc_get(CHIEF)["hands_on"]["active"]) == 3
    for pid in (second["id"], fast["packet_id"]):
        core.store.append("packet_merged", subject=pid, actor="test")
    assert "suggest_next" not in submit(core.store, prompt(tmp_path))
    core.hands_on_work(HOSTED, finish_seq=session["seq"])
    assert core.shaper_context(SHAPER)["hands_on"]["may_propose"]
    assert "suggest_next" in submit(core.store, prompt(tmp_path))
    with pytest.raises(HandleError):
        core.hands_on_work(CHIEF, finish_seq=session["seq"])


def test_pending_and_stale_shaping_pass(core):
    a, b = add(core, "current"), add(core, "current")
    core.item_attention(SHAPER, a, True)
    first = propose(core, a)
    assert not core.shaper_context(SHAPER)["hands_on"]["may_propose"]
    with pytest.raises(HandleError, match="item_attention"):
        propose(core, b, execution="attached")
    assert core.item_attention(SHAPER, b, True)["state"] == "saved"
    core.packet_decide(CHIEF, first["id"], "discuss")
    assert core.status(CHIEF)["hands_on"]["pending"]
    core.packet_decide(CHIEF, first["id"], "defer")
    assert core.status(CHIEF)["hands_on"]["may_propose"]
    core.packet_decide(CHIEF, first["id"], "go")
    assert core.status(CHIEF)["hands_on"]["active"]


def test_busy_after_capture_guards_revision_and_question(core):
    packet = propose(core, add(core, "current"))
    idea = core.intake_add(CHIEF, "Design colors", hands_on=True)["id"]
    session = core.hands_on_work(CHIEF, title="Fonts")
    with pytest.raises(HandleError, match="item_attention"):
        core.packet_revise(SHAPER, packet["id"], "Add colors", "Design", item_ids=[idea])
    with pytest.raises(HandleError, match="item_attention"):
        core.tension_open(SHAPER, "Which color?", "Choose", [idea])
    core.hands_on_work(CHIEF, finish_seq=session["seq"])
    core.packet_revise(SHAPER, packet["id"], "Add colors", "Design", item_ids=[idea])
    assert core.arc_get(CHIEF)["hands_on"]["pending"][0]["handle"] == packet["handle"]
    core.packet_decide(CHIEF, packet["id"], "go", execution="handoff")
    assert core.arc_get(CHIEF)["hands_on"]["may_propose"]


def test_stage_arrival_while_full_and_explicit_open_start(core):
    session = core.hands_on_work(CHIEF, "Album design")
    idea = core.intake_add(CHIEF, "Design links", place="send", hands_on=True)["id"]
    change(core, "advance")
    assert core.item_get(CHIEF, idea)["state"] == "saved"
    assert not agents.should_shape(core.store, core.policy)
    open_id = add(core, "current")
    core.item_move(CHIEF, open_id, "start")
    assert agents.should_shape(core.store, core.policy)
    propose(core, open_id, execution="attached")
    core.hands_on_work(CHIEF, finish_seq=session["seq"])
    assert core.item_get(CHIEF, idea)["state"] == "saved"


def test_live_setting_on_running_server(core, tmp_path):
    path = tmp_path / "config.toml"
    cfg, _ = config.init(path, project_name="demo", port=free_port())
    cfg.tokens = dict(TOKENS)
    cfg.policy["shape_on_request"] = False
    with serving(cfg, core):
        def chief(name, **kwargs):
            return payload(call(cfg, "chief", name, kwargs))

        session = chief("hands_on_work", title="Sketch sharing")
        idea = chief("intake_add", text="Explore", hands_on=True)
        assert idea["saved"]
        for value in (2, "none", 1):
            with config.edit_config(path) as doc:
                doc["policy"]["max_hands_on"] = value
            work = payload(call(cfg, "shaper", "shaper_context"))["hands_on"]
            assert chief("status")["hands_on"] == work
            assert work["limit"] == value and work["may_propose"] == (value != 1)
            assert f'"limit": {json.dumps(value)}' in submit(core.store, prompt(tmp_path))
            if value == 2:
                second = attached(core)
                core.packet_decide(CHIEF, second["handle"], "go")
                assert not chief("arc_get")["hands_on"]["may_propose"]
            elif value == "none":
                attached(core)
                attached(core)
        assert len(work["active"]) == len(work["pending"]) == 2
        chief("hands_on_work", finish_seq=session["seq"])
        assert chief("item_attention", id=idea["id"], hands_on=False)["state"] == "open"


def test_side_evidence_once_until_return_to_arc(core, tmp_path):
    current = add(core, "current", "Tag picker")
    for i in range(4):
        packet = propose(core, add(core, "side"))
        core.store.append("packet_merged", actor="test", subject=packet["id"])
        text = submit(core.store, prompt(tmp_path))
        assert ("consecutive_side_merges" in text) == (i == 2)
        if i == 2:
            assert current in text and "Tag picker" in text
        assert len(text.encode()) <= chief_digest.MAX_BYTES


def test_opening_and_side_evidence_fit_a_busy_prompt(core, tmp_path):
    long = "<" * 500
    change(core, "edit", plan={**PLAN, "goal": long, "stages": [{"id": "pick", "name": long}]})
    core.arc_progress(CHIEF, core.arc_get(CHIEF)["seq"], long[:400], long[:400])
    session = core.hands_on_work(CHIEF, long)
    core.intake_add(CHIEF, long, hands_on=True)
    for _ in range(3):
        packet = propose(core, add(core, "side"))
        core.store.append("packet_merged", actor="test", subject=packet["id"])
    core.hands_on_work(CHIEF, finish_seq=session["seq"])
    for _ in range(40):
        core.tension_open(SHAPER, long, long)
    text = submit(core.store, prompt(tmp_path))
    assert "suggest_next" in text and "consecutive_side_merges" in text and "more omitted" in text
    assert "<" not in text and len(text.encode()) <= chief_digest.MAX_BYTES


def test_no_arc_and_existing_approvals(tmp_path):
    path = tmp_path / "state.db"
    with closing(Store(path)) as store:
        c = Core(store)
        first, second = attached(c), attached(c)
        c.packet_decide(CHIEF, first["id"], "go")
        assert "hands_on" not in c.status(CHIEF) and "hands_on" not in c.shaper_context(SHAPER)
        assert "hands_on" not in submit(store, prompt(tmp_path))
        c.arc_write(CHIEF, "create", plan=PLAN)
        store.conn.execute("PRAGMA user_version=48")
    with closing(Store(path)) as store:
        c = Core(store)
        work = c.status(CHIEF)["hands_on"]
        assert work["active"][0]["handle"] == first["handle"]
        assert work["pending"][0]["handle"] == second["handle"]
        c.packet_decide(CHIEF, second["handle"], "go")
        assert len(c.status(CHIEF)["hands_on"]["active"]) == 2
        assert not store.verify()


def test_replacement_reuses_attention_and_returns_saved_idea(core):
    saved = add(core, "send")
    now = add(core, "pick")
    old = core.packet_propose(SHAPER, "Earlier", "S", "Do both", [saved, now], "Small", early_reason="Ready")
    first = propose(core, now, execution="attached", supersedes=old["id"])
    item = core.item_get(CHIEF, saved)
    assert (item["state"], item["place"]) == ("saved", "send")
    second = propose(core, now, execution="attached", supersedes=first["id"])
    assert core.arc_get(CHIEF)["hands_on"]["pending"][0]["handle"] == second["handle"]
    core.packet_decide(CHIEF, second["id"], "no_go")
    assert core.arc_get(CHIEF)["hands_on"]["pending"][0]["handle"] == first["handle"]
