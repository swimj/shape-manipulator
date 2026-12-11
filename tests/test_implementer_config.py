"""The config CLI validates a whole edit before pinning anything."""

import os
import subprocess
import sys
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from shape_manipulator import (
    agents, cli, codex_app, command_log, config, inspection, launchd, server_restart, upgrade_pending,
)
from shape_manipulator.core import Caller, HandleError
from shape_manipulator.overview import snapshot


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


def test_light_route_catalog_default_reaches_shaper_and_chief(catalog, capsys):
    path, factory, _ = catalog
    command = ["config", "policy.light_implementers"]
    assert cli.main(command) == 0
    assert "policy.light_implementers = []" in capsys.readouterr().out
    factory.assert_not_called()

    assert cli.main([*command, "--add", "first", "--effort", "low"]) == 0
    assert "sm -i demo config policy.light_implementers --restart" in capsys.readouterr().out
    assert cli.main([*command, "--add", "second"]) == 0
    saved = path.read_bytes()
    assert cli.main([*command, "--add", "second"]) == 0 and path.read_bytes() == saved
    cfg = config.load(path)
    light = {"model": "second", "reasoning_effort": "low"}
    choices = [{"model": "first", "reasoning_effort": "low"}, light]
    assert cfg.policy["light_implementers"] == choices and cfg.implementer == {}
    core = cli._core(cfg)
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    assert core.shaper_context(shaper)["policy"]["light_implementers"] == choices
    assert core.config_view(chief)["policy"]["light_implementers"] == choices
    item = core.intake_add(chief, "Hide the button")["id"]
    args = (shaper, "Button", "S", "Hide the button", [item], "Checked by the UI test")
    with pytest.raises(HandleError, match="not in policy.light_implementers"):
        core.packet_propose(*args, implementer={"model": "first", "reasoning_effort": "high"})
    pid = core.packet_propose(*args, implementer=light)["id"]
    assert core.packet_get(chief, pid)["implementer"] == light

    capsys.readouterr()
    assert cli.main(["config"]) == 0
    listing = capsys.readouterr().out
    assert 'policy.light_implementers = [{"model": "first"' in listing
    assert "choices: first, second, legacy" in listing
    factory.reset_mock()
    assert cli.main([*command, "--clear"]) == 0
    assert config.load(path).policy["light_implementers"] == []
    factory.assert_not_called()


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
                assert config.load(path).policy["light_implementers"] == [{"model": "first", "reasoning_effort": "high"}]
            assert cli.main(["-i", "demo", "dispatch", "--once"]) == 0
            assert upgrade_pending.PAUSED in capsys.readouterr().out
            held.close()

        monkeypatch.setattr(server_restart.time, "sleep", release)
        assert cli.main(["-i", "demo", "config", "policy.light_implementers", "--add", "first", "--restart"]) == 0
    assert actions == restart_kicks(home)
    assert "demo: server restarted" in capsys.readouterr().out
    row, = command_log.recent(home, "config", 1)
    assert row["args"]["restart"] and row["args"]["add"] == command_log.REDACTED


@pytest.mark.parametrize("flags", [[], ["--clear"]])
def test_config_restart_applies_unchanged_settings(catalog, launchctl, capsys, flags):
    path, _, _ = catalog
    launchd.install(config.load(path), path.parent)
    _, actions = launchctl
    actions.clear()
    assert cli.main(["config", "policy.light_implementers", *flags, "--restart"]) == 0
    assert "Nothing changed" in capsys.readouterr().out
    assert actions == restart_kicks(path.parent)


@pytest.mark.parametrize("interrupt", [False, True])
def test_config_restart_cleans_up_on_failure_or_interrupt(catalog, launchctl, monkeypatch, interrupt):
    path, _, _ = catalog
    home = path.parent
    launchd.install(config.load(path), home)
    command = ["config", "policy.light_implementers", "--restart"]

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
    (["--add", "unknown"], "Valid options: first, second, legacy"),
    (["--add", "second", "--effort", "high"], "for model 'second'. Valid options: low"),
    (["--add", "legacy"], "no default reasoning effort"),
    (["--add", "two words", "--effort", "low", "--offline"], "without whitespace"),
    (["--add", "second", "--offline"], "--effort"),
])
def test_invalid_light_route_leaves_config_intact(catalog, capsys, flags, error):
    path, _, _ = catalog
    before = path.read_bytes()
    assert cli.main(["config", "policy.light_implementers", *flags]) != 0
    assert error in capsys.readouterr().err and path.read_bytes() == before


def test_offline_light_route_preserves_partial_entries(catalog):
    path, factory, _ = catalog
    with config.edit_config(path) as doc:
        doc["policy"]["light_implementers"] = [{"reasoning_effort": "low"}]
    assert cli.main(["config", "policy.light_implementers", "--add", "unlisted", "--effort", "medium", "--offline"]) == 0
    assert config.load(path).policy["light_implementers"] == [
        {"reasoning_effort": "low"}, {"model": "unlisted", "reasoning_effort": "medium"}]
    factory.assert_not_called()


def test_propose_revise_and_decide_packet_settings(catalog):
    path, factory, _ = catalog
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    low = {"reasoning_effort": "low"}
    second = {"model": "second", **low}
    allowed = [low, second, {"model": "second"}, {"model": "unknown"}, {"reasoning_effort": "unknown"}]
    with config.edit_config(path) as doc:
        doc["policy"]["light_implementers"] = allowed
    cfg = config.load(path)
    core = cli._core(cfg)
    item = core.intake_add(chief, "Adjust the label")["id"]
    args = (shaper, "Label", "S", "Rename the label", [item], "One literal")
    assert core.shaper_context(shaper)["policy"]["light_implementers"] == allowed
    assert core.config_view(chief)["policy"]["light_implementers"] == allowed
    with pytest.raises(HandleError, match="policy.light_implementers"):
        core.packet_propose(*args, implementer={"model": "first"})
    factory.assert_not_called()
    for choice, error in [(allowed[2], "reasoning_effort 'high'"), (allowed[3], "Unsupported implementer.model"),
                          (allowed[4], "Unsupported implementer.reasoning_effort")]:
        with pytest.raises(HandleError, match=error):
            core.packet_propose(*args, implementer=choice)
    assert config.load(path).implementer == {} and not core.store.events(kinds=["packet_proposed"])
    pid = core.packet_propose(*args, implementer=second)["id"]
    assert core.packet_get(chief, pid)["implementer"] == core.status(chief)["awaiting_decision"][0]["implementer"] == second
    row, = snapshot(cfg)["packets"]
    assert (row["model"], row["reasoning_effort"], row["service_tier"]) == ("second", "low", None)
    assert "model=second · reasoning_effort=low" in cli.board(cfg, core.store, path.parent)
    core.packet_revise(shaper, pid, "Change two labels", "Mechanical")
    assert core.packet_get(chief, pid)["implementer"] == second
    with pytest.raises(HandleError, match="Unsupported implementer.reasoning_effort"):
        core.packet_revise(shaper, pid, "Bad revision", "Mechanical", implementer=allowed[4])
    assert core.packet_get(chief, pid)["body_md"] == "Change two labels"
    core.packet_revise(shaper, pid, "Change two labels", "Mechanical", implementer=low)
    row, = snapshot(cfg, view="live")["packets"]
    assert (row["model"], row["reasoning_effort"]) == (None, "low")
    factory.reset_mock()
    core.packet_route(chief, pid, {})
    factory.assert_not_called()
    assert core.packet_get(chief, pid)["implementer"] == {}
    core.packet_route(chief, pid, {"model": "first"})
    with pytest.raises(HandleError, match="Unsupported implementer"):
        core.packet_decide(chief, pid, "go", implementer={"model": "unknown"})
    assert core.packet_get(chief, pid)["state"] == "proposed"
    core.packet_decide(chief, pid, "go", implementer=low)
    with pytest.raises(HandleError, match="fresh go"):
        core.packet_revise(shaper, pid, "Two labels", "Routine", minor=True, implementer={})
    core.packet_revise(shaper, pid, "Across interfaces", "Interactions", minor=False, implementer={})
    assert core.packet_get(chief, pid)["implementer"] == {}
    core.packet_route(chief, pid, second)
    core.packet_decide(chief, pid, "go", implementer={})
    core.store.rebuild_index()
    assert core.packet_get(chief, pid)["implementer"] == {} and core.store.verify() == []


def test_shaper_cannot_route_without_light_choices(catalog):
    path, factory, _ = catalog
    core = cli._core(config.load(path))
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    item = core.intake_add(chief, "Simplify label")["id"]
    args = (shaper, "Label", "S", "Edit label", [item], "One file")
    with pytest.raises(HandleError, match="light_implementers"):
        core.packet_propose(*args, implementer={"reasoning_effort": "low"})
    pid = core.packet_propose(*args)["id"]
    with pytest.raises(HandleError, match="light_implementers"):
        core.packet_revise(shaper, pid, "Edit label", "Mechanical", implementer={"model": "first"})
    factory.assert_not_called()
    with pytest.raises(HandleError, match="only model and reasoning_effort"):
        core.packet_route(chief, pid, {"service_tier": "priority"})
    core.packet_route(chief, pid, {"model": "first"})
    core.packet_decide(chief, pid, "go", execution="attached")
    assert core.packet_get(chief, pid)["implementer"] == {}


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


def pinned_instance(name, model="first", tier="default"):
    path = config.root() / name / "config.toml"
    config.init(path, project_name=name)
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": model, "reasoning_effort": "low", "service_tier": tier}
    return path


def test_bulk_light_routes_validate_inherited_tier_before_writing(catalog, capsys):
    demo, _, _ = catalog
    alpha = pinned_instance("alpha", tier="priority")
    command = ["config", "--all-instances", "policy.light_implementers"]
    before = [p.read_bytes() for p in (demo, alpha)]
    assert cli.main([*command, "--add", "second"]) == 1
    assert "alpha: Unsupported implementer.service_tier" in capsys.readouterr().err
    assert [p.read_bytes() for p in (demo, alpha)] == before
    assert cli.main([*command, "--add", "first"]) == 0
    assert "sm config --all-instances policy.light_implementers --restart" in capsys.readouterr().out
    for path in (demo, alpha):
        assert config.load(path).policy["light_implementers"] == [{"model": "first", "reasoning_effort": "high"}]
    assert cli.main([*command, "--clear"]) == 0
    assert all(config.load(p).policy["light_implementers"] == [] for p in (demo, alpha))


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
            doc["policy"]["light_implementers"] = [{"reasoning_effort": "low"}]

    command = ["config", "--all-instances", "policy.light_implementers", "--restart"]
    assert cli.main([*command, "--clear"]) == 1
    assert "unmanaged: not managed by launchd; restart `sm serve` yourself" in capsys.readouterr().err
    assert config.load(unmanaged).policy["light_implementers"] == []

    assert actions == restart_kicks(demo.parent) + restart_kicks(shared.parent)
    actions.clear()
    with config.edit_config(demo) as doc:
        doc["policy"]["light_implementers"] = [{"reasoning_effort": "low"}]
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
    assert settings == {"model": "first", "reasoning_effort": "low", "service_tier": "default"}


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
