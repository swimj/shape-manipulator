"""Headless role runs: planning, the has-work check and the lock. No real claude is launched."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from shape_manipulator import agents
from shape_manipulator.activity import recent_activity
from shape_manipulator.config import Config
from shape_manipulator.core import Caller, Core
from shape_manipulator.store import Store, utc_iso


REVIEW_INSTRUCTION = agents.PR_INSTRUCTION + "\n\n" + agents.CHECK_INSTRUCTION + "\n\nOpen your PR against `main` and leave it for a human to review and merge.\n"


def cfg(**project) -> Config:
    return Config(tokens={"shaper": "t"}, project={"name": "demo", **project})


def test_shaper_without_repo_has_only_sm_tools(tmp_path):
    plan = agents.plan_shaper(cfg(), tmp_path)
    assert plan.cwd == tmp_path
    assert plan.argv[plan.argv.index("--tools") + 1] == ""
    assert plan.argv[plan.argv.index("--allowedTools") + 1 : plan.argv.index("--output-format")] == ["mcp__sm"]
    assert "--restricted" in plan.argv and "--strict-mcp-config" in plan.argv
    prompt = plan.argv[plan.argv.index("--append-system-prompt") + 1]
    assert "**demo**" in prompt and "Without a checkout" in prompt and "{" not in prompt.split("```")[0]
    assert "Product" in prompt and "Release vision" in prompt
    assert plan.run_id in str(plan.log_path) and plan.task == agents.SHAPER_TASK
    assert not (tmp_path / "chief-code").exists() and not (tmp_path / "shaper-code").exists()


def test_shaper_dry_run_previews_checkout_and_read_tools_without_fetching(tmp_path):
    plan = agents.plan_shaper(cfg(repo_path=str(tmp_path / "repo")), tmp_path, dry_run=True)
    assert plan.cwd == tmp_path / "shaper-code" and not plan.cwd.exists()
    assert plan.argv[plan.argv.index("--tools") + 1] == "Read,Grep,Glob"
    allowed = plan.argv[plan.argv.index("--allowedTools") + 1 : plan.argv.index("--output-format")]
    assert set(allowed) == {"Read", "Grep", "Glob", "mcp__sm"}
    assert "wiki_gap" in plan.argv[plan.argv.index("--append-system-prompt") + 1]


def test_has_work_ignores_own_events():
    store = Store(":memory:")
    assert not agents.has_work(store, "shaper")
    store.append("item_added", actor="human:chief", subject="itm_1", payload={"text": "x"})
    assert agents.has_work(store, "shaper")
    store.set_cursor("shaper", 1)
    store.append("tension_opened", actor="shaper:run_1", subject="ten_1", payload={})
    assert not agents.has_work(store, "shaper")


@pytest.mark.parametrize("kind", ["packet_discuss", "tension_resolved", "run_blocked"])
def test_strong_signals_wait_only_for_spacing(kind):
    store = Store(":memory:")
    policy = Config().policy
    last = datetime(2026, 11, 27, tzinfo=UTC)
    store.append("run_recorded", actor="shaper:r", subject="", ts=last.isoformat(), payload={"role": "shaper"})
    five_later = last + timedelta(minutes=5)
    event = store.append(kind, actor="human:chief", subject="subject", ts=five_later.isoformat())
    assert not agents.should_shape(store, policy, now=five_later)
    assert agents.should_shape(store, policy, now=last + timedelta(minutes=15))
    assert agents.should_shape(store, {**policy, "shaper_min_spacing_minutes": 5}, now=five_later)
    store.set_cursor("shaper", event.seq)
    assert not agents.should_shape(store, policy, now=last + timedelta(hours=1))


def test_only_explicit_requests_override_spacing():
    store = Store(":memory:")
    policy = Config().policy
    store.append("run_recorded", actor="shaper:r", subject="", payload={"role": "shaper"})
    core = Core(store)
    chief = Caller.for_role("chief")
    tension = core.tension_open(Caller.for_role("shaper"), "Format?", "CSV or JSON?", [])
    core.tension_resolve(chief, tension["id"], "CSV")
    # Upgraded logs can still contain a pending implicit request from the old handle.
    store.append("shape_requested", actor=chief.actor, subject=tension["id"])
    assert not agents.should_shape(store, policy)
    request = core.request_shape(chief)
    assert agents.should_shape(store, policy)
    store.set_cursor("shaper", request["seq"])
    assert not agents.should_shape(store, policy)


def test_timed_hold_wakes_once_at_spacing_even_if_it_matures_during_a_pass():
    store = Store(":memory:")
    now = datetime(2026, 12, 10, tzinfo=UTC)
    core = Core(store, clock=lambda: now)
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    item = store.append("item_added", actor=chief.actor, subject="itm_exports", payload={"text": "Review exports"},
                        ts="2026-12-10T00:00:00.000000Z").subject
    core.item_hold(chief, item, "Wait", revisit_after_days=1)
    assert not agents.should_shape(store, core.policy, now=now + timedelta(hours=23))
    assert not agents.has_work(store, "shaper", now=now + timedelta(hours=23))
    before = core.shaper_context(shaper)
    now += timedelta(days=1)
    core.run_complete(shaper, "shaper", before["through_seq"])
    store.append("run_recorded", actor="shaper:r", subject="", ts=now.isoformat(), payload={"role": "shaper"})
    last_event = store.max_seq()
    assert not agents.should_shape(store, core.policy, now=now)
    now += timedelta(minutes=core.policy["shaper_min_spacing_minutes"])
    assert agents.should_shape(store, core.policy, now=now)
    assert store.max_seq() == last_event

    # The chief and an interrupted shaping pass can observe the deadline first.
    assert core.status(chief)["holds_due_since_last_look"][0]["id"] == item
    assert not agents.has_work(store, "shaper", now=now)  # custodial checks use the spaced deadline signal
    context = core.shaper_context(shaper)
    assert agents.should_shape(store, core.policy, now=now)
    core.run_complete(shaper, "shaper", context["through_seq"])
    assert not agents.should_shape(store, core.policy, now=now + timedelta(days=1))
    assert len(store.events(kinds=["item_revisit_due"])) == 1


def test_intake_wakes_by_item_age_and_keeps_younger_intake_visible():
    store = Store(":memory:")
    now = datetime(2026, 11, 27, tzinfo=UTC)
    core = Core(store, clock=lambda: now)
    shaper = Caller.for_role("shaper")
    for name, minutes in (("old", 70), ("young", 10)):
        store.append("item_added", actor="human:chief", subject=name, ts=utc_iso(now - timedelta(minutes=minutes)))
    assert agents.should_shape(store, core.policy, now=now)
    context = core.shaper_context(shaper)
    assert [(i["id"], i["eligible"]) for i in context["open_items"]] == [("old", True), ("young", False)]
    core.run_complete(shaper, "shaper", context["through_seq"])
    store.append("item_added", actor="human:chief", subject="new arrival", ts=utc_iso(now))
    assert not agents.should_shape(store, core.policy, now=now)


def test_young_item_behind_cursor_wakes_once_even_if_it_matures_during_the_pass(tmp_path):
    store = Store(tmp_path / "state.db")
    now = datetime(2026, 11, 27, tzinfo=UTC)
    core = Core(store, clock=lambda: now, policy={"shaper_quiet_minutes": 10})
    shaper = Caller.for_role("shaper")
    item = store.append("item_added", actor="human:chief", subject="idea", ts=utc_iso(now))
    now += timedelta(minutes=10) - timedelta(microseconds=1)
    assert not agents.should_shape(store, core.policy, now=now)
    before = core.shaper_context(shaper)
    assert before["open_items"][0]["eligible"] is False
    now += timedelta(microseconds=1)
    store.close()
    store = Store(tmp_path / "state.db")
    core = Core(store, clock=lambda: now, policy={"shaper_quiet_minutes": 10})
    core.run_complete(shaper, "shaper", before["through_seq"])
    assert store.get_cursor("shaper") >= item.seq
    assert agents.should_shape(store, core.policy, now=now)
    ready = core.shaper_context(shaper)
    assert ready["open_items"][0]["eligible"] is True
    assert agents.should_shape(store, core.policy, now=now)  # An interrupted read leaves the wake pending.
    core.run_complete(shaper, "shaper", ready["through_seq"])
    assert not agents.should_shape(store, core.policy, now=now + timedelta(days=1))


def test_explicit_request_admits_young_intake_for_that_pass():
    store = Store(":memory:")
    now = datetime(2026, 11, 27, tzinfo=UTC)
    core = Core(store, clock=lambda: now)
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    store.append("item_added", actor=chief.actor, subject="young", ts=utc_iso(now))
    store.append("shape_requested", actor=chief.actor, subject="ten_legacy")
    assert not core.shaper_context(shaper)["open_items"][0]["eligible"]
    core.request_shape(chief)
    context = core.shaper_context(shaper)
    assert context["open_items"][0]["eligible"]
    core.run_complete(shaper, "shaper", context["through_seq"])
    store.append("item_added", actor=chief.actor, subject="later", ts=utc_iso(now + timedelta(minutes=5)))
    now += timedelta(minutes=20)
    ordinary = core.shaper_context(shaper)
    assert [i["eligible"] for i in ordinary["open_items"]] == [False, False]
    core.run_complete(shaper, "shaper", ordinary["through_seq"])
    now += timedelta(minutes=40)
    assert not agents.should_shape(store, core.policy, now=now)
    assert [i["eligible"] for i in core.shaper_context(shaper)["open_items"]] == [True, False]
    assert agents.should_shape(store, core.policy, now=now + timedelta(minutes=5))


def test_existing_shaper_cursor_uses_recorded_start_for_intake_age():
    store = Store(":memory:")
    start = datetime(2026, 11, 27, tzinfo=UTC)
    for item, minutes in (("already old", 60), ("young at start", 30)):
        store.append("item_added", actor="human:chief", subject=item, ts=utc_iso(start - timedelta(minutes=minutes)))
    store.set_cursor("shaper", store.max_seq())
    store.append("run_recorded", actor="shaper:r", subject="", ts=utc_iso(start + timedelta(minutes=10)),
                 payload={"role": "shaper", "duration_s": 600, "exit_code": 0})
    assert not agents.should_shape(store, Config().policy, now=start + timedelta(minutes=29))
    assert agents.should_shape(store, Config().policy, now=start + timedelta(minutes=30))


@pytest.mark.parametrize("already_seen", [False, True])
def test_fast_track_review_ignores_cursor_and_spacing(already_seen):
    store = Store(":memory:")
    core = Core(store)
    packet = core.fast_track(Caller.for_role("chief"), "fix typo", "Typo", "S", "Fix typo.")
    store.append("run_recorded", actor="shaper:r", subject="", payload={"role": "shaper"})
    if already_seen:
        store.set_cursor("shaper", store.max_seq())
    assert agents.should_shape(store, core.policy)
    core.packet_review(Caller.for_role("shaper"), packet["packet_id"], "flag", "Wrong spelling")
    assert not agents.should_shape(store, core.policy)
    # The fast-track capture has its own review signal.
    assert not agents.should_shape(store, {**core.policy, "shaper_quiet_minutes": 0, "shaper_min_spacing_minutes": 0})


def test_blocked_handoff_remains_due_until_it_has_a_tension():
    store = Store(":memory:")
    core = Core(store)
    p = store.append("packet_proposed", actor="shaper:r", subject="pkt_abc")
    blocked = store.append("run_blocked", actor="dispatcher:r", subject=p.subject,
                           payload={"thread_id": "t", "worktree": "/wt", "question": "Which format?"})
    store.set_cursor("shaper", blocked.seq)
    assert agents.should_shape(store, core.policy)
    core.tension_open(Caller.for_role("shaper"), "Format?", packet_id=p.subject)
    assert not agents.should_shape(store, core.policy)


def test_lock_is_exclusive(tmp_path):
    with agents.locked(tmp_path, "shaper"):
        with pytest.raises(agents.LockBusy):
            with agents.locked(tmp_path, "shaper"):
                pass
    with agents.locked(tmp_path, "shaper"):
        pass


def test_implementer_codex_exec_gets_brief_and_merge_instruction(tmp_path):
    c = Config(project={"name": "demo"})
    c.agents["implementer"] = [
        "codex", "exec", "--worktree", "-s", "workspace-write",
        "-c", "sandbox_workspace_write.network_access=true", "--json", "-o", "{last_message}", "-",
    ]
    packet = {"id": "pkt_1", "title": "T", "body_md": "## Goal\nx", "decision_note": "one commit"}
    plan = agents.plan_implementer(c, tmp_path, packet, tmp_path / "repo")
    assert plan.argv[:3] == ["codex", "exec", "--worktree"]
    assert "sandbox_workspace_write.network_access=true" in plan.argv
    assert plan.cwd == tmp_path / "repo" and plan.env == {} and plan.use_mcp is False
    assert plan.task == "# T\n\n## Goal\nx\n\none commit\n\n" + REVIEW_INSTRUCTION
    assert str(plan.last_message_path) in plan.argv


def test_implementer_claude_alternative(tmp_path):
    c = Config(project={"name": "demo"})
    c.agents["implementer"] = ["claude", "-p", "-w", "sm-{packet_id}", "--mcp-config", "{mcp_config}"]
    plan = agents.plan_implementer(c, tmp_path, {"id": "pkt_1", "title": "T", "body_md": "b"}, tmp_path)
    assert plan.argv[3] == "sm-pkt_1" and plan.argv[-1] == str(plan.mcp_path)
    assert plan.task == "# T\n\nb\n\n" + REVIEW_INSTRUCTION
    assert not plan.use_mcp


def test_parse_codex_jsonl():
    out = "\n".join([
        '{"type":"thread.started","thread_id":"t"}',
        '{"type":"item.completed","item":{"type":"agent_message","text":"working"}}',
        '{"type":"item.completed","item":{"type":"agent_message","text":"## Summary\\ndone"}}',
        '{"type":"turn.completed","usage":{"input_tokens":1000,"cached_input_tokens":900,"output_tokens":50}}',
        "not json",
    ])
    text, usage = agents.parse_codex_jsonl(out)
    assert text == "## Summary\ndone"
    assert usage == {"input_tokens": 100, "cache_read_tokens": 900, "output_tokens": 50, "num_turns": 1}
    assert agents.parse_output(["codex", "exec"], out)[0] == text


def test_live_log_streams_harness_output(tmp_path):
    """A fake harness prints codex-style JSONL; the log is readable and the result parsed."""
    script = tmp_path / "fake_codex"
    script.write_text(
        "#!/bin/sh\n"
        "cat > /dev/null\n"
        "echo '{\"type\":\"item.completed\",\"item\":{\"type\":\"command_execution\",\"command\":\"npm test\",\"exit_code\":0}}'\n"
        "echo '{\"type\":\"item.completed\",\"item\":{\"type\":\"agent_message\",\"text\":\"## Summary\\\\ndone\"}}'\n"
        "echo '{\"type\":\"turn.completed\",\"usage\":{\"input_tokens\":10,\"cached_input_tokens\":4,\"output_tokens\":3}}'\n"
        "echo oops >&2\n"
    )
    script.chmod(0o755)
    c = Config(tokens={"implementer": "t"}, project={"name": "demo"})
    plan = agents.RunPlan("implementer", "run_x", tmp_path, [str(script).replace("fake_codex", "fake_codex")], "task",
                          tmp_path / "run_x.log", tmp_path / "run_x.mcp.json", subject="pkt_1")
    plan.argv = [str(script)]
    result = agents.execute(c, plan)
    log = plan.log_path.read_text()
    assert "$ npm test  (exit 0)" in log and "agent: ## Summary" in log and "oops" in log
    assert [e["kind"] for e in recent_activity(tmp_path, plan.run_id)] == ["command", "agent"]
    assert result.exit_code == 0 and not plan.mcp_path.exists()


def test_headless_role_still_times_out(tmp_path):
    c = cfg()
    plan = agents.plan_shaper(c, tmp_path)
    plan.argv = ["sleep", "2"]
    assert agents.execute(c, plan, timeout=0).exit_code == 124


def test_stop_message_and_notify(monkeypatch):
    assert agents.stop_message(agents.RunResult("r", 0, "  which one?\n", 1.0)) == "which one?"
    assert agents.stop_message(agents.RunResult("r", 0, "x", 1.0, asked=["a?", "b?"])) == "a? | b?"
    assert agents.stop_message(agents.RunResult("r", 0, "Plan.", 1.0, asked=["a?"]), planning=True) == "Plan.\n\na?"
    assert "without a message" in agents.stop_message(agents.RunResult("r", 0, "", 1.0))
    c = Config()
    assert agents.notify(c, "t", "m") is False  # nothing configured
    calls = []
    monkeypatch.setattr(agents.subprocess, "run", lambda argv, **kw: calls.append(argv))
    c.policy["notify_command"] = ["notify", "{title}", "{message}"]
    assert agents.notify(c, "sm", "needs you") and calls == [["notify", "sm", "needs you"]]
