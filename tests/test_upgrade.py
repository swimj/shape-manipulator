"""sm upgrade: install only a newer release, then refresh LaunchAgents and restart idle servers."""
from shape_manipulator import agents, config, upgrade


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
