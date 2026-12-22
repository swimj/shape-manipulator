"""sm upgrade: install only a newer release, then refresh LaunchAgents and restart idle servers."""
import fcntl
import os
import plistlib
import subprocess
import sys
from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from shape_manipulator import agents, chief_attach, cli, codex_app, command_log, config, launchd, upgrade, upgrade_pending
from shape_manipulator.core import Caller, Core, HandleError
from shape_manipulator.store import Store, utc_iso


@pytest.fixture(autouse=True)
def codex_defaults(monkeypatch):
    values = {"model": "scratch-model", "reasoning_effort": "medium", "service_tier": "priority"}
    monkeypatch.setattr(codex_app, "AppServer", Mock(spec=codex_app.AppServer))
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
    saved = config.load(path)
    assert saved.implementer == codex_defaults
    # Neither route field was pinned before bootstrap. Keep both catalog defaults
    # for interactive research and preserve every existing line, including comments.
    assert saved.research_thread_pins() == {"model": ""}
    upgraded = path.read_bytes()
    assert original in upgraded.replace(b'research_thread_model = ""\n', b"", 1)
    assert path.stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(codex_app, "discover_settings", lambda *a, **kw: pytest.fail("already pinned"))
    assert cli.main(["upgrade", "--finish"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "implementer.model"]) == 0
    assert capsys.readouterr().out.strip() == "implementer.model = scratch-model"
    assert path.read_bytes() == upgraded
    assert config.load(path).tokens == cfg.tokens


def test_upgrade_dates_legacy_holds_once_per_instance(monkeypatch):
    monkeypatch.setattr(upgrade, "managed_instances", lambda: [])
    instances = {"demo": 10, "other": 3}
    for name, days in instances.items():
        path = config.root() / name / "config.toml"
        cfg, _ = config.init(path, project_name=name)
        with config.edit_config(path) as doc:
            if name != "demo":
                doc["policy"]["hold_revisit_days"] = days
        with closing(Store(cfg.db_path)) as store:
            for item in ("old", "newer", "timed", "open"):
                store.append("item_added", subject=item, actor="human:chief", payload={"text": item})
            store.append("item_held", subject="old", actor="shaper:old", payload={"reason": "Record"})
            store.append("item_held", subject="newer", actor="human:chief", payload={"reason": "Park", "revisit_at": None})
            store.append("item_held", subject="timed", actor="human:chief",
                         payload={"reason": "Scheduled", "revisit_at": "2030-01-01T12:00:00.000000Z"})

    start = datetime.now(UTC)
    assert cli.main(["upgrade", "--finish"]) == 0
    finish = datetime.now(UTC)
    assert cli.main(["upgrade", "--finish"]) == 0
    for name, days in instances.items():
        assert cli.main(["-i", name, "rebuild-index"]) == 0
        assert cli.main(["-i", name, "verify"]) == 0
        with closing(Store(config.root() / name / "state.db")) as store:
            events = [e for e in store.events(kinds=["item_held"]) if e.actor == "system:upgrade"]
            assert [(e.subject, e.payload["reason"]) for e in events] == [("old", "Record"), ("newer", "Park")]
            for event in events:
                held_at = datetime.fromisoformat(event.ts)
                assert start <= held_at <= finish
                assert datetime.fromisoformat(event.payload["revisit_at"]) == held_at + timedelta(days=days)
            deadlines = dict(store.query("SELECT id, revisit_at FROM items WHERE state = 'held'"))
            assert deadlines == {"old": events[0].payload["revisit_at"], "newer": events[1].payload["revisit_at"],
                                 "timed": "2030-01-01T12:00:00.000000Z"}


def test_shaper_reviews_existing_holds_once_per_instance(monkeypatch):
    monkeypatch.setattr(upgrade, "managed_instances", lambda: [])
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    now = datetime.now(UTC)
    deadline = utc_iso(now + timedelta(days=7, hours=2))
    paths = []
    for name in ["first", "second"]:
        cfg, _ = config.init(config.root() / name / "config.toml", project_name=name)
        paths.append(cfg.db_path)
        with closing(Store(cfg.db_path)) as store:
            for item in ["wait", "ambiguous", "changed", "Smart release proposals", "Chief-as-entity",
                         "experiment", "chosen"]:
                store.append("item_added", actor=chief.actor, subject=item,
                             payload={"text": item, "labels": ["experiment"] if item == "experiment" else []})
                store.append("item_held", actor=chief.actor if item == "chosen" else shaper.actor, subject=item,
                             ts=utc_iso(now), payload={"reason": "Later" if item == "ambiguous" else "After k7",
                                                       "revisit_at": deadline})
            store.append("packet_proposed", actor=shaper.actor, subject="pkt_k7", payload={"handle": "k7"})
            store.set_cursor("shaper", store.max_seq())

    for _ in range(2):
        assert cli.main(["upgrade", "--finish"]) == 0
    for path in paths:
        with closing(Store(path)) as store:
            core = Core(store)
            assert agents.should_shape(store, core.policy)
            ctx = core.shaper_context(shaper)
            assert [i["id"] for i in ctx["hold_review"]] == ["wait", "ambiguous", "changed"]
            assert not ctx["open_items"]
            for item in ["Smart release proposals", "Chief-as-entity", "experiment", "chosen"]:
                detail = core.item_get(chief, item)
                assert detail["revisit_kind"] == "explicit" and detail["revisit_at"] == deadline
                assert detail["prerequisites"] == [] and detail["note"] == "After k7"
                with pytest.raises(HandleError):
                    core.item_hold(shaper, item, "After k7", prerequisites=["k7"], review_hold_seq=core._item(item)["updated_seq"])
            old, untouched, changed = ctx["hold_review"]
            core.item_hold(chief, "changed", "After k7", 14)
            with pytest.raises(HandleError, match="no longer"):
                core.item_hold(shaper, "changed", "After k7", prerequisites=["k7"], review_hold_seq=changed["hold_seq"])
            with pytest.raises(HandleError, match="unchanged"):
                core.item_hold(shaper, "wait", "Different", prerequisites=["k7"], review_hold_seq=old["hold_seq"])
            result = core.item_hold(shaper, "wait", "After k7", prerequisites=["k7"], review_hold_seq=old["hold_seq"])
            assert result["revisit_at"] == deadline and result["revisit_kind"] == "safety_net"
            assert result["prerequisites"][0]["id"] == "pkt_k7"
            assert core.item_get(chief, "wait")["note"] == "After k7"
            # A failed pass can retry without converting the same hold again.
            store.rebuild_index()
            retry = core.shaper_context(shaper)
            assert retry["hold_review"] == [untouched]
            core.run_complete(shaper, "shaper", retry["through_seq"])
            assert not agents.should_shape(store, core.policy)
            assert "hold_review" not in core.shaper_context(shaper)
            assert core._item("ambiguous")["updated_seq"] == untouched["hold_seq"]
            core.item_hold(chief, "ambiguous", "After k7")
    assert cli.main(["upgrade", "--finish"]) == 0
    for path in paths:
        with closing(Store(path)) as store:
            assert len(store.events(kinds=["hold_review_requested"])) == 1
            assert "hold_review" not in Core(store).shaper_context(shaper)
            assert store.verify() == []


def test_merge_policy_default_and_sm_dev_upgrade(monkeypatch, capsys):
    dev = config.root() / "sm-dev" / "config.toml"
    other = config.root() / "other" / "config.toml"
    for path in (dev, other):
        config.init(path)
        assert config.load(path).merge_policy == "review"
        assert '# merge_policy = "review"' in path.read_text()
    monkeypatch.setattr(upgrade, "managed_instances", lambda: [])
    assert cli.main(["upgrade", "--finish"]) == 0
    assert config.load(dev).project["merge_policy"] == "auto"
    assert "merge_policy" not in config.load(other).project

    monkeypatch.setattr(codex_app, "discover_settings", lambda *a: pytest.fail("policy needs no Codex probe"))
    assert cli.main(["-i", "sm-dev", "config", "project.merge_policy", "review"]) == 0
    assert cli.main(["-i", "other", "config", "merge_policy", "auto"]) == 0
    original = other.read_bytes()
    assert cli.main(["-i", "other", "config", "project.merge_policy", "automatic"]) == 1
    assert other.read_bytes() == original
    assert cli.main(["upgrade", "--finish"]) == 0
    assert config.load(dev).merge_policy == "review" and config.load(other).merge_policy == "auto"
    capsys.readouterr()
    assert cli.main(["-i", "other", "config", "project.merge_policy"]) == 0
    assert capsys.readouterr().out.strip() == "project.merge_policy = auto"


def test_upgrade_installs_only_a_newer_release(monkeypatch):
    home = config.root() / "demo"
    config.init(home / "config.toml")
    monkeypatch.setattr(upgrade, "managed_instances", lambda: [home])
    calls = []

    def record(argv, **kw):
        assert upgrade_pending.is_pending(home)
        calls.append(argv)

    monkeypatch.setattr(upgrade, "version", lambda _: "0.10.0")
    monkeypatch.setattr(upgrade.subprocess, "run", record)

    def exec_finish(sm, argv, env):
        record(argv)
        with monkeypatch.context() as m:
            m.setenv(command_log.UPGRADE_START_ENV, env[command_log.UPGRADE_START_ENV])
            m.setattr(upgrade, "finish", lambda: 0)
            assert cli.main(argv[1:]) == 0

    monkeypatch.setattr(upgrade.os, "execve", exec_finish)
    monkeypatch.setattr(upgrade, "latest_tag", lambda: "v0.10.0")
    assert upgrade.upgrade() == 0 and not calls and not upgrade_pending.is_pending(home)
    monkeypatch.setattr(upgrade, "latest_tag", lambda: "v0.11.0")
    upgrade.upgrade()
    assert calls[0][-1].endswith("@v0.11.0") and calls[1][1:] == ["upgrade", "--finish"]
    row, = command_log.recent(home, "upgrade", 20)
    assert row["args"] == {} and row["exit_code"] == 0

    def fail_install(argv, **kwargs):
        assert upgrade_pending.is_pending(home)
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(upgrade.subprocess, "run", fail_install)
    with pytest.raises(subprocess.CalledProcessError):
        upgrade.upgrade()
    assert not upgrade_pending.is_pending(home)


@pytest.mark.parametrize(("lock", "step"), [
    ("dispatcher", "restart the server"),
    ("reviewer", "restart the server"),
    ("research", "restart the server"),
    ("install-launchd", "refresh LaunchAgents"),
    ("settings", "restart the server"),
])
def test_finish_restarts_idle_instance_while_another_waits(monkeypatch, launchctl, capsys, lock, step):
    busy, idle = [config.root() / name for name in ("a", "b")]
    _, actions = launchctl
    for home in (busy, idle):
        cfg, _ = config.init(home / "config.toml")
        launchd.install(cfg, home)
    actions.clear()

    def kicks(home):
        prefix = f"gui/{os.getuid()}/"
        return [["kickstart", "-k", prefix + launchd.job_label(home, "serve")],
                ["kickstart", prefix + launchd.job_label(home, "dispatcher")]]

    with ExitStack() as held:
        if lock == "settings":
            directory = os.open(busy, os.O_RDONLY | os.O_DIRECTORY)
            held.callback(os.close, directory)
            fcntl.flock(directory, fcntl.LOCK_EX)
        else:
            held.enter_context(agents.locked(busy, lock))

        def sleep(_):
            assert actions == kicks(idle)
            assert upgrade_pending.is_pending(busy) and not upgrade_pending.is_pending(idle)
            held.close()

        monkeypatch.setattr(upgrade.time, "sleep", sleep)
        assert upgrade.finish() == 0
    assert actions == kicks(idle) + kicks(busy)
    assert not upgrade_pending.is_pending(busy)
    output = capsys.readouterr().out
    assert f"a: waiting to {step}" in output
    assert output.count("a: server restarted") == output.count("b: server restarted") == 1
    assert output.count(f'{launchd.job_label(busy, "serve")}.plist') == 2  # setup and one refresh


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
    assert len(before) == 11 and not launcher.exists() and not actions
    assert cli.main(["-i", "demo", "install-launchd"]) == 0
    assert [cmd[0] for cmd in actions] == ["bootstrap"] * len(before)
    stats = {name: (agents_dir / name).stat() for name in before}
    old_launcher = launcher.read_bytes()
    actions.clear()

    python, path = select_install("new venv's $bin")
    assert render("after") == before
    assert launcher.read_bytes() == old_launcher and not actions
    assert cli.main(["upgrade", "--finish"]) == 0
    assert len(actions) == 2 and actions[0][:2] == ["kickstart", "-k"]
    assert actions[0][2].endswith(".serve")
    assert actions[1] == ["kickstart", f"gui/{os.getuid()}/{launchd.job_label(home, 'dispatcher')}"]
    for name, data in before.items():
        plist = agents_dir / name
        assert plist.read_bytes() == data
        assert (plist.stat().st_ino, plist.stat().st_mtime_ns) == (stats[name].st_ino, stats[name].st_mtime_ns)

    job = plistlib.loads(next(data for name, data in before.items() if name.endswith(".compactor.plist")))
    result = subprocess.run(job["ProgramArguments"], env=job["EnvironmentVariables"],
                            check=True, capture_output=True, text=True)
    assert result.stdout.splitlines() == [
        python, path, "-m", "shape_manipulator.cli", "tick", "compactor", "--scheduled"]


def test_upgrade_does_not_wait_for_or_unload_legacy_chief(launchctl, monkeypatch, capsys):
    home = config.root() / "demo"
    cfg, _ = config.init(home / "config.toml")
    _, actions = launchctl
    launchd.install(cfg, home)
    actions.clear()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "other-claude"))
    calls = []

    def query(target, kind, **fields):
        assert target == home and any(cmd[1] == "-k" for cmd in actions)
        calls.append((kind, set(fields)))
        return {} if kind == "upgrade" else {"type": "status", "running": True, "busy": True}

    monkeypatch.setattr(chief_attach, "query", query)
    monkeypatch.setattr(upgrade.time, "sleep", lambda _: pytest.fail("waited on a running chief"))
    with agents.locked(home, "chief-host"):
        assert upgrade.finish() == 0
    assert calls == [("upgrade", {"sm_version"}), ("upgrade", set()), ("status", set())]
    assert all("chief-host" not in cmd[-1] for cmd in actions)
    output = capsys.readouterr().out
    assert "still on the old version" in output and "does not support" in output and "turn running" in output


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
    assert [cmd[0] for cmd in actions] == ["kickstart"] * 2
    assert all(path.read_bytes() == data for path, data in legacy.items())

    actions.clear()
    monkeypatch.setattr(sys, "executable", "/moved/bin/python")
    assert upgrade.finish() == 0
    assert [cmd[0] for cmd in actions] == ["bootout", "bootstrap"] * len(legacy) + ["kickstart"] * 2
    for label, content in launchd.definitions(cfg, home).items():
        assert (directory / f"{label}.plist").read_bytes() == content

    actions.clear()
    monkeypatch.setattr(sys, "executable", "/moved-again/bin/python")
    assert upgrade.finish() == 0
    assert [cmd[0] for cmd in actions] == ["kickstart"] * 2


@pytest.mark.parametrize(("old_hours", "expected"), [(3, 86400), (2, 7200)])
def test_upgrade_replaces_old_shaper_timer(tmp_path, monkeypatch, launchctl, old_hours, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = config.root() / "demo"
    path = home / "config.toml"
    cfg, _ = config.init(path, project_name="demo")
    with config.edit_config(path) as doc:
        doc["policy"]["shaper_interval_hours"] = old_hours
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


def test_upgrade_reloads_ten_minute_harvester(tmp_path, launchctl):
    home = config.root() / "demo"
    path = home / "config.toml"
    cfg, _ = config.init(path, project_name="demo")
    cfg.policy["harvest_interval_seconds"] = 600
    launchd.install(cfg, home)
    _, actions = launchctl
    actions.clear()

    assert cli.main(["upgrade", "--finish"]) == 0
    label = launchd.job_label(home, "harvester")
    job = tmp_path / "Library" / "LaunchAgents" / f"{label}.plist"
    assert plistlib.loads(job.read_bytes())["StartInterval"] == 60
    domain = f"gui/{os.getuid()}"
    assert [cmd for cmd in actions if cmd[0] in ("bootout", "bootstrap")] == [
        ["bootout", f"{domain}/{label}"], ["bootstrap", domain, str(job)]]


def test_upgrade_provisions_legacy_reviewer_job_and_private_token(launchctl):
    home = config.root() / "demo"
    path = home / "config.toml"
    cfg, _ = config.init(path, project_name="demo")
    original = {r: t for r, t in cfg.tokens.items() if r != "reviewer"}
    with config.edit_config(path) as doc:
        del doc["roles"]["reviewer"]
    loaded, actions = launchctl
    directory = home.parents[1] / "Library" / "LaunchAgents"
    directory.mkdir(parents=True)
    for label, content in launchd.definitions(cfg, home).items():
        if not label.endswith(".reviewer"):
            (directory / f"{label}.plist").write_bytes(content)
            loaded.add(label)
    assert cli.main(["upgrade", "--finish"]) == 0
    tokens = config.load(path).tokens
    assert tokens == {**original, "reviewer": tokens["reviewer"]}
    assert tokens["reviewer"] and tokens["reviewer"] not in original.values()
    assert path.stat().st_mode & 0o777 == 0o600
    job = directory / (launchd.job_label(home, "reviewer") + ".plist")
    assert ["bootstrap", f"gui/{os.getuid()}", str(job)] in actions
    assert cli.main(["upgrade", "--finish"]) == 0
    assert config.load(path).tokens == tokens


def test_notice_once_per_instance_leaves_policy_untouched(monkeypatch, capsys):
    monkeypatch.setattr(upgrade, "managed_instances", lambda: [])
    originals = {}
    for name in ("one", "two", "fresh"):
        path = config.root() / name / "config.toml"
        config.init(path, project_name=name)
        with config.edit_config(path) as doc:
            doc["agents"] = {"implementer": ["custom"]}
            if name != "fresh":
                doc["policy"].update(shaper_interval_hours=3, notify_command=["secret"])
        originals[path] = path.read_bytes()
    for attempt in range(2):
        assert cli.main(["upgrade", "--finish"]) == 0
        output = capsys.readouterr().out
        for name in ("one", "two"):
            assert output.count(f"sm -i {name} config cleanup") == 1 - attempt
        assert "secret" not in output and "fresh config cleanup" not in output
        assert all(path.read_bytes() == data for path, data in originals.items())
