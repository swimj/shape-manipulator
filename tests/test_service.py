"""Deploy a local Git project through the CLI and run its actual LaunchAgent command."""

import json
import os
import plistlib
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from shape_manipulator import agents, cli, config, launchd
from shape_manipulator.service import KEEP_RELEASES, Service
from shape_manipulator.store import Store


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
                          cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


BOOK = f"""
version = 1
build = ["sh", "build.sh"]
start = [{json.dumps(sys.executable)}, "-u", "app.py"]
env = {{ GREETING = "hello $HOME" }}
health = {{ command = ["sh", "check.sh"], timeout_seconds = 4 }}
[[pre_deploy]]
command = ["sh", "-c", "echo backup >> steps"]
[[pre_deploy]]
command = ["sh", "migrate.sh"]
"""


class App:
    process = None
    fail_kicks = 0

    def __init__(self, tmp, run, loaded, actions):
        self.run = run
        self.home = config.root() / "demo"
        self.root = self.home / "service"
        self.current = self.root / "current"
        self.source = tmp / "merged project"
        self.repo = tmp / "dev"
        self.source.mkdir()
        git(self.source, "init", "-b", "stable")
        (self.source / "ops").mkdir()
        (self.source / "ops/app.toml").write_text(BOOK)
        (self.source / "build.sh").write_text("""
set -eu
test -z "${SM_HOME-}${GH_TOKEN-}${CODEX_HOME-}"
test "$GREETING" = 'hello $HOME'
test -d "$SM_SERVICE_LOG_DIR"
test -d "$SM_SERVICE_DATA_DIR"
echo build > steps
pwd -P > built-in
echo "$SM_SERVICE_COMMIT" > version
echo building
""")
        (self.source / "migrate.sh").write_text('echo migrate >> steps\n')
        (self.source / "app.py").write_text("""
import os, time
from pathlib import Path
assert not {"SM_HOME", "GH_TOKEN", "CODEX_HOME"}.intersection(os.environ)
assert Path("built-in").read_text().strip() == os.getcwd()
assert os.environ["SM_SERVICE_COMMIT"] == Path("version").read_text().strip()
assert os.environ["GREETING"] == "hello $HOME"
print("ready", os.environ["SM_SERVICE_COMMIT"])
Path(os.environ["SM_SERVICE_DATA_DIR"], "pid").write_text(str(os.getpid()))
Path("ready").touch()
time.sleep(120)
""")
        (self.source / "check.sh").write_text('test -f ready && test -f "$SM_SERVICE_DATA_DIR/pid"\n')
        self.first = self.commit()
        git(tmp, "clone", str(self.source), str(self.repo))
        path = self.home / "config.toml"
        config.init(path, project_name="demo")
        self.notice = tmp / "notice"
        with config.edit_config(path) as doc:
            doc["project"].update(repo_path=str(self.repo), base_branch="stable")
            doc["service"] = {"runbook": "ops/app.toml"}
            doc["policy"]["notify_command"] = ["sh", "-c", 'echo "$1" "$2" >> "$3"', "notify",
                                               "{title}", "{message}", str(self.notice)]
            doc["implementer"] = {"model": "m", "reasoning_effort": "high", "service_tier": "default"}
        self.cfg = config.load(path)
        self.store = Store(self.cfg.db_path)
        self.service = Service(self.cfg, self.store)
        self.label = launchd.job_label(self.home, "service")
        self.plist = tmp / "Library/LaunchAgents" / f"{self.label}.plist"
        self.loaded = loaded
        self.actions = actions

    def commit(self, **files):
        for name, content in files.items():
            (self.source / name).write_text(content)
        git(self.source, "add", ".")
        git(self.source, "commit", "-m", "test release")
        return git(self.source, "rev-parse", "HEAD")

    def stop(self):
        if self.process is not None:
            self.process.kill()
            self.process.wait()
            self.process = None

    def launchctl(self, argv, **kwargs):
        result = self.run(argv, **kwargs)
        if argv[0] != "launchctl":
            return result
        if argv[1] == "bootstrap" and Path(argv[-1]) == self.plist:
            if self.current.exists():
                self.start()
            return result
        if not argv[-1].endswith("/" + self.label):
            return result
        if argv[1] == "bootout":
            self.stop()
        if argv[1] == "print":
            running = self.process and self.process.poll() is None
            result.stdout = "  state = running\n" if running else "  state = waiting\n"
        if argv[1] == "kickstart":
            assert argv[2] == "-k" and self.label in self.loaded
            if self.fail_kicks:
                self.fail_kicks -= 1
                raise subprocess.CalledProcessError(7, argv)
            self.stop()
            self.start()
        return result

    def start(self):
        job = plistlib.loads(self.plist.read_bytes())
        if self.current.exists():
            (self.current / "ready").unlink(missing_ok=True)
        with open(job["StandardOutPath"], "ab") as log:
            self.process = subprocess.Popen(job["ProgramArguments"], cwd=job["WorkingDirectory"],
                                            stdout=log, stderr=subprocess.STDOUT)
        if not self.current.exists():
            assert self.process.wait(timeout=5) == 0


@pytest.fixture
def app(tmp_path, launchctl, monkeypatch, capsys):
    project = App(tmp_path, subprocess.run, *launchctl)
    monkeypatch.setenv("GH_TOKEN", "keep-out")
    monkeypatch.setenv("SM_HOME", str(project.home))
    monkeypatch.setattr(subprocess, "run", project.launchctl)
    try:
        assert cli.main(["install-launchd"]) == 0
        capsys.readouterr()
        project.actions.clear()
        yield project
    finally:
        project.stop()
        project.store.close()


def test_deploy_runs_merged_tree_then_restart_logs_status_and_replay(app, capsys):
    job = plistlib.loads(app.plist.read_bytes())
    assert job["KeepAlive"]["PathState"] == {str(app.current): True}
    assert job["StandardErrorPath"] == job["StandardOutPath"] == str(app.service.log)
    assert not app.service.status()["running"]
    assert not app.current.exists()
    assert app.store.max_seq() == 0
    (app.repo / "build.sh").write_text("exit 2")
    sha = app.commit(feature="new")
    assert cli.main(["service", "deploy"]) == 0
    assert "health check passed" in capsys.readouterr().out
    release = app.current.resolve()
    assert release.parent == app.root / "releases" and release.name.startswith(sha)
    assert (release / "feature").read_text() == "new"
    assert (release / "steps").read_text().splitlines() == ["build", "backup", "migrate"]
    assert git(app.repo, "rev-parse", "HEAD") == app.first
    assert (app.repo / "build.sh").read_text() == "exit 2"
    assert cli.main(["service", "status"]) == 0
    out = capsys.readouterr().out
    assert "running" in out and sha in out and "deploy succeeded" in out and "previous none" in out
    old = app.process
    assert cli.main(["service", "restart"]) == 0
    assert old.poll() is not None and app.process.pid != old.pid
    assert app.current.resolve() == release
    assert app.actions == [["kickstart", "-k", app.service.target]] * 2
    capsys.readouterr()
    assert cli.main(["service", "logs", "-n", "1"]) == 0
    assert capsys.readouterr().out == f"ready {sha}\n"
    assert [e.kind for e in app.store.events()] == [
        "service_deploy_started", "service_deploy_succeeded", "service_restarted"]
    assert not agents.has_work(app.store, "shaper")
    assert cli.main(["rebuild-index"]) == cli.main(["verify"]) == 0
    assert app.service.status()["last_deploy"]["kind"] == "service_deploy_succeeded"


@pytest.mark.parametrize(("file", "step"), [("build.sh", "build"), ("migrate.sh", "pre_deploy[2]")])
def test_failure_before_switch_leaves_running_release_untouched(app, capsys, file, step):
    app.service.deploy()
    old, active = app.process, app.current.resolve()
    app.actions.clear()
    app.commit(**{file: "echo private-output; exit 42"})
    assert cli.main(["service", "deploy"]) == 1
    assert step in capsys.readouterr().err
    assert app.current.resolve() == active and old.poll() is None and not app.actions
    assert app.store.events()[-1].payload["step"] == step
    assert "private-output" not in str(app.store.events())
    assert not app.service.status()["previous"]


def test_nonblocking_step_warns_and_continues(app, capsys):
    optional = BOOK.replace('command = ["sh", "-c", "echo backup >> steps"]',
                            'command = ["sh", "-c", "exit 9"]\nblocking = false')
    app.commit(**{"ops/app.toml": optional})
    assert cli.main(["service", "deploy"]) == 0
    assert "warning: pre_deploy[1]" in capsys.readouterr().err
    assert (app.current / "steps").read_text() == "build\nmigrate\n"


def bad_health(app):
    return app.commit(**{"check.sh": "exit 1", "ops/app.toml": BOOK.replace("seconds = 4", "seconds = 0.4")})


def test_auto_rollback_restores_prior_start_and_check_and_notifies(app, capsys):
    app.service.deploy()
    active, old = app.current.resolve(), app.process
    bad = bad_health(app)
    assert cli.main(["service", "deploy"]) == 1
    err = capsys.readouterr().err
    assert "health" in err and "automatically rolled back" in err
    assert app.current.resolve() == active and app.process.pid != old.pid
    assert app.process.poll() is None and (active / "ready").exists()
    assert "automatically rolled back" in app.notice.read_text()
    assert app.actions == [["kickstart", "-k", app.service.target]] * 3
    failed, rolled = app.store.events()[-2:]
    assert failed.kind == "service_deploy_failed" and failed.payload["step"] == "health"
    assert failed.payload["release"].startswith(bad)
    assert rolled.kind == "service_rolled_back" and rolled.payload["automatic"]
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Needs you · service" in out and "health" in out and "rolled back" in out
    assert cli.main(["status", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)["service"]
    assert summary["current"] == active.name and summary["previous"] is None
    assert summary["last_deploy"]["step"] == "health" and summary["needs_you"]
    assert app.store.verify() == []


def test_first_failed_health_stops_job_and_preserves_files(app):
    bad_health(app)
    assert cli.main(["service", "deploy"]) == 1
    assert not app.current.is_symlink() and not app.service.status()["running"]
    assert (app.root / "data").is_dir() and list((app.root / "releases").iterdir())
    assert cli.main(["service", "deploy", "--commit", app.first]) == 0
    assert app.service.status()["running"]


def test_automatic_recovery_keeps_the_earlier_manual_rollback_target(app):
    first = app.service.deploy()["release"]
    app.commit(next="updated")
    second = app.service.deploy()["release"]
    bad_health(app)
    assert cli.main(["service", "deploy"]) == 1
    assert app.current.resolve().name == second and app.service.status()["previous"] == first
    assert cli.main(["service", "rollback"]) == 0
    assert app.current.resolve().name == first


def test_kick_failure_also_rolls_back_and_failed_recovery_is_visible(app, capsys):
    app.service.deploy()
    active = app.current.resolve()
    app.commit(change="new")
    app.fail_kicks = 2
    assert cli.main(["service", "deploy"]) == 1
    assert app.current.resolve() == active
    assert "automatic rollback failed at restart" in capsys.readouterr().err
    assert app.store.events()[-1].kind == "service_rollback_failed"
    assert app.service.status()["needs_you"]


def test_manual_rollback_after_redeploy_prunes_only_old_releases(app, capsys):
    first = app.service.deploy()["release"]
    second = app.service.deploy()["release"]
    assert first != second
    data = app.root / "data" / "persistent"
    data.write_text("saved")
    releases = app.root / "releases"
    (releases / "unrelated").mkdir()
    (releases / ("a" * 40 + "-1")).symlink_to(app.root / "data")
    unknown = releases / ("b" * 40 + "-1")
    unknown.mkdir()
    assert cli.main(["service", "rollback"]) == 0
    assert app.current.resolve().name == first
    assert app.service.status()["previous"] == second
    assert app.store.events()[-1].kind == "service_rolled_back"
    for i in range(KEEP_RELEASES + 1):
        app.commit(n=str(i))
        app.service.deploy()
    assert not (releases / first).exists()
    assert not (releases / second).exists()
    assert (releases / "unrelated").is_dir() and unknown.is_dir()
    assert len(list(releases.glob("*/steps"))) == KEEP_RELEASES
    before = app.service.status()
    assert cli.main(["service", "rollback"]) == 0
    after = app.service.status()
    assert after["current"] == before["previous"] and after["previous"] == before["current"]
    assert data.read_text() == "saved" and app.service.log.exists()
    assert (app.current / "steps").read_text().count("migrate") == 1
    assert app.store.verify() == []


def test_requires_fetched_base_ancestry_and_exclusive_lock(app, capsys):
    git(app.repo, "switch", "-c", "unmerged")
    git(app.repo, "commit", "--allow-empty", "-m", "local only")
    other = git(app.repo, "rev-parse", "HEAD")
    for ref in (other, "HEAD", "--help"):
        assert cli.main(["service", "deploy", "--commit", ref] if not ref.startswith("-")
                        else ["service", "deploy", "--commit=" + ref]) == 1
    assert not app.current.exists() and not app.actions
    seq = app.store.max_seq()
    with agents.locked(app.home, "service"):
        for action in ("deploy", "restart", "rollback"):
            assert cli.main(["service", action]) == 1
            assert "already running" in capsys.readouterr().err
    assert app.store.max_seq() == seq
    app.commit(other="tip")
    assert cli.main(["service", "deploy", "--commit", app.first[:12]]) == 0
    assert app.current.resolve().name.startswith(app.first)


def test_upgrade_refreshes_job_independently_of_serve(app, monkeypatch):
    app.service.deploy()
    app.actions.clear()
    monkeypatch.delenv("SM_HOME")
    app.plist.write_bytes(plistlib.dumps({"Label": app.label}))
    assert cli.main(["upgrade", "--finish"]) == 0
    assert plistlib.loads(app.plist.read_bytes())["KeepAlive"]
    assert ["bootout", app.service.target] in app.actions
    old = app.process
    app.actions.clear()
    assert cli.main(["upgrade", "--finish"]) == 0
    assert all(app.label not in action[-1] for action in app.actions)
    assert app.process is old and old.poll() is None


def test_config_runbook_checks_fetched_base_and_preserves_handwritten_table(app, capsys):
    path = app.home / "config.toml"
    path.write_text(path.read_text().replace('runbook = "ops/app.toml"', "runbook = 'ops/app.toml'  # keep"))
    original = path.read_bytes()
    assert cli.main(["config", "service.runbook"]) == 0
    assert capsys.readouterr().out == "service.runbook = ops/app.toml\n"
    git(app.repo, "switch", "-c", "feature")
    (app.repo / "ops/app.toml").rename(app.repo / "ops/other.toml")
    git(app.repo, "add", ".")
    git(app.repo, "commit", "-m", "unmerged rename")
    assert cli.main(["config", "service.runbook", "ops/app.toml"]) == 0
    assert not capsys.readouterr().err
    assert path.read_bytes() == original
    assert cli.main(["config", "service.runbook", "ops/other.toml"]) == 0
    assert "base branch" in capsys.readouterr().err
    assert config.load(path).service_runbook == "ops/other.toml"
    assert cli.main(["config", "service.runbook", "--clear"]) == 0
    assert config.load(path).service_runbook is None
    assert cli.main(["config", "service.runbook", "ops/app.toml"]) == 0
    assert not capsys.readouterr().err
    assert config.load(path).service_runbook == "ops/app.toml"
    assert not app.actions


@pytest.mark.parametrize("value", ["", "  ", ".", "/ops/book", "ops/../book", "ops/\0book"])
def test_invalid_runbook_edit_leaves_config_intact(value, capsys):
    path = config.root() / "demo/config.toml"
    config.init(path, project_name="demo")
    original = path.read_bytes()
    assert cli.main(["config", "service.runbook", value]) == 1
    assert "relative file path inside the repository" in capsys.readouterr().err
    assert path.read_bytes() == original


def test_removing_declaration_retires_the_job_on_reinstall(app, tmp_path):
    app.service.deploy()
    old, release = app.process, app.current.resolve()
    assert cli.main(["config", "service.runbook", "--clear"]) == 0
    assert "[service]" not in (app.home / "config.toml").read_text()
    assert cli.main(["install-launchd", "--render-only", str(tmp_path / "plists")]) == 0
    assert app.plist.exists() and old.poll() is None
    assert cli.main(["install-launchd"]) == 0
    assert not app.plist.exists() and app.label not in app.loaded
    assert old.poll() is not None
    assert app.current.resolve() == release and (app.root / "data/pid").exists()


def test_undeclared_instance_has_no_job_activity_or_status(launchctl, capsys):
    home = config.root() / "demo"
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    launchd.install(cfg, home)
    loaded, actions = launchctl
    assert launchd.job_label(home, "service") not in loaded
    actions.clear()
    capsys.readouterr()
    assert cli.main(["status", "--json"]) == 0
    assert "service" not in json.loads(capsys.readouterr().out)
    for action in ("deploy", "rollback", "restart", "status", "logs"):
        assert cli.main(["service", action]) == 2
        assert "[service]" in capsys.readouterr().err
    assert not actions and not (home / "service").exists()
    assert Store(cfg.db_path).max_seq() == 0


@pytest.mark.parametrize("service", [{}, [], "path", {"runbook": ""}, {"runbook": 7}, {"runbook": "../unsafe"},
                                      {"runbook": "/absolute"}, {"runbook": "file", "extra": True}])
def test_rejects_invalid_service_declaration(tmp_path, service):
    with pytest.raises(ValueError, match="service"):
        config.from_document(tmp_path / "config.toml", {"service": service})


@pytest.mark.parametrize("change", [
    ("version = 1", "version = 2"),
    ("version = 1", "version = true"),
    ('build = ["sh", "build.sh"]', 'build = "sh build.sh"'),
    ('command = ["sh", "check.sh"]', 'url = "https://example.org/"'),
    ('command = ["sh", "check.sh"]', 'url = "http://localhost@other.example"'),
    ('command = ["sh", "check.sh"]', 'url = "http://127.0.0.1:99999/"'),
    ('seconds = 4', 'seconds = nan'),
    ('GREETING', 'SM_SERVICE_DATA_DIR'),
    ('[[pre_deploy]]', '[[pre_deploy]]\nblocking = "false"'),
    ('[[pre_deploy]]', '[[pre_deploy]]\nblockng = false'),
])
def test_runbook_validated_in_full_before_build(tmp_path, change):
    from shape_manipulator.service_runbook import Runbook

    (tmp_path / "app.toml").write_text(BOOK.replace(*change))
    with pytest.raises(ValueError):
        Runbook.read(tmp_path.resolve(), "app.toml")


def test_rejects_symlink_runbook_before_project_code(app):
    (app.source / "ops/app.toml").rename(app.source / "real")
    (app.source / "ops/app.toml").symlink_to("../real")
    app.commit()
    assert cli.main(["service", "deploy"]) == 1
    assert app.store.events()[-1].payload["step"] == "runbook"
    assert not list((app.root / "releases").glob("*/steps")) and not app.actions


def test_http_probe_retries_local_url_and_never_follows_redirects(app):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
            else:
                self.send_response(503 if len(requests) == 1 else 204)
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://localhost:{server.server_port}"
            http = BOOK.replace('command = ["sh", "check.sh"]', f'url = "{url}/health?ready=1"')
            app.commit(**{"ops/app.toml": http})
            assert cli.main(["service", "deploy"]) == 0
            assert requests[:2] == ["/health?ready=1", "/health?ready=1"]
            redirect = http.replace("/health?ready=1", "/redirect").replace("seconds = 4", "seconds = 0.4")
            app.commit(**{"ops/app.toml": redirect})
            assert cli.main(["service", "deploy"]) == 1
            assert "/redirect" in requests and "/elsewhere" not in requests
            assert requests[-1] == "/health?ready=1"
        finally:
            server.shutdown()
            thread.join()


def test_probe_timeout_and_failed_manual_rollback_recover_current(app):
    first = app.service.deploy()["release"]
    app.commit(**{"ops/app.toml": BOOK.replace("seconds = 4", "seconds = 0.5")})
    second = app.service.deploy()["release"]
    (app.root / "releases" / first / "check.sh").write_text("sleep 30")
    assert cli.main(["service", "rollback"]) == 1
    failed, restored = app.store.events()[-2:]
    assert failed.kind == "service_rollback_failed" and failed.payload["step"] == "health"
    assert "timed out" in failed.payload["reason"]
    assert restored.kind == "service_rolled_back" and restored.payload["automatic"]
    assert app.current.resolve().name == second and app.service.status()["previous"] == first


def test_rollback_after_interrupted_switch_targets_last_confirmed_build(app):
    first = app.service.deploy()["release"]
    app.commit(user_visible="second")
    second = app.service.deploy()["release"]
    # Simulate a terminated client after replacing the symlink but before confirmation.
    app.current.unlink()
    app.current.symlink_to(Path("releases") / first)
    assert cli.main(["service", "restart"]) == 1
    assert cli.main(["service", "rollback"]) == 0
    assert app.current.resolve().name == second
    assert app.service.status()["previous"] == first
