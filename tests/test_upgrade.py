"""sm upgrade: install only a newer release, then refresh LaunchAgents and restart idle servers."""
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from shape_manipulator import agents, cli, codex_app, config, launchd, upgrade


@pytest.fixture(autouse=True)
def codex_defaults(monkeypatch):
    values = {"model": "scratch-model", "reasoning_effort": "medium", "service_tier": "priority"}
    monkeypatch.setattr(codex_app, "discover_settings", lambda *args: values.copy())
    return values


def test_upgrade_and_cli_pin_settings_once(tmp_path, monkeypatch, capsys, codex_defaults):
    home = config.root() / "demo"
    path = home / "config.toml"
    cfg, _ = config.init(path, project_name="demo")
    with path.open("a") as f:
        f.write('\n[custom] # keep this comment\nvalue = "unchanged"\n')
    original = path.read_bytes()
    monkeypatch.setattr(upgrade, "managed_instances", lambda: [])
    assert cli.main(["upgrade", "--finish"]) == 0
    assert "pinned implementer model=scratch-model, reasoning_effort=medium, service_tier=priority" in capsys.readouterr().out
    assert config.load(path).implementer == codex_defaults
    assert original in path.read_bytes() and path.stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(codex_app, "discover_settings", lambda *a: pytest.fail("already pinned"))
    assert cli.main(["upgrade", "--finish"]) == 0
    for key, value in [("model", "next-model"), ("reasoning_effort", "low"), ("service_tier", "default")]:
        assert cli.main(["config", f"implementer.{key}", value]) == 0
    assert cli.main(["config", "implementer.model", " "]) == 1
    capsys.readouterr()
    assert cli.main(["config"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "implementer.model = next-model", "implementer.reasoning_effort = low", "implementer.service_tier = default",
    ]
    assert config.load(path).tokens == cfg.tokens


def test_upgrade_installs_only_a_newer_release(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(upgrade, "version", lambda _: "0.10.0")
    monkeypatch.setattr(upgrade.subprocess, "run", lambda argv, **kw: calls.append(argv))
    monkeypatch.setattr(upgrade.os, "execv", lambda *a: calls.append(a[1]))
    monkeypatch.setattr(upgrade, "latest_tag", lambda: "v0.10.0")
    assert upgrade.upgrade() == 0 and not calls
    monkeypatch.setattr(upgrade, "latest_tag", lambda: "v0.11.0")
    upgrade.upgrade()
    assert calls[0][-1].endswith("@v0.11.0") and calls[1][1:] == ["upgrade", "--finish"]


def test_finish_waits_for_idle_roles_before_restarting(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = config.root() / "demo"
    config.init(home / "config.toml", project_name="demo")
    assert upgrade.managed_instances() == []
    monkeypatch.setattr(upgrade, "managed_instances", lambda: [home])
    installs, kicks = [], []
    monkeypatch.setattr(upgrade.launchd, "install", lambda cfg, h: installs.append(h))
    held = agents.locked(home, "dispatcher").__enter__()

    def run(argv, **kw):
        kicks.append(argv)

    def sleep(_):
        held.__exit__()
    monkeypatch.setattr(upgrade.subprocess, "run", run)
    monkeypatch.setattr(upgrade.time, "sleep", sleep)
    assert upgrade.finish() == 0
    assert installs == [home] and kicks[0][:3] == ["launchctl", "kickstart", "-k"]
    assert kicks[0][3].endswith(".serve")


@pytest.fixture
def launchctl(monkeypatch):
    actions = []
    loaded = set()
    run = subprocess.run

    def record(argv, **kwargs):
        if argv[0] != "launchctl":
            return run(argv, **kwargs)
        if argv[1] == "print":
            return subprocess.CompletedProcess(argv, int(argv[2].split("/")[-1] not in loaded))
        actions.append(argv[1:])
        if argv[1] == "bootstrap":
            loaded.add(Path(argv[3]).stem)
        elif argv[1] == "bootout":
            loaded.remove(argv[2].split("/")[-1])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", record)
    return loaded, actions


def test_upgrade_with_new_python_and_path_keeps_launchagents_registered(tmp_path, monkeypatch, launchctl):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = config.root() / "demo"
    config.init(home / "config.toml", project_name="demo")
    launcher = home / "launchd-sm"
    agents_dir = tmp_path / "Library" / "LaunchAgents"
    _, actions = launchctl

    def select_install(name):
        directory = tmp_path / name
        directory.mkdir()
        python = directory / "python"
        python.write_text('#!/bin/sh\nprintf \'%s\\n\' "$0" "$PATH" "$@"\n')
        python.chmod(0o700)
        monkeypatch.setattr(sys, "executable", str(python))
        monkeypatch.setenv("PATH", f"relative:{directory}:/bin")
        return str(python), f"{directory}:/bin"

    def render(name):
        directory = tmp_path / name
        assert cli.main(["-i", "demo", "install-launchd", "--render-only", str(directory)]) == 0
        return {p.name: p.read_bytes() for p in directory.glob("*.plist")}

    select_install("old venv")
    before = render("before")
    assert len(before) == 7 and not launcher.exists() and not actions
    assert cli.main(["-i", "demo", "install-launchd"]) == 0
    assert [cmd[0] for cmd in actions] == ["bootstrap"] * 7
    stats = {name: (agents_dir / name).stat() for name in before}
    old_launcher = launcher.read_bytes()
    actions.clear()

    python, path = select_install("new venv's $bin")
    assert render("after") == before
    assert launcher.read_bytes() == old_launcher and not actions
    assert cli.main(["upgrade", "--finish"]) == 0
    assert len(actions) == 1 and actions[0][:2] == ["kickstart", "-k"]
    assert actions[0][2].endswith(".serve")
    for name, data in before.items():
        plist = agents_dir / name
        assert plist.read_bytes() == data
        assert (plist.stat().st_ino, plist.stat().st_mtime_ns) == (stats[name].st_ino, stats[name].st_mtime_ns)

    job = plistlib.loads(next(data for name, data in before.items() if name.endswith(".compactor.plist")))
    result = subprocess.run(job["ProgramArguments"], env=job["EnvironmentVariables"],
                            check=True, capture_output=True, text=True)
    assert result.stdout.splitlines() == [
        python, path, "-m", "shape_manipulator.cli", "tick", "compactor", "--scheduled"]


def test_upgrade_preserves_matching_legacy_jobs_and_migrates_stale_ones(tmp_path, monkeypatch, launchctl):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/bin:/usr/bin")
    home = config.root() / "demo"
    cfg, _ = config.init(home / "config.toml")
    directory = tmp_path / "Library" / "LaunchAgents"
    directory.mkdir(parents=True)
    legacy = {}
    loaded, actions = launchctl
    for label, content in launchd.definitions(cfg, home).items():
        job = plistlib.loads(content)
        job["ProgramArguments"] = [sys.executable, "-m", "shape_manipulator.cli", *job["ProgramArguments"][2:]]
        job["EnvironmentVariables"]["PATH"] = "/bin:/usr/bin"
        path = directory / f"{label}.plist"
        legacy[path] = plistlib.dumps(job)
        path.write_bytes(legacy[path])
        loaded.add(label)

    assert upgrade.finish() == 0
    assert [cmd[0] for cmd in actions] == ["kickstart"]
    assert all(path.read_bytes() == data for path, data in legacy.items())

    actions.clear()
    monkeypatch.setattr(sys, "executable", "/moved/bin/python")
    assert upgrade.finish() == 0
    assert [cmd[0] for cmd in actions] == ["bootout", "bootstrap"] * 7 + ["kickstart"]
    for label, content in launchd.definitions(cfg, home).items():
        assert (directory / f"{label}.plist").read_bytes() == content

    actions.clear()
    monkeypatch.setattr(sys, "executable", "/moved-again/bin/python")
    assert upgrade.finish() == 0
    assert [cmd[0] for cmd in actions] == ["kickstart"]


@pytest.mark.parametrize(("old_hours", "expected"), [(3, 86400), (2, 7200)])
def test_upgrade_replaces_old_shaper_timer(tmp_path, monkeypatch, launchctl, old_hours, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = config.root() / "demo"
    path = home / "config.toml"
    cfg, _ = config.init(path, project_name="demo")
    path.write_text(path.read_text().replace("shaper_custodial_interval_hours = 24",
                                             f"shaper_interval_hours = {old_hours}"))
    directory = tmp_path / "Library" / "LaunchAgents"
    directory.mkdir(parents=True)
    loaded, _ = launchctl
    for label, content in launchd.definitions(cfg, home).items():
        if label.endswith(".shaper-check"):
            continue
        if label.endswith(".shaper"):
            old_job = plistlib.loads(content)
            old_job["StartInterval"] = old_hours * 3600
            old_job["ProgramArguments"].remove("--custodial")
            content = plistlib.dumps(old_job)
        (directory / f"{label}.plist").write_bytes(content)
        loaded.add(label)

    assert cli.main(["upgrade", "--finish"]) == 0
    installed = {p.stem.rsplit(".", 1)[-1]: plistlib.loads(p.read_bytes()) for p in directory.glob("*.plist")}
    assert installed["shaper"]["ProgramArguments"][2:] == ["tick", "shaper", "--custodial"]
    assert installed["shaper"]["StartInterval"] == expected
    assert installed["shaper-check"]["StartInterval"] == 60
    assert installed["shaper-check"]["Label"] in loaded
