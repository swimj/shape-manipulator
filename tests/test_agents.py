"""Headless role runs: planning, the has-work check and the lock. No real claude is launched."""

from __future__ import annotations

import pytest

from shape_manipulator import agents
from shape_manipulator.config import Config
from shape_manipulator.store import Store


def cfg(**project) -> Config:
    return Config(tokens={"shaper": "t"}, project={"name": "demo", **project})


def test_plan_wiki_only_has_no_file_tools(tmp_path):
    plan = agents.plan_shaper(cfg(), tmp_path)
    assert plan.cwd == tmp_path
    assert plan.argv[plan.argv.index("--tools") + 1] == ""
    assert "--restricted" in plan.argv and "--strict-mcp-config" in plan.argv
    prompt = plan.argv[plan.argv.index("--append-system-prompt") + 1]
    assert "**demo**" in prompt and "no access to the codebase" in prompt and "{" not in prompt.split("```")[0]
    assert plan.run_id in str(plan.log_path) and plan.task


def test_plan_transition_reads_repo(tmp_path):
    plan = agents.plan_shaper(cfg(transition=True, repo_path=str(tmp_path / "repo")), tmp_path)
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


def test_implementer_codex_exec_gets_prompt_in_task(tmp_path):
    c = Config(tokens={"implementer": "tok"}, project={"name": "demo"})
    c.agents["implementer"] = [
        "codex", "exec", "--worktree", "-s", "workspace-write",
        "-c", "sandbox_workspace_write.network_access=true", "--json", "-o", "{last_message}", "-",
    ]
    packet = {"id": "pkt_1", "title": "T", "body_md": "## Goal\nx", "decision_note": "one commit"}
    plan = agents.plan_implementer(c, tmp_path, packet, tmp_path / "repo", "main")
    assert plan.argv[:3] == ["codex", "exec", "--worktree"]
    assert "sandbox_workspace_write.network_access=true" in plan.argv
    assert plan.cwd == tmp_path / "repo" and plan.env == {"SM_TOKEN": "tok"}
    assert plan.task.startswith("# Implementer: demo") and "one commit" in plan.task
    assert str(plan.last_message_path) in plan.argv


def test_implementer_claude_alternative(tmp_path):
    c = Config(tokens={"implementer": "tok"}, project={"name": "demo"})
    c.agents["implementer"] = ["claude", "-p", "-w", "sm-{packet_id}", "--append-system-prompt", "{prompt_text}"]
    plan = agents.plan_implementer(c, tmp_path, {"id": "pkt_1", "title": "T", "body_md": "b"}, tmp_path, "main")
    assert plan.argv[3] == "sm-pkt_1" and plan.argv[-1].startswith("# Implementer")
    assert plan.task.startswith("Implement packet pkt_1")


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
    assert result.exit_code == 0 and not plan.mcp_path.exists()



def test_default_implementer_is_app_server_thread(tmp_path):
    c = Config(tokens={"implementer": "tok"}, project={"name": "demo"})
    assert agents.is_app_server(c)
    plan = agents.plan_implementer(c, tmp_path, {"id": "pkt_1", "title": "Do X", "body_md": "b"}, tmp_path, "main")
    assert plan.thread_name == "sm: Do X" and plan.instructions.startswith("# Implementer")
    assert plan.task.startswith("Implement packet pkt_1") and plan.env == {"SM_TOKEN": "tok"}


def test_blocked_question_and_notify(monkeypatch):
    r = agents.RunResult("r", 0, "done\nSM-BLOCKED: which one?", 1.0)
    assert agents.blocked_question(r) == "which one?"
    assert agents.blocked_question(agents.RunResult("r", 0, "x", 1.0, asked=["a?", "b?"])) == "a? | b?"
    assert agents.blocked_question(agents.RunResult("r", 0, "## Summary", 1.0)) is None
    c = Config()
    assert agents.notify(c, "t", "m") is False  # nothing configured
    calls = []
    monkeypatch.setattr(agents.subprocess, "run", lambda argv, **kw: calls.append(argv))
    c.policy["notify_command"] = ["notify", "{title}", "{message}"]
    assert agents.notify(c, "sm", "needs you") and calls == [["notify", "sm", "needs you"]]
