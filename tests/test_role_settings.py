"""Role defaults, public edits, launch isolation and recorded settings."""

import json
import sys
from contextlib import closing

import pytest

from shape_manipulator import (
    agents, chief_host, chief_launch, cli, completion, config, headless_codex, inspection, overview, research, wiki,
)
from shape_manipulator.settings_view import settings_view
from shape_manipulator.store import Store


@pytest.fixture
def instance(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    config.init(path, project_name="demo")
    return path


def flags(argv):
    return tuple(argv[argv.index("--" + field) + 1] for field in ("model", "effort"))


def question(cfg, home, agent):
    return research.plan_run(cfg, home, {"id": "q-1", "agent": agent}, "private", "run_id")


def test_all_launches_and_chief_fingerprint(instance, monkeypatch):
    cfg, home = config.load(), instance.parent
    monkeypatch.setattr(chief_host.shutil, "which", lambda _: "/bin/claude")
    plans = [agents.plan_shaper(cfg, home), agents.plan_reviewer(cfg, home), wiki.plan(cfg, home),
             wiki.plan(cfg, home, rebuild=True), completion.plan(cfg, home, {"id": "packet"}, "task"),
             question(cfg, home, "claude")]
    for plan in plans:
        model = "opus" if plan.role in ("shaper", "research") else "claude-opus-5-5"
        assert flags(plan.argv) == (model, "medium")
        assert plan.settings == config.RoleSettings("claude", model, "medium")

    session = chief_launch.Session.select(home)

    def chief():
        return cli.chief_launch_config(config.load(), home, hosted=True, session=session)

    before = chief()
    assert flags(before.argv()) == ("opus", "medium")
    assert cli.main(["config", "policy.shaper_model", "sonnet"]) == 0
    assert flags(agents.plan_shaper(config.load(), home).argv) == ("sonnet", "medium")
    assert chief().fingerprint == before.fingerprint
    assert cli.main(["config", "policy.chief_model", "haiku"]) == 0
    changed = chief()
    assert changed.fingerprint != before.fingerprint
    assert cli.main(["config", "policy.chief_effort", "low"]) == 0
    assert chief().fingerprint != changed.fingerprint
    options = chief_host.options(chief(), None)
    assert (options.model, options.effort) == flags(cli.chief_command(config.load(), home)[1]) == ("haiku", "low")
    assert flags(agents.plan_shaper(config.load(), home).argv) == ("sonnet", "medium")


def test_research_switches_and_catalog_validation(instance, monkeypatch, capsys, research_binaries):
    def catalog(*args, **kwargs):
        return [{"model": name, "supportedReasoningEfforts": [{"reasoningEffort": effort}]}
                for name, effort in [("gpt-6.3-astra", "medium"), ("other", "low")]]

    monkeypatch.setattr(headless_codex, "read_catalog", catalog)
    home = instance.parent

    def batch(**values):
        revision = settings_view(config.load(), home)["revision"]
        edits = {f"policy.research_{key}": {"value": value} for key, value in values.items()}
        return cli.main(["config", "--if-current", revision, "--batch", json.dumps(edits)])

    assert batch(agent="claude", model="sonnet", effort="max") == 0
    assert flags(question(config.load(), home, "claude").argv) == ("sonnet", "max")
    assert question(config.load(), home, "codex").settings == config.RoleSettings("codex", "gpt-6.3-astra", "medium")
    original = instance.read_bytes()
    assert batch(model="missing", agent="codex") != 0
    assert batch(effort="max", agent="codex") != 0
    assert instance.read_bytes() == original
    assert batch(effort="low", model="other", agent="codex") == 0
    assert question(config.load(), home, "codex").settings == config.RoleSettings("codex", "other", "low")
    assert flags(question(config.load(), home, "claude").argv) == ("opus", "medium")
    assert cli.main(["config", "policy.research_agent", "claude"]) == 0
    assert flags(question(config.load(), home, "claude").argv) == ("opus", "medium")
    assert cli.main(["config", "policy.research_agent", "codex"]) == 0
    assert config.load().role_settings("research") == config.RoleSettings("codex", "gpt-6.3-astra", "medium")
    original = instance.read_bytes()
    for field, value in [("shaper_agent", "codex"), ("research_model", "absent"), ("research_effort", "max"),
                         ("chief_effort", "unknown"), ("completion_model", "bad model"), ("reviewer_model", "gpt-6")]:
        assert cli.main(["config", "policy." + field, value]) != 0
        assert original == instance.read_bytes()
    assert "Available agents: claude" in capsys.readouterr().err


def test_custom_role_cannot_be_edited_or_disclose_arguments(instance, capsys):
    command = [sys.executable, "-c", "import sys; print(sys.argv)", "--model", "private-model"]
    with config.edit_config(instance) as doc:
        doc["agents"] = {"shaper": command}
    cfg, home = config.load(), instance.parent
    plan = agents.plan_shaper(cfg, home)
    assert plan.argv == command
    view = settings_view(cfg, home)
    rows = [row for group in view["groups"] for row in group["rows"] if row["key"] == "agents.shaper"]
    assert len(rows) == 1 and rows[0]["value"] == "custom" and not rows[0].get("editable")
    original = instance.read_bytes()
    assert cli.main(["config", "policy.shaper_model", "sonnet"]) != 0
    assert cli.main(["config", "--if-current", view["revision"], "--batch",
                     '{"policy.shaper_effort":{"value":"low"}}']) != 0
    assert original == instance.read_bytes()
    result = agents.execute(cfg, plan)
    assert result.exit_code == 0
    with closing(Store(cfg.db_path)) as store:
        agents.record(store, plan, result)
        assert store.events()[0].payload["agent"] == "custom"
        output = capsys.readouterr()
        for data in (view, inspection.public_config(home), output, store.events(), plan.log_path.read_text()):
            assert "private-model" not in str(data)


def test_reported_model_activity_and_replay(instance, capsys):
    cfg, home = config.load(), instance.parent
    plan = agents.plan_shaper(cfg, home)
    _, usage = agents.parse_claude_json('{"modelUsage":{"claude-opus-5-5":{}}}')
    with closing(Store(cfg.db_path)) as store:
        store.append("run_recorded", actor="shaper:old", subject="", payload={"role": "shaper", "run_id": "old"})
        agents.record(store, plan, agents.RunResult(plan.run_id, 0, "", 5, usage))
        reviewer = agents.plan_reviewer(cfg, home)
        agents.record(store, reviewer, agents.RunResult(reviewer.run_id, 1, "", 0))
    assert cli.main(["runs"]) == 0
    assert "shaper/claude/claude-opus-5-5/medium" in capsys.readouterr().out
    snapshot = overview.snapshot(cfg)
    assert snapshot["runs"][0]["model"] == "claude-opus-5-5" and snapshot["runs"][2]["model"] is None
    assert snapshot["events"][1]["detail"] == "Shaper run · Claude · claude-opus-5-5 · medium · 5 s"
    for command in ("verify", "rebuild-index", "verify"):
        assert cli.main([command]) == 0
    assert overview.snapshot(cfg)["runs"] == snapshot["runs"]
