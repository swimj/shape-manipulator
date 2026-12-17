import json
import sys
import time

import pytest

from shape_manipulator import agents, cli, config, research
from shape_manipulator.core import Caller


@pytest.fixture
def instance(tmp_path, monkeypatch, research_binaries):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    cfg, _ = config.init(tmp_path / "config.toml", project_name="scratch")
    return cfg, cli._core(cfg), tmp_path


def test_background_tool_list_and_prompt(instance):
    cfg, _, home = instance
    cfg.project["repo_path"] = str(home / "repo")
    plan = research.plan_run(cfg, home, {"id": "q-1"}, "dummy", "run_test")
    argv = plan.argv
    assert "--strict-mcp-config" in argv and "--restricted" not in argv
    assert argv[argv.index("--max-turns") + 1] == str(research.MAX_TURNS)
    assert set(argv[argv.index("--tools") + 1].split(",")) == {"Read", "Glob", "Grep", "WebFetch", "WebSearch"}
    definition = json.loads(argv[argv.index("--agents") + 1])["investigator"]
    _, chief, _ = cli.chief_command(cfg, home)
    interactive = json.loads(chief[chief.index("--agents") + 1])["investigator"]
    assert set(definition["tools"]) == set(interactive["tools"]) | {"mcp__sm__research_report"}
    assert {t for t in definition["tools"] if t.startswith("mcp__sm__context_")} == {"mcp__sm__context_read"}
    assert definition["prompt"].startswith(interactive["prompt"])
    assert definition["omitClaudeMd"] and argv[argv.index("--agent") + 1] == "investigator"
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["autoMemoryEnabled"] is False and settings["hooks"]["PreToolUse"]
    assert set(plan.mcp_servers) == {"sm", "packet_files"}
    assert plan.mcp_servers["packet_files"] == interactive["mcpServers"][0]["packet_files"]


@pytest.mark.parametrize(("mode", "state", "reason"), [
    ("turns", "capped", "turn limit"),
    ("timeout", "capped", "wall-clock limit"),
    ("no-report", "failed", "without submitting"),
    ("launch-error", "failed", "Could not run"),
    ("harness-error", "failed", "exit 7"),
])
def test_stopped_runs_are_visible_and_never_retried(instance, monkeypatch, capsys, mode, state, reason):
    cfg, core, home = instance
    chief = Caller.for_role("chief")
    q = core.research_ask(chief, "What happened?")["id"]
    original_plan = research.plan_run
    launches = []

    def fixture_plan(*args):
        plan = original_plan(*args)
        launches.append(plan)
        if mode == "timeout":
            plan.argv = [sys.executable, "-c", "import time; time.sleep(60)"]
        elif mode == "launch-error":
            plan.argv = [str(home / "missing-claude")]
        else:
            envelope = {"subtype": "error_max_turns", "is_error": True} if mode == "turns" else {"subtype": "success"}
            plan.argv = [sys.executable, "-c",
                         f"print({json.dumps(envelope)!r}); raise SystemExit({7 if mode == 'harness-error' else 0})"]
        return plan

    monkeypatch.setattr(research, "plan_run", fixture_plan)
    assert cli.main(["tick", "research", "--timeout", "1"]) != 0
    assert not launches[0].mcp_path.exists()
    outcome, = core.status(chief)["research"]["stopped"]
    assert outcome["state"] == state and reason in outcome["reason"]
    assert cli.main(["status"]) == 0 and reason in capsys.readouterr().out
    before = core.store.max_seq()
    assert cli.main(["tick", "research", "--force"]) == 0
    assert len(launches) == 1 and core.store.max_seq() == before
    assert core.research_get(chief, q)["state"] == state and core.store.verify() == []
    assert core.research_ask(chief, "What happened?")["id"] != q


def test_interrupted_claim_survives_restart_and_dry_run(instance):
    cfg, core, home = instance
    chief = Caller.for_role("chief")
    q = core.research_ask(chief, "Look up the options")["id"]
    plan = research.plan_run(cfg, home, {"id": q}, "dummy", research.new_id("run"))
    core.store.append("research_started", actor="sm:research", subject=q,
                      payload={"token_hash": research.token_hash("dummy"), "run_id": plan.run_id,
                               "expires_at": time.time() + 600})
    plan.mcp_path.parent.mkdir(exist_ok=True)
    plan.mcp_path.write_text("expired")
    assert cli.main(["tick", "research", "--dry-run"]) == 0 and core.research_get(chief, q)["state"] == "running"
    assert cli.main(["tick", "research"]) == 0
    assert not plan.mcp_path.exists() and core.research_get(chief, q)["state"] == "failed"
    assert core.store.verify() == []
