"""The config CLI validates a whole edit before pinning anything."""

import hashlib
import json
import os
import subprocess
import sys
import tomllib
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from shape_manipulator import (
    adapters, agents, cli, codex_app, command_log, config, implementer, inspection, launchd, server_restart, upgrade_pending,
)
from shape_manipulator.core import Caller, HandleError
from shape_manipulator.overview import snapshot


@pytest.fixture
def catalog(tmp_path, monkeypatch, research_binaries):
    # Plain config also reads the independent headless research catalog.
    monkeypatch.setattr(adapters.codex, "models", lambda *_: {"gpt-6.3-astra": adapters.Model(("medium",), "medium")})
    monkeypatch.setitem(config.BUILTIN_ROUTES, "default", {"model": "first", "reasoning_effort": "high"})
    path = config.root() / "demo" / "config.toml"
    config.init(path, project_name="demo")
    with config.edit_config(path) as doc:
        doc["project"]["repo_path"] = str(tmp_path)
    server = Mock(spec=codex_app.AppServer)

    def request(method, params):
        if method == "thread/start":
            expected = config.load(path).project.get("repo_path", str(path.parent))
            assert params["ephemeral"] and params["cwd"] == expected
            return {"model": params.get("model", "first"), "modelProvider": "demo-provider", "reasoningEffort": None}
        assert method == "model/list" and params["includeHidden"]
        if "cursor" not in params:
            return {"data": [{"model": "first", "defaultReasoningEffort": "high",
                              "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "high"}],
                              "serviceTiers": [{"id": "priority"}], "additionalSpeedTiers": ["fast"]}],
                    "nextCursor": "second-page"}
        assert params["cursor"] == "second-page"
        return {"data": [{"model": "second", "defaultReasoningEffort": "low",
                          "supportedReasoningEfforts": [{"reasoningEffort": "low"}],
                          "serviceTiers": []},
                         {"model": "legacy", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}]}

    server.request.side_effect = request
    factory = Mock(return_value=server)
    monkeypatch.setattr(codex_app, "AppServer", factory)
    return path, factory, server


def test_list_and_edit_model_effort_and_tier(catalog, capsys):
    path, factory, server = catalog
    assert cli.main(["config"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "  research model choices: gpt-6.3-astra" in lines
    assert lines[-4:] == [
        "routes = " + json.dumps({k: {**v, "source": "built-in"} for k, v in config.BUILTIN_ROUTES.items()}),
        "  model choices: first, second, legacy",
        "  reasoning_effort choices: low, high",
        "implementer.service_tier = default  (choices: default, priority, fast)  (all routes)",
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


def test_light_route_catalog_default_reaches_shaper_and_chief(catalog, capsys):
    path, factory, _ = catalog
    command = ["config", "routes.light"]
    assert cli.main(command) == 0
    assert '"source": "built-in"' in capsys.readouterr().out
    factory.assert_not_called()

    assert cli.main([*command, "first", "--effort", "low"]) == 0
    assert "restart" not in capsys.readouterr().out
    assert cli.main([*command, "second"]) == 0
    saved = path.read_bytes()
    assert cli.main([*command, "second"]) == 0 and path.read_bytes() == saved
    cfg = config.load(path)
    light = {"model": "second", "reasoning_effort": "low"}
    assert cli.main(["config", "routes.complex", "first", "--effort", "low"]) == 0
    cfg = config.load(path)
    choices = {"light": light, "complex": {"model": "first", "reasoning_effort": "low"}}
    assert cfg.routes == choices and cfg.implementer == {}
    core = cli._core(cfg)
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    assert core.shaper_context(shaper)["routes"] == {**config.BUILTIN_ROUTES, **choices}
    assert core.config_view(chief)["routes"] == {
        k: {**v, "source": "saved" if k in choices else "built-in"}
        for k, v in {**config.BUILTIN_ROUTES, **choices}.items()}
    item = core.intake_add(chief, "Hide the button")["id"]
    args = (shaper, "Button", "S", "Hide the button", [item], "Checked by the UI test")
    pid = core.packet_propose(*args, route="light")["id"]
    assert core.packet_get(chief, pid)["route"] == "light"
    assert snapshot(cfg)["implementer_routes"]["light"] == light

    capsys.readouterr()
    assert cli.main(["config"]) == 0
    listing = capsys.readouterr().out
    assert '"light": {"model": "second", "reasoning_effort": "low", "source": "saved"}' in listing
    assert "choices: first, second, legacy" in listing
    factory.reset_mock()
    assert cli.main([*command, "--clear"]) == 0
    assert config.load(path).routes == {"complex": choices["complex"]}
    factory.assert_not_called()


def test_route_edits_reach_context_and_proposals_without_catalog_checks(catalog, capsys):
    path, _, _ = catalog
    core = cli._core(config.load(path))
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    command = ["config", "routes.complex"]

    def propose():
        item = core.intake_add(chief, "Adjust a label")["id"]
        core.packet_propose(shaper, "Label", "S", "Edit the label", [item], "Mechanical", route="complex")

    assert core.shaper_context(shaper)["routes"] == config.BUILTIN_ROUTES
    assert cli.main([*command, "first"]) == 0
    assert core.shaper_context(shaper)["routes"]["complex"] == {"model": "first", "reasoning_effort": "high"}
    propose()

    # Proposal choices are stable even if the mini lacks the selected effort.
    assert cli.main([*command, "second", "--offline", "--effort", "high"]) == 0
    assert core.shaper_context(shaper)["routes"]["complex"] == {"model": "second", "reasoning_effort": "high"}
    propose()
    assert cli.main([*command, "--clear"]) == 0
    assert core.shaper_context(shaper)["routes"] == config.BUILTIN_ROUTES
    propose()
    assert "restart" not in capsys.readouterr().out


def restart_kicks(home):
    prefix = f"gui/{os.getuid()}/"
    return [["kickstart", "-k", prefix + launchd.job_label(home, "serve")],
            ["kickstart", prefix + launchd.job_label(home, "dispatcher")]]


def test_config_restart_writes_before_waiting_and_holds_server_locks(catalog, launchctl, monkeypatch, capsys):
    path, _, _ = catalog
    home = path.parent
    launchd.install(config.load(path), home)
    _, actions = launchctl
    actions.clear()
    run = subprocess.run

    def check_kick(argv, **kwargs):
        assert argv[:2] == ["launchctl", "kickstart"]
        if "-k" in argv:
            assert upgrade_pending.is_pending(home)
            for role in launchd.SERVER_LOCKS:
                with pytest.raises(agents.LockBusy), agents.locked(home, role):
                    pytest.fail(f"{role} lock is free during server restart")
        else:
            assert not upgrade_pending.is_pending(home)
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", check_kick)
    with ExitStack() as held:
        held.enter_context(agents.locked(home, "shaper"))

        def release(_):
            assert "waiting to restart the server (shaper" in capsys.readouterr().out
            assert not actions
            with config.lock_config_directory(home, wait=False):
                assert config.load(path).routes == {"light": {"model": "first", "reasoning_effort": "high"}}
            assert cli.main(["-i", "demo", "dispatch", "--once"]) == 0
            assert upgrade_pending.PAUSED in capsys.readouterr().out
            held.close()

        monkeypatch.setattr(server_restart.time, "sleep", release)
        assert cli.main(["-i", "demo", "config", "routes.light", "first", "--restart"]) == 0
    assert actions == restart_kicks(home)
    assert "demo: server restarted" in capsys.readouterr().out
    row, = command_log.recent(home, "config", 1)
    assert row["args"]["restart"] and row["args"]["value"] == command_log.REDACTED


@pytest.mark.parametrize("flags", [[], ["--clear"]])
def test_config_restart_applies_unchanged_settings(catalog, launchctl, capsys, flags):
    path, _, _ = catalog
    launchd.install(config.load(path), path.parent)
    _, actions = launchctl
    actions.clear()
    assert cli.main(["config", "routes.light", *flags, "--restart"]) == 0
    assert "Nothing changed" in capsys.readouterr().out
    assert actions == restart_kicks(path.parent)


@pytest.mark.parametrize("args", [
    ["project.merge_policy", "auto"],
    ["policy.handoff_lanes", "2"],
    ["implementer.reasoning_effort", "low"],
    ["implementer.model"],
    ["--all-instances", "implementer.service_tier", "fast"],
])
def test_config_restart_accepts_other_keys(catalog, launchctl, args):
    path, _, _ = catalog
    launchd.install(config.load(path), path.parent)
    _, actions = launchctl
    actions.clear()
    assert cli.main(["config", *args, "--restart"]) == 0
    assert actions == restart_kicks(path.parent)


@pytest.mark.parametrize("interrupt", [False, True])
def test_config_restart_cleans_up_on_failure_or_interrupt(catalog, launchctl, monkeypatch, interrupt):
    path, _, _ = catalog
    home = path.parent
    launchd.install(config.load(path), home)
    command = ["config", "routes.light", "--restart"]

    def fail(argv, **kwargs):
        assert upgrade_pending.is_pending(home)
        raise subprocess.CalledProcessError(1, argv)

    def cancel(_):
        assert upgrade_pending.is_pending(home)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "run", fail)
    if interrupt:
        monkeypatch.setattr(server_restart.time, "sleep", cancel)
        with agents.locked(home, "research"), pytest.raises(KeyboardInterrupt):
            cli.main(command)
    else:
        assert cli.main(command) == 1
    assert not upgrade_pending.is_pending(home)


@pytest.mark.parametrize(("flags", "error"), [
    (["unknown"], "Valid options: first, second, legacy"),
    (["second", "--effort", "high"], "for model 'second'. Valid options: low"),
    (["legacy"], "no default reasoning effort"),
    (["two words", "--effort", "low", "--offline"], "without whitespace"),
    (["second", "--offline"], "--effort"),
])
def test_invalid_light_route_leaves_config_intact(catalog, capsys, flags, error):
    path, _, _ = catalog
    before = path.read_bytes()
    assert cli.main(["config", "routes.light", *flags]) != 0
    assert error in capsys.readouterr().err and path.read_bytes() == before


@pytest.mark.parametrize("legacy", [{"model": "first", "reasoning_effort": "low"}, {"reasoning_effort": "low"}])
def test_single_legacy_light_entry_migrates_at_bootstrap(catalog, legacy):
    from shape_manipulator import upgrade

    path, _, _ = catalog
    cfg = config.load(path)
    del cfg.project["repo_path"]  # This upgrade only needs a catalog, with no Git checkout.
    cfg.policy["light_implementers"] = [legacy]
    path.write_text(config.render(cfg))
    before = path.read_bytes()
    assert config.load(path).routes["light"] == legacy and path.read_bytes() == before
    assert upgrade._prepare(path.parent, wait=True) == 0
    saved = tomllib.loads(path.read_text())
    assert "light_implementers" not in saved["policy"]
    assert saved["routes"] == {"light": {"model": "first", "reasoning_effort": "low"}}
    migrated = path.read_bytes()
    assert upgrade._prepare(path.parent, wait=True) == 0 and path.read_bytes() == migrated


def test_offline_set_and_clear_replace_only_the_named_route(catalog):
    path, factory, _ = catalog
    cfg = config.load(path)
    cfg.policy["light_implementers"] = [{"model": "first", "reasoning_effort": "high"}]
    path.write_text(config.render(cfg))
    assert cli.main(["config", "routes.complex", "unlisted", "--offline", "--effort", "low"]) == 0
    assert cli.main(["config", "routes.light", "--clear"]) == 0
    saved = tomllib.loads(path.read_text())
    assert "light_implementers" not in saved["policy"]
    assert saved["routes"] == {"complex": {"model": "unlisted", "reasoning_effort": "low"}}
    before = path.read_bytes()
    assert cli.main(["config", "routes.default", "--clear"]) == 0
    assert before == path.read_bytes()
    factory.assert_not_called()


def test_named_route_requires_one_complete_pair(catalog):
    path, _, _ = catalog
    cfg = config.load(path)
    for invalid in ([{"model": "first"}], {"reasoning_effort": "low"}, {"model": "first"}):
        cfg.routes = {"light": invalid}
        path.write_text(config.render(cfg))
        with pytest.raises(ValueError, match="requires exactly model and reasoning_effort"):
            config.load(path)


@pytest.mark.parametrize("execution", ["handoff", "attached"])
def test_propose_revise_and_decide_packet_settings(catalog, execution):
    path, factory, _ = catalog
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    low = {"reasoning_effort": "low"}
    second = {"model": "second", **low}
    with config.edit_config(path) as doc:
        doc["routes"] = {"light": {"model": "first", **low}, "complex": second}
        doc["implementer"] = {"model": "first", "reasoning_effort": "high", "service_tier": "default"}
    cfg = config.load(path)
    core = cli._core(cfg)
    item = core.intake_add(chief, "Adjust the label", labels=["attached"] if execution == "attached" else [])["id"]
    args = (shaper, "Label", "S", "Rename the label", [item], "One literal")
    with pytest.raises(HandleError, match="route must be"):
        core.packet_propose(*args, route=second, execution=execution)
    pid = core.packet_propose(*args, route="light", execution=execution)["id"]
    proposal, = core.store.events(kinds=["packet_proposed"])
    assert proposal.payload["route"] == "light" and "implementer" not in proposal.payload
    assert core.packet_get(chief, pid)["route"] == core.status(chief)["awaiting_decision"][0]["route"] == "light"
    assert "Light route" in cli.board(cfg, core.store, path.parent)
    view = snapshot(cfg)
    assert view["implementer_routes"] == {"default": {"model": "first", "reasoning_effort": "high"},
                                          "light": {"model": "first", "reasoning_effort": "low"}, "complex": second}
    assert view["packets"][0]["route"] == "light"
    core.packet_revise(shaper, pid, "Change two labels", "Mechanical")
    assert core.packet_get(chief, pid)["route"] == "light"
    core.packet_revise(shaper, pid, "Change two labels", "Mechanical", route="complex")
    assert core.packet_get(chief, pid, view="current")["route"] == "complex"
    core.packet_revise(shaper, pid, "Change two labels", "Mechanical", route="default")
    row, = snapshot(cfg, view="live")["packets"]
    assert row["route"] == "default" and row["model"] is None and row["reasoning_effort"] is None
    factory.reset_mock()
    core.packet_route(chief, pid, {})
    factory.assert_not_called()
    assert core.packet_get(chief, pid)["implementer"] == {}
    core.packet_route(chief, pid, route="complex")
    assert core.packet_get(chief, pid)["route"] == "complex"
    with pytest.raises(HandleError, match="Unsupported implementer.reasoning_effort"):
        core.packet_route(chief, pid, {"model": "second", "reasoning_effort": "high"})
    core.packet_route(chief, pid, {"model": "first"})
    assert "Pinned · model=first" in cli.board(cfg, core.store, path.parent)
    row, = snapshot(cfg)["packets"]
    assert (row["route"], row["model"], row["reasoning_effort"]) == ("pinned", "first", None)
    with pytest.raises(HandleError, match="Unsupported implementer"):
        core.packet_decide(chief, pid, "go", implementer={"model": "unknown"})
    assert core.packet_get(chief, pid)["state"] == "proposed"
    core.packet_decide(chief, pid, "go", implementer=low)
    assert core.packet_get(chief, pid)["implementer"] == low
    with pytest.raises(HandleError, match="fresh go"):
        core.packet_revise(shaper, pid, "Two labels", "Routine", minor=True, route="light")
    core.packet_revise(shaper, pid, "Across interfaces", "Interactions", minor=False, route="default")
    assert core.packet_get(chief, pid)["implementer"] == {}
    core.packet_route(chief, pid, second)
    core.packet_decide(chief, pid, "go", implementer={})
    core.store.rebuild_index()
    assert core.packet_get(chief, pid)["implementer"] == {} and core.store.verify() == []


@pytest.mark.parametrize("execution", ["handoff", "attached"])
def test_cannot_select_custom_route(catalog, execution):
    path, factory, _ = catalog
    core = cli._core(config.load(path))
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    item = core.intake_add(chief, "Simplify label")["id"]
    args = (shaper, "Label", "S", "Edit label", [item], "One file")
    with pytest.raises(HandleError, match="route must be"):
        core.packet_propose(*args, route="custom", execution=execution)
    pid = core.packet_propose(*args, execution=execution)["id"]
    with pytest.raises(HandleError, match="route must be"):
        core.packet_revise(shaper, pid, "Edit label", "Mechanical", route="custom")
    with pytest.raises(HandleError, match="route must be"):
        core.packet_decide(chief, pid, "go", route="custom")
    factory.assert_not_called()
    with pytest.raises(HandleError, match="only model and reasoning_effort"):
        core.packet_route(chief, pid, {"service_tier": "priority"})
    core.packet_route(chief, pid, {"model": "first"})
    core.packet_decide(chief, pid, "go", execution="attached")
    assert core.packet_get(chief, pid)["implementer"] == {"model": "first"}


@pytest.mark.parametrize(("before", "override", "expected"), [
    ({"route": "light"}, {}, "light"),
    ({"implementer": {"reasoning_effort": "low"}}, {}, "pinned"),
    ({"implementer": {"model": "first"}}, {"route": "light"}, "light"),
    ({"route": "light"}, {"implementer": {"model": "first"}}, "pinned"),
    ({"route": "light"}, {"route": "default"}, "default"),
])
def test_switch_to_attached_keeps_route_unless_overridden(catalog, before, override, expected):
    path, _, _ = catalog
    with config.edit_config(path) as doc:
        doc["routes"] = {"light": {"model": "first", "reasoning_effort": "low"}}
    cfg = config.load(path)
    core = cli._core(cfg)
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    item = core.intake_add(chief, "Adjust the label")["id"]
    pid = core.packet_propose(shaper, "Label", "S", "Rename the label", [item], "One literal")["id"]
    core.packet_route(chief, pid, **before)
    core.packet_decide(chief, pid, "go", execution="attached", **override)
    core.store.rebuild_index()
    packet = core.packet_get(chief, pid)
    assert (packet["state"], packet["execution"], packet["route"]) == ("approved", "attached", expected)
    assert packet["implementer"] == (override or before).get("implementer", {})
    assert core.store.verify() == []


def test_repair_unknown_offline_model_before_first_bootstrap(catalog, capsys):
    path, _, server = catalog
    assert cli.main(["config", "--offline", "implementer.model", "typo"]) == 0
    assert cli.main(["config"]) == 0
    assert '"model": "typo"' in (out := capsys.readouterr().out) and "model choices: first, second, legacy" in out
    assert config.load(path).implementer == {"model": "typo", "service_tier": "default"}
    probe = server.request.call_args
    assert probe.args[0] == "thread/start" and "model" not in probe.args[1]
    assert cli.main(["config", "implementer.model", "first"]) == 0
    assert config.load(path).implementer == {"model": "first", "service_tier": "default"}


def test_catalog_helps_repair_a_preexisting_unknown_model(catalog, capsys):
    path, _, _ = catalog
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "retired", "reasoning_effort": "low", "service_tier": "default"}
    before = path.read_bytes()
    assert cli.main(["config"]) == 0
    assert '"model": "retired"' in (out := capsys.readouterr().out) and "model choices: first, second, legacy" in out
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
        assert '"model": "first"' in view.out and "app-server exited" in view.err
    factory.reset_mock()
    assert cli.main(["config", "--offline", "implementer.model", "two words"]) == 1
    assert path.read_bytes() == before
    assert cli.main(["config", "--offline", "implementer.model", "custom"]) == 0
    expected = {"model": "custom"}
    if pinned:
        expected.update(service_tier="default")
    assert config.load(path).implementer == expected
    factory.assert_not_called()


def pinned_instance(name, model="first", tier="default"):
    path = config.root() / name / "config.toml"
    config.init(path, project_name=name)
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": model, "reasoning_effort": "low", "service_tier": tier}
    return path


def test_bulk_light_routes_validate_inherited_tier_before_writing(catalog, capsys):
    demo, _, _ = catalog
    alpha = pinned_instance("alpha", tier="priority")
    command = ["config", "--all-instances", "routes.light"]
    before = [p.read_bytes() for p in (demo, alpha)]
    assert cli.main([*command, "second"]) == 1
    assert "alpha: routes.light: Unsupported implementer.service_tier" in capsys.readouterr().err
    assert [p.read_bytes() for p in (demo, alpha)] == before
    assert cli.main([*command, "first"]) == 0
    assert "restart" not in capsys.readouterr().out
    for path in (demo, alpha):
        assert config.load(path).routes == {"light": {"model": "first", "reasoning_effort": "high"}}
    assert cli.main([*command, "--clear"]) == 0
    assert all(config.load(p).routes == {} for p in (demo, alpha))


def test_bulk_restart_selects_changed_instances_and_reports_unmanaged(catalog, launchctl, capsys):
    demo, _, _ = catalog
    other = pinned_instance("other")
    shared = pinned_instance("shared")
    shared.unlink()
    shared.symlink_to(demo)
    unmanaged = pinned_instance("unmanaged")
    for path in (demo, other, shared):
        launchd.install(config.load(path), path.parent)
    _, actions = launchctl
    actions.clear()
    (config.root() / "demo-alias").symlink_to(demo.parent, target_is_directory=True)
    for path in (demo, unmanaged):
        with config.edit_config(path) as doc:
            doc["routes"] = {"light": {"model": "first", "reasoning_effort": "low"}}

    command = ["config", "--all-instances", "routes.light", "--restart"]
    assert cli.main([*command, "--clear"]) == 1
    assert "unmanaged: not managed by launchd; restart `sm serve` yourself" in capsys.readouterr().err
    assert config.load(unmanaged).routes == {}

    assert actions == restart_kicks(demo.parent) + restart_kicks(shared.parent)
    actions.clear()
    with config.edit_config(demo) as doc:
        doc["routes"] = {"light": {"model": "first", "reasoning_effort": "low"}}
    assert cli.main([*command, "--clear"]) == 0  # The unmanaged instance was already up to date.
    assert actions == restart_kicks(demo.parent) + restart_kicks(shared.parent)
    actions.clear()
    assert cli.main(command) == 1
    assert "Nothing changed" in capsys.readouterr().out
    assert actions == restart_kicks(demo.parent) + restart_kicks(other.parent) + restart_kicks(shared.parent)


def test_bulk_tier_read_write_and_history(catalog, capsys, monkeypatch, tmp_path):
    demo, factory, _ = catalog
    alpha = pinned_instance("alpha", tier="fast")
    beta = pinned_instance("beta")
    monkeypatch.setenv("SM_INSTANCE", "alpha")
    key = "implementer.service_tier"
    command = ["config", "--all-instances", key]
    before = demo.read_bytes()
    assert cli.main(command) == 0
    assert capsys.readouterr() == (
        f"alpha: {key} = fast\nbeta: {key} = default\ndemo: {key} = (unpinned)\n", "")
    assert demo.read_bytes() == before
    factory.assert_not_called()

    inode = alpha.stat().st_ino
    assert cli.main([*command, "fast"]) == 0
    assert capsys.readouterr() == (
        f"alpha: {key} fast (unchanged)\nbeta: {key} default -> fast\ndemo: {key} (unpinned) -> fast\n", "")
    assert alpha.stat().st_ino == inode
    for path in (alpha, beta, demo):
        assert config.load(path).implementer["service_tier"] == "fast"
        assert path.stat().st_mode & 0o777 == 0o600
        write, read = command_log.recent(path.parent, "config", 10)
        assert write["args"] == {"all_instances": True, "key": key, "value": "fast"} and write["exit_code"] == 0
        assert read["args"] == {"all_instances": True, "key": key} and read["exit_code"] == 0
    assert [call.kwargs["cwd"] for call in factory.call_args_list] == [alpha.parent, beta.parent, tmp_path]


@pytest.mark.parametrize("options", [[], ["--until", "23:59"]])
def test_bulk_rejection_reports_every_incompatible_model_before_any_write(catalog, capsys, monkeypatch, options):
    monkeypatch.setattr(config, "implementer_now", lambda: datetime(2030, 1, 1, 12).astimezone(UTC))
    demo, _, _ = catalog
    paths = [demo, pinned_instance("another", model="second"), pinned_instance("third", model="second")]
    before = [path.read_bytes() for path in paths]
    assert cli.main(["config", "--all-instances", "implementer.service_tier", "fast", *options]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    for name in ("another", "third"):
        assert f"{name}: Unsupported implementer.service_tier 'fast' for model 'second'. Valid options: default." in err
    assert "demo:" not in err
    assert [path.read_bytes() for path in paths] == before
    for path in paths:
        row, = command_log.recent(path.parent, "config", 1)
        assert row["args"]["all_instances"] and row["exit_code"] == 1


def test_bulk_override_expires_in_all_views_with_each_instances_original_pin(catalog, monkeypatch, capsys):
    demo, _, _ = catalog  # The usual bootstrap supplies this instance's fallback.
    other = pinned_instance("other", tier="priority")
    now = datetime(2030, 1, 1, 12).astimezone(UTC)
    expiry = datetime(2030, 1, 1, 23, 59).astimezone(UTC)
    monkeypatch.setattr(config, "implementer_now", lambda: now)
    key = "implementer.service_tier"
    bulk = ["config", "--all-instances", key]
    assert cli.main([*bulk, "fast", "--until", "23:59"]) == 0
    saved = [path.read_bytes() for path in (demo, other)]
    capsys.readouterr()
    assert cli.main(bulk) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"demo: {key} = fast (until 23:59, then default)",
        f"other: {key} = fast (until 23:59, then priority)",
    ]
    for path, pinned in [(demo, "default"), (other, "priority")]:
        assert config.load(path).implementer["service_tier"] == pinned
        view = inspection.public_config(path.parent)
        assert view["implementer"]["service_tier"] == "fast"
        assert view["implementer_overrides"] == {"service_tier": {"until": expiry.isoformat(), "pinned": pinned}}
        assert cli.main(["-i", path.parent.name, "config"]) == 0
        assert f"{key} = fast (until 23:59, then {pinned})  (choices:" in capsys.readouterr().out

    now = expiry
    assert cli.main(bulk) == 0
    assert capsys.readouterr().out.splitlines() == [f"demo: {key} = default", f"other: {key} = priority"]
    for path, pinned in [(demo, "default"), (other, "priority")]:
        assert cli.main(["-i", path.parent.name, "config", key]) == 0
        assert capsys.readouterr().out.strip() == f"{key} = {pinned}"
        view = inspection.public_config(path.parent)
        assert view["implementer"]["service_tier"] == pinned and not view["implementer_overrides"]
    assert [path.read_bytes() for path in (demo, other)] == saved


def test_replace_clear_and_plain_set_affect_only_the_named_override(catalog, monkeypatch, capsys):
    path, _, _ = catalog
    now = datetime(2030, 1, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(config, "implementer_now", lambda: now)
    tier = ["config", "implementer.service_tier"]
    expiry = "2030-01-03T09:30:00+05:30"
    assert cli.main([*tier, "priority", "--until", expiry]) == 0
    assert cli.main([*tier, "fast", "--until", expiry]) == 0
    assert cli.main(["config", "implementer.reasoning_effort", "low", "--until", expiry]) == 0
    view = inspection.public_config(path.parent)
    assert view["implementer_overrides"]["service_tier"] == {"until": "2030-01-03T04:00:00+00:00", "pinned": "default"}
    assert cli.main(["config", "--all-instances", "implementer.service_tier", "--clear-override"]) == 0
    assert " -> default" in capsys.readouterr().out
    assert cli.main(["config", "implementer.reasoning_effort", "low"]) == 0
    now += timedelta(days=3)
    settings = config.load(path).implementer
    assert settings == {"reasoning_effort": "low", "service_tier": "default"}


def test_overlapping_overrides_validate_the_model_at_each_expiry(catalog, monkeypatch, capsys):
    path, _, _ = catalog
    monkeypatch.setattr(config, "implementer_now", lambda: datetime(2030, 1, 1, 12).astimezone(UTC))
    assert cli.main(["config", "implementer.reasoning_effort", "low"]) == 0
    assert cli.main(["config", "implementer.model", "second"]) == 0
    assert cli.main(["config", "implementer.model", "first", "--until", "15:00"]) == 0
    tier = ["config", "implementer.service_tier", "fast", "--until"]
    before = path.read_bytes()
    assert cli.main([*tier, "16:00"]) == 1
    assert "for model 'second'" in capsys.readouterr().err and path.read_bytes() == before
    assert cli.main([*tier, "14:00"]) == 0
    before = path.read_bytes()
    assert cli.main(["config", "implementer.model", "--clear-override"]) == 1
    assert "for model 'second'" in capsys.readouterr().err and path.read_bytes() == before


def test_offline_override_discovers_its_fallback_on_the_next_online_read(catalog, monkeypatch, capsys):
    path, factory, server = catalog
    monkeypatch.setattr(config, "implementer_now", lambda: datetime(2030, 1, 1, 12).astimezone(UTC))
    assert cli.main(["config", "--offline", "implementer.service_tier", "fast", "--until", "23:59"]) == 0
    factory.assert_not_called()
    assert "service_tier" not in config.load(path).implementer
    capsys.readouterr()
    assert cli.main(["config", "implementer.service_tier"]) == 0
    assert "fast (until 23:59, then default)" in capsys.readouterr().out
    probe, = [call for call in server.request.call_args_list if call.args[0] == "thread/start"]
    assert "serviceTier" not in probe.args[1]
    assert config.load(path).implementer["service_tier"] == "default"


@pytest.mark.parametrize("args", [
    ["implementer.service_tier", "fast", "--until", "10:00"],
    ["implementer.service_tier", "fast", "--until", "yesterday"],
    ["implementer.service_tier", "fast", "--until", "25:61"],
    ["implementer.service_tier", "--until", "23:59"],
    ["merge_policy", "auto", "--until", "23:59"],
    ["--all-instances", "policy.handoff_lanes", "2", "--until", "23:59"],
    ["merge_policy", "--clear-override"],
    ["implementer.model", "first", "--clear-override"],
])
def test_invalid_override_args_leave_config_untouched(catalog, monkeypatch, args):
    path, factory, _ = catalog
    before = path.read_bytes()
    monkeypatch.setattr(config, "implementer_now", lambda: datetime(2030, 1, 1, 12).astimezone(UTC))
    assert cli.main(["config", *args]) != 0
    factory.assert_not_called()
    assert path.read_bytes() == before


def test_bulk_requires_explicit_scope_and_public_key(catalog, capsys):
    demo, factory, _ = catalog
    other = pinned_instance("other")
    before = [path.read_bytes() for path in (demo, other)]
    key = "implementer.service_tier"
    assert cli.main(["config", key, "fast"]) != 0
    assert "several instances" in capsys.readouterr().err
    assert cli.main(["-i", "demo", "config", "--all-instances", key, "fast"]) == 2
    assert "--all-instances cannot be combined with -i" in capsys.readouterr().err
    assert cli.main(["config", "--all-instances"]) == 2
    assert "requires a config key" in capsys.readouterr().err
    with pytest.raises(SystemExit) as offline:
        cli.main(["config", "--all-instances", "--offline", key, "fast"])
    assert offline.value.code == 2
    for values in ([], ["private-new-value"]):
        with pytest.raises(SystemExit) as rejected:
            cli.main(["config", "--all-instances", "roles.chief", *values])
        assert rejected.value.code == 2
        out, err = capsys.readouterr()
        assert not out and "invalid choice: 'roles.chief'" in err
        assert "private-new-value" not in err
    factory.assert_not_called()
    assert [path.read_bytes() for path in (demo, other)] == before


def test_bulk_merge_policy_supports_default_and_alias(catalog, capsys):
    demo, factory, _ = catalog
    other = pinned_instance("other")
    assert cli.main(["-i", "other", "config", "project.merge_policy", "auto"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "--all-instances", "merge_policy", "auto"]) == 0
    assert capsys.readouterr() == ("demo: merge_policy review -> auto\nother: merge_policy auto (unchanged)\n", "")
    assert cli.main(["config", "--all-instances", "project.merge_policy"]) == 0
    assert capsys.readouterr() == ("demo: project.merge_policy = auto\nother: project.merge_policy = auto\n", "")
    assert config.load(demo).merge_policy == config.load(other).merge_policy == "auto"
    factory.assert_not_called()


def test_bulk_edits_share_directory_lock_for_symlinked_configs(tmp_path):
    shared = tmp_path / "configs"
    shared.mkdir()
    for name in ("a", "b"):
        path = pinned_instance(name)
        target = shared / f"{name}.toml"
        path.rename(target)
        path.symlink_to(target)
    (config.root() / "alias").symlink_to(config.root() / "a", target_is_directory=True)

    result = subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "config", "--all-instances",
                             "merge_policy", "auto"], capture_output=True, text=True, timeout=10, check=True)
    for name in ("a", "alias", "b"):
        assert f"{name}: merge_policy review -> auto" in result.stdout.splitlines()
        assert config.load(config.root() / name / "config.toml").merge_policy == "auto"
        assert len(command_log.recent(config.root() / name, "config", 10)) == 1


def public_rows(capsys):
    assert cli.main(["-i", "demo", "config", "--json"]) == 0
    result = capsys.readouterr()
    assert not result.err
    view = json.loads(result.out)
    return view["revision"], {row["key"]: row for group in view["groups"] for row in group["rows"]}


def test_public_catalog_matches_edits_without_pinning(catalog, capsys):
    path, factory, server = catalog
    before = path.read_bytes()
    revision, _ = public_rows(capsys)
    factory.assert_not_called()
    assert cli.main(["config", "--json", "--catalog"]) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["defaults"] == {"service_tier": "default"}
    models = response["models"]
    assert models == {
        "first": {"reasoning_effort": ["low", "high"], "default_effort": "high",
                  "service_tier": ["default", "priority", "fast"]},
        "second": {"reasoning_effort": ["low"], "default_effort": "low", "service_tier": ["default"]},
        "legacy": {"reasoning_effort": ["low"]},
    }
    assert public_rows(capsys)[0] == revision and path.read_bytes() == before
    factory.assert_called_once()
    assert [c.args[0] for c in server.request.call_args_list] == ["model/list", "model/list", "thread/start"]

    for model, choices in models.items():
        for effort in ("low", "high", "unknown"):
            accepted = effort in choices["reasoning_effort"]
            assert (cli.main(["config", "routes.light", model, "--effort", effort]) == 0) == accepted
        assert cli.main(["config", "implementer.reasoning_effort", "low"]) == 0
        assert cli.main(["config", "implementer.model", model]) == 0
        for tier in ("fast", "priority", "custom", "default"):
            accepted = "service_tier" not in choices or tier in choices["service_tier"]
            assert (cli.main(["config", "implementer.service_tier", tier]) == 0) == accepted


def test_public_catalog_filters_identifiers_and_private_diagnostics(catalog, capsys):
    path, factory, server = catalog
    token = config.load(path).tokens["chief"]
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "safe", "reasoning_effort": "low", "service_tier": "default"}
    server.request.side_effect = None
    server.request.return_value = {"data": [
        {"model": "private:model", "supportedReasoningEfforts": []},
        {"model": token, "supportedReasoningEfforts": []},
        {"model": "safe", "description": "private", "additionalSpeedTiers": [token],
         "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "sk-1234567890123456789"}]},
    ]}
    assert cli.main(["config", "--json", "--catalog"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "models": {"safe": {"reasoning_effort": ["low"], "service_tier": ["default"]}}, "defaults": {},
    }
    revision, _ = public_rows(capsys)
    assert cli.main(["config", "--if-current=" + revision, "--", "implementer.model", "gone"]) == 1
    error = capsys.readouterr().err
    assert "safe" in error and token not in error and "private" not in error
    factory.side_effect = OSError("private error")
    assert cli.main(["config", "--json", "--catalog"]) == 1
    result = capsys.readouterr()
    assert not result.out and "catalog" in result.err and "private" not in result.err
    assert public_rows(capsys)[0] == revision


def test_public_config_read_only_and_redacted(catalog, capsys):
    path, factory, _ = catalog
    token = config.load(path).tokens["chief"]
    with config.edit_config(path) as doc:
        doc.setdefault("agents", {})["shaper"] = ["claude", "--mcp-config", "private-mcp", "--model", token]
        doc["agents"]["implementer"] = ["private-harness", "--secret", "private-argv"]
        doc.setdefault("policy", {})["notify_command"] = ["private-webhook"]
        doc["implementer"] = {"model": token}
        doc["routes"] = {"small": {"model": "sk-1234567890123456789", "reasoning_effort": "low"}}
        doc["project"]["repo_path"] = "https://private@repo"
    before = path.read_bytes()
    assert cli.main(["config", "--json"]) == 0
    result = capsys.readouterr()
    for secret in (*config.load(path).tokens.values(), "private-", "private@", "sk-123", "--mcp-config"):
        assert secret not in result.out + result.err
    assert "[redacted]" in result.out
    _, rows = public_rows(capsys)
    assert not rows["routes.default"].get("editable") and not rows["routes.small"].get("editable")
    assert rows["implementer.service_tier"]["value"] is None
    assert path.read_bytes() == before
    factory.assert_not_called()


def test_settings_groups_cover_each_public_key_once(catalog, capsys):
    path, _, _ = catalog
    with config.edit_config(path) as doc:
        doc["routes"] = {"small": {"model": "first", "reasoning_effort": "low"}}
    public = inspection.public_config(path.parent)
    assert cli.main(["config", "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    digest = json.dumps([path.parent.name, public, config.BUILTIN_ROUTES], sort_keys=True).encode()
    assert view["revision"] == hashlib.sha256(digest).hexdigest()

    groups = view["groups"]
    assert [group["title"] for group in groups] == [
        "Hand-offs and implementers", "Chief", "Shaper", "Managed service", "Wiki",
        "Lessons and research", "Harvest and dispatch", "Project", "Server and notifications",
    ]
    for group in groups:
        assert group["description"].strip() and len(group["description"].splitlines()) == 1

    # Derive coverage independently of the layout so an unplaced public setting fails here.
    # Overrides decorate pins and these two launchd intervals already have policy rows.
    expected = {f"{section}.{key}" for section, values in public.items()
                if section not in ("implementer_overrides", "policy_sources") for key in values}
    expected -= {"timer_seconds.shaper", "timer_seconds.harvester"}
    for role in config.ROLE_DEFAULTS:
        assert set(public["agents"][role]) == {"agent", "model", "effort"}
        expected.remove(f"agents.{role}")
        expected.update(f"policy.{role}_{key}" for key in public["agents"][role])
    keys = [[row["key"] for row in group["rows"]] for group in groups]
    assert sorted(key for group in keys for key in group) == sorted(expected)
    assert keys == [
        ["routes.default", "routes.light", "routes.complex", "routes.small", "implementer.service_tier",
         "agents.implementer", "project.merge_policy", "policy.handoff_lanes", "policy.worktree_limit",
         "policy.worktree_idle_days", "timer_seconds.dispatcher"],
        ["policy.chief_agent", "policy.chief_model", "policy.chief_effort", "policy.chief_permission_mode",
         "policy.chief_shell", "policy.chief_live_notices", "policy.chief_idle_seconds", "policy.sync_interval_days",
         "policy.hold_revisit_days", "policy.hold_safety_net_days", "timer_seconds.chief-usage"],
        ["policy.shaper_agent", "policy.shaper_model", "policy.shaper_effort", "policy.max_pending_proposals",
         "policy.max_hands_on", "policy.build_bias_hours", "policy.shape_on_request",
         "policy.shaper_quiet_minutes", "policy.shaper_min_spacing_minutes", "policy.shaper_custodial_interval_hours",
         "timer_seconds.shaper-check"],
        ["service.runbook"],
        ["policy.compactor_agent", "policy.compactor_model", "policy.compactor_effort", "policy.compactor_pending_threshold", "policy.compactor_interval_hours",
         "timer_seconds.compactor", "timer_seconds.wiki-rebuild"],
        ["policy.reviewer_agent", "policy.reviewer_model", "policy.reviewer_effort",
         "policy.research_agent", "policy.research_model", "policy.research_effort",
         "policy.auto_answer_questions",
         "policy.research_thread_model", "policy.research_thread_effort",
         "policy.lesson_issue_repo", "policy.research_thread_timeout_seconds", "timer_seconds.reviewer", "timer_seconds.research"],
        ["policy.completion_agent", "policy.completion_model", "policy.completion_effort", "policy.harvest_interval_seconds",
         "timer_seconds.complete-merges", "timer_seconds.check-merges", "timer_seconds.collect"],
        ["project.name", "project.repo_path", "project.github", "project.base_branch", "project.worktree_root",
         "project.context_path"],
        ["server.host", "server.port", "server.db_path", "policy.notify_command_configured"],
    ]


def test_public_settings_cover_cli_edits_and_timing(catalog, monkeypatch, capsys):
    from shape_manipulator.settings_view import EDITABLE

    monkeypatch.setattr(launchd, "job_installed", lambda home, role: True)
    with pytest.raises(SystemExit) as done:
        cli.main(["config", "--help"])
    assert done.value.code == 0
    help_text = capsys.readouterr().out
    _, rows = public_rows(capsys)
    expected = {"project.merge_policy", "policy.handoff_lanes", "policy.worktree_limit",
                "policy.worktree_idle_days", "policy.chief_shell", "policy.chief_idle_seconds",
                "policy.chief_permission_mode", "policy.chief_live_notices", "policy.research_thread_timeout_seconds",
                "policy.auto_answer_questions",
                *SHAPER_EDITS, *config.ROLE_KEYS, *config.THREAD_KEYS, "service.runbook", "project.context_path", "routes.default", "routes.light", "routes.complex",
                "implementer.service_tier"}
    assert set(EDITABLE) == expected
    assert expected == {key for key, row in rows.items() if row.get("editable")}
    assert rows["routes.default"]["note"] == EDITABLE["routes.default"]
    assert "all routes" in rows["implementer.service_tier"]["title"]
    for key, note in EDITABLE.items():
        assert note and note in help_text and rows[key]["note"] == note
        assert cli._config_key(key)
    assert all(row["note"] for row in rows.values())
    assert rows["project.merge_policy"]["restart"] and not rows["policy.chief_shell"]["restart"]
    assert not rows["service.runbook"]["restart"]
    assert not rows["project.context_path"]["restart"]
    assert not rows["policy.research_agent"]["restart"]
    assert not rows["policy.auto_answer_questions"]["restart"]
    assert rows["policy.research_agent"]["choices"] == ["claude", "codex"]
    assert rows["policy.worktree_limit"]["value"] == "15"
    assert rows["policy.worktree_idle_days"]["value"] == "14"
    assert not rows["policy.worktree_idle_days"]["restart"]
    assert rows["policy.sync_interval_days"]["value"] == "7"
    assert rows["policy.hold_revisit_days"]["value"] == "10"
    assert rows["policy.hold_safety_net_days"]["value"] == "30"
    assert rows["policy.harvest_interval_seconds"]["value"] == "60"
    assert "LaunchAgents" in rows["policy.shaper_custodial_interval_hours"]["note"]


def test_confirmed_config_edit_reload_rejection_and_history(catalog, monkeypatch, capsys):
    path, _, _ = catalog
    monkeypatch.setenv(command_log.CALLER_ENV, "app")
    revision, rows = public_rows(capsys)
    assert rows["project.merge_policy"]["value"] == "review"
    edit = ["-i", "demo", "config", "--if-current=" + revision, "--"]
    assert cli.main([*edit, "policy.handoff_lanes", "3"]) == 0
    row = command_log.recent(path.parent, "config", 1)[0]
    assert row["caller"] == "app" and row["args"]["key"] == "policy.handoff_lanes"
    new, rows = public_rows(capsys)
    assert rows["policy.handoff_lanes"]["value"] == "3" and new != revision
    before = path.read_bytes()
    assert cli.main([*edit, "policy.handoff_lanes", "4"]) == 1
    assert "Settings changed" in capsys.readouterr().err
    for args in (["project.merge_policy", "auto"], ["implementer.model", "--all-instances"]):
        assert cli.main(["-i", "demo", "config", "--if-current=" + new, "--", *args]) == 1
        err = capsys.readouterr().err
        assert cli.main(["config", "--", *args]) == 1
        assert err and err == capsys.readouterr().err
    assert path.read_bytes() == before


def test_confirmed_route_and_override_edits(catalog, capsys):
    def edit(*args):
        revision, _ = public_rows(capsys)
        assert cli.main(["config", "--if-current=" + revision, *args]) == 0
        assert not capsys.readouterr().out
        return public_rows(capsys)[1]

    rows = edit("--effort=low", "--", "routes.light", "second")
    assert rows["routes.light"]["value"] == "second" and rows["routes.light"]["effort"] == "low"
    assert edit("--clear", "--", "routes.light")["routes.light"]["routeSource"] == "built-in"
    until = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    rows = edit("--until=" + until, "--", "implementer.reasoning_effort", "low")
    assert rows["routes.default"]["overrides"]["reasoning_effort"]["pinned"] == "high"
    assert rows["routes.default"]["effort"] == "low"
    rows = edit("--clear-override", "--", "implementer.reasoning_effort")
    assert rows["routes.default"]["effort"] == "high"


def test_confirmed_restart_only_after_validation(catalog, launchctl, capsys):
    path, _, _ = catalog
    launchd.install(config.load(path), path.parent)
    _, actions = launchctl
    actions.clear()
    capsys.readouterr()
    revision, rows = public_rows(capsys)
    assert rows["policy.handoff_lanes"]["restart"]
    command = ["config", "--if-current=" + revision, "--restart", "--", "policy.handoff_lanes"]
    assert cli.main([*command, "0"]) == 1 and not actions
    assert cli.main([*command, "2"]) == 0
    assert actions == restart_kicks(path.parent)


def test_confirmed_edit_redacts_hidden_pin_in_validation_error(catalog, capsys):
    path, _, _ = catalog
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "private:model", "reasoning_effort": "high", "service_tier": "default"}
    revision, rows = public_rows(capsys)
    assert rows["routes.default"]["value"] == "[redacted]"
    assert cli.main(["config", "--if-current=" + revision, "--", "implementer.reasoning_effort", "low"]) == 1
    result = capsys.readouterr()
    assert "[redacted]" in result.err and "private:model" not in result.err + result.out


def test_app_settings_refuse_project_mismatch(catalog, monkeypatch, capsys):
    path, _, _ = catalog
    revision, _ = public_rows(capsys)
    before = path.read_bytes()
    monkeypatch.setenv(command_log.CALLER_ENV, "app")
    monkeypatch.setenv("SM_HOME", str(path.parent))
    command = ["-i", "other", "config"]
    assert cli.main([*command, "--json"]) == 2
    assert cli.main([*command, "--if-current=" + revision, "--", "policy.handoff_lanes", "2"]) == 2
    result = capsys.readouterr()
    assert not result.out and "does not match" in result.err
    assert path.read_bytes() == before


def batch(revision, edits, *flags):
    raw = edits if isinstance(edits, str) else json.dumps(edits)
    return cli.main(["-i", "demo", "config", "--if-current=" + revision, "--batch=" + raw, *flags])


SHAPER_EDITS = {
    "policy.max_hands_on": "none",
    "policy.max_pending_proposals": "none",
    "policy.build_bias_hours": "0",
    "policy.shaper_quiet_minutes": "0",
    "policy.shaper_min_spacing_minutes": "0",
    "policy.shape_on_request": "false",
    "policy.hold_revisit_days": "1",
    "policy.hold_safety_net_days": "2",
}


def test_shaper_rule_edits(catalog, monkeypatch, capsys):
    path, factory, _ = catalog
    monkeypatch.setattr(launchd, "job_installed", lambda *args: True)
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "first", "reasoning_effort": "high", "service_tier": "default"}
        doc["policy"].update(build_bias_hours=0.5, shaper_quiet_minutes=1.5, shaper_min_spacing_minutes=0.25)
    revision, rows = public_rows(capsys)
    assert rows["policy.max_pending_proposals"]["value"] == "5"
    assert "none for no limit" in rows["policy.max_pending_proposals"]["note"]
    assert rows["policy.shape_on_request"]["choices"] == ["true", "false"]
    assert [rows[key]["value"] for key in SHAPER_EDITS if key.endswith(("hours", "minutes"))] == ["0.5", "1.5", "0.25"]
    assert all(rows[key]["editable"] and not rows[key]["restart"] for key in SHAPER_EDITS)
    assert batch(revision, {key: {"value": value} for key, value in SHAPER_EDITS.items()}) == 0
    history = command_log.recent(path.parent, "config", 1)[0]["args"]["batch"]
    assert {entry["key"]: entry["value"] for entry in history} == {
        key: "[redacted]" if value.isdecimal() else value for key, value in SHAPER_EDITS.items()}
    changed, rows = public_rows(capsys)
    assert changed != revision and all(rows[key]["value"] == value for key, value in SHAPER_EDITS.items())
    assert batch(changed, {"policy.max_pending_proposals": {"value": "8"}}) == 0
    assert config.load(path).policy["max_pending_proposals"] == 8
    factory.assert_not_called()


def test_shaper_rules_across_instances(catalog, capsys):
    other = config.root() / "other" / "config.toml"
    config.init(other, project_name="other")
    for key, value in SHAPER_EDITS.items():
        assert cli.main(["config", "--all-instances", key, value]) == 0
        capsys.readouterr()
        for name in ("demo", "other"):
            assert cli.main(["-i", name, "config", key]) == 0
            assert capsys.readouterr().out == f"{key} = {value} (saved)\n"
    assert config.load(other).policy["shape_on_request"] is False


@pytest.mark.parametrize("key,value,expected", [
    ("max_hands_on", "0", "positive whole number"),
    ("max_pending_proposals", "0", "none"),
    ("max_pending_proposals", "unlimited", "positive whole number"),
    ("max_pending_proposals", "1.5", "none"),
    ("build_bias_hours", "0.5", "whole number"),
    ("shaper_quiet_minutes", "-1", "0 or more"),
    ("shaper_min_spacing_minutes", "none", "0 or more"),
    ("shape_on_request", "yes", "true or false"),
    ("hold_revisit_days", "0", "positive whole number"),
    ("hold_safety_net_days", "1.1", "positive whole number"),
    *((key.removeprefix("policy."), "9999999999", "at most") for key in SHAPER_EDITS
      if key.endswith(("days", "hours", "minutes"))),
])
def test_invalid_shaper_edits_match_and_leave_config_untouched(catalog, capsys, key, value, expected):
    path, _, _ = catalog
    before = path.read_bytes()
    revision, _ = public_rows(capsys)
    key = "policy." + key
    assert cli.main(["config", key, value]) == 1
    error = capsys.readouterr().err
    assert key in error and expected in error
    assert batch(revision, {"policy.chief_shell": {"value": "false"}, key: {"value": value}}) == 1
    assert capsys.readouterr().err == error
    assert path.read_bytes() == before
    batch_log, single_log = command_log.recent(path.parent, "config", 2)
    assert single_log["args"]["value"] == batch_log["args"]["batch"][1]["value"] == "[redacted]"


def test_batch_terminal_live_notices(catalog, capsys):
    path, _, _ = catalog
    key = "policy.chief_live_notices"
    revision, rows = public_rows(capsys)
    assert rows[key]["value"] == "false" and rows[key]["choices"] == ["true", "false"]
    assert rows[key]["editable"] and not rows[key]["restart"]
    assert batch(revision, {key: {"value": "on"}}) == 1
    assert "true or false" in capsys.readouterr().err
    assert batch(revision, {key: {"value": "true"}}) == 0
    assert command_log.recent(path.parent, "config", 1)[0]["args"]["batch"] == [{"key": key, "value": "true"}]
    changed, rows = public_rows(capsys)
    assert changed != revision and rows[key]["value"] == "true"


def test_batch_chief_permission_mode(catalog, monkeypatch, capsys):
    path, _, _ = catalog
    monkeypatch.setattr(launchd, "job_installed", lambda home, role: True)
    key = "policy.chief_permission_mode"
    revision, rows = public_rows(capsys)
    assert rows[key]["value"] == "auto" and rows[key]["choices"] == ["auto", "manual"]
    assert rows[key]["editable"] and not rows[key]["restart"]
    original = path.read_bytes()
    assert batch(revision, {key: {"value": "default"}, "policy.chief_shell": {"value": "false"}}) == 1
    assert "auto or manual" in capsys.readouterr().err and path.read_bytes() == original
    assert batch(revision, {key: {"value": "manual"}}) == 0
    assert command_log.recent(path.parent, "config", 1)[0]["args"]["batch"] == [{"key": key, "value": "manual"}]
    changed, rows = public_rows(capsys)
    assert changed != revision and rows[key]["value"] == "manual"


def test_batch_service_runbook(catalog, capsys):
    path, _, _ = catalog
    key = "service.runbook"
    revision, rows = public_rows(capsys)
    assert rows[key]["value"] is None
    original = path.read_bytes()
    assert batch(revision, {key: {"value": "../book"}, "policy.handoff_lanes": {"value": "2"}}) == 1
    assert "relative file path" in capsys.readouterr().err
    assert path.read_bytes() == original
    token = config.load(path).tokens["chief"]
    assert batch(revision, {key: {"value": f"ops/{token}.toml"}}) == 1
    error = capsys.readouterr().err
    assert "public settings" in error and token not in error
    assert path.read_bytes() == original
    assert batch(revision, {key: {"value": "ops/my app.toml"}}) == 0
    assert "Warning" in capsys.readouterr().err
    changed, rows = public_rows(capsys)
    assert changed != revision and rows[key]["value"] == "ops/my app.toml"
    assert "Warning" in rows[key]["note"]
    assert batch(revision, {key: {"clear": True}}) == 1
    assert "Settings changed" in capsys.readouterr().err
    assert batch(changed, {key: {"clear": True}}) == 0
    assert "[service]" not in path.read_text()
    assert public_rows(capsys)[0] == revision


def test_batch_atomic_policy_restart_and_stale_revision(catalog, launchctl, monkeypatch, capsys):
    path, factory, _ = catalog
    launchd.install(config.load(path), path.parent)
    _, actions = launchctl
    actions.clear()
    capsys.readouterr()
    monkeypatch.setenv(command_log.CALLER_ENV, "app")
    revision, _ = public_rows(capsys)
    edits = {"policy.chief_shell": {"value": "true"}, "policy.handoff_lanes": {"value": "3"},
             "project.merge_policy": {"value": "auto"}}
    before = path.read_bytes()
    assert batch(revision, edits, "--restart") == 1
    assert "requires project.merge_policy" in capsys.readouterr().err
    assert path.read_bytes() == before and not actions
    del edits["project.merge_policy"]
    assert batch(revision, edits, "--restart") == 0
    assert actions == restart_kicks(path.parent)
    row = command_log.recent(path.parent, "config", 1)[0]
    assert row["caller"] == "app" and row["args"]["restart"]
    assert row["args"]["batch"] == [{"key": "policy.chief_shell", "value": "true"},
                                     {"key": "policy.handoff_lanes", "value": "[redacted]"}]
    saved = path.read_bytes()
    assert config.load(path).handoff_lanes == 3 and config.load(path).policy["chief_shell"]
    edits = {"project.merge_policy": {"value": "auto"}, "policy.handoff_lanes": {"value": "1"}}
    assert batch(revision, edits, "--restart") == 1
    assert "Settings changed. Reload" in capsys.readouterr().err
    assert path.read_bytes() == saved and actions == restart_kicks(path.parent)
    assert batch(public_rows(capsys)[0], edits) == 0
    assert config.load(path).merge_policy == "auto" and config.load(path).handoff_lanes == 1
    factory.assert_not_called()
    assert "implementer" not in tomllib.loads(path.read_text())


def test_batch_thread_effort_uses_original_route_model(catalog, capsys, monkeypatch):
    from shape_manipulator import adapters

    path, _, _ = catalog
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "first", "reasoning_effort": "low", "service_tier": "default"}
    monkeypatch.setattr(adapters.codex, "models", lambda cfg: {"first": adapters.Model(("low", "high"), "low")})
    revision, _ = public_rows(capsys)
    assert batch(revision, {"routes.default": {"value": "second"},
                            "policy.research_thread_effort": {"value": "high"}}) == 0
    cfg = config.load(path)
    assert cfg.research_thread_pins() == {"model": "first", "effort": "high"}
    assert cfg.route_settings["default"] == {"model": "second", "reasoning_effort": "low"}


def test_batch_model_and_effort_only_valid_together(catalog, capsys):
    path, factory, server = catalog
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "second", "reasoning_effort": "low", "service_tier": "default"}
    server.request.side_effect = None
    server.request.return_value = {"data": [
        {"model": name, "supportedReasoningEfforts": [{"reasoningEffort": effort}]}
        for name, effort in (("first", "high"), ("second", "low"))
    ]}
    revision, _ = public_rows(capsys)
    before = path.read_bytes()
    edits = {"implementer.model": {"value": "first"}, "implementer.reasoning_effort": {"value": "high"}}
    for key, edit in edits.items():
        assert batch(revision, {key: edit}) == 1
        assert "Unsupported implementer.reasoning_effort" in capsys.readouterr().err
        assert path.read_bytes() == before
    factory.reset_mock()
    assert batch(revision, edits) == 0
    factory.assert_called_once()
    assert config.load(path).implementer == {"model": "first", "reasoning_effort": "high", "service_tier": "default"}


def test_batch_route_tier_and_override_expiries(catalog, capsys):
    path, _, _ = catalog
    revision, _ = public_rows(capsys)
    before = path.read_bytes()
    edits = {"routes.light": {"value": "second"}, "implementer.service_tier": {"value": "fast"}}
    assert batch(revision, edits) == 1
    assert "routes.light" in capsys.readouterr().err and path.read_bytes() == before
    edits["implementer.service_tier"]["value"] = "default"
    assert batch(revision, edits) == 0
    assert config.load(path).routes["light"] == {"model": "second", "reasoning_effort": "low"}
    revision, _ = public_rows(capsys)
    before = path.read_bytes()
    assert batch(revision, {"implementer.service_tier": {"value": "fast"}}) == 1
    assert "routes.light" in capsys.readouterr().err
    until = datetime.now(UTC) + timedelta(hours=1)
    edits = {"routes.light": {"clear": True},
             "implementer.model": {"value": "second", "until": (until + timedelta(hours=1)).isoformat()},
             "implementer.reasoning_effort": {"value": "low", "until": until.isoformat()}}
    assert batch(revision, edits) == 1
    assert "reasoning_effort 'high'" in capsys.readouterr().err and path.read_bytes() == before
    edits["implementer.model"]["until"] = until.isoformat()
    assert batch(revision, edits) == 0
    assert not config.load(path).routes
    revision, rows = public_rows(capsys)
    assert rows["routes.default"]["overrides"]["model"]["pinned"] == "first"
    assert batch(revision, {key: {"clear": True} for key in edits if key.startswith("implementer.")}) == 0
    assert "overrides" not in config.load(path).implementer


@pytest.mark.parametrize("edits", [
    {}, [], '{"policy.chief_shell":{"value":"true"},"policy.chief_shell":{"value":"false"}}',
    {"roles.chief": {"value": "secret"}}, {"policy.sync_interval_days": {"value": "1"}},
    {"routes.pinned": {"value": "first"}}, {"routes.NAME": {"value": "first"}},
    {"policy.research_thread_model": {"clear": True}}, {"policy.handoff_lanes": {"value": "1", "until": "22:00"}},
    {"implementer.model": {"value": "second", "effort": "low"}}, {"routes.light": {"value": 42}},
])
def test_batch_rejects_malformed_or_private_edits(catalog, capsys, edits):
    path, factory, _ = catalog
    before = path.read_bytes()
    assert batch(public_rows(capsys)[0], edits) == 1
    assert path.read_bytes() == before
    factory.assert_not_called()


def test_batch_redacts_errors_and_refuses_hidden_rows(catalog, capsys, monkeypatch):
    path, factory, _ = catalog
    monkeypatch.setenv(command_log.CALLER_ENV, "app")
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "private:model", "reasoning_effort": "low", "service_tier": "default"}
        doc["routes"] = {"light": {"model": "private:route", "reasoning_effort": "high"}}
    before = path.read_bytes()
    revision, _ = public_rows(capsys)
    for key in ("implementer.model", "routes.light"):
        assert batch(revision, {key: {"value": "first"}}) == 1
        assert "not publicly editable" in capsys.readouterr().err
    factory.assert_not_called()
    edits = {"policy.handoff_lanes": {"value": "2"}, "implementer.reasoning_effort": {"value": "high"}}
    assert batch(revision, edits) == 1
    result = capsys.readouterr()
    assert "[redacted]" in result.err and "private:" not in result.out + result.err
    factory.side_effect = OSError("private:provider")
    assert batch(revision, edits) == 1
    assert "private:" not in capsys.readouterr().err + (path.parent / command_log.FILENAME).read_text()
    assert path.read_bytes() == before


def test_batch_rejects_one_bad_value_without_pinning_or_restarting(catalog, capsys, monkeypatch):
    path, _, _ = catalog
    monkeypatch.setenv(command_log.CALLER_ENV, "app")
    restart = Mock()
    monkeypatch.setattr(server_restart, "restart_servers", restart)
    before = path.read_bytes()
    revision, _ = public_rows(capsys)
    edits = {"policy.chief_idle_seconds": {"value": "3600"}, "implementer.model": {"value": "first"},
             "routes.light": {"value": "second", "effort": "invalid"}}
    assert batch(revision, edits, "--restart") == 1
    assert "routes.light: Unsupported implementer.reasoning_effort 'invalid'" in capsys.readouterr().err
    assert path.read_bytes() == before
    restart.assert_not_called()
    row = command_log.recent(path.parent, "config", 1)[0]
    assert row["caller"] == "app" and row["exit_code"] == 1
    assert all(private not in json.dumps(row) for private in ("routes.light", "first", '"second"', "invalid"))


def test_batch_redacts_route_validation_and_catalog_choices(catalog, capsys):
    path, _, server = catalog
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "first", "reasoning_effort": "low", "service_tier": "default"}
        doc["routes"] = {"hidden": {"model": "private:route", "reasoning_effort": "high"}}
    server.request.side_effect = None
    server.request.return_value = {"data": [
        {"model": "first", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]},
        {"model": "private:option", "supportedReasoningEfforts": []},
    ]}
    before = path.read_bytes()
    revision, _ = public_rows(capsys)
    assert batch(revision, {"implementer.service_tier": {"value": "custom"}}) == 1
    result = capsys.readouterr()
    assert "routes.hidden" in result.err and "[redacted]" in result.err
    assert "private:" not in result.out + result.err and path.read_bytes() == before


def test_batch_requires_revision_and_single_online_scope(catalog, capsys):
    path, factory, _ = catalog
    before = path.read_bytes()
    payload = '{"policy.handoff_lanes":{"value":"3"}}'
    revision, _ = public_rows(capsys)
    assert cli.main(["config", "--batch", payload]) == 2
    for flags in (["--offline"], ["--json"], ["--all-instances"], ["policy.chief_shell", "false"]):
        assert batch(revision, payload, *flags) == 2
    assert path.read_bytes() == before
    factory.assert_not_called()


def test_default_route_aliases_and_packet_resolution(catalog, capsys):
    path, _, _ = catalog
    command = ["config", "routes.default"]
    assert cli.main([*command, "first", "--effort", "high"]) == 0
    before = path.read_bytes()
    assert cli.main([*command, "second", "--effort", "high"]) == 1
    assert path.read_bytes() == before
    assert cli.main([*command, "second"]) == 0
    assert "routes" not in tomllib.loads(path.read_text())
    capsys.readouterr()
    for key, expected in (("model", "second"), ("reasoning_effort", "low")):
        assert cli.main(["config", "implementer." + key]) == 0
        assert capsys.readouterr().out.splitlines()[-1] == f"implementer.{key} = {expected}"
    assert cli.main(["config", "implementer.model", "first"]) == 0
    assert cli.main(["config", "implementer.reasoning_effort", "high"]) == 0
    assert cli.main(command) == 0
    assert 'routes.default = {"model": "first", "reasoning_effort": "high", "source": "saved"}' in capsys.readouterr().out
    assert cli.main([*command, "first", "--effort", "low"]) == 0
    cfg = config.load(path)
    for choice in ({}, {"model": "second"}, {"reasoning_effort": "high"}):
        route = "pinned" if choice else "default"
        result = implementer.kickoff_settings(cfg, path.parent, {"route": route, "implementer": choice},
                                              path.parent)
        assert result.applied_route == route and result.requested == choice
        assert result.values == {"model": "first", "reasoning_effort": "low", "service_tier": "default", **choice}


def test_default_route_bulk_and_offline(catalog, capsys):
    demo, factory, _ = catalog
    assert cli.main(["config", "--offline", "routes.default", "future", "--effort", "max"]) == 0
    assert config.load(demo).implementer == {"model": "future", "reasoning_effort": "max"}
    factory.assert_not_called()
    other = pinned_instance("other", tier="priority")
    before = [p.read_bytes() for p in (demo, other)]
    command = ["config", "--all-instances", "routes.default"]
    assert cli.main([*command, "second"]) == 1
    assert "other: Unsupported implementer.service_tier" in capsys.readouterr().err
    assert [p.read_bytes() for p in (demo, other)] == before
    assert cli.main([*command, "first"]) == 0
    for path in (demo, other):
        assert config.load(path).route_settings["default"] == {"model": "first", "reasoning_effort": "high"}

    assert cli.main([*command, "--clear"]) == 0
    for path in (demo, other):
        assert "model" not in config.load(path).implementer
        assert config.load(path).route_settings["default"] == config.BUILTIN_ROUTES["default"]


def test_default_batch_alias_conflicts_and_clear(catalog, capsys):
    path, _, _ = catalog
    revision, _ = public_rows(capsys)
    before = path.read_bytes()
    assert batch(revision, {"routes.default": {"clear": True}, "implementer.model": {"value": "first"}}) == 1
    assert "Conflicting edits" in capsys.readouterr().err
    edit = {"routes.default": {"value": "second"}, "policy.handoff_lanes": {"value": "3"}}
    for edits in ({"implementer.model": {"value": "first"}, **edit},
                  {**edit, "implementer.reasoning_effort": {"value": "high"}}):
        assert batch(revision, edits) == 1
        assert "Conflicting edits" in capsys.readouterr().err
        assert path.read_bytes() == before
    assert batch(revision, {**edit, "implementer.reasoning_effort": {"value": "low"}}) == 0
    assert config.load(path).implementer == {"model": "second", "reasoning_effort": "low"}


def test_default_route_saved_pair_under_overrides(catalog, capsys, monkeypatch):
    path, _, _ = catalog
    now = datetime(2030, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(config, "implementer_now", lambda: now)
    until = (now + timedelta(days=1)).isoformat()
    assert cli.main(["config", "implementer.reasoning_effort", "low", "--until", until]) == 0
    assert cli.main(["config", "implementer.model", "second", "--until", until]) == 0
    assert cli.main(["config", "routes.default", "first", "--effort", "low"]) == 0
    capsys.readouterr()
    revision, rows = public_rows(capsys)
    active = rows["routes.default"]
    assert active["value"] == "second" and active["effort"] == "low"
    assert active["overrides"]["model"] == {"until": until, "pinned": "first"}
    assert batch(revision, {"routes.default": {"value": "first", "effort": "high"}}) == 0
    route = inspection.public_config(path.parent)["routes"]["default"]
    assert route["model"] == "second" and route["reasoning_effort"] == "low"
    assert route["overrides"]["reasoning_effort"] == {"until": until, "pinned": "high"}
    capsys.readouterr()
    assert cli.main(["config", "routes.default"]) == 0
    assert json.loads(capsys.readouterr().out.split(" = ")[1]) == route
    now += timedelta(days=1)
    assert config.load(path).route_settings["default"] == {"model": "first", "reasoning_effort": "high"}


def test_default_override_redacts_saved_and_effective_values(catalog, capsys):
    path, _, _ = catalog
    token = config.load(path).tokens["chief"]
    with config.edit_config(path) as doc:
        doc["implementer"] = {
            "model": token, "reasoning_effort": "low", "service_tier": "default",
            "overrides": {
                "model": {"value": "first", "until": datetime.now(UTC) + timedelta(days=1)},
                "reasoning_effort": {"value": "private:effort", "until": datetime.now(UTC) + timedelta(days=2)},
            },
        }
    before = path.read_bytes()
    for args in ([], ["routes"], ["routes.default"], ["--all-instances", "routes.default"],
                 ["implementer.model"], ["implementer.reasoning_effort"], ["--json"]):
        assert cli.main(["config", *args]) == 0
        result = capsys.readouterr()
        assert "[redacted]" in result.out
        assert token not in result.out + result.err and "private:effort" not in result.out + result.err
    route = inspection.public_config(path.parent)["routes"]["default"]
    assert route["overrides"]["model"]["pinned"] == route["reasoning_effort"] == "[redacted]"
    revision, rows = public_rows(capsys)
    assert not rows["routes.default"].get("editable")
    for key in ("routes.default", "implementer.model", "implementer.reasoning_effort"):
        assert batch(revision, {key: {"value": "first"}}) == 1
        assert "not publicly editable" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_default_route_validates_saved_pair_at_override_expiry(catalog, capsys):
    path, _, _ = catalog
    until = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    assert cli.main(["config", "implementer.reasoning_effort", "low", "--until", until]) == 0
    capsys.readouterr()
    revision, _ = public_rows(capsys)
    before = path.read_bytes()
    assert cli.main(["config", "routes.default", "second", "--effort", "high"]) == 1
    assert batch(revision, {"routes.default": {"value": "second", "effort": "high"}}) == 1
    assert capsys.readouterr().err.count("Unsupported implementer.reasoning_effort 'high'") == 2
    assert path.read_bytes() == before


@pytest.mark.parametrize("name", ["default", "light", "complex"])
def test_clear_saved_pair_even_when_builtin_missing(catalog, capsys, name):
    path, factory, _ = catalog
    key = "routes." + name
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "second", "reasoning_effort": "low", "service_tier": "priority",
                              "overrides": {"model": {"value": "first", "until": datetime.now(UTC) + timedelta(days=1)}}}
        doc["routes"] = {"light": config.BUILTIN_ROUTES["light"], "complex": config.BUILTIN_ROUTES["complex"]}
    revision, rows = public_rows(capsys)
    assert rows[key]["routeSource"] == "saved" and rows[key]["builtIn"] == config.BUILTIN_ROUTES[name]
    assert batch(revision, {key: {"clear": True}}) == 0
    revision, rows = public_rows(capsys)
    assert rows[key]["routeSource"] == "built-in"
    cfg = config.load(path)
    assert cfg.research_thread_pins() == {"model": "second", "effort": "low"}
    assert cfg.implementer["service_tier"] == "priority" and "model" in cfg.implementer["overrides"]
    if name == "default":
        assert "model" not in cfg.implementer and "reasoning_effort" not in cfg.implementer
    else:
        assert name not in cfg.routes
    assert batch(revision, {"project.merge_policy": {"value": "auto"}}) == 0
    factory.assert_not_called()


def test_legacy_custom_route_is_read_only_and_removable(catalog, capsys):
    from shape_manipulator import upgrade

    path, _, _ = catalog
    pair = {"model": "second", "reasoning_effort": "low"}
    with config.edit_config(path) as doc:
        del doc["project"]["repo_path"]
        doc["project"]["name"] = "other"
        doc["routes"] = {"batch": pair}
    for command in (lambda: upgrade._prepare(path.parent, wait=True), lambda: cli.main(["config"])):
        assert command() == 0
        warning = capsys.readouterr().err
        assert "batch is no longer offered" in warning and "sm -i demo config routes.batch --clear" in warning
    cfg = config.load(path)
    core = cli._core(cfg)
    assert core.shaper_context(Caller.for_role("shaper"))["routes"] == config.BUILTIN_ROUTES
    revision, rows = public_rows(capsys)
    assert not rows["routes.batch"].get("editable")
    for name in ("batch", "custom"):
        key = "routes." + name
        assert cli.main(["config", key, "first", "--offline", "--effort", "high"]) == 1
        assert config.ROUTE_ERROR in capsys.readouterr().err
        assert batch(revision, {key: {"value": "first"}}) == 1
        assert config.ROUTE_ERROR in capsys.readouterr().err
    assert config.load(path).routes == {"batch": pair}
    core.store.append("packet_proposed", actor="shaper:old", subject="pkt_old", payload={"route": "batch"})
    core.store.append("packet_merged", actor="harvester", subject="pkt_old", payload={})
    assert cli.main(["config", "routes.batch", "--clear"]) == 0
    assert not config.load(path).routes
    core.store.rebuild_index()
    assert core.packet_get(Caller.for_role("chief"), "pkt_old")["route"] == "batch"


def test_missing_default_allows_shared_tier_and_other_edits(catalog, monkeypatch, capsys):
    path, _, _ = catalog
    monkeypatch.setitem(config.BUILTIN_ROUTES["default"], "model", "absent")
    assert cli.main(["config", "implementer.service_tier", "default"]) == 0
    capsys.readouterr()
    revision, _ = public_rows(capsys)
    assert batch(revision, {"routes.light": {"value": "second", "effort": "low"},
                            "project.merge_policy": {"value": "auto"}}) == 0
    assert config.load(path).routes["light"] == {"model": "second", "reasoning_effort": "low"}


def test_reset_rechecks_builtin_preview(catalog, monkeypatch, capsys):
    path, _, _ = catalog
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "second", "reasoning_effort": "low"}
    revision, _ = public_rows(capsys)
    monkeypatch.setitem(config.BUILTIN_ROUTES["default"], "model", "new-release")
    assert batch(revision, {"routes.default": {"clear": True}}) == 1
    assert config.load(path).implementer["model"] == "second"
