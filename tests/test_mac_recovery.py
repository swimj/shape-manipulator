"""Run the Mac streams through the upgrade restart sequence on a disposable mini."""
import json
import socket
import subprocess
import sys
from contextlib import ExitStack, closing, contextmanager

import pytest

from shape_manipulator import chief_attach as wire, client_service, client_store, launchd, server_restart, upgrade
from shape_manipulator.store import Store
from test_chief_host import binary, detached, instance, wait_for
from test_client_chat import mini, serve
from test_client_service import project
from test_mac_client import running, stop_process, swift_client

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Mac app and URLSession")

SERVER = r"""
import asyncio
from pathlib import Path
import uvicorn
from starlette.responses import Response, JSONResponse
from shape_manipulator import client_service
bind = client_service.settings()
serve = client_service.application(bind)

async def app(scope, receive, send):
    if scope["type"] == "http":
        path = scope["path"].split("/")[-1]
        if path == "snapshot":
            with open("reads", "a") as log:
                print(scope["path"], file=log)
            if Path("hold").exists():
                async def delay(message):
                    if message.get("body"):
                        Path("held").touch()
                        while Path("hold").exists():
                            await asyncio.sleep(.02)
                    await send(message)
                return await serve(scope, receive, delay)
        if path in {"projects", "updates", "attach", "chat"}:
            with open("requests", "a") as log:
                print(path, file=log)
        fault = Path("fail-" + path)
        if fault.exists():
            code = int(fault.read_text())
            fault.unlink()
            return await Response("private upstream error", status_code=code)(scope, receive, send)
        if path == "projects" and Path("mismatch").exists():
            return await JSONResponse({"cursor":"other", "projects":[], "mini_id":"wrong"})(scope, receive, send)
        if Path("block-" + path).exists():
            return await Response(status_code=503)(scope, receive, send)
        if path in {"updates", "attach"}:
            legacy = Path("legacy").exists()
            first_ping = True

            async def forward(message):
                nonlocal first_ping
                if path == "updates" and Path("no-frames").exists() and message.get("body"):
                    if first_ping:
                        first_ping = False
                        # Flush the HTTP response to URLSession without delivering an event.
                        await send({**message, "body": b"\n"})
                    return
                if path == "updates" and Path("partial").exists() and b"event: changes" in message.get("body", b""):
                    if Path("replaying").exists():
                        return  # Send the first missed batch, then only pings.
                    Path("replaying").touch()
                if message["type"] == "http.response.start" and legacy:
                    message["headers"] = [(k, v) for k, v in message["headers"] if k != b"x-sm-ping-seconds"]
                if message.get("body", b"").startswith(b":"):
                    if legacy or Path("silent").exists():
                        return  # Leave TCP and the SSE response open, but swallow every ping.
                    if first_ping:
                        first_ping = False
                        return  # A single missed ping on a healthy connection.
                await send(message)
            return await serve(scope, receive, forward)
    await serve(scope, receive, send)

uvicorn.run(app, host=bind.host, port=bind.port, access_log=False, log_level="error", timeout_graceful_shutdown=1)
"""


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def connected(mini, detached, tmp_path, mode):
    _, home, _ = mini
    registry = client_store.ClientStore()
    http_port = port()
    (client_store.directory() / "server.toml").write_text(f"port = {http_port}\n")
    issued = registry.exchange(registry.pair("Mac"))
    assert registry.set_chat(issued["device_id"], True)
    host, relay = detached[0]()
    session = relay.read("ready")["session"]
    relay.proc.stdin.close()
    relay.proc.wait(timeout=5)
    wait_for(lambda: not wire.query(home, "status")["attached"])
    with ExitStack() as stack:
        service = stack.enter_context(running(tmp_path, SERVER))
        app, send, wait = stack.enter_context(swift_client(
            tmp_path, "client_recovery.swift", extra=["Markdown", "ChiefAttachments", "ClientChat", "ChiefOutbox", "ChiefChat", "ShapeMonitor"]))
        for value in (mode, f"http://127.0.0.1:{http_port}", issued["device_id"], issued["token"], registry.mini_id, session):
            send(value)
        wait("connected")
        yield host, relay, service, app, send, wait


def test_mac_stream_silence(mini, detached, tmp_path):
    with connected(mini, detached, tmp_path, "silence") as (_, _, _, app, _, wait):
        wait("recovered")
        assert app.wait(timeout=10) == 0
    requests = (tmp_path / "requests").read_text().splitlines()
    assert requests.count("attach") == 2 and requests.count("updates") == 2


@contextmanager
def work_client(tmp_path, mode):
    cfg = project("demo")
    other = project("other")
    registry = client_store.ClientStore()
    http_port = port()
    (client_store.directory() / "server.toml").write_text(f"port = {http_port}\n")
    issued = registry.exchange(registry.pair("Mac"))
    (tmp_path / mode).touch()
    with running(tmp_path, SERVER), swift_client(
            tmp_path, "client_recovery.swift",
            extra=["Markdown", "ChiefAttachments", "ClientChat", "ChiefOutbox", "ChiefChat", "ShapeMonitor"]
    ) as (app, send, wait):
        for value in ("work-" + mode, f"http://127.0.0.1:{http_port}", issued["device_id"], issued["token"], registry.mini_id, ""):
            send(value)
        wait("saved")
        with closing(Store(other.db_path)) as db:
            db.append("sync_due", actor="clock", subject="")
        client_service._observe(registry)

        def change(packet, *, replace=False):
            if replace:
                cfg.db_path.rename(cfg.db_path.with_suffix("." + packet))
            with closing(Store(cfg.db_path)) as db:
                if replace:
                    for _ in range(15):
                        db.append("sync_due", actor="clock", subject="")
                db.append("packet_proposed", actor="shaper", subject="pkt_" + packet,
                          payload={"handle": packet, "title": packet, "body_md": "New work."})
            client_service._observe(registry)
            send(packet)
        yield change, wait
        assert app.wait(timeout=10) == 0
    assert set((tmp_path / "reads").read_text().splitlines()) == {"/v1/projects/demo/snapshot"}


def test_mac_work_during_silent_stream(tmp_path):
    with work_client(tmp_path, "no-frames") as (change, wait):
        for packet in ("one", "two"):
            change(packet)
            wait(packet)
        wait("manual")
    assert (tmp_path / "requests").read_text().splitlines().count("updates") >= 3


@pytest.mark.parametrize("mode", ["block-updates", "partial"])
def test_mac_work_without_replay(tmp_path, mode):
    with work_client(tmp_path, mode) as (change, wait):
        change("one")
        wait("one")
        if mode == "block-updates":
            wait("check identity")
            (tmp_path / "mismatch").touch()
            change("wrong", replace=True)
        wait("manual")
    if mode == "partial":
        assert (tmp_path / "replaying").exists()
        assert (tmp_path / "requests").read_text().splitlines().count("updates") == 1


def test_mac_work_history(tmp_path):
    (tmp_path / "block-updates").touch()
    with work_client(tmp_path, "reset") as (change, wait):
        change("one")
        wait("reading")
        (tmp_path / "block-projects").touch()
        change("replacement", replace=True)
        wait("preserved")
        (tmp_path / "block-projects").unlink()
        change("confirmed")
        wait_for(lambda: (tmp_path / "held").exists())
        change("newest", replace=True)
        (tmp_path / "block-updates").unlink()
        wait("discarded")


def test_mac_sleep_wake(mini, detached, tmp_path):
    with connected(mini, detached, tmp_path, "sleep") as (_, _, _, app, send, wait):
        send()
        wait("asleep")
        wait_for(lambda: not wire.query(mini[1], "status")["attached"])
        send()
        wait("awake")
        assert app.wait(timeout=10) == 0
    requests = (tmp_path / "requests").read_text().splitlines()
    assert requests.count("attach") == 2 and requests.count("updates") == 2


def test_mac_network_change(mini, detached, tmp_path):
    with connected(mini, detached, tmp_path, "network") as (_, _, service, app, _, wait):
        service.kill()
        service.wait(timeout=5)
        (tmp_path / "fail-updates").write_text("429")
        (tmp_path / "fail-attach").write_text("502")
        with running(tmp_path, SERVER):
            wait("path recovered")
            assert app.wait(timeout=10) == 0
    requests = (tmp_path / "requests").read_text().splitlines()
    assert requests.count("attach") == 3 and requests.count("updates") == 3


def test_mac_legacy_idle_user_retry_and_log(mini, detached, tmp_path):
    legacy = tmp_path / "legacy"
    legacy.touch()
    with connected(mini, detached, tmp_path, "retry") as (_, _, service, app, _, wait):
        wait("legacy idle")
        legacy.unlink()
        service.kill()
        service.wait(timeout=5)
        (tmp_path / "fail-updates").write_text("429")
        (tmp_path / "fail-attach").write_text("502")
        with running(tmp_path, SERVER):
            wait("retried")
            assert app.wait(timeout=10) == 0
    requests = (tmp_path / "requests").read_text().splitlines()
    assert requests.count("attach") == 3 and requests.count("updates") == 3
    log = tmp_path / "Connections/history.json"
    assert log.stat().st_size < 32 * 1024 and log.stat().st_mode & 0o777 == 0o600
    assert log.parent.stat().st_mode & 0o777 == 0o700
    entries = json.loads(log.read_bytes())
    assert len(entries) == 200
    assert all(row.keys() <= {"stream", "event", "reason", "time", "seconds"} for row in entries)
    assert {row["reason"] for row in entries} == {"dns"}


@pytest.mark.parametrize("mode", ["upgrade", "overlap"])
def test_mac_upgrade(mini, detached, launchctl, tmp_path, monkeypatch, mode):
    cfg, home, _ = mini
    launchd.install(cfg, home)
    launchd.install_client()
    monkeypatch.setattr(upgrade.implementer, "settings", lambda *a, **kw: {})
    monkeypatch.setattr(server_restart, "version", lambda _: "next")
    with ExitStack() as stack:
        output = stack.enter_context((tmp_path / "project.log").open("ab"))

        def project_server():
            proc = subprocess.Popen([sys.executable, "-m", "shape_manipulator.cli", "serve", "--port", str(port())],
                                    stdout=output, stderr=output)
            stack.callback(stop_process, proc, timeout=10)
            return proc

        project = project_server()
        host, relay, service, app, send, wait = stack.enter_context(connected(mini, detached, tmp_path, mode))
        session = wire.query(home, "client_status")["session"]
        assert project.poll() is None

        # The launchctl fixture intercepts all jobs. Run the client and project
        # replacements on their actual -k commands, in upgrade.finish order.
        run = subprocess.run

        def schedule(argv, **kw):
            result = run(argv, **kw)
            if argv[:3] == ["launchctl", "kickstart", "-k"]:
                if argv[-1].endswith(".client"):
                    service.kill()
                    service.wait(timeout=5)
                    if mode == "upgrade":
                        # A restarting proxy can answer before the service does.
                        for path in ("projects", "chat"):
                            (tmp_path / ("fail-" + path)).write_text("500")
                        stack.enter_context(running(tmp_path, SERVER))
                        wait("client restarted")
                elif argv[-1].endswith(".serve"):
                    project.kill()
                    project.wait(timeout=5)
                    if mode == "upgrade":
                        send()
                        wait("project offline")
                    project_server()
            return result

        monkeypatch.setattr(subprocess, "run", schedule)
        assert upgrade.finish(poll=.05) == 0
        assert host.wait(timeout=10) == 0
        assert wire.stopped_status(home)["restarting"]
        if mode == "overlap":
            # The client service was down for the whole handover. The Mac
            # missed ended and must wait for supervision on fresh discovery.
            stack.enter_context(running(tmp_path, SERVER))
            wait("restarting")
        wait_for(lambda: (tmp_path / "kicks").exists())
        successor = serve(mini)
        wait("chief restarted")
        status = wire.query(home, "client_status")
        assert status["stream"] != relay.stream and status["session"] == session and status["attached"]
        assert status["protected_seconds"] == 0
        send()
        wait("stopped")
        assert successor.wait(timeout=10) == 0
        assert wire.stopped_status(home)["deliberate_stop"]
        assert app.wait(timeout=10) == 0
