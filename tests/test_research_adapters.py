"""Research asks, settings and worker start share one capability and model contract."""

import json
import os
import subprocess
import sys
import tomllib
from contextlib import closing
from dataclasses import replace

import pytest

from shape_manipulator import adapters, agents, cli, config, headless_codex, research
from shape_manipulator.core import Caller
from shape_manipulator.settings_view import settings_view

CHIEF = Caller.for_role("chief")
NO_EFFORT = "claude-haiku-4-5-20251001"


@pytest.fixture
def instance(tmp_path, monkeypatch, research_binaries):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo")
    core = cli._core(cfg)
    with closing(core.store):
        yield cfg, core, tmp_path


def batch(**values):
    cfg = config.load()
    revision = settings_view(cfg, cfg.instance_dir)["revision"]
    edits = {f"policy.research_{key}": {"value": value} for key, value in values.items()}
    return cli.main(["config", "--if-current", revision, "--batch", json.dumps(edits)])


def test_missing_capability_blocks_settings_intake_and_launch(instance, monkeypatch, capsys):
    cfg, core, home = instance
    q = core.research_ask(CHIEF, "Already queued", agent="claude")
    monkeypatch.setattr(adapters.claude, "CAPABILITIES", adapters.claude.CAPABILITIES - {"web search"})
    monkeypatch.setattr(agents, "execute", lambda *a, **k: pytest.fail("worker started"))
    message = "cannot run headless research .*missing web search.*Available agents: codex"
    with pytest.raises(adapters.UnsupportedFlow, match=message):
        core.research_ask(CHIEF, "Requires web", agent="claude")
    with pytest.raises(adapters.UnsupportedFlow, match=message):
        research.plan_run(cfg, home, q, "private", "run_test")
    assert len(core.store.events(kinds=["research_asked"])) == 1
    rows = {r["key"]: r for g in settings_view(cfg, home)["groups"] for r in g["rows"]}
    assert rows["policy.research_agent"]["choices"] == ["codex"]
    before = (home / "config.toml").read_bytes()
    assert batch(agent="claude", model="sonnet") != 0
    assert "missing web search" in capsys.readouterr().err
    assert (home / "config.toml").read_bytes() == before
    assert cli.main(["tick", "research"]) != 0
    stopped = core.research_get(CHIEF, q["id"])
    assert stopped["agent"] == "claude" and "missing web search" in stopped["reason"]
    assert core.store.verify() == []


def test_unsupported_flow_and_missing_binary_are_distinct(instance, monkeypatch):
    cfg, core, _ = instance
    with pytest.raises(adapters.UnsupportedFlow, match="unsupported interactive flow.*Available agents: none"):
        replace(research.FLOW, kind="interactive").preflight(cfg, "claude")
    monkeypatch.setattr(adapters, "which", lambda agent: agent if agent != "codex" else None)
    with pytest.raises(adapters.Unavailable, match="codex is temporarily unavailable.*PATH.*Available agents: claude"):
        core.research_ask(CHIEF, "Any news?", agent="codex")
    assert not core.store.events()


def test_claude_model_defaults_explicit_effort_and_no_setting(instance, capsys):
    _, core, home = instance
    path = home / "config.toml"
    assert batch(agent="claude") == 0
    assert cli.main(["config", "policy.research_effort", "xhigh"]) == 0
    assert cli.main(["config", "policy.research_model", "claude-opus-4-6"]) == 0
    assert config.load().role_settings("research").effort == "high"
    assert batch(effort="low", model="sonnet") == 0
    assert config.load().role_settings("research").effort == "low"
    original = path.read_bytes()
    assert batch(effort="xhigh", model="claude-opus-4-6") != 0
    assert "claude-opus-4-6 does not support effort 'xhigh'. Valid efforts: low, medium, high, max." in capsys.readouterr().err
    assert cli.main(["config", "policy.research_model", "claude-unknown"]) != 0
    assert "Unknown claude model" in capsys.readouterr().err
    assert path.read_bytes() == original
    assert cli.main(["config", "policy.research_model", "claude-opus-4-6", "--effort", "max"]) == 0
    assert config.load().role_settings("research").effort == "max"
    assert batch(model=NO_EFFORT) == 0
    cfg = config.load()
    assert cfg.role_settings("research") == config.RoleSettings("claude", NO_EFFORT, None)
    plan = research.plan_run(cfg, home, core.research_ask(CHIEF, "Any news?"), "private", "run_test")
    assert "--effort" not in plan.argv
    assert cli.main(["config", "policy.research_effort"]) == 0
    assert "(no effort)" in capsys.readouterr().out
    assert batch(effort="low") != 0
    assert "has no effort setting" in capsys.readouterr().err
    assert batch(model="sonnet") == 0
    assert config.load().role_settings("research").effort == "medium"


def test_codex_model_default_missing_default_and_public_catalog(instance, monkeypatch, capsys):
    cfg, _, home = instance
    token = cfg.tokens["chief"]

    def entry(model, efforts, default=None):
        return {"model": model, "defaultReasoningEffort": default,
                "supportedReasoningEfforts": [{"reasoningEffort": e} for e in efforts]}

    entries = [entry("gpt-6.3-astra", ["low", "medium"], "low"), entry("other", ["low", "medium"], "medium"),
               entry("explicit", ["low"]), entry("fixed", []), entry(token, ["high"]), entry("private", [token])]
    monkeypatch.setattr(headless_codex, "read_catalog", lambda _: entries)
    before = (home / "config.toml").read_bytes()
    assert cli.main(["config", "--json", "--catalog", "policy.research_model"]) == 0
    result = capsys.readouterr().out
    assert token not in result
    choices = json.loads(result)
    assert choices["claude"]["models"][NO_EFFORT] == {"default_effort": None, "reasoning_effort": []}
    assert choices["codex"]["models"]["other"] == {"default_effort": "medium", "reasoning_effort": ["low", "medium"]}
    assert "private" not in choices["codex"]["models"]
    assert (home / "config.toml").read_bytes() == before
    assert batch(agent="codex") == 0
    assert config.load().role_settings("research").effort == "medium"  # agent's built-in pair
    assert batch(model="other") == 0
    assert config.load().role_settings("research").effort == "medium"
    assert batch(model="explicit") != 0
    assert "requires an explicit effort. Valid efforts: low" in capsys.readouterr().err
    assert batch(model="explicit", effort="low") == 0
    assert batch(model="fixed") == 0 and config.load().role_settings("research").effort is None
    assert batch(model="gpt-6.3-astra") == 0
    assert config.load().role_settings("research").effort == "low"


def test_old_pins_and_queued_settings_rechecked_without_switching(instance, monkeypatch):
    cfg, core, home = instance
    path = home / "config.toml"
    with config.edit_config(path) as doc:
        doc["policy"]["research_model"] = "claude-opus-4-6"
    assert config.load().role_settings("research").effort == "medium"
    question = core.research_ask(CHIEF, "Queued")
    with config.edit_config(path) as doc:
        doc["policy"]["research_effort"] = "xhigh"
    assert config.load().role_settings("research").effort == "xhigh"
    with pytest.raises(adapters.ModelError, match="xhigh.*Valid efforts: low, medium, high, max"):
        core.research_ask(CHIEF, "Reject this")
    monkeypatch.setattr(agents, "execute", lambda *a, **k: pytest.fail("worker started"))
    assert cli.main(["tick", "research"]) != 0
    stopped = core.research_get(CHIEF, question["id"])
    assert stopped["agent"] == "claude" and "Valid efforts: low, medium, high, max" in stopped["reason"]
    with config.edit_config(path) as doc:
        doc["policy"].update(research_agent="codex", research_model="retired", research_effort="custom")
    assert config.load().role_settings("research") == config.RoleSettings("codex", "retired", "custom")
    assert research.plan_run(config.load(), home, question, "secret", "run_q").settings == cfg.role_settings("research", "claude")


def test_claude_inventory_and_applied_defaults_are_control_only(monkeypatch):
    cfg = config.Config(tokens={"chief": "secret-token"})
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "high")
    monkeypatch.setattr(adapters, "which", lambda name: "/bin/claude")

    def run(argv, *, input, env, cwd, **kwargs):
        assert "CLAUDE_CODE_EFFORT_LEVEL" not in env
        assert os.listdir(cwd) == [] and "--strict-mcp-config" in argv and "--model" not in argv
        assert "secret-token" not in input + str(argv)
        replies = []
        for line in input.splitlines():
            item = json.loads(line)
            assert item["type"] == "control_request"
            request = item["request"]
            if request["subtype"] == "initialize":
                response = {"models": [
                    {"value": "opus", "resolvedModel": "claude-opus-5-5", "supportsEffort": True,
                     "supportedEffortLevels": ["medium", "high"]},
                    {"value": NO_EFFORT}, {"value": "claude-secret-token"}], "account": "secret-token"}
            elif request["subtype"] == "apply_flag_settings":
                model = request["settings"]["model"]
                response = {}
            else:
                assert request["subtype"] == "get_settings"
                response = {"applied": {"model": NO_EFFORT if model == NO_EFFORT else "claude-opus-5-5",
                                        "effort": None if model == NO_EFFORT else "medium"}}
            replies.append(json.dumps({"type": "control_response", "response": {
                "request_id": item["request_id"], "subtype": "success", "response": response}}))
        return subprocess.CompletedProcess(argv, 0, "\n".join(reversed(replies)))

    monkeypatch.setattr(subprocess, "run", run)
    models = research.FLOW.models(cfg, "claude")
    assert models == {"opus": adapters.Model(("medium", "high"), "medium"),
                      "claude-opus-5-5": adapters.Model(("medium", "high"), "medium"),
                      NO_EFFORT: adapters.Model((), None)}

    def failed(*args, **kwargs):
        raise subprocess.CalledProcessError(1, ["secret-token"])

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(adapters.Unavailable, match="temporarily unavailable.*Claude Code") as exc:
        research.FLOW.models(cfg, "claude")
    assert "secret-token" not in str(exc.value)


def test_worker_diagnostics_cannot_log_bearer(instance, monkeypatch):
    cfg, _, home = instance
    token = research.TOKEN_PREFIX + "fixture"
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "high")
    plan = research.plan_run(cfg, home, {"id": "q-1"}, token, "run_test")
    assert token not in repr(plan)
    plan.argv = [sys.executable, "-c", """
import json, os, sys
from pathlib import Path
path = Path(sys.argv[1])
assert path.stat().st_mode & 0o777 == 0o600
secret = json.loads(path.read_text())["mcpServers"]["sm"]["headers"]["Authorization"].split()[-1]
assert secret not in str(os.environ) and "CLAUDE_CODE_EFFORT_LEVEL" not in os.environ
print(secret, file=sys.stderr)
print(secret)
print(json.dumps({"result": secret, "model": secret, "total_cost_usd": 0.12}))
""", str(plan.mcp_path)]
    result = research.FLOW.execute(cfg, plan, timeout=10, pass_fds=())
    assert result.exit_code == 0 and result.usage == {"cost_usd": 0.12}
    assert token not in plan.log_path.read_text() and not plan.mcp_path.exists()


@pytest.mark.parametrize(("saved", "expected"), [
    ({"research_agent": "claude"}, ("claude", "opus", "medium")),
    ({"research_model": "claude-opus-4-6"}, ("claude", "claude-opus-4-6", "medium")),
    ({"research_effort": "high"}, ("claude", "opus", "high")),
    ({"research_agent": "codex", "research_model": "gpt-6.1-terra", "research_effort": "high"},
     ("codex", "gpt-6.1-terra", "high")),
])
def test_existing_selections_stay_on_their_agent(instance, saved, expected, monkeypatch):
    _, core, home = instance
    path = home / "config.toml"
    with config.edit_config(path) as doc:
        doc["policy"].update(saved)
    before = path.read_bytes()
    cfg = config.load()
    assert tomllib.loads(config.render(cfg))["policy"] == cfg.saved_policy == saved
    assert cfg.role_settings("research") == config.RoleSettings(*expected)
    monkeypatch.setattr(headless_codex, "probe", lambda *args: None)
    question = core.research_ask(CHIEF, "Saved choice")
    assert question["agent"] == expected[0]
    assert research.plan_run(cfg, home, question, "secret", "run_q").settings == config.RoleSettings(*expected)
    assert path.read_bytes() == before


@pytest.mark.parametrize("edit", [{"model": "other"}, {"effort": "low"}])
def test_first_codex_edit_round_trips_without_becoming_a_claude_pin(instance, monkeypatch, edit):
    monkeypatch.setattr(adapters.codex, "models", lambda *_: {
        "gpt-6.3-astra": adapters.Model(("medium", "low"), "medium"),
        "other": adapters.Model(("low",), "low"),
    })
    assert batch(**edit) == 0
    cfg = config.load()
    assert cfg.saved_policy["research_agent"] == "codex"
    assert cfg.role_settings("research") == config.RoleSettings("codex", edit.get("model", "gpt-6.3-astra"), "low")
    assert cfg.research_thread_pins() == {}
