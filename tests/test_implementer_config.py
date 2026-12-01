"""The config CLI validates a whole edit before pinning anything."""

from unittest.mock import Mock

import pytest

from shape_manipulator import cli, codex_app, config


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    path = config.root() / "demo" / "config.toml"
    config.init(path, project_name="demo")
    with config.edit_config(path) as doc:
        doc["project"]["repo_path"] = str(tmp_path)
    server = Mock(spec=codex_app.AppServer)

    def request(method, params):
        if method == "thread/start":
            assert params["ephemeral"] and params["cwd"] == str(tmp_path)
            return {"model": params.get("model", "first"), "modelProvider": "demo-provider", "reasoningEffort": None}
        assert method == "model/list" and params["includeHidden"]
        if "cursor" not in params:
            return {"data": [{"model": "first", "defaultReasoningEffort": "high",
                              "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "high"}],
                              "serviceTiers": [{"id": "priority"}], "additionalSpeedTiers": ["fast"]}],
                    "nextCursor": "second-page"}
        assert params["cursor"] == "second-page"
        return {"data": [{"model": "second", "supportedReasoningEfforts": [{"reasoningEffort": "low"}],
                          "serviceTiers": []},
                         {"model": "legacy", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}]}

    server.request.side_effect = request
    factory = Mock(return_value=server)
    monkeypatch.setattr(codex_app, "AppServer", factory)
    return path, factory, server


def test_list_and_edit_model_effort_and_tier(catalog, capsys):
    path, factory, server = catalog
    assert cli.main(["config"]) == 0
    assert capsys.readouterr().out.splitlines()[-3:] == [
        "implementer.model = first  (choices: first, second, legacy)",
        "implementer.reasoning_effort = high  (choices: low, high)",
        "implementer.service_tier = default  (choices: default, priority, fast)",
    ]
    factory.assert_called_once()
    assert [c.args[0] for c in server.request.call_args_list] == ["model/list", "model/list", "thread/start"]
    server.reset_mock()

    for key, value in [("reasoning_effort", "low"), ("service_tier", "fast"),
                       ("service_tier", "default"), ("model", "second")]:
        assert cli.main(["config", f"implementer.{key}", value]) == 0
        assert config.load(path).implementer[key] == value
    assert cli.main(["config"]) == 0
    assert "implementer.service_tier = default  (choices: default)" in capsys.readouterr().out
    assert all(c.args[0] == "model/list" for c in server.request.call_args_list)

    assert cli.main(["config", "implementer.model", "legacy"]) == 0
    assert cli.main(["config", "implementer.service_tier", "custom"]) == 0
    before = path.read_bytes()
    assert cli.main(["config", "implementer.service_tier", "two words"]) == 1
    assert "without whitespace" in capsys.readouterr().err and path.read_bytes() == before


@pytest.mark.parametrize(("key", "value", "message"), [
    ("model", "typo", "Valid options: first, second, legacy"),
    ("reasoning_effort", "ultra", "for model 'first'. Valid options: low, high"),
    ("service_tier", "turbo", "for model 'first'. Valid options: default, priority, fast"),
    ("model", "second", "reasoning_effort 'high' for model 'second'. Valid options: low"),
])
def test_rejection_preserves_even_unpinned_config(catalog, capsys, key, value, message):
    path, _, _ = catalog
    before = path.read_bytes()
    assert cli.main(["config", f"implementer.{key}", value]) == 1
    assert message in capsys.readouterr().err
    assert path.read_bytes() == before


def test_model_change_checks_existing_service_tier(catalog, capsys):
    path, _, _ = catalog
    assert cli.main(["config", "implementer.reasoning_effort", "low"]) == 0
    assert cli.main(["config", "implementer.service_tier", "priority"]) == 0
    before = path.read_bytes()
    assert cli.main(["config", "implementer.model", "second"]) == 1
    assert "service_tier 'priority' for model 'second'. Valid options: default" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_repair_unknown_offline_model_before_first_bootstrap(catalog, capsys):
    path, _, server = catalog
    assert cli.main(["config", "--offline", "implementer.model", "typo"]) == 0
    before = path.read_bytes()
    assert cli.main(["config"]) == 0
    assert "implementer.model = typo  (choices: first, second, legacy)" in capsys.readouterr().out
    assert path.read_bytes() == before
    assert cli.main(["config", "implementer.model", "first"]) == 0
    probe = server.request.call_args
    assert probe.args[0] == "thread/start" and "model" not in probe.args[1]
    assert config.load(path).implementer == {"model": "first", "reasoning_effort": "high", "service_tier": "default"}


def test_catalog_helps_repair_a_preexisting_unknown_model(catalog, capsys):
    path, _, _ = catalog
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "retired", "reasoning_effort": "low", "service_tier": "default"}
    before = path.read_bytes()
    assert cli.main(["config"]) == 0
    assert "implementer.model = retired  (choices: first, second, legacy)" in capsys.readouterr().out
    assert cli.main(["config", "implementer.reasoning_effort", "low"]) == 1
    assert "Valid options: first, second, legacy" in capsys.readouterr().err and path.read_bytes() == before
    assert cli.main(["config", "implementer.model", "second"]) == 0
    assert config.load(path).implementer["model"] == "second"


@pytest.mark.parametrize("pinned", [False, True])
def test_app_server_unavailable_requires_explicit_override(catalog, capsys, pinned):
    path, factory, server = catalog
    if pinned:
        assert cli.main(["config"]) == 0
        server.request.side_effect = codex_app.AppServerDisconnected("model/list: app-server exited")
    else:
        factory.side_effect = FileNotFoundError("codex")
    before = path.read_bytes()
    assert cli.main(["config", "implementer.model", "custom"]) == 1
    error = capsys.readouterr().err
    assert "Codex app-server" in error and "--offline" in error and path.read_bytes() == before
    if pinned:
        assert cli.main(["config"]) == 0
        view = capsys.readouterr()
        assert "implementer.model = first" in view.out and "app-server exited" in view.err
    factory.reset_mock()
    assert cli.main(["config", "--offline", "implementer.model", "two words"]) == 1
    assert path.read_bytes() == before
    assert cli.main(["config", "--offline", "implementer.model", "custom"]) == 0
    expected = {"model": "custom"}
    if pinned:
        expected.update(reasoning_effort="high", service_tier="default")
    assert config.load(path).implementer == expected
    factory.assert_not_called()
