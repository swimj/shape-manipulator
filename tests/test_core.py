"""Milestone 2: every handle, including refused calls for the wrong role."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from shape_manipulator.agents import has_work
from shape_manipulator.core import ALL_ROLES, HANDLES, Caller, Core, HandleError, RoleError
from shape_manipulator.ids import new_id
from shape_manipulator.inspection import ARTIFACT_BYTES, PAYLOAD_BYTES
from shape_manipulator.store import Store

CHIEF = Caller.for_role("chief")
SHAPER = Caller.for_role("shaper", "run_test")
COMPACTOR = Caller.for_role("compactor", "run_test")

# The roles table from docs/spec.md, "Handles". Changing it is a spec change.
SPEC_ROLES = {
    "open_sync_thread": {"chief"},
    "open_research_thread": {"chief"},
    "research_thread_servers": {"chief"},
    "research_thread_allow": {"chief"},
    "research_thread_remove": {"chief"},
    "research_thread_browser": {"chief"},
    "close_research_thread": {"chief"},
    "research_ask": {"chief"},
    "research_get": {"chief"},
    "research_report": {"research"},
    "config_view": {"chief", "research"},
    "command_history": {"chief", "research"},
    "event_query": {"chief", "research"},
    "handoff_run": {"chief", "research"},
    "diagnostic_list": {"chief", "research"},
    "diagnostic_call": {"chief", "research"},
    "deployment_status": {"chief"},
    "service_status": {"chief"},
    "service_logs": {"chief", "research"},
    "service_deploy": {"chief"},
    "service_restart": {"chief"},
    "service_rollback": {"chief"},
    "pr_read": {"chief", "research"},
    "pr_checks": {"chief", "research"},
    "chief_launch": {"chief"},
    "chief_refresh": {"chief"},
    "chief_reload": {"chief"},
    "pr_land_preview": {"chief"},
    "pr_land": {"chief"},
    "pr_land_cancel": {"chief"},
    "merge_check_dismiss": {"chief"},
    "pr_rebase": {"chief"},
    "pr_feedback": {"chief"},
    "guidance_add": {"chief"},
    "guidance_edit": {"chief"},
    "guidance_withdraw": {"chief"},
    "arc_get": {"chief", "shaper", "sync"},
    "arc_write": {"chief"},
    "arc_progress": {"chief"},
    "hands_on_work": {"chief"},
    "item_attention": {"chief", "shaper"},
    "item_move": {"chief"},
    "item_append": {"chief"},
    "intake_add": {"chief"},
    "pending_handin_list": {"implementer"},
    "pending_handin_get": {"implementer"},
    "handin_submit": {"implementer"},
    "project_list": {"chief"},
    "project_send": {"chief"},
    "project_history": {"chief"},
    "handin_get": {"chief", "research"},
    "handin_accept": {"chief"},
    "handin_reference": {"chief"},
    "handin_pin": {"chief"},
    "reference_list": {"chief", "research"},
    "handin_dismiss": {"chief"},
    "item_label": {"chief"},
    "candidate_list": {"chief"},
    "candidate_add": {"chief"},
    "candidate_edit": {"chief"},
    "candidate_review": {"chief"},
    "candidate_merge": {"chief"},
    "sync_schedule": {"chief"},
    "sync_set_interval": {"chief"},
    "status": {"chief", "shaper", "research"},
    "packet_get": {"chief", "shaper", "compactor", "research", "implementer"},
    "packet_list": {"chief", "shaper", "compactor", "research", "implementer"},
    "packet_decide": {"chief"},
    "packet_settings": {"chief"},
    "packet_prioritize": {"chief"},
    "packet_retry": {"chief"},
    "packet_dismiss": {"chief"},
    "check_in_reply": {"chief"},
    "handoff_control": {"chief"},
    "packet_shelve": {"chief"},
    "packet_move_shelved": {"chief"},
    "packet_drop_shelved": {"chief"},
    "tension_resolve": {"chief", "shaper"},
    "item_list": {"chief", "shaper", "research", "implementer"},
    "item_get": {"chief", "shaper", "research", "implementer"},
    "tension_list": {"chief", "shaper", "research", "implementer"},
    "tension_get": {"chief", "shaper", "research", "implementer"},
    "intervention_log": {"chief"},
    "lesson_edit": {"chief"},
    "lesson_close": {"chief"},
    "lesson_list": {"chief", "shaper", "research"},
    "request_shape": {"chief"},
    "request_compact": {"chief"},
    "shaper_context": {"shaper"},
    "packet_propose": {"shaper"},
    "packet_abandon": {"shaper"},
    "packet_revise": {"shaper"},
    "tension_open": {"shaper"},
    "run_reply": {"shaper"},
    "restack_onto_base": {"shaper"},
    "run_steer": {"shaper"},
    "run_reply_defer": {"shaper"},
    "item_hold": {"chief", "shaper"},
    "item_complete": {"chief", "shaper"},
    "item_drop": {"chief"},
    "item_subsume": {"shaper"},
    "run_complete": {"shaper", "compactor"},
    "notes_read": {"chief", "shaper"},
    "wiki_read": {"chief", "shaper", "compactor", "research"},
    "direction_write": {"chief"},
    "context_read": {"chief", "shaper", "compactor", "research"},
    "context_bind": {"chief"},
    "context_write": {"chief"},
    "context_delete": {"chief"},
    "wiki_pending": {"compactor"},
    "wiki_write": {"compactor"},
    "wiki_mark_ingested": {"compactor"},
    "wiki_publish": {"compactor"},
    "wiki_gap": {"chief", "shaper"},
    "fast_track": {"chief"},
    "followup_list": {"chief", "research"},
    "packet_review": {"shaper"},
}

SYNC_WRITES = {
    "arc_write", "arc_progress", "hands_on_work", "item_attention", "item_move", "item_append",
    "intake_add", "item_label", "item_hold", "item_drop", "direction_write", "context_write", "context_delete",
    "candidate_add", "candidate_edit", "candidate_review", "candidate_merge", "sync_schedule",
}
for name, roles in SPEC_ROLES.items():
    if ("research" in roles and name != "research_report") or name in SYNC_WRITES or name == "candidate_list":
        roles.add("sync")

# Plausible arguments for each handle; the role check must fire before validation.
EXAMPLE_ARGS = {
    "arc_get": {},
    "arc_write": {"action": "finish", "seq": 1},
    "hands_on_work": {"title": "Design"},
    "item_attention": {"id": "itm_test", "hands_on": True},
    "arc_progress": {"seq": 1, "progress": "Running", "unknowns": "Coverage"},
    "item_move": {"id": "itm_test", "place": "after"},
    "item_append": {"id": "itm_test", "text": "More"},
    "open_sync_thread": {},
    "open_research_thread": {"title": "Investigate", "framing": "Explore the options."},
    "research_thread_servers": {},
    "research_thread_allow": {"id": "test-thread", "server": "test"},
    "research_thread_remove": {"id": "test-thread", "server": "test"},
    "research_thread_browser": {"id": "test-thread"},
    "close_research_thread": {"id": "test-thread"},
    "research_ask": {"question": "When?"},
    "research_get": {"id": "q-1"},
    "research_report": {"id": "q-1", "findings": "x", "sources": [], "open_points": [], "wiki_worthy": []},
    "config_view": {},
    "command_history": {},
    "event_query": {},
    "handoff_run": {"id": "pkt_x"},
    "diagnostic_list": {},
    "diagnostic_call": {"endpoint": "activity"},
    "deployment_status": {},
    "service_status": {},
    "service_logs": {"lines": 5},
    "service_deploy": {"commit": "aabbccdd"},
    "service_restart": {},
    "service_rollback": {},
    "pr_read": {"id": "pkt_x"},
    "pr_checks": {"id": "pkt_x"},
    "chief_launch": {},
    "chief_refresh": {},
    "chief_reload": {"tools_version": "launch"},
    "pr_land_preview": {"id": "pkt_x"},
    "pr_land": {"id": "pkt_x", "revision": "a"},
    "pr_land_cancel": {"id": "pkt_x"},
    "merge_check_dismiss": {"seq": 1},
    "pr_rebase": {"id": "pkt_x"},
    "pr_feedback": {"id": "pkt_x", "message": "Change the label."},
    "guidance_add": {"packet_id": "pkt_x", "message": "Also update the export."},
    "guidance_edit": {"packet_id": "pkt_x", "seq": 1, "message": "Keep the old caption."},
    "guidance_withdraw": {"packet_id": "pkt_x", "seq": 1},
    "intake_add": {"text": "x"},
    "pending_handin_list": {},
    "pending_handin_get": {"id": "hin_x"},
    "handin_submit": {"summary": "Bug", "body": "Details"},
    "project_list": {},
    "project_send": {"request_id": "trial", "recipient": "another", "summary": "Bug", "body": "Details"},
    "project_history": {},
    "handin_get": {"id": "hin_x"},
    "handin_accept": {"id": "hin_x"},
    "handin_reference": {"id": "hin_x"},
    "handin_pin": {"id": "hin_x", "pinned": True},
    "reference_list": {},
    "handin_dismiss": {"id": "hin_x", "reason": "Duplicate"},
    "item_label": {"id": "itm_x", "add": ["long-term"]},
    "candidate_list": {},
    "candidate_add": {"target": "project", "change": "x", "reason": "y", "prompted_by": "z"},
    "candidate_edit": {"id": "cand_x", "change": "new"},
    "candidate_review": {"id": "cand_x", "outcome": "kept"},
    "candidate_merge": {"id": "cand_x", "duplicate_id": "cand_y"},
    "sync_schedule": {"outcome": "skipped"},
    "sync_set_interval": {"days": 14},
    "status": {},
    "followup_list": {},
    "packet_get": {"id": "pkt_x"},
    "packet_list": {},
    "packet_decide": {"id": "pkt_x", "decision": "go"},
    "packet_settings": {"id": "pkt_x", "implementer": {}},
    "packet_prioritize": {"id": "pkt_x", "urgent": True},
    "packet_retry": {"id": "pkt_x"},
    "packet_dismiss": {"id": "pkt_x", "note": "Covered elsewhere"},
    "packet_move_shelved": {"id": "pkt_x", "place": "after"},
    "check_in_reply": {"id": "pkt_x", "message": "move it", "review_seq": 1},
    "handoff_control": {"id": "pkt_x", "action": "step_in"},
    "packet_shelve": {"id": "pkt_x", "reason": "Pause this"},
    "packet_drop_shelved": {"id": "pkt_x", "reason": "Stop this", "ideas": "intake"},
    "tension_resolve": {"id": "ten_x", "resolution": "r"},
    "item_list": {},
    "item_get": {"id": "itm_x"},
    "tension_list": {},
    "tension_get": {"id": "ten_x"},
    "intervention_log": {"packet_id": "pkt_x", "what_happened": "w", "why_premature": "y"},
    "lesson_edit": {"id": 1, "what_happened": "Clarified"},
    "lesson_close": {"id": 1, "outcome": "dropped", "note": "Resolved"},
    "lesson_list": {},
    "request_shape": {},
    "request_compact": {},
    "shaper_context": {},
    "packet_propose": {"title": "t", "size": "S", "body_md": "b", "item_ids": ["itm_x"], "rationale": "r"},
    "packet_abandon": {"id": "pkt_x", "reason": "Acceptance changed"},
    "packet_revise": {"id": "pkt_x", "body_md": "b", "rationale": "r"},
    "tension_open": {"title": "t", "body": "b", "item_ids": []},
    "run_reply": {"tension_id": "ten_x"},
    "restack_onto_base": {"tension_id": "ten_x"},
    "run_steer": {"packet_id": "pkt_x", "message": "Use the existing default."},
    "run_reply_defer": {"tension_id": "ten_x", "reason": "Changes acceptance"},
    "item_hold": {"id": "itm_x", "reason": "r"},
    "item_drop": {"id": "itm_x", "reason": "r"},
    "item_complete": {"id": "itm_x", "reason": "r"},
    "item_subsume": {"id": "itm_x", "by": "itm_y", "rationale": "r"},
    "run_complete": {"role": "shaper", "through_seq": 0},
    "notes_read": {"ref": "notes:example"},
    "wiki_read": {},
    "direction_write": {"content": "Justin's direction"},
    "context_read": {},
    "context_bind": {},
    "context_write": {"path": "DIGEST.md", "content": "For gardeners"},
    "context_delete": {"path": "DIGEST.md"},
    "wiki_pending": {},
    "wiki_write": {"path": "index.md", "content": "c", "source_seqs": []},
    "wiki_mark_ingested": {"seqs": [1]},
    "wiki_publish": {"through_seq": 1, "pages": [], "seqs": [], "summary": "The wiki was current."},
    "wiki_gap": {"missing": "m", "found_at": "f"},
    "fast_track": {"text": "t", "title": "t", "size": "S", "body_md": "b"},
    "packet_review": {"id": "pkt_x", "verdict": "clear", "note": "n"},
}


@pytest.fixture
def core() -> Core:
    return Core(Store(":memory:"))


def propose(core: Core, item_ids: list[str], **kw) -> str:
    args = {"title": "T", "size": "S", "body_md": "## Goal\nx", "item_ids": item_ids, "rationale": "r", **kw}
    return core.packet_propose(SHAPER, **args)["id"]


# -- role checks -----------------------------------------------------------------


def test_handle_roles_match_spec():
    assert {name: set(spec.roles) for name, spec in HANDLES.items()} == SPEC_ROLES


def test_event_query_pages_past_oversized_payload(core):
    item = core.intake_add(CHIEF, "字" * 100_000)
    core.intake_add(CHIEF, "Next")
    page = core.event_query(CHIEF, limit=1)
    event, = page["events"]
    assert page["next_after"] == event["seq"] == item["seq"]
    assert event["payload_truncated"]
    assert len(event["payload"]["preview_json"].encode()) <= PAYLOAD_BYTES
    assert core.event_query(CHIEF, after=page["next_after"])["events"][0]["payload"]["text"] == "Next"
    assert core.event_query(CHIEF, subject=item["id"])["events"] == [event]
    assert core.event_query(CHIEF, subject="unknown") == {"events": [], "next_after": None}
    for args in ({"limit": 0}, {"after": -1}, {"after": 2**63}):
        with pytest.raises(HandleError):
            core.event_query(CHIEF, **args)


@pytest.mark.parametrize("since", ["last week", "2026-12-02T00:00:00", 7])
def test_event_query_rejects_invalid_since(core, since):
    with pytest.raises(HandleError, match="since"):
        core.event_query(CHIEF, since=since)


def test_handoff_artifacts_stay_bounded_and_inside_runs(tmp_path):
    core = Core(Store(":memory:"), instance_dir=tmp_path)
    pid = propose(core, [core.intake_add(CHIEF, "Idea")["id"]])
    runs = tmp_path / "runs"
    runs.mkdir()
    run_id = new_id("run")
    log = runs / f"{run_id}.log"
    core.store.append("run_recorded", actor=f"implementer:{run_id}", subject=pid,
                      payload={"role": "implementer", "run_id": run_id, "exit_code": 1})
    log.write_text("Failed to start thread\n")
    view = core.handoff_run(CHIEF, pid)
    assert view["log_tail"] == ["Failed to start thread"] and view["instructions_run_id"] is None
    run_id = new_id("run")
    core.store.append("run_started", actor="dispatcher", subject=pid, payload={"run_id": run_id})
    view = core.handoff_run(CHIEF, pid)
    assert view["instructions"] is view["log_tail"] is None  # a run with missing files
    kickoff = runs / f"{run_id}.kickoff.txt"
    kickoff.write_text("Goal\n" + "x" * ARTIFACT_BYTES + "\nMerge when green.\n")
    log = runs / f"{run_id}.log"
    log.write_text("start\n" + "y" * (ARTIFACT_BYTES * 2) + "\nend")
    view = core.handoff_run(CHIEF, core._packet(pid)["handle"])
    assert view["instructions_truncated"] and view["instructions"].startswith("Goal\n")
    assert view["instructions"].endswith("Merge when green.\n")
    assert view["log_truncated"] and view["log_tail"][-1] == "end"
    assert sum(map(len, view["log_tail"])) <= ARTIFACT_BYTES
    with pytest.raises(HandleError):
        core.handoff_run(CHIEF, pid, lines=201)

    outside = tmp_path / "other.log"
    outside.write_text("private")
    log.unlink()
    log.symlink_to(outside)
    assert core.handoff_run(CHIEF, pid)["log_tail"] is None
    runs.rename(tmp_path / "elsewhere")
    runs.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    assert core.handoff_run(CHIEF, pid)["instructions"] is None
    runs.unlink()
    runs.mkdir()
    core.store.append("run_started", actor="dispatcher", subject=pid, payload={"run_id": "../other"})
    assert core.handoff_run(CHIEF, pid)["log_tail"] is None
    with pytest.raises(HandleError):
        core.handoff_run(CHIEF, "../other")

    attached = propose(core, [core.intake_add(CHIEF, "Plan")["id"]], execution="attached")
    core.store.append("run_started", actor="dispatcher", subject=attached, payload={"run_id": run_id})
    log.write_text("Planning")
    view = core.handoff_run(CHIEF, attached)
    assert view["execution"] == "attached" and view["instructions"] is view["log_tail"] is None


@pytest.mark.parametrize(
    "name,role",
    [(n, r) for n, roles in SPEC_ROLES.items() for r in ALL_ROLES if r not in roles],
)
def test_wrong_role_is_refused_and_writes_nothing(core, name, role):
    before = core.store.max_seq()
    with pytest.raises(RoleError):
        core.call(Caller.for_role(role, "run_test"), name, **EXAMPLE_ARGS[name])
    assert core.store.max_seq() == before


def test_unknown_role_and_handle():
    with pytest.raises(RoleError):
        Caller.for_role("admin")
    with pytest.raises(HandleError):
        Core(Store(":memory:")).call(CHIEF, "drop_tables")


# -- chief -------------------------------------------------------------------


def test_intake_add(core):
    out = core.intake_add(CHIEF, "dark mode toggle", refs=["https://x"])
    assert out["id"].startswith("itm_")
    ev = core.store.events()[-1]
    assert (ev.kind, ev.actor, ev.subject) == ("item_added", "human:chief", out["id"])
    with pytest.raises(HandleError):
        core.intake_add(CHIEF, "   ")


def test_status_digest_and_completions_since_last_look(core):
    a = core.intake_add(CHIEF, "a")["id"]
    pkt = propose(core, [a])
    core.tension_open(SHAPER, "Q?", "which way", [a])
    s = core.status(CHIEF)
    assert [p["id"] for p in s["awaiting_decision"]] == [pkt]
    assert len(s["open_tensions"]) == 1
    assert s["items"]["in_packet"] == 1

    core.packet_decide(CHIEF, pkt, "go")
    core.store.append("packet_merged", actor="harvester", subject=pkt,
                      payload={"pr_url": "u", "completion": {"summary": "did it"}})
    s = core.status(CHIEF)
    assert [c["packet_id"] for c in s["completions_since_last_look"]] == [pkt]
    assert s["completions_since_last_look"][0]["summary"] == "did it"
    assert core.status(CHIEF)["completions_since_last_look"] == []  # already seen
    # Each role has its own "last look".
    assert len(core.status(SHAPER)["completions_since_last_look"]) == 1


def test_packet_get_and_list(core):
    a = core.intake_add(CHIEF, "a")["id"]
    pkt = propose(core, [a])
    got = core.packet_get(COMPACTOR, pkt)
    assert got["items"][0]["text"] == "a" and got["state"] == "proposed"
    assert [p["id"] for p in core.packet_list(CHIEF, state="proposed")["packets"]] == [pkt]
    assert core.packet_list(CHIEF, state="merged")["packets"] == []
    with pytest.raises(HandleError):
        core.packet_get(CHIEF, "pkt_nope")


@pytest.mark.parametrize("decision,state", [("go", "approved"), ("no-go", "rejected"), ("discuss", "discuss")])
@pytest.mark.parametrize("deferred", [False, True])
def test_packet_decide(core, decision, state, deferred):
    a = core.intake_add(CHIEF, "a")["id"]
    pkt = propose(core, [a])
    if deferred:
        core.packet_decide(CHIEF, pkt, "defer", note="Later")
    result = core.packet_decide(CHIEF, pkt, decision, note="n", execution="attached")
    assert result["state"] == state
    p = core.packet_get(CHIEF, pkt)
    assert p["decision_note"] == "n"
    if decision == "go":
        assert (p["execution"], p["approved_seq"]) == ("attached", result["seq"])
    if decision == "discuss":
        assert p["discussion_owner"] == "shaper"
    assert core._item(a)["state"] == ("open" if decision == "no-go" else "in_packet")
    if decision == "discuss":
        assert core.packet_decide(CHIEF, pkt, "go")["state"] == "approved"
    else:
        with pytest.raises(HandleError):
            core.packet_decide(CHIEF, pkt, "go")


@pytest.mark.parametrize("event,state", [
    ("packet_deferred", "deferred"), ("packet_go", "approved"), ("packet_queued", "queued"),
    ("run_started", "running"), ("run_blocked", "blocked"), ("pr_opened", "pr_open"),
    ("pr_merge_blocked", "merge_blocked"), ("run_failed", "failed"), ("packet_merged", "merged"),
    ("packet_no_go", "rejected"), ("packet_abandoned", "abandoned"), ("packet_dismissed", "dismissed"),
])
def test_defer_refuses_other_states_without_writing(core, event, state):
    pkt = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    last = core.store.append(event, subject=pkt, actor="test")
    with pytest.raises(HandleError, match=f"{state}.*defer requires proposed or discuss"):
        core.packet_decide(CHIEF, pkt, "defer")
    assert core.store.max_seq() == last.seq


def test_packet_decide_rejects_bad_decision(core):
    pkt = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    with pytest.raises(HandleError):
        core.packet_decide(CHIEF, pkt, "maybe")


def test_tension_resolve(core):
    t = core.tension_open(SHAPER, "Q", "body", [])["id"]
    core.tension_resolve(CHIEF, t, "use B")
    assert core._tension(t)["resolution"] == "use B"
    with pytest.raises(HandleError):
        core.tension_resolve(SHAPER, t, "again")


def test_chief_reads_items_and_tensions(core):
    a = core.intake_add(CHIEF, "sync offline edits")["id"]
    b = core.intake_add(CHIEF, "later idea")["id"]
    hold = core.item_hold(SHAPER, b, "waiting on the sync rewrite")
    t = core.tension_open(SHAPER, "Merge or overwrite?", "On conflict, merge or last-write-wins?", [a])["id"]

    listed = {i["id"]: i for i in core.item_list(CHIEF, full=True)["items"]}
    assert listed[a]["tensions"] == [t] and listed[b]["note"] == "waiting on the sync rewrite"
    assert [i["id"] for i in core.item_list(CHIEF, state="held")["items"]] == [b]
    with pytest.raises(HandleError):
        core.item_list(CHIEF, state="bogus")
    assert core.status(CHIEF, full=True)["held_items"] == [
        {"id": b, "text": "later idea", "reason": "waiting on the sync rewrite", "labels": [],
         "revisit_at": hold["revisit_at"], "revisit_kind": "interval", "prerequisites": [], "due": False, "release": None}
    ]

    got = core.tension_get(CHIEF, t)
    assert got["body"].startswith("On conflict") and got["items"][0]["text"] == "sync offline edits"
    assert [x["id"] for x in core.tension_list(CHIEF)] == [t]
    assert core.item_get(CHIEF, a)["tensions"] == [{"id": t, "title": "Merge or overwrite?", "state": "open"}]


def test_label_edits_on_subsumed_and_packet_items(core):
    older = core.intake_add(CHIEF, "First idea")["id"]
    newer = core.intake_add(CHIEF, "Refined idea")["id"]
    core.item_subsume(SHAPER, older, by=newer, rationale="Refinement")
    packet = propose(core, [newer])
    for item, state in [(older, "subsumed"), (newer, "in_packet")]:
        core.item_label(CHIEF, item, add=["Design notes"])
        match, = core.item_list(CHIEF, state=state, label="design notes")["items"]
        assert match["id"] == item and match["labels"] == ["design notes"]
    assert core.item_list(CHIEF, label="design notes")["items"] == []
    assert core.packet_get(CHIEF, packet)["items"][0]["labels"] == ["design notes"]
    assert core.item_get(CHIEF, older)["subsumed_by_item"]["labels"] == ["design notes"]


def test_label_validation_is_atomic(core):
    item = core.intake_add(CHIEF, "Idea", labels=["kept"])
    for bad in (["  "], ["x" * 65], [1], "tag"):
        with pytest.raises(HandleError):
            core.intake_add(CHIEF, "Other", labels=bad)
        with pytest.raises(HandleError):
            core.item_label(CHIEF, item["id"], add=["valid"], remove=bad)
    for args in ({}, {"add": ["A"], "remove": [" a "]}):
        with pytest.raises(HandleError):
            core.item_label(CHIEF, item["id"], **args)
    with pytest.raises(HandleError, match="no item"):
        core.item_label(CHIEF, "unknown", add=["valid"])
    with pytest.raises(HandleError):
        core.item_list(CHIEF, label="  ")
    assert core.item_get(CHIEF, item["id"])["labels"] == ["kept"]
    assert core.store.max_seq() == item["seq"]


def test_chief_resolve_adds_linked_follow_ups(core):
    a = core.intake_add(CHIEF, "sync offline edits")["id"]
    t = core.tension_open(SHAPER, "Merge?", "merge or overwrite", [a])["id"]
    out = core.tension_resolve(CHIEF, t, "merge per field", follow_ups=["show a conflict badge"])
    (f,) = out["follow_up_ids"]
    assert core._item(f)["refs"] == [t] and core._item(f)["state"] == "open"
    assert [e.kind for e in core.store.events()][-2:] == ["item_added", "tension_resolved"]
    assert [i["id"] for i in core.tension_get(CHIEF, t)["follow_ups"]] == [f]

    ctx = core.shaper_context(SHAPER)
    (resolved,) = ctx["newly_resolved"]
    assert resolved["resolution"] == "merge per field" and resolved["follow_up_ids"] == [f]
    core.run_complete(SHAPER, "shaper", ctx["through_seq"])
    assert core.shaper_context(SHAPER)["newly_resolved"] == []


def test_only_chief_adds_follow_ups(core):
    t = core.tension_open(SHAPER, "Q", "body", [])["id"]
    with pytest.raises(HandleError):
        core.tension_resolve(SHAPER, t, "r", follow_ups=["x"])
    assert core._tension(t)["state"] == "open"
    core.tension_resolve(SHAPER, t, "r")
    assert core.store.events()[-1].kind == "tension_resolved"  # no shape request from the shaper itself


def test_reply_requires_chiefs_resolution_for_this_stop(core):
    pid = propose(core, [core.intake_add(CHIEF, "color")["id"]])

    def block(**where):
        core.store.append("run_blocked", actor="dispatcher", subject=pid, payload={"question": "Color?", **where})

    block(worktree="/tmp/legacy")
    assert core.shaper_context(SHAPER)["newly_blocked"] == []
    with pytest.raises(HandleError, match="thread"):
        core.tension_open(SHAPER, "Color", "Color?", packet_id=pid)
    block(thread_id="thread", worktree="/tmp/code")
    core.store.set_cursor("shaper", core.store.max_seq())  # the old shaper already saw this stop
    assert has_work(core.store, "shaper")
    assert [p["id"] for p in core.shaper_context(SHAPER)["newly_blocked"]] == [pid]
    t = core.tension_open(SHAPER, "Color", packet_id=core._packet(pid)["handle"], suggested_reply="Blue")
    assert core.tension_open(SHAPER, "Color", "Color?", packet_id=pid) == t
    assert core.shaper_context(SHAPER)["newly_blocked"] == []
    tid = t["id"]
    assert not has_work(core.store, "shaper")
    assert core.tension_list(CHIEF)[0]["suggested_reply"] == "Blue"
    assert core.tension_get(CHIEF, tid)["body"] == "Color?"
    assert core.tension_get(CHIEF, tid)["packet_id"] == pid
    with pytest.raises(RoleError):
        core.tension_resolve(SHAPER, tid, "Blue")
    with pytest.raises(HandleError, match="resolved"):
        core.run_reply(SHAPER, tid)
    unrelated = core.tension_open(SHAPER, "Other", "Which size?")["id"]
    core.tension_resolve(CHIEF, unrelated, "Small")
    with pytest.raises(HandleError, match="packet-linked"):
        core.run_reply(SHAPER, unrelated)
    answer = "  Rød 🌷\r\n\tkeep this spacing.\n "
    core.tension_resolve(CHIEF, tid, answer)
    assert next(t for t in core.shaper_context(SHAPER)["newly_resolved"] if t["id"] == tid)["packet_id"] == pid
    with pytest.raises(HandleError, match="sm ids"):
        core.run_reply(SHAPER, tid, f"Read {tid}")
    requested = core.run_reply(SHAPER, tid, "Use the existing palette.")
    assert core.run_reply(SHAPER, tid, "A later guess.") == requested
    with pytest.raises(HandleError, match="already been queued"):
        core.run_reply_defer(SHAPER, tid, "Changes the goal")
    amendments = core.packet_get(CHIEF, pid)["amendments"]
    assert amendments == [{"seq": requested["seq"], "tension_id": tid, "answer": answer,
                           "reply": answer + "\n\nUse the existing palette."}]
    core.store.append("run_resumed", actor="dispatcher", subject=pid, payload={"run_id": "r"})
    with pytest.raises(HandleError, match="blocked"):
        core.run_reply(SHAPER, tid)
    block(thread_id="thread")
    with pytest.raises(HandleError, match="earlier stop"):
        core.run_reply(SHAPER, tid)
    assert core.shaper_context(SHAPER)["newly_blocked"][0]["id"] == pid
    next_tension = core.tension_open(SHAPER, "Color again", "Color?", packet_id=pid)["id"]
    core.tension_resolve(CHIEF, next_tension, "Build a theme editor too.")
    core.run_reply_defer(SHAPER, next_tension, "A theme editor changes the goal.")
    assert core.status(CHIEF)["blocked"][0]["reply_deferred"] == "A theme editor changes the goal."
    with pytest.raises(HandleError, match="changes the approved brief"):
        core.run_reply(SHAPER, next_tension)
    assert core._packet(pid)["state"] == "blocked" and len(core.store.events(kinds=["packet_amended"])) == 1
    assert core.store.verify() == []


def test_every_active_lesson_survives_new_interventions_and_shaper_passes(core):
    pkt = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    ids = [core.intervention_log(CHIEF, pkt, "redid the API", "the schema wasn't settled")["id"]]
    for n in range(21):
        ids.append(core.intervention_log(CHIEF, pkt, f"redirected work {n}", "too early")["id"])
    ctx = core.shaper_context(SHAPER)
    assert "recent_interventions" not in ctx
    first_event = next(e for e in ctx["new_events"] if e["seq"] == ids[0])
    assert first_event["payload"] == {"lesson_id": ids[0]}
    core.run_complete(SHAPER, "shaper", ctx["through_seq"])
    lessons = core.shaper_context(SHAPER)["active_lessons"]
    assert lessons == ctx["active_lessons"] == core.status(CHIEF)["active_lessons"]
    assert [lesson["id"] for lesson in lessons] == ids
    assert all(lesson["state"] == "active" and lesson["packet_id"] == pkt for lesson in lessons)
    assert lessons[0]["what_happened"] == "redid the API"
    assert lessons[0]["why_premature"] == "the schema wasn't settled"
    with pytest.raises(HandleError):
        core.intervention_log(CHIEF, "pkt_nope", "w", "y")


@pytest.mark.parametrize("outcome,note", [
    ("integrated", "Added to the project's packaging guide."),
    ("dropped", "The old packaging tool was retired."),
])
def test_lesson_closure_is_terminal_and_replays(core, outcome, note):
    pkt = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    lesson = core.intervention_log(CHIEF, pkt, "rebuilt the app", "signing was unsettled")["id"]
    other = core.intervention_log(CHIEF, pkt, "redid the copy", "translation was pending")["id"]
    closed = core.lesson_close(CHIEF, lesson, outcome, note)
    event, = core.store.events(after=other)
    assert (event.kind, event.subject, event.actor) == (f"lesson_{outcome}", pkt, CHIEF.actor)
    assert event.payload == {"lesson_id": lesson, "note": note}
    assert closed == {"id": lesson, "state": outcome, "seq": event.seq}
    with pytest.raises(HandleError, match="already"):
        core.lesson_close(CHIEF, lesson, "dropped", "Changed my mind")
    with pytest.raises(HandleError, match=f"already {outcome}"):
        core.lesson_edit(CHIEF, lesson, why_premature="A different reason")
    assert core.store.max_seq() == event.seq
    assert core.store.verify() == []
    core.store.rebuild_index()
    active = core.shaper_context(SHAPER)["active_lessons"]
    assert [entry["id"] for entry in active] == [other]
    assert core.status(CHIEF)["active_lessons"] == active
    record, = core.lesson_list(CHIEF, outcome)
    assert (record["id"], record["state"], record["note"], record["closed_by"]) == (lesson, outcome, note, CHIEF.actor)
    assert record["packet_id"] == pkt
    assert record["what_happened"] == "rebuilt the app"
    assert record["why_premature"] == "signing was unsettled"


def test_invalid_lesson_decisions_leave_the_log_alone(core):
    pkt = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    lesson = core.intervention_log(CHIEF, pkt, "w", "y")["id"]
    for id, outcome, note in [
        (lesson, "expired", "old"), (lesson, "integrated", "  "), (lesson + 1, "dropped", "why"),
    ]:
        with pytest.raises(HandleError):
            core.lesson_close(CHIEF, id, outcome, note)
    assert core.store.max_seq() == lesson
    assert core.lesson_list(CHIEF)[0]["state"] == "active"


def test_requests(core):
    core.request_shape(CHIEF)
    core.request_compact(CHIEF)
    assert [e.kind for e in core.store.events()] == ["shape_requested", "compact_requested"]


# -- shaper -----------------------------------------------------------------------


def test_shaper_context_and_run_complete(core):
    a = core.intake_add(CHIEF, "a")["id"]
    ctx = core.shaper_context(SHAPER)
    assert ctx["cursor"] == 0 and ctx["through_seq"] == 1
    assert [e["subject"] for e in ctx["new_events"]] == [a]
    assert ctx["open_items"][0]["id"] == a and ctx["open_items"][0]["age_hours"] is not None
    assert ctx["policy"]["may_propose"] is True

    core.run_complete(SHAPER, "shaper", ctx["through_seq"])
    assert core.shaper_context(SHAPER)["new_events"] == []
    with pytest.raises(HandleError):
        core.run_complete(SHAPER, "compactor", 1)  # someone else's cursor
    with pytest.raises(HandleError):
        core.run_complete(SHAPER, "shaper", 0)  # backwards
    with pytest.raises(HandleError):
        core.run_complete(SHAPER, "shaper", 99)  # past the end


def test_item_age_uses_clock(core):
    core.intake_add(CHIEF, "a")
    core.clock = lambda: datetime.now(UTC) + timedelta(hours=5)
    assert core.shaper_context(SHAPER)["open_items"][0]["age_hours"] >= 4.9


def test_packet_propose_validation(core):
    a = core.intake_add(CHIEF, "a")["id"]
    with pytest.raises(HandleError):
        propose(core, [a], size="XL")
    with pytest.raises(HandleError):
        propose(core, [a, "itm_missing"])
    with pytest.raises(HandleError):
        propose(core, [])
    pkt = propose(core, [a], wiki_refs=["index.md"])
    assert core._packet(pkt)["wiki_refs"] == ["index.md"]
    with pytest.raises(HandleError):
        propose(core, [a])  # already in a packet: no duplicate proposals


@pytest.mark.parametrize("first_result, second_result", [
    ("packet_no_go", "packet_no_go"),
    ("packet_merged", "packet_no_go"),
    ("packet_no_go", "packet_merged"),
    ("packet_merged", "packet_merged"),
    ("run_failed", "packet_merged"),
    ("packet_merged", "run_failed"),
])
def test_split_item_follows_both_deliveries_and_keeps_history(core, first_result, second_result):
    item = core.intake_add(CHIEF, "Offline reads and chat reconnect")["id"]
    first, second = [propose(core, [item], title=title, partial_item_ids=[item])
                     for title in ("Offline reads", "Chat reconnect")]
    before = core.item_get(CHIEF, item)
    assert before["state"] == "in_packet" and before["packet_id"] == second
    assert [l["packet_id"] for l in before["packet_links"]] == [first, second]
    assert all(l["partial"] and l["state"] == "proposed" for l in before["packet_links"])
    assert core.item_list(CHIEF, "in_packet", full=True)["items"][0]["packet_links"] == before["packet_links"]
    assert core.packet_get(SHAPER, first)["items"][0]["packet_links"] == before["packet_links"]
    context = core.shaper_context(SHAPER)
    assert context["open_items"] == []
    assert context["linked_items"] == [{"id": item, "packet_id": second, "packet_links": before["packet_links"]}]
    assert [p["partial_item_ids"] for p in context["packets"]] == [[item], [item]]

    def finish(packet, outcome):
        if outcome == "packet_no_go":
            core.packet_decide(CHIEF, packet, "no_go")
        else:
            core.packet_decide(CHIEF, packet, "go")
            core.store.append(outcome, actor="harvester", subject=packet)

    finish(second, second_result)
    remaining = core.item_get(CHIEF, item)
    assert remaining["state"] == "in_packet" and remaining["packet_id"] == remaining["packet"]["id"] == first
    assert core.item_list(SHAPER)["items"] == []
    assert core.shaper_context(SHAPER)["linked_items"][0]["packet_links"] == remaining["packet_links"]
    with pytest.raises(HandleError, match="live"):
        core.item_complete(SHAPER, item, "Premature")
    core.store.rebuild_index()
    finish(first, first_result)
    result = core.item_get(CHIEF, item)
    assert (result["state"], result["packet_id"]) == ("open", second)
    expected = {"packet_no_go": "rejected", "packet_merged": "merged", "run_failed": "failed"}
    assert [l["state"] for l in result["packet_links"]] == [expected[first_result], expected[second_result]]
    assert core.store.verify() == []
    core.store.rebuild_index()
    assert core.item_get(CHIEF, item)["packet_links"] == result["packet_links"]
    assert core.shaper_context(SHAPER)["open_items"][0]["packet_links"] == result["packet_links"]
    if "packet_merged" not in (first_result, second_result):
        with pytest.raises(HandleError, match="merged"):
            core.item_complete(CHIEF, item, "Nothing landed")
        retry = propose(core, [item], title="Cover the entire idea")
        finish(retry, "packet_merged")
        assert core.item_get(CHIEF, item)["state"] == "in_packet"
        return
    with pytest.raises(HandleError, match="partial_item_ids"):
        propose(core, [item], title="Bypass the split")
    retry = propose(core, [item], title="Finish the outstanding work", partial_item_ids=[item])
    finish(retry, "packet_merged")
    assert core.item_get(CHIEF, item)["state"] == "open"
    core.item_complete(SHAPER, item, "Offline reads and reconnect both shipped")
    done = core.item_get(CHIEF, item)
    assert (done["state"], done["packet_id"]) == ("in_packet", retry)
    assert [l["packet_id"] for l in done["packet_links"]] == [first, second, retry]
    with pytest.raises(HandleError, match="already complete"):
        propose(core, [item], partial_item_ids=[item])
    assert core.store.verify() == []


@pytest.mark.parametrize("caller", [SHAPER, CHIEF])
def test_complete_split_after_adding_last_part_by_revision(core, caller):
    item, other = [core.intake_add(CHIEF, text)["id"] for text in ("Export and import", "Other")]
    first = propose(core, [item], title="Export", partial_item_ids=[item])
    core.store.append("packet_merged", actor="harvester", subject=first)
    core.item_hold(SHAPER, item, "More later")
    last = propose(core, [other])
    with pytest.raises(HandleError, match="partial_item_ids"):
        core.packet_revise(SHAPER, last, "Import", "Add import", [item])
    core.packet_revise(SHAPER, last, "Import", "Add import", [item], partial_item_ids=[item])
    history = next(i for i in core.packet_get(SHAPER, last)["items"] if i["id"] == item)["packet_links"]
    assert [(l["title"], l["state"]) for l in history] == [("Export", "merged"), ("T", "proposed")]
    merge = core.store.append("packet_merged", actor="harvester", subject=last, payload={"pr_url": "pr/2"})
    core.item_hold(SHAPER, item, "Review coverage", prerequisites=[core.intake_add(CHIEF, "Check")["id"]])
    with pytest.raises(HandleError, match="reason"):
        core.item_complete(caller, item, "  ")
    reason = "Both directions covered"
    result = core.item_complete(caller, item, reason)
    event, = core.store.events(kinds=["item_completed"])
    assert (event.seq, event.actor, event.subject) == (result["seq"], caller.actor, item)
    assert event.payload == {"merge_seq": merge.seq, "reason": reason}
    assert result["pr_url"] == "pr/2"
    core.store.rebuild_index()
    view = core.item_get(CHIEF, item)
    assert (view["state"], view["note"], view["split_completed_seq"]) == ("in_packet", reason, event.seq)
    assert not view["revisit_at"] and not core.store.query("SELECT * FROM hold_prerequisites")
    members = core.packet_get(CHIEF, last, full=True)["items"]
    assert next(i for i in members if i["id"] == item)["split_completed_seq"] == event.seq
    for target in (item, other):
        with pytest.raises(HandleError):
            core.item_complete(caller, target, "Already covered")
    assert len(core.store.events(kinds=["item_completed"])) == 1
    assert core.store.verify() == []


@pytest.mark.parametrize("minor", [None, False, True])
def test_revision_can_split_existing_and_add_shared_intake_without_reordering_links(core, minor):
    item, other = [core.intake_add(CHIEF, text)["id"] for text in ("Split me", "Whole")]
    older = propose(core, [other])
    newer = propose(core, [item])
    created = core.packet_get(CHIEF, newer)["created_seq"]
    core.packet_revise(SHAPER, newer, "First part", "Only the UI", [item], partial_item_ids=[item])
    if minor is not None:
        core.packet_decide(CHIEF, older, "go")
        core.store.append("packet_queued", actor="dispatcher", subject=older)
    added = core.packet_revise(SHAPER, older, "Other part", "Only storage", [item], minor=minor,
                               partial_item_ids=[item])
    core.packet_revise(SHAPER, newer, "Clarify", "Same goal")
    packet = core.packet_get(CHIEF, older)
    assert packet["item_ids"] == [other, item] and packet["partial_item_ids"] == [item]
    view = core.item_get(SHAPER, item)
    assert view["packet_id"] == older
    assert [(l["packet_id"], l["created_seq"], l["partial"]) for l in view["packet_links"]] == [
        (newer, created, True), (older, added["seq"], True)]
    assert core.store.verify() == []
    core.store.rebuild_index()
    assert core.packet_get(CHIEF, older) == packet


@pytest.mark.parametrize("existing_partial, requested_partial", [(False, False), (True, False), (False, True)])
def test_every_link_must_opt_in_to_sharing(core, existing_partial, requested_partial):
    item, other, extra = [core.intake_add(CHIEF, text)["id"] for text in ("Shared?", "Other", "Extra")]
    propose(core, [item], partial_item_ids=[item] if existing_partial else None)
    packet = propose(core, [other])
    before = core.store.max_seq()
    partial = [item] if requested_partial else None
    with pytest.raises(HandleError, match="in_packet.*partial_item_ids"):
        propose(core, [item], partial_item_ids=partial)
    with pytest.raises(HandleError, match="in_packet.*partial_item_ids"):
        core.packet_revise(SHAPER, packet, "new", "why", [extra, item], partial_item_ids=partial)
    assert core.store.max_seq() == before
    assert core.item_get(CHIEF, extra)["state"] == "open"


def test_invalid_partial_sets_and_shared_attached_labels_are_checked(core):
    item, other = [core.intake_add(CHIEF, text)["id"] for text in ("Shared", "Other")]
    packet = propose(core, [other])
    for invalid in ([other], [item, item], item, [None]):
        with pytest.raises(HandleError, match="partial_item_ids"):
            propose(core, [item], partial_item_ids=invalid)
        with pytest.raises(HandleError, match="partial_item_ids"):
            core.packet_revise(SHAPER, packet, "new", "why", [item], partial_item_ids=invalid)
    core.item_hold(SHAPER, item, "Later")
    propose(core, [item], partial_item_ids=[item])
    core.item_label(CHIEF, item, add=["attached"])
    with pytest.raises(HandleError, match="attached"):
        propose(core, [item], partial_item_ids=[item])
    with pytest.raises(HandleError, match="attached"):
        core.packet_revise(SHAPER, packet, "new", "why", [item], partial_item_ids=[item])
    propose(core, [item], execution="attached", partial_item_ids=[item])
    assert core.item_get(CHIEF, item)["revisit_at"] is None


def test_superseding_an_abandoned_part_leaves_deferred_sibling_alone(core):
    item = core.intake_add(CHIEF, "Two parts")["id"]
    kept, stopped = [propose(core, [item], partial_item_ids=[item]) for _ in range(2)]
    core.packet_decide(CHIEF, kept, "defer")
    core.store.append("run_blocked", actor="dispatcher", subject=stopped)
    core.packet_abandon(SHAPER, stopped, "Change this part")
    assert core.item_get(CHIEF, item)["packet_id"] == kept
    with pytest.raises(HandleError, match="in_packet"):
        core.item_hold(SHAPER, item, "Later")
    with pytest.raises(HandleError, match="in_packet"):
        core.item_subsume(SHAPER, item, core.intake_add(CHIEF, "New")["id"], "Overlaps")
    with pytest.raises(HandleError, match="in_packet"):
        propose(core, [item], supersedes=stopped)
    replacement = propose(core, [item], partial_item_ids=[item], supersedes=stopped)
    for pid in (replacement, kept):
        core.packet_decide(CHIEF, pid, "go")
        core.store.append("packet_merged", actor="harvester", subject=pid)
    core.store.rebuild_index()
    result = core.item_get(CHIEF, item)
    assert result["state"] == "open"
    assert [(l["state"], l["retired_seq"] is None) for l in result["packet_links"]] == [
        ("merged", True), ("abandoned", False), ("merged", True)]


@pytest.mark.parametrize("recovery", ["run_joined", "pr_opened"])
def test_failed_part_recovery_and_later_dismissal_preserve_item_history(core, recovery):
    item = core.intake_add(CHIEF, "Two parts")["id"]
    done, failed = [propose(core, [item], partial_item_ids=[item]) for _ in range(2)]
    core.store.append("packet_merged", actor="harvester", subject=done)
    core.store.append("run_failed", actor="dispatcher", subject=failed)
    assert core.item_get(CHIEF, item)["state"] == "open"
    core.store.append(recovery, actor="chief", subject=failed)
    assert core.item_get(CHIEF, item)["state"] == "in_packet"
    core.store.append("run_failed", actor="harvester", subject=failed)
    core.packet_dismiss(CHIEF, failed, "Closed on purpose")
    assert core.item_get(CHIEF, item)["state"] == "open"
    core.item_hold(SHAPER, item, "Wait")
    core.item_subsume(SHAPER, item, core.intake_add(CHIEF, "Replacement")["id"], "Covered")
    core.store.rebuild_index()
    result = core.item_get(CHIEF, item)
    assert result["state"] == "subsumed"
    assert [l["state"] for l in result["packet_links"]] == ["merged", "dismissed"]


def test_late_pr_on_a_failed_attempt_still_counts_as_live_after_reshaping(core):
    item = core.intake_add(CHIEF, "Recover my export")["id"]
    original = propose(core, [item], partial_item_ids=[item])
    core.store.append("run_failed", actor="dispatcher", subject=original)
    retry = propose(core, [item])
    core.store.append("pr_opened", actor="human:link", subject=original)
    core.packet_decide(CHIEF, retry, "no_go")
    view = core.item_get(CHIEF, item)
    assert (view["state"], view["packet_id"]) == ("in_packet", original)
    core.store.append("run_failed", actor="harvester", subject=original)
    assert core.item_get(CHIEF, item)["state"] == "open"
    assert core.store.verify() == []


@pytest.mark.parametrize("event", [None, "packet_go", "packet_discuss", "packet_no_go", "packet_queued",
                                   "run_started", "run_blocked", "pr_opened", "pr_merge_blocked",
                                   "packet_merged", "packet_abandoned", "packet_dismissed"])
def test_dismiss_refuses_every_state_except_failed(core, event):
    pid = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    if event:
        core.store.append(event, actor="test", subject=pid)
    before = core.store.max_seq()
    with pytest.raises(HandleError, match="only failed packets"):
        core.packet_dismiss(CHIEF, pid, "Covered elsewhere")
    assert core.store.max_seq() == before


@pytest.mark.parametrize("event", [None, "packet_discuss", "packet_deferred", "packet_queued", "run_started",
                                   "run_blocked", "run_failed", "pr_opened", "pr_merge_blocked", "packet_merged",
                                   "packet_no_go", "packet_abandoned", "packet_dismissed"])
def test_priority_requires_unclaimed_approval_for_both_packets(core, event):
    store = core.store
    for pid in ("pkt_ab", "pkt_cd"):
        store.append("packet_proposed", actor="shaper", subject=pid)
    store.append("packet_go", actor="chief", subject="pkt_ab")
    if event:
        store.append(event, actor="test", subject="pkt_cd")
    before = store.max_seq()
    with pytest.raises(HandleError, match="requires an approved packet"):
        core.packet_prioritize(CHIEF, "cd", urgent=True)
    with pytest.raises(HandleError, match="requires an approved packet"):
        core.packet_prioritize(CHIEF, "cd", run_next=True)
    with pytest.raises(HandleError, match="requires an approved packet"):
        core.packet_prioritize(CHIEF, "ab", before="cd")
    assert store.max_seq() == before


def test_priority_refuses_invalid_or_stale_moves_without_writing(core):
    store = core.store
    for pid in ("pkt_ab", "pkt_cd"):
        store.append("packet_proposed", actor="shaper", subject=pid)
        store.append("packet_go", actor="chief", subject=pid)
    seen = store.max_seq()
    core.packet_prioritize(CHIEF, "ab", urgent=True)
    for ref, args, message in [
        ("ab", {"urgent": False, "seen_through": seen}, "changed"),
        ("cd", {"before": "ab", "seen_through": seen}, "changed"),
        ("ab", {"before": "pkt_ab"}, "before itself"),
        ("ab", {"before": "missing"}, "no packet"),
        ("ab", {}, "exactly one"),
        ("ab", {"urgent": False, "before": "cd"}, "exactly one"),
        ("ab", {"urgent": "false"}, "true or false"),
        ("ab", {"run_next": True}, "already urgent"),
        ("cd", {"run_next": 1}, "must be true"),
        ("cd", {"run_next": True, "before": "ab"}, "exactly one"),
        ("cd", {"run_next": True, "urgent": False}, "exactly one"),
    ]:
        with pytest.raises(HandleError, match=message):
            core.packet_prioritize(CHIEF, ref, **args)
    assert store.max_seq() == seen + 1


@pytest.mark.parametrize("event", [None, "packet_go", "packet_discuss", "packet_no_go", "packet_queued",
                                   "run_started", "pr_opened", "packet_merged", "packet_abandoned"])
def test_abandon_refuses_every_other_state(core, event):
    pid = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    if event:
        core.store.append(event, actor="test", subject=pid)
    before = core.store.max_seq()
    with pytest.raises(HandleError, match="only blocked or failed"):
        core.packet_abandon(SHAPER, pid, "Change the goal")
    assert core.store.max_seq() == before


@pytest.mark.parametrize("stop", ["run_blocked", "run_failed"])
def test_abandon_reopens_items_and_replacement_needs_a_decision(core, stop):
    items = [core.intake_add(CHIEF, text)["id"] for text in ("a", "b")]
    pid = propose(core, items)
    core.packet_decide(CHIEF, pid, "go")
    core.store.append(stop, actor="dispatcher", subject=pid)
    handle = core.packet_get(SHAPER, pid)["handle"]
    for reason in ("", " \t\n", None):
        with pytest.raises(HandleError, match="reason"):
            core.packet_abandon(SHAPER, handle, reason)
    assert not core.store.events(kinds=["packet_abandoned"])
    reason = "Justin's answer changes the acceptance check."
    result = core.packet_abandon(SHAPER, handle, reason)
    event, = core.store.events(kinds=["packet_abandoned"])
    assert (event.subject, event.actor, event.payload) == (pid, SHAPER.actor, {"reason": reason})
    assert result["seq"] == event.seq and result["state"] == "abandoned"
    assert [(i["id"], i["packet_id"]) for i in core.item_list(SHAPER, "open")["items"]] == [(i, pid) for i in items]

    revised = propose(core, items, body_md="Check the new behavior.", supersedes=handle)
    assert core.packet_get(CHIEF, revised)["supersedes"] == pid
    assert [p["id"] for p in core.status(CHIEF)["awaiting_decision"]] == [revised]
    assert core.packet_get(CHIEF, pid)["failure"] == reason
    core.packet_decide(CHIEF, revised, "no_go")
    assert core.packet_get(CHIEF, pid)["state"] == "abandoned"


@pytest.mark.parametrize("decision", [None, "discuss", "defer"])
def test_replace_and_restore_proposal(core, decision):
    keep, release, extra = [core.intake_add(CHIEF, t)["id"] for t in ("keep", "release", "extra")]
    old = propose(core, [keep, release], body_md="Original brief")
    if decision:
        core.packet_decide(CHIEF, old, decision, "Original note")
    before = core.packet_get(CHIEF, old)
    core.policy["max_pending_proposals"] = 1
    new = propose(core, [keep, extra], supersedes=before["handle"])
    assert core.packet_get(CHIEF, new)["supersedes"] == old
    assert core.packet_get(CHIEF, old)["replaced_by"] == new
    assert [p["id"] for p in core.status(CHIEF)["awaiting_decision"]] == [new]
    with pytest.raises(HandleError, match="abandoned"):
        core.packet_decide(CHIEF, old, "go")
    assert core.item_get(CHIEF, release)["state"] == "open"
    assert core.item_get(CHIEF, keep)["packet_id"] == new
    core.packet_decide(CHIEF, new, "discuss")
    core.packet_decide(CHIEF, new, "defer")
    assert core.packet_get(CHIEF, old)["state"] == "abandoned"
    result = core.packet_decide(CHIEF, new, "no_go")
    assert result["restored"] == before["handle"]
    restored = core.packet_get(CHIEF, old)
    for key in ("state", "discussion_owner", "body_md", "decision_note", "item_ids"):
        assert restored[key] == before[key]
    with pytest.raises(HandleError, match="changed"):
        core.packet_decide(CHIEF, old, "go", seen_through=before["updated_seq"])
    assert core.item_get(CHIEF, extra)["state"] == "open"
    assert all(core.item_get(CHIEF, i)["packet_id"] == old for i in [keep, release])
    assert core.store.verify() == []


def test_replacement_respects_split_siblings_and_restores_whole_coverage(core):
    item = core.intake_add(CHIEF, "Export")["id"]
    old = propose(core, [item])
    new = propose(core, [item], supersedes=old, partial_item_ids=[item])
    core.packet_decide(CHIEF, new, "no_go")
    core.packet_decide(CHIEF, old, "go")
    core.store.append("packet_merged", actor="harvester", subject=old)
    assert core.item_get(CHIEF, item)["state"] == "in_packet"

    shared = core.intake_add(CHIEF, "Import")["id"]
    left, right = [propose(core, [shared], partial_item_ids=[shared]) for _ in range(2)]
    with pytest.raises(HandleError, match="partial_item_ids"):
        propose(core, [shared], supersedes=left)
    new = propose(core, [shared], supersedes=left, partial_item_ids=[shared])
    core.packet_decide(CHIEF, new, "no_go")
    assert [l["packet_id"] for l in core.item_get(CHIEF, shared)["packet_links"]
            if l["retired_seq"] is None] == [left, right]


def test_restoration_leaves_reassigned_idea_with_new_owner(core):
    a, b = [core.intake_add(CHIEF, t)["id"] for t in ("one", "two")]
    old = propose(core, [a, b])
    new = propose(core, [a], supersedes=old)
    owner = propose(core, [b])
    assert core.packet_decide(CHIEF, new, "no_go")["moved_item_ids"] == [b]
    assert core.packet_get(CHIEF, old)["item_ids"] == [a]
    core.packet_decide(CHIEF, old, "go")
    assert core.item_get(CHIEF, b)["packet_id"] == owner
    assert core.store.verify() == []


def test_replacement_protects_dependencies_and_conditional_go(core):
    a, b = [core.intake_add(CHIEF, t)["id"] for t in ("one", "two")]
    old = propose(core, [a])
    propose(core, [b], builds_on=old)
    urgent = core.fast_track(CHIEF, "Export now", "Export", "S", "Export notes.")["packet_id"]
    seq = core.store.max_seq()
    for ref, error in [(old, "builds on"), (urgent, "conditional go")]:
        with pytest.raises(HandleError, match=error):
            propose(core, [a], supersedes=ref)
    assert core.store.max_seq() == seq


@pytest.mark.parametrize(("event", "state"), [(None, "approved"), ("run_started", "running"),
                                             ("packet_shelved", "shelved")])
def test_replacement_protects_decided_work(core, event, state):
    pid = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    item = core.intake_add(CHIEF, "b")["id"]
    core.packet_decide(CHIEF, pid, "go")
    if event:
        core.store.append(event, actor="test", subject=pid)
    for ref, error in [(pid, state), ("bad-ref", "no packet")]:
        with pytest.raises(HandleError, match=error):
            propose(core, [item], supersedes=ref)
    assert core.item_get(CHIEF, item)["state"] == "open"


def test_max_pending_proposals(core):
    core.policy["max_pending_proposals"] = 2
    items = [core.intake_add(CHIEF, str(i))["id"] for i in range(3)]
    propose(core, [items[0]])
    propose(core, [items[1]])
    assert core.shaper_context(SHAPER)["policy"]["may_propose"] is False
    with pytest.raises(HandleError, match="max_pending_proposals"):
        propose(core, [items[2]])


def test_defer_frees_slot_and_undefer_restores_the_brief_at_capacity(core):
    items = [core.intake_add(CHIEF, str(i))["id"] for i in range(6)]
    proposals = [propose(core, [item]) for item in items[:4]]
    pkt = propose(core, [items[4]], builds_on=proposals[0], wiki_refs=["export.md"], execution="attached")
    original = core.packet_get(CHIEF, pkt, full=True)
    assert core.shaper_context(SHAPER)["policy"]["may_propose"] is False
    with pytest.raises(HandleError, match="max_pending_proposals"):
        propose(core, [items[5]])

    parked = core.packet_decide(CHIEF, original["handle"], "defer", "After launch")
    event = core.store.events()[-1]
    assert (event.seq, event.ledger, event.kind, event.actor, event.subject, event.payload) == (
        parked["seq"], "decision", "packet_deferred", CHIEF.actor, pkt, {"note": "After launch"})
    ctx = core.shaper_context(SHAPER)
    packet, = [p for p in ctx["packets"] if p["state"] == "deferred"]
    assert packet["id"] == pkt and packet["decision_note"] == "After launch"
    assert ctx["policy"]["pending_proposals"] == 4 and ctx["policy"]["may_propose"]
    deferred = deepcopy(original)
    deferred["items"][0]["packet_links"][0]["state"] = "deferred"
    assert core.packet_get(CHIEF, pkt, full=True) == {**deferred, "state": "deferred", "decision_note": "After launch",
                                          "updated_seq": parked["seq"]}
    assert packet["item_ids"] == [items[4]] and core.item_get(CHIEF, items[4])["state"] == "in_packet"
    assert core.store.verify() == []
    before = core.store.max_seq()
    with pytest.raises(HandleError, match="deferred.*cannot be revised"):
        core.packet_revise(SHAPER, pkt, "New brief", "Edit", [items[5]])
    with pytest.raises(HandleError, match="deferred"):
        core.packet_abandon(SHAPER, pkt, "Retire it")
    assert core.store.max_seq() == before

    propose(core, [items[5]])
    assert core.shaper_context(SHAPER)["policy"]["may_propose"] is False
    restored = core.packet_decide(CHIEF, original["handle"], "undefer")
    assert restored["state"] == "proposed"
    assert core.store.events()[-1].kind == "packet_undeferred"
    assert core.shaper_context(SHAPER)["policy"]["pending_proposals"] == 6
    assert core.packet_get(CHIEF, pkt, full=True) == {**original, "updated_seq": restored["seq"]}
    with pytest.raises(HandleError, match="undefer requires deferred"):
        core.packet_decide(CHIEF, pkt, "undefer")
    assert core.store.verify() == []


@pytest.mark.parametrize("before_defer", ["proposed", "discuss", "flagged"])
def test_deferred_fast_lane_returns_for_justins_decision(core, before_defer):
    pkt = core.fast_track(CHIEF, "Export now", "Export", "S", "Export notes.")["packet_id"]
    if before_defer == "discuss":
        core.packet_decide(CHIEF, pkt, "discuss", "Which format?")
    elif before_defer == "flagged":
        core.packet_review(SHAPER, pkt, "flag", "Which format?")
    assert core.packet_decide(CHIEF, pkt, "defer")["state"] == "deferred"
    status = core.status(CHIEF)
    assert [p["id"] for p in status["deferred"]] == [pkt]
    assert not any(status[k] for k in ("awaiting_decision", "with_shaper", "in_discussion", "fast_lane_in_review"))
    core.packet_decide(CHIEF, pkt, "undefer")
    assert [p["id"] for p in core.status(CHIEF)["awaiting_decision"]] == [pkt]
    assert core.shaper_context(SHAPER)["urgent_to_review"] == []
    with pytest.raises(HandleError, match="no pending fast-lane review"):
        core.packet_review(SHAPER, pkt, "flag", "Stale review")


@pytest.mark.parametrize("discuss", [False, True])
def test_revise_pending_packet_absorbs_intake_and_replays(core, discuss):
    core.policy["max_pending_proposals"] = 1
    original, late, held = [core.intake_add(CHIEF, text)["id"] for text in ("Export notes", "CSV", "Include dates")]
    pkt = propose(core, [original])
    core.item_hold(SHAPER, held, "Waiting for export")
    if discuss:
        core.packet_decide(CHIEF, pkt, "discuss", note="include the date")
        status = core.status(CHIEF)
        assert [p["id"] for p in status["with_shaper"]] == [pkt]
        assert status["awaiting_decision"] == status["in_discussion"] == []
    proposal = core.packet_get(CHIEF, pkt)
    assert proposal["revised_seq"] is None
    revision = core.packet_revise(SHAPER, proposal["handle"], "Export dated notes as CSV.", "Same export",
                                  item_ids=[held, original, late])
    event, = core.store.events(kinds=["packet_revised"])
    assert event.subject == pkt and event.payload["added_item_ids"] == [held, late]
    assert event.seq == revision["seq"]
    # Another body-only revision retains all three items.
    revision = core.packet_revise(SHAPER, pkt, "Export notes as CSV with ISO dates.", "Clarify the date format")
    packet = core.packet_get(CHIEF, pkt)
    assert (packet["body_md"], packet["rationale"]) == ("Export notes as CSV with ISO dates.", "Clarify the date format")
    assert packet["state"] == revision["state"] == "proposed"
    assert packet["revised_seq"] == core.status(CHIEF)["awaiting_decision"][0]["revised_seq"] == revision["seq"]
    assert packet["item_ids"] == [original, held, late]
    assert {i["id"] for i in packet["items"] if i["state"] == "in_packet"} == {original, late, held}
    assert core.item_list(CHIEF)["items"] == []
    assert core.store.verify() == []
    core.store.rebuild_index()
    assert core.packet_get(CHIEF, pkt) == packet
    core.packet_decide(CHIEF, pkt, "no_go")
    assert {i["id"] for i in core.item_list(CHIEF, "open")["items"]} == {original, late, held}


@pytest.mark.parametrize("unavailable", ["in_packet", "subsumed"])
def test_revise_rejects_unavailable_items_atomically(core, unavailable):
    original, valid, invalid = [core.intake_add(CHIEF, text)["id"] for text in ("a", "b", "c")]
    pkt = propose(core, [original])
    if unavailable == "in_packet":
        propose(core, [invalid])
    else:
        core.item_subsume(SHAPER, invalid, valid, "Covered")
    before = core.packet_get(CHIEF, pkt)
    with pytest.raises(HandleError, match=unavailable):
        core.packet_revise(SHAPER, pkt, "new body", "why", [valid, invalid])
    assert not core.store.events(kinds=["packet_revised"])
    assert core.packet_get(CHIEF, pkt) == before
    assert core.item_get(CHIEF, valid)["state"] == "open"


@pytest.mark.parametrize("event", ["packet_no_go", "run_started", "pr_opened",
                                   "run_blocked", "run_failed", "packet_merged", "packet_abandoned"])
def test_revise_refuses_packets_outside_pre_start_states(core, event):
    pkt = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    core.store.append(event, subject=pkt, actor="test")
    before = core.store.max_seq()
    with pytest.raises(HandleError, match=core._packet(pkt)["state"]):
        core.packet_revise(SHAPER, pkt, "new body", "why", minor=True)
    assert core.store.max_seq() == before


@pytest.mark.parametrize("queued", [False, True])
def test_revise_after_go_requires_explicit_classification(core, queued):
    pkt = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    core.packet_decide(CHIEF, pkt, "go")
    if queued:
        core.store.append("packet_queued", subject=pkt, actor="dispatcher")
    before = core.store.max_seq()
    for invalid in (None, "false", 0):
        with pytest.raises(HandleError, match="set minor"):
            core.packet_revise(SHAPER, pkt, "new body", "why", minor=invalid)
    assert core.store.max_seq() == before


@pytest.mark.parametrize("discussion", ["flag", "discuss"])
def test_fast_lane_revision_needs_justins_go(core, discussion):
    pkt = core.fast_track(CHIEF, "Export now", "Export", "S", "Export notes.")["packet_id"]
    with pytest.raises(HandleError, match="packet_review"):
        core.packet_revise(SHAPER, pkt, "Export CSV.", "Use CSV")
    assert not core.store.events(kinds=["packet_revised"])
    if discussion == "flag":
        core.packet_review(SHAPER, pkt, "flag", "Which format?")
        assert [p["id"] for p in core.status(CHIEF)["in_discussion"]] == [pkt]
    else:
        core.packet_decide(CHIEF, pkt, "discuss", "Use CSV")
    core.packet_revise(SHAPER, pkt, "Export CSV.", "Use CSV")
    assert core.shaper_context(SHAPER)["urgent_to_review"] == []
    assert [p["id"] for p in core.status(CHIEF)["awaiting_decision"]] == [pkt]
    assert core.packet_decide(CHIEF, pkt, "go")["state"] == "approved"


def test_tension_open_checks_items(core):
    b = core.intake_add(CHIEF, "b")["id"]
    assert core.tension_open(SHAPER, "t", "body", [b])["id"].startswith("ten_")
    assert core.tension_open(SHAPER, "t", "body", [])["id"].startswith("ten_")
    with pytest.raises(HandleError):
        core.tension_open(SHAPER, "t", "body", ["itm_missing"])


def test_item_hold_and_subsume(core):
    old = core.intake_add(CHIEF, "old idea")["id"]
    new = core.intake_add(CHIEF, "newer idea")["id"]
    core.item_hold(SHAPER, old, "wait for design")
    assert core._item(old)["state"] == "held"
    core.item_subsume(SHAPER, old, new, "newer covers it")
    item = core._item(old)
    assert (item["state"], item["subsumed_by"]) == ("subsumed", new)
    with pytest.raises(HandleError):
        core.item_hold(SHAPER, old, "again")
    with pytest.raises(HandleError):
        core.item_subsume(SHAPER, new, new, "self")


def test_timed_and_legacy_holds_in_shaper_context(core):
    now = datetime(2026, 12, 10, 15, tzinfo=UTC)
    core.clock = lambda: now
    timed = core.intake_add(CHIEF, "Revisit exports", labels=["export"])["id"]
    record = core.intake_add(CHIEF, "Keep the decision")["id"]
    core.store.append("item_held", actor=SHAPER.actor, subject=record, payload={"reason": "decision record"})
    hold = core.item_hold(CHIEF, timed, "Wait for launch", revisit_after_days=7)
    deadline = "2026-12-17T15:00:00.000000Z"
    assert hold["revisit_at"] == deadline
    event = core.store.events(after=hold["seq"] - 1)[0]
    assert (event.kind, event.actor, event.payload) == (
        "item_held", CHIEF.actor, {"reason": "Wait for launch", "revisit_at": deadline, "revisit_kind": "explicit"})
    assert core.item_get(CHIEF, timed)["revisit_at"] == deadline
    assert [i["revisit_at"] for i in core.item_list(CHIEF, state="held")["items"]] == [deadline, None]

    now += timedelta(days=7) - timedelta(microseconds=1)
    core.store.rebuild_index()
    before = core.shaper_context(SHAPER)
    assert before["held_not_due"] == 1
    legacy, = before["open_items"]
    assert (legacy["id"], legacy["due"], legacy["revisit_at"]) == (record, True, None)
    assert all(e["subject"] != timed for e in before["new_events"])

    now += timedelta(microseconds=1)
    after = core.shaper_context(SHAPER)
    assert after["held_not_due"] == 0
    assert [(i["id"], i["due"], i["revisit_at"]) for i in after["open_items"]] == [
        (timed, True, deadline), (record, True, None)]
    assert after["open_items"][0]["updated_seq"] == hold["seq"]
    assert core.store.verify() == []


@pytest.mark.parametrize("caller", [CHIEF, SHAPER])
def test_hold_uses_instance_interval_unless_overridden(core, caller):
    core.clock = lambda: datetime(2026, 12, 10, 15, tzinfo=UTC)
    item = core.intake_add(CHIEF, "Brainstorm")["id"]
    assert core.item_hold(caller, item, "Keep")["revisit_at"] == "2026-12-20T15:00:00.000000Z"
    core.policy["hold_revisit_days"] = 2
    assert core.item_hold(caller, item, "Sooner")["revisit_at"] == "2026-12-12T15:00:00.000000Z"
    assert core.item_hold(caller, item, "After review", 5)["revisit_at"] == "2026-12-15T15:00:00.000000Z"


@pytest.mark.parametrize("starting_state", ["open", "held", "due"])
def test_drop_retires_item_and_preserves_elapsed_notice(core, starting_state):
    now = datetime(2026, 12, 10, tzinfo=UTC)
    core.clock = lambda: now
    item = core.intake_add(CHIEF, "Archive exports", labels=["someday"])["id"]
    if starting_state != "open":
        core.item_hold(SHAPER, item, "After launch", 2)
    if starting_state == "due":
        now += timedelta(days=2)
    reason = "The project no longer needs exports"
    result = core.item_drop(CHIEF, item, reason)
    event, = core.store.events(kinds=["item_dropped"])
    assert (event.seq, event.subject, event.actor, event.payload) == (result["seq"], item, CHIEF.actor, {"reason": reason})
    core.store.rebuild_index()
    detail = core.item_get(CHIEF, item)
    assert (detail["state"], detail["note"], detail["revisit_at"]) == ("dropped", reason, None)
    assert core.item_list(CHIEF)["items"] == []
    entry, = core.item_list(CHIEF, state="dropped", label="someday", full=True)["items"]
    assert (entry["id"], entry["note"]) == (item, reason)
    context = core.shaper_context(SHAPER)
    assert context["open_items"] == context["new_events"] == []
    assert context["held_not_due"] == 0
    now += timedelta(days=10)
    status = core.status(CHIEF)
    assert status["items"]["open"] == status["items"]["held"] == 0
    assert [notice["reason"] for notice in status["holds_due_since_last_look"]] == (
        ["After launch"] if starting_state == "due" else [])
    with pytest.raises(HandleError, match="dropped"):
        core.item_hold(CHIEF, item, "Reopen")
    with pytest.raises(HandleError, match="dropped"):
        propose(core, [item])
    assert core.store.verify() == []


def test_drop_requires_reason_and_live_intake(core):
    older, newer = (core.intake_add(CHIEF, text)["id"] for text in ("Old export", "Export"))
    with pytest.raises(HandleError, match="reason"):
        core.item_drop(CHIEF, older, "   ")
    core.item_subsume(SHAPER, older, newer, "Same work")
    propose(core, [newer])
    for item, state in [(older, "subsumed"), (newer, "in_packet")]:
        with pytest.raises(HandleError, match=state):
            core.item_drop(CHIEF, item, "Obsolete")
    assert core.store.events(kinds=["item_dropped"]) == []


def test_chief_sees_elapsed_holds_once_even_after_shaping(core):
    now = datetime(2026, 12, 10, tzinfo=UTC)
    core.clock = lambda: now
    item = core.intake_add(CHIEF, "Review exports")["id"]
    hold = core.item_hold(SHAPER, item, "Wait for launch", 1)
    assert core.status(CHIEF)["holds_due_since_last_look"] == []
    now += timedelta(days=1)
    notice = {"id": item, "text": "Review exports", "reason": "Wait for launch", "revisit_at": hold["revisit_at"],
              "revisit_kind": "interval", "release": {"trigger": "interval", "prerequisites": []}}
    before = core.store.max_seq()
    assert core.status(CHIEF, peek=True)["holds_due_since_last_look"] == [notice]
    assert core.store.max_seq() == before
    core.item_hold(SHAPER, item, "Check launch results", 3)
    assert core.shaper_context(SHAPER)["held_not_due"] == 1
    assert "holds_due_since_last_look" not in core.status(SHAPER)
    core.store.rebuild_index()
    assert core.status(CHIEF)["holds_due_since_last_look"] == [notice]
    assert core.status(CHIEF)["holds_due_since_last_look"] == []

    # Changing a hold before its deadline cancels the old reminder.
    core.item_hold(CHIEF, item, "Keep for the record")
    now += timedelta(days=3)
    assert core.status(CHIEF)["holds_due_since_last_look"] == []
    assert core.item_get(CHIEF, item)["revisit_at"] == "2026-12-21T00:00:00.000000Z"


@pytest.mark.parametrize("days", [0, -1, True, 1.5, 10**10])
def test_reject_invalid_revisit_time(core, days):
    item = core.intake_add(CHIEF, "Review exports")
    with pytest.raises(HandleError, match="revisit_after_days"):
        core.item_hold(CHIEF, item["id"], "Wait", days)
    assert core.store.max_seq() == item["seq"]


def test_packet_and_subsume_clear_hold_deadlines(core):
    now = datetime(2026, 12, 10, tzinfo=UTC)
    core.clock = lambda: now
    first, extra, obsolete = [core.intake_add(CHIEF, text)["id"] for text in ("Export", "CSV", "Old format")]
    for item in (first, extra, obsolete):
        core.item_hold(SHAPER, item, "Review after launch", 1)
    packet = propose(core, [first])
    core.packet_revise(SHAPER, packet, "Support CSV", "Same export", item_ids=[extra])
    core.item_subsume(SHAPER, obsolete, extra, "Covered by CSV")
    core.packet_decide(CHIEF, packet, "no_go")
    now += timedelta(days=1)
    assert core.status(CHIEF)["holds_due_since_last_look"] == []
    assert [(i["id"], i["revisit_at"]) for i in core.shaper_context(SHAPER)["open_items"]] == [
        (first, None), (extra, None)]
    assert core.item_get(CHIEF, obsolete)["revisit_at"] is None
    assert core.store.verify() == []


# -- wiki -------------------------------------------------------------------------


def test_wiki_cycle(core):
    assert core.wiki_read(CHIEF)["exists"] is False
    pkt = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    merged = core.store.append(
        "packet_merged", actor="harvester", subject=pkt,
        payload={"wiki_delta": [{"page": "decisions.md", "change": "x"}]},
    )
    pending = core.wiki_pending(COMPACTOR)["deltas"]
    assert [p["seq"] for p in pending] == [merged.seq]
    assert pending[0]["wiki_delta"][0]["page"] == "decisions.md"

    core.wiki_write(COMPACTOR, "index.md", "# Alpha\n", [merged.seq])
    core.wiki_mark_ingested(COMPACTOR, [merged.seq])
    assert core.wiki_pending(COMPACTOR) == {"deltas": [], "gaps": []}
    assert core.wiki_read(CHIEF)["content"] == "# Alpha\n"
    assert core.shaper_context(SHAPER)["wiki_index"]["content"] == "# Alpha\n"
    with pytest.raises(HandleError):
        core.wiki_mark_ingested(COMPACTOR, [merged.seq])  # no longer pending
    for bad in ("/etc/x.md", "../x.md", "notes.txt"):
        with pytest.raises(HandleError):
            core.wiki_write(COMPACTOR, bad, "c", [])


def test_index_still_matches_replay_after_handles(core):
    test_wiki_cycle(core)
    assert core.store.verify() == []


# -- wiki gaps ---------------------------------------------


def test_wiki_gap_flow(core):
    gap = core.wiki_gap(CHIEF, "where lookups are stored", "spikes/x/reader-ledger.ts", page="architecture/reader.md")
    core.wiki_gap(SHAPER, "which slices are built", "design/delivery.md")
    pending = core.wiki_pending(COMPACTOR)["gaps"]
    assert [g["page"] for g in pending] == ["architecture/reader.md", ""]
    assert pending[0]["actor"] == "human:chief"
    stats = core.status(CHIEF)["wiki_gaps"]
    assert stats["open"] == 2 and stats["reported_by_day"][0]["reported"] == 2

    core.wiki_mark_ingested(COMPACTOR, [gap["seq"]])
    assert len(core.wiki_pending(COMPACTOR)["gaps"]) == 1
    assert core.status(CHIEF)["wiki_gaps"]["open"] == 1
    with pytest.raises(HandleError):
        core.wiki_gap(CHIEF, "", "x")
    assert core.store.verify() == []


# -- execution, fast lane, runs ---------------------------------------------------


def test_attached_label_requires_attached_proposal_but_allows_go_override(core):
    item = core.intake_add(CHIEF, "Try layouts", labels=[" Attached "])["id"]
    with pytest.raises(HandleError, match=item) as error:
        propose(core, [item])
    assert 'execution="attached"' in str(error.value)
    assert "route" not in str(error.value)
    assert not core.store.events(kinds=["packet_proposed"])

    pkt = propose(core, [item], execution="attached")
    assert core.packet_get(CHIEF, pkt)["execution"] == "attached"
    core.packet_decide(CHIEF, pkt, "go", execution="handoff")
    assert core.packet_get(CHIEF, pkt)["execution"] == "handoff"


def test_attached_label_can_be_toggled_before_shaping(core):
    plain = core.intake_add(CHIEF, "Export")["id"]
    preview = core.intake_add(CHIEF, "Preview", labels=["attached-files"])["id"]
    core.item_label(CHIEF, preview, add=[" ATTACHED "])
    with pytest.raises(HandleError, match=preview) as error:
        propose(core, [plain, preview])
    assert plain not in str(error.value)

    core.item_label(CHIEF, preview, remove=["Attached"])
    pkt = propose(core, [plain, preview])
    assert core.packet_get(CHIEF, pkt)["execution"] == "handoff"


@pytest.mark.parametrize("minor", [None, True, False])
def test_revise_checks_attached_label_only_on_new_items(core, minor):
    original = core.intake_add(CHIEF, "Export")["id"]
    handoff = propose(core, [original])
    core.item_label(CHIEF, original, add=["attached"])
    core.packet_revise(SHAPER, handoff, "Export CSV", "Clarify format", [original])
    assert core.packet_get(CHIEF, handoff)["execution"] == "handoff"

    attached = propose(core, [core.intake_add(CHIEF, "Design")["id"]], execution="attached")
    if minor is not None:
        for pkt in (handoff, attached):
            core.packet_decide(CHIEF, pkt, "go")
    additions = [core.intake_add(CHIEF, text, labels=["attached"])["id"] for text in ("Preview", "Layout")]
    before = core.store.max_seq()
    with pytest.raises(HandleError) as error:
        core.packet_revise(SHAPER, handoff, "Add preview", "Related", additions, minor=minor)
    assert all(item in str(error.value) for item in additions)
    assert core.store.max_seq() == before

    core.packet_revise(SHAPER, attached, "Add preview", "Related", additions, minor=minor)
    assert core.packet_get(CHIEF, attached)["item_ids"][1:] == additions


def test_execution_suggested_then_overridden(core):
    a = core.intake_add(CHIEF, "a")["id"]
    pkt = propose(core, [a], execution="attached")
    assert core._packet(pkt)["execution"] == "attached"
    core.packet_decide(CHIEF, pkt, "go", execution="handoff")
    assert core._packet(pkt)["execution"] == "handoff"
    with pytest.raises(HandleError):
        propose(core, [core.intake_add(CHIEF, "b")["id"]], execution="sometimes")


def test_rejected_notes_reach_the_shaper(core):
    pkt = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    core.packet_decide(CHIEF, pkt, "no-go", note="not while the wall is changing")
    rejected = core.shaper_context(SHAPER)["recently_rejected"]
    assert rejected[0]["id"] == pkt and rejected[0]["decision_note"] == "not while the wall is changing"


@pytest.mark.parametrize("verdict,state", [("clear", "approved"), ("flag", "discuss")])
def test_fast_lane(core, verdict, state):
    out = core.fast_track(CHIEF, "fix the typo on the ticket now", "Fix ticket typo", "S", "## Goal\nx", "attached")
    pkt = out["packet_id"]
    status = core.status(CHIEF)
    assert [p["id"] for p in status["fast_lane_in_review"]] == [pkt]
    assert status["awaiting_decision"] == []
    assert core.store.events()[-1].seq == out["seq"]
    assert [p["id"] for p in core.shaper_context(SHAPER)["urgent_to_review"]] == [pkt]

    core.packet_review(SHAPER, pkt, verdict, "checked against in-flight work")
    p = core._packet(pkt)
    assert (p["state"], p["review_note"], p["execution"]) == (state, "checked against in-flight work", "attached")
    assert core.shaper_context(SHAPER)["urgent_to_review"] == []
    with pytest.raises(HandleError):
        core.packet_review(SHAPER, pkt, "clear", "again")
    assert core.store.verify() == []


def test_review_only_for_urgent(core):
    pkt = propose(core, [core.intake_add(CHIEF, "a")["id"]])
    with pytest.raises(HandleError):
        core.packet_review(SHAPER, pkt, "clear", "n")


def test_run_stats(core):
    core.store.append("run_recorded", actor="shaper:run_1", subject="", payload={
        "run_id": "run_1", "role": "shaper", "cost_usd": 0.12, "input_tokens": 100,
        "cache_read_tokens": 50, "output_tokens": 20, "num_turns": 7, "exit_code": 0,
    })
    runs = core.status(CHIEF)["runs"]
    assert runs["recent"][0]["run_id"] == "run_1"
    assert runs["totals_by_role"] == [{"role": "shaper", "runs": 1, "cost_usd": 0.12, "input_tokens": 150, "output_tokens": 20, "code_reads": None}]


# -- packet handles ----------------------------------------------------------------


def test_short_handle_extends_only_on_collision():
    from shape_manipulator.ids import is_handle, short_handle

    assert short_handle("pkt_01J0000000000000000000ABK7", set()) == "k7"
    assert short_handle("pkt_01J0000000000000000000ABK7", {"k7"}) == "bk7"
    assert short_handle("pkt_01J0000000000000000000ABK7", {"k7", "bk7"}) == "abk7"
    assert is_handle("k7") and not is_handle("k") and not is_handle("K7") and not is_handle("ku")


def test_packets_are_addressed_by_handle_exactly(core):
    a, b = core.intake_add(CHIEF, "a")["id"], core.intake_add(CHIEF, "b")["id"]
    out = core.packet_propose(SHAPER, title="Settings refactor", size="S", body_md="x", item_ids=[a], rationale="r")
    other = propose(core, [b])
    h = out["handle"]
    assert len(h) == 2 and core.packet_get(CHIEF, h)["id"] == out["id"]
    assert core.status(CHIEF)["awaiting_decision"][0]["handle"] == h
    assert core.packet_get(CHIEF, h)["handle"] != core.packet_get(CHIEF, other)["handle"]

    decided = core.packet_decide(CHIEF, h.upper(), "go")
    assert (decided["id"], decided["handle"], decided["title"]) == (out["id"], h, "Settings refactor")
    assert core.store.events()[-1].subject == out["id"]  # the log always names the full id
    for ref in (h[0], out["id"][:10], "Settings refactor", "1"):
        with pytest.raises(HandleError):
            core.packet_get(CHIEF, ref)


def test_handle_collision_lengthens_the_new_packet_only():
    store = Store(":memory:")
    first, second = "pkt_01J000000000000000000AAK7", "pkt_01J000000000000000000BBK7"
    for pid in (first, second):
        store.append("packet_proposed", actor="shaper", subject=pid,
                     payload={"title": pid, "size": "S", "body_md": "x", "item_ids": [], "rationale": "r"})
    handles = lambda: dict(store.query("SELECT id, handle FROM packets"))  # noqa: E731
    assert handles() == {first: "k7", second: "bk7"}
    store.rebuild_index()
    assert handles() == {first: "k7", second: "bk7"}  # replay gives the same handles


def test_recorded_handle_is_kept_and_a_taken_one_is_replaced():
    store = Store(":memory:")
    store.append("packet_proposed", actor="shaper", subject="pkt_01J000000000000000000AAK7",
                 payload={"handle": "zz", "title": "t", "size": "S", "body_md": "x", "item_ids": [], "rationale": "r"})
    store.append("packet_proposed", actor="shaper", subject="pkt_01J000000000000000000AAQ4",
                 payload={"handle": "zz", "title": "t", "size": "S", "body_md": "x", "item_ids": [], "rationale": "r"})
    assert [r[0] for r in store.query("SELECT handle FROM packets ORDER BY created_seq")] == ["zz", "q4"]


@pytest.mark.parametrize(("handle", "caller"), [("run_steer", SHAPER), ("guidance_add", CHIEF)])
def test_steer_requires_the_dispatcher_owned_handoff_turn(core, handle, caller):
    item = core.intake_add(CHIEF, "label")["id"]
    pid = propose(core, [item])
    def steer(message="Use the current label.", packet=pid):
        return core.call(caller, handle, packet_id=packet, message=message)
    with pytest.raises(HandleError, match="running"):
        steer()
    def record(kind, **payload):
        core.store.append(kind, actor="dispatcher", subject=pid, payload=payload)
    record("run_started", run_id="r", harness="codex")
    with pytest.raises(HandleError, match="no recorded thread"):
        steer()
    record("run_started", run_id="r", thread_id="t", harness="claude")
    with pytest.raises(HandleError, match="Codex app-server hand-off .*claude"):
        steer()
    record("run_started", run_id="r", thread_id="t", harness="codex")
    if caller == SHAPER:
        with pytest.raises(HandleError, match="no active Codex app-server turn"):
            steer()
    record("run_steering_opened", run_id="r", turn_id="turn")
    with pytest.raises(HandleError, match="non-empty"):
        steer("   ")
    record("run_joined", thread_id="t")
    with pytest.raises(HandleError, match="joined"):
        steer()
    attached = propose(core, [core.intake_add(CHIEF, "preview")["id"]], execution="attached")
    core.store.append("run_started", actor="dispatcher", subject=attached, payload={"run_id": "ra", "thread_id": "ta"})
    with pytest.raises(HandleError, match="attached"):
        steer(packet=attached)
    assert not core.store.events(kinds=["run_steer_requested"])
