"""Headless role runs: planning, the has-work check and the lock. No real claude is launched."""

from __future__ import annotations

import pytest

from shape_manipulator import agents
from shape_manipulator.config import Config
from shape_manipulator.store import Store


def cfg(**project) -> Config:
    return Config(tokens={"shaper": "t"}, project={"name": "demo", **project})


def test_plan_wiki_only_has_no_file_tools(tmp_path):
    plan = agents.plan_run(cfg(), tmp_path, "shaper")
    assert plan.cwd == tmp_path
    assert plan.argv[plan.argv.index("--tools") + 1] == ""
    assert "--restricted" in plan.argv and "--strict-mcp-config" in plan.argv
    prompt = plan.argv[plan.argv.index("--append-system-prompt") + 1]
    assert "**demo**" in prompt and "no access to the codebase" in prompt and "{" not in prompt.split("```")[0]
    assert plan.run_id in str(plan.log_path) and plan.task


def test_plan_transition_reads_repo(tmp_path):
    plan = agents.plan_run(cfg(transition=True, repo_path=str(tmp_path / "repo")), tmp_path, "shaper")
    assert plan.cwd == tmp_path / "repo"
    assert plan.argv[plan.argv.index("--tools") + 1] == "Read,Grep,Glob"
    i = plan.argv.index("--allowedTools")
    assert plan.argv[i + 1 : i + 5] == ["Read", "Grep", "Glob", "mcp__sm"]
    assert "wiki_gap" in plan.argv[plan.argv.index("--append-system-prompt") + 1]


def test_has_work_ignores_own_events():
    store = Store(":memory:")
    assert not agents.has_work(store, "shaper")
    store.append("item_added", actor="human:front-door", subject="itm_1", payload={"text": "x"})
    assert agents.has_work(store, "shaper")
    store.set_cursor("shaper", 1)
    store.append("tension_opened", actor="shaper:run_1", subject="ten_1", payload={})
    assert not agents.has_work(store, "shaper")


def test_lock_is_exclusive(tmp_path):
    with agents.locked(tmp_path, "shaper"):
        with pytest.raises(agents.LockBusy):
            with agents.locked(tmp_path, "shaper"):
                pass
    with agents.locked(tmp_path, "shaper"):
        pass
