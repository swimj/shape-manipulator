"""Settings inheritance, source-sensitive writes and deliberate cleanup."""

import json
import tomllib
from unittest.mock import Mock

import pytest

from shape_manipulator import adapters, chief_attach, cli, command_log, config, inspection, policy_cleanup
from shape_manipulator.settings_view import settings_view


@pytest.fixture
def path(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    config.init(path, project_name="demo", port=8755)
    return path


def view(path):
    return settings_view(config.load(path), path.parent)


def batch(revision, edits):
    return cli.main(["config", "--batch", json.dumps(edits), "--if-current", revision])


def test_new_instances_inherit_and_saved_choices_survive(path, monkeypatch):
    doc = tomllib.loads(path.read_text())
    assert not doc.get("policy")
    cfg = config.load(path)
    assert cfg.policy == config.DEFAULT_POLICY and cfg.name == "demo" and cfg.port == 8755
    assert cfg.db_path == path.parent / "state.db" and all(cfg.tokens[role] for role in config.ROLES)
    assert cli.main(["config", "policy.build_bias_hours", "4"]) == 0
    monkeypatch.setitem(config.DEFAULT_POLICY, "build_bias_hours", 12)
    monkeypatch.setitem(config.DEFAULT_POLICY, "shaper_quiet_minutes", 9)
    cfg = config.load(path)
    assert cfg.policy["shaper_quiet_minutes"] == 9 and cfg.policy["build_bias_hours"] == 4
    monkeypatch.setitem(policy_cleanup.EARLIER_DEFAULTS, "build_bias_hours", (4,))
    assert policy_cleanup.candidates(cfg) == {"policy.build_bias_hours": ("4", "12")}
    assert cli.main(["config", "policy.build_bias_hours", "--clear"]) == 0
    assert config.load(path).policy["build_bias_hours"] == 12


def test_sources_match_across_views(path, capsys, monkeypatch):
    with config.edit_config(path) as doc:
        doc["policy"].update(chief_model="opus", compactor_agent="codex", harvest_interval_seconds=60,
                             notify_command=["secret"], unknown="secret")
    monkeypatch.setenv(command_log.CALLER_ENV, "chief")
    public = inspection.public_config(path.parent)
    sources = public["policy_sources"]
    assert cli.main(["config"]) == 0
    output = capsys.readouterr().out
    assert "secret" not in output
    rows = {row["key"][7:]: row for group in view(path)["groups"] for row in group["rows"]
            if row["key"].startswith("policy.") and row["key"] not in config.THREAD_KEYS}
    assert rows.keys() == sources.keys()
    for name, row in rows.items():
        saved = name in {"chief_model", "compactor_agent", "harvest_interval_seconds", "notify_command_configured"}
        assert sources[name] == row["source"] == ("saved" if saved else "default")
        assert f"policy.{name} = {row['value']} ({row['source']})" in output
        assert ("defaultValue" in row) == bool(row.get("editable"))
    assert rows["compactor_model"]["defaultValue"] == "gpt-6.3-astra"


def test_equal_choice_and_reset_change_revision_and_notify(path, capsys, monkeypatch):
    notify = Mock()
    monkeypatch.setattr(chief_attach, "notify", notify)
    key = "policy.max_pending_proposals"
    before = view(path)["revision"]
    assert cli.main(["config", key, "5"]) == 0
    saved = view(path)["revision"]
    assert saved != before
    assert batch(before, {key: {"clear": True}}) == 1
    assert config.load(path).saved_policy == {"max_pending_proposals": 5}
    assert batch(saved, {key: {"clear": True}}) == 0
    assert "5 (default)" in capsys.readouterr().out
    assert view(path)["revision"] == before and not config.load(path).saved_policy
    assert notify.call_count == 2
    assert command_log.recent(path.parent, "config", 1)[0]["args"]["batch"] == [{"key": key, "clear": True}]
    assert cli.main(["config", key, "none"]) == 0
    assert config.load(path).may_propose(99)
    assert cli.main(["config", key, "--clear"]) == 0
    assert not config.load(path).may_propose(5)


def test_reset_keeps_comments_and_other_keys(path):
    path.write_text(path.read_text().replace("[policy]", """[policy]
# local choices
chief_shell = false # keep this
light_implementers = []
hold_revisit_days = 14 # my choice"""))
    assert cli.main(["config", "policy.chief_shell", "--clear"]) == 0
    assert config.load(path).saved_policy == {"hold_revisit_days": 14, "light_implementers": []}
    assert "# keep this" in path.read_text().splitlines()
    assert "# local choices" in path.read_text() and "14 # my choice" in path.read_text()


def test_clear_agent_does_not_discard_incompatible_pins(path, capsys):
    with config.edit_config(path) as doc:
        doc["policy"].update(completion_agent="codex", completion_model="gpt-6.3-astra", completion_effort="low")
    original = path.read_bytes()
    agent = "policy.completion_agent"
    assert cli.main(["config", agent, "--clear"]) == 1
    assert "completion_model" in capsys.readouterr().err and path.read_bytes() == original
    revision = view(path)["revision"]
    assert batch(revision, {agent: {"clear": True}, "policy.chief_shell": {"value": "false"}}) == 1
    assert path.read_bytes() == original
    assert batch(revision, {agent: {"clear": True}, "policy.completion_model": {"clear": True}}) == 0
    assert config.load(path).saved_policy == {"completion_effort": "low"}


def test_reset_research_preserves_other_field_and_validates(path, research_binaries, capsys):
    with config.edit_config(path) as doc:
        doc["policy"].update(research_model="claude-opus-4-6", research_effort="high")
    assert cli.main(["config", "policy.research_model", "--clear"]) == 0
    assert config.load(path).saved_policy == {"research_effort": "high"}
    with config.edit_config(path) as doc:
        doc["policy"].update(research_model="claude-haiku-4-5-20251001", research_effort="")
    before = path.read_bytes()
    assert cli.main(["config", "policy.research_effort", "--clear"]) == 1
    assert "no effort" in capsys.readouterr().err and path.read_bytes() == before


def test_cleanup_requires_fresh_list_and_explicit_matching_keys(path, capsys, monkeypatch, research_binaries):
    monkeypatch.setattr(adapters.codex, "models", lambda *_: {"gpt-6.3-astra": adapters.Model(("medium",), "medium")})
    token = config.load(path).tokens["chief"]
    with config.edit_config(path) as doc:
        doc["policy"].update(shaper_interval_hours=3, shape_request_check_minutes=10, research_agent="claude",
                             harvest_interval_seconds=60, chief_shell=False, sync_interval_days=7,
                             research_thread_effort="high", private=token, notify_command=["secret", token])
    before = path.read_bytes()
    def listing():
        assert cli.main(["config", "cleanup"]) == 0
        result = capsys.readouterr()
        assert token not in str(result) and "secret" not in str(result)
        table = [" ".join(row.split()) for row in result.out.splitlines()]
        assert "policy.shaper_interval_hours 3 24 (shaper_custodial_interval_hours)" in table
        assert "policy.shape_request_check_minutes 10 retired" in table
        assert "policy.harvest_interval_seconds 60 60" in table
        assert "policy.research_agent" in result.out
        for field in ("notify_command", "chief_shell", "research_thread", "private"):
            assert field not in result.out
        return result.out.split("--if-current ")[1].split()[0]
    rev = listing()
    assert path.read_bytes() == before and not (path.parent / command_log.FILENAME).exists()
    with config.edit_config(path) as doc:
        doc["policy"]["sync_interval_days"] = 8
    before = path.read_bytes()
    def remove(rev, key):
        return cli.main(["config", "cleanup", "--if-current", rev, "--remove", "policy.harvest_interval_seconds",
                         "--remove", key])
    assert remove(rev, "policy.research_agent") == 1
    assert remove(listing(), "policy.private") == 1
    assert path.read_bytes() == before
    assert remove(listing(), "policy.research_agent") == 0
    out = capsys.readouterr().out
    assert "sm install-launchd" in out and token not in out
    expected = tomllib.loads(before.decode())["policy"]
    del expected["harvest_interval_seconds"], expected["research_agent"]
    assert config.load(path).saved_policy == expected
    path.write_text("private = 'sensitive text' broken")
    assert cli.main(["config", "cleanup"]) == 1
    assert "sensitive" not in str(capsys.readouterr())


def test_complete_copied_policy_can_be_released_offline(path):
    with config.edit_config(path) as doc:
        doc["policy"].update(config.DEFAULT_POLICY)
    cfg = config.load(path)
    rows = policy_cleanup.candidates(cfg)
    assert rows.keys() == {"policy." + key for key in config.DEFAULT_POLICY}
    args = ["config", "cleanup", "--if-current", policy_cleanup.revision(path.parent, rows)]
    for key in rows:
        args.extend(["--remove", key])
    assert cli.main(args) == 0
    assert not config.load(path).saved_policy and config.load(path).policy == cfg.policy


def test_bulk_source_only_reset_targets_changed_instance(isolated_root, monkeypatch, capsys):
    one, two = isolated_root / "one", isolated_root / "two"
    for home in (one, two):
        config.init(home / "config.toml", project_name=home.name)
    key = "policy.chief_shell"
    assert cli.main(["-i", "one", "config", key, "true"]) == 0
    notify = Mock()
    monkeypatch.setattr(chief_attach, "notify", notify)
    assert cli.main(["config", "--all-instances", key, "--clear"]) == 0
    notify.assert_called_once_with(one)
    assert "true (saved) -> true (default)" in capsys.readouterr().out


@pytest.mark.parametrize(("agent", "model", "effort", "default"), [
    ("claude", "claude-opus-5-5", "medium", "opus"),
    ("codex", "gpt-6.1-terra", "high", "gpt-6.3-astra"),
])
def test_research_cleanup_recognizes_outgoing_pairs(path, agent, model, effort, default,
                                                    capsys, monkeypatch, research_binaries):
    with config.edit_config(path) as doc:
        doc["policy"].update(research_agent=agent, research_model=model, research_effort=effort)
    rows = policy_cleanup.candidates(config.load(path))
    assert rows["policy.research_model"] == (model, default)
    assert rows["policy.research_effort"] == (effort, "medium")
    monkeypatch.setattr(adapters.codex, "models", lambda *_: {default: adapters.Model(("medium",), "medium")})
    revision = policy_cleanup.revision(path.parent, rows)
    assert cli.main(["config", "cleanup", "--if-current", revision, "--remove", "policy.research_model",
                     "--remove", "policy.research_effort"]) == 0
    output = capsys.readouterr().out
    assert f"policy.research_model = {default} (default)" in output
    assert "policy.research_effort = medium (default)" in output
    assert config.load(path).saved_policy == {"research_agent": agent}
