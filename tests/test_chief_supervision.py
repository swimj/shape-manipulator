"""The project's login server supervises a real host and SDK with a disposable Claude."""

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager, closing, nullcontext
from tempfile import TemporaryFile
from types import SimpleNamespace
from uuid import uuid4

import pytest

from shape_manipulator import (
    agents, chief_attach as wire, chief_host, chief_session, chief_supervision as supervision,
    cli, config, launchd, mcp_server, policy_cleanup, upgrade_pending,
)
from test_chief_host import Client, binary, detached, instance, status, wait_for


@pytest.fixture
def installed(instance, detached, monkeypatch):
    _, home = instance
    jobs = []
    directory = home.parent / "Library/LaunchAgents"
    directory.mkdir(parents=True)
    (directory / f"{launchd.job_label(home, 'chief-host')}.plist").touch()
    # Stand in only for launchctl. Spawn the same --serve command without
    # an attachment, and keep track of every attempt including early exits.
    def kick(target):
        assert target == home
        jobs.append(detached[1]("--serve"))

    monkeypatch.setattr(launchd, "kick_chief", kick)
    monkeypatch.setenv("TEST_CAPTURE_TOOLS", "1")
    return jobs


def ready(home):
    wait_for(lambda: (wire.query(home, "client_status") or {}).get("ready"))
    live = wire.query(home, "client_status")
    assert live["running"] and not live["attached"] and not live["busy"] and not live["pending"]
    assert live["owner"] is None and live["protected_seconds"] == 0
    return live


@asynccontextmanager
async def login_server(cfg):
    core = cli._core(cfg)
    with closing(core.store):
        app = mcp_server.http_app(core, cfg)
        async with app.router.lifespan_context(app):
            yield


def test_default_detached_clock_survives_days_even_with_permission(instance, monkeypatch):
    cfg, home = instance
    assert cfg.policy["chief_idle_seconds"] == "off"

    async def exercise():
        with TemporaryFile() as transcript:
            session = chief_session.Session(home, transcript)
            session.begin(None, last={})
            launch = cli.chief_launch_config(cfg, home, hosted=True)

            async def serve(launch, chat, drive):
                drive(object()).close()
                with monkeypatch.context() as clock:
                    now = session.loop.time()
                    clock.setattr(session.loop, "time", lambda: now + 48 * 3600)
                    assert session.status()["idle_seconds"] >= 48 * 3600
                    assert session.timer is None and not session.stopped.is_set()
                    key = str(uuid4())
                    future = chat.pending[key] = session.loop.create_future()
                    chat.busy = True
                    session.publish("permission", id=key)
                    assert session.upgrade() == "approval pending"
                    assert session.timer is None and not future.done() and not session.stopped.is_set()
                    session.writer = object()
                    session.check_idle()
                    assert session.status()["idle_seconds"] == 0

            monkeypatch.setattr(chief_host, "serve", serve)
            assert await session.host(SimpleNamespace(), lambda *args: (launch, cfg)) == 0

    asyncio.run(exercise())
    key = "policy.chief_idle_seconds"
    assert cli.main(["config", key, "43200"]) == 0
    assert config.load().policy["chief_idle_seconds"] == 43200
    assert policy_cleanup.candidates(config.load())[key] == ("43200", "off")
    assert cli.main(["config", key, "off"]) == 0
    assert config.load().policy["chief_idle_seconds"] == "off"


def test_stable_host_earns_fresh_attempts_and_stop_commits_before_teardown(instance, installed, monkeypatch):
    _, home = instance
    assert supervision.STABLE_SECONDS == 30
    monkeypatch.setattr(supervision, "STABLE_SECONDS", .01)

    async def exercise():
        with TemporaryFile() as transcript:
            session = chief_session.Session(home, transcript)
            session.begin(str(uuid4()), last={}, attempts=2)
            session.chat = chief_host.Conversation([], session.publish)
            assert wire.last_conversation(home)["attempts"] == 2
            session.drive(object()).close()
            await asyncio.sleep(.05)
            assert "attempts" not in wire.last_conversation(home)
            session.stop("Chief host stopped.", deliberate=True)
            assert not session.closed.is_set()
            assert wire.last_conversation(home)["deliberate_stop"]

    asyncio.run(exercise())
    supervision.check(home)
    assert not installed


def test_server_restores_after_login_and_crash_without_attachment(instance, installed, detached, binary, monkeypatch):
    cfg, home = instance
    start, spawn = detached
    monkeypatch.setattr(supervision, "CHECK_SECONDS", .1)
    host, client = start()
    sid = client.read("ready")["session"]
    host.terminate()  # Logout may leave a clean termination or just the running record.
    assert host.wait(timeout=10) == 0

    async def login():
        async with login_server(cfg):
            await asyncio.to_thread(wait_for, lambda: len(installed) == 1)
            live = await asyncio.to_thread(ready, home)
            assert live["session"] == sid and live["stream"] != client.stream
            installed[0].kill()
            await asyncio.to_thread(installed[0].wait, 5)
            await asyncio.to_thread(wait_for, lambda: len(installed) == 2)
            second = await asyncio.to_thread(ready, home)
            assert second["session"] == sid and second["stream"] != live["stream"]
            assert not binary.with_name("user").exists()
            assert not binary.with_name("answer").exists()
            assert wire.query(home, "client_alerts")["items"] == []
            await asyncio.sleep(.25)
            assert len(installed) == 2

    async def login_after_stop():
        async with login_server(cfg):
            await asyncio.sleep(.25)

    asyncio.run(login())
    # Shutting down sm serve has no effect on the host.
    client = Client(spawn("--reattach"))
    assert "continued_from" in client.attached and client.attached["continued_from"] is None
    assert [e["type"] for e in client.through("caught_up")] == ["ready", "caught_up"]
    client.send("stop")
    assert client.read("ended")["deliberate_stop"]
    assert installed[-1].wait(timeout=10) == 0
    asyncio.run(login_after_stop())
    assert len(installed) == 2


@pytest.mark.parametrize("change", ["upgrade", "settings"])
def test_detached_reload_and_guarded_race(change, instance, installed, detached, binary):
    _, home = instance
    start, spawn = detached
    host, client = start()
    sid = client.read("ready")["session"]
    client.proc.stdin.close()
    client.proc.wait(timeout=5)
    wait_for(lambda: not wire.query(home, "status")["attached"])
    if change == "upgrade":
        assert wire.query(home, "upgrade", sm_version="next")["reason"] == "upgrade"
    else:
        assert cli.main(["config", "policy.chief_permission_mode", "manual"]) == 0
    assert host.wait(timeout=10) == 0
    assert status()["restarting"]
    supervision.check(home)
    live = ready(home)
    assert live["session"] == sid and live["stream"] != client.stream
    assert binary.with_name("mode").read_text() == ("default" if change == "settings" else "auto")
    assert not binary.with_name("user").exists()
    assert not (home / wire.LAST_END).exists()
    assert spawn("--serve").wait(timeout=5) != 0
    supervision.check(home)
    assert len(installed) == 1

    args = ["--attach", "--resume", sid, "--stream", client.stream, "--if-detached"]
    resumed = Client(spawn(*args))
    assert resumed.stream == live["stream"] and resumed.attached["continued_from"] == client.stream
    assert [e["type"] for e in resumed.through("caught_up")] == ["ready", "caught_up"]
    assert json.loads(spawn(*args).communicate(timeout=5)[0])["reason"] == "attached"
    resumed.send("stop")
    assert resumed.read("ended")["deliberate_stop"]
    assert installed[0].wait(timeout=10) == 0
    assert wire.query(home, "upgrade", sm_version="another") is None
    supervision.check(home)
    assert len(installed) == 1
    job, opened = start("--resume", sid)
    assert opened.read("ready")["session"] == sid
    assert wire.last_conversation(home)["deliberate_stop"] is False
    assert not opened.attached.get("continued_from")
    job.kill()


def test_only_confirmed_hosted_conversations_and_no_idle_restart(instance, installed):
    _, home = instance
    sid, stream = str(uuid4()), str(uuid4())
    prior = {"session": sid, "stream": stream}
    supervision.check(home)
    for fields in ({}, {"deliberate_stop": True}, {"deliberate_stop": False, "reason": "idle"},
                   {"deliberate_stop": False, "session": "invalid"}):
        launchd._replace_file(home / wire.LAST_END, wire.encode({**prior, **fields}))
        supervision.check(home)
    launchd._replace_file(home / wire.LAST_END, wire.encode({**prior, "reason": "upgrade"}))
    mark = upgrade_pending.mark(home)
    supervision.check(home)
    mark.unlink()
    (home / wire.LAST_END).chmod(0o644)
    supervision.check(home)
    assert not installed


@pytest.mark.parametrize("failure", ["crash", "subscription", "locked"])
def test_persistent_retry_limit_and_explicit_recovery(instance, installed, detached, binary, monkeypatch, failure):
    _, home = instance
    start, spawn = detached
    first, client = start()
    sid = client.read("ready")["session"]
    first.kill()
    first.wait(timeout=5)
    if failure == "subscription":
        monkeypatch.setenv("TEST_ACCOUNT", '{"apiProvider":"other"}')
    with agents.locked(home, f"chief-{sid}") if failure == "locked" else nullcontext():
        for attempt in range(1, 4):
            supervision.check(home)
            assert len(installed) == attempt
            job = installed[-1]
            if failure == "crash":
                assert ready(home)["session"] == sid
                job.kill()
            assert job.wait(timeout=10) != 0
        for _ in range(4):
            supervision.check(home)
        assert len(installed) == 3
        end = status()
        assert end["reason"] == "failed" and not end["deliberate_stop"] and not end.get("restarting")
        assert end["session"] == sid and "3 restart attempts" in end["text"]
        assert {"crash": "unexpectedly", "subscription": "subscription", "locked": "already running"}[failure] in end["text"]
        if failure == "locked":
            assert not binary.with_name("user").exists()
        refused = spawn("--attach", "--resume", sid, "--stream", end["stream"], "--if-detached")
        assert json.loads(refused.communicate(timeout=5)[0])["type"] == "absent"
    monkeypatch.delenv("TEST_ACCOUNT", raising=False)
    job, resumed = start("--resume", sid)
    assert resumed.read("ready")["session"] == sid
    assert "attempts" not in wire.last_conversation(home)
    resumed.send("stop")
    assert resumed.read("ended")["deliberate_stop"]
    assert job.wait(timeout=5) == 0


def test_unavailable_job_and_stale_kick_are_bounded(instance, launchctl, monkeypatch):
    _, home = instance
    _, actions = launchctl
    monkeypatch.setattr(launchd, "job_installed", lambda *args: True)
    now = int(time.time())
    monkeypatch.setattr(supervision.time, "time", lambda: now)
    record = {"session": str(uuid4()), "stream": str(uuid4()), "deliberate_stop": False}
    launchd._replace_file(home / wire.CURRENT, wire.encode(record))
    for _ in range(4):
        supervision.check(home)
        supervision.check(home)
        now += supervision.KICK_TIMEOUT
    assert actions == [["kickstart", f"gui/{os.getuid()}/{launchd.job_label(home, 'chief-host')}"]] * 3
    end = wire.stopped_status(home)
    assert end["reason"] == "failed" and "login" in end["text"]
    assert not wire.can_resume(home, record["stream"], record["session"])
