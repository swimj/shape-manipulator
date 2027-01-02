"""Drive the Mac's real URLSession reader and stream against a disposable mini."""

import fcntl
import hashlib
import json
import os
import select
import signal
import subprocess
import sys
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

import pytest

from loopback import free_port
from shape_manipulator import client_service, client_store, config
from shape_manipulator.store import Store
from test_arcs import seed_arc
from test_client_service import project

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Mac app and URLSession")
ROOT = Path(__file__).resolve().parents[1]

# Keep catalog discovery local and record only methods, paths and stream positions.
SERVER = r"""
import asyncio
import json
import uvicorn
from pathlib import Path
from starlette.responses import RedirectResponse, JSONResponse, Response
from shape_manipulator import client_service as service
from shape_manipulator import agents, launchd, restack, server_restart, settings_batch
agents.wake_after = lambda *_: None
restack.finish_rebase = lambda *_: ("", False)
launchd.job_installed = lambda *_: True
settings_batch.notify_change = lambda *a, **kw: True
def restart(*a, **kw):
    with open("restarts", "a") as log:
        print("restart", file=log)
    return int(Path("fail-restart").exists())
server_restart.restart_servers = restart
service.settings_view.catalog_view = lambda *_: {"models": {"fixture": {}}}
service.settings_view.research_catalog = lambda *_: {"codex": {"models": {"fixture": {}}}}
bind = service.settings()
serve = service.application(bind)

async def app(scope, receive, send):
    if scope["type"] == "http":
        cursor = dict(scope["headers"]).get(b"last-event-id", b"").decode()
        with open("requests", "a") as log:
            print(json.dumps([scope["method"], scope["path"], cursor]), file=log)
        if scope["path"] == "/v1/projects/alpha/snapshot" and b"x-sm-base" in dict(scope["headers"]):
            Path("refresh").touch()
        if scope["path"] == "/v1/pair" and not Path("paired-once").exists():
            Path("paired-once").touch()
            return await Response("gateway-test", status_code=502)(scope, receive, send)
        if scope["path"] in ("/v1/gateway", "/v1/unavailable"):
            error = "project_unavailable" if scope["path"].endswith("unavailable") else "gateway"
            return await JSONResponse({"error": error}, status_code=503)(scope, receive, send)
        if scope["path"] == "/v1/projects" and Path("missing-project").exists():
            await asyncio.sleep(.1)
            return await JSONResponse(json.loads(Path("missing-project").read_bytes()))(scope, receive, send)
        if scope["path"] == "/v1/updates":
            if not Path("gateway").exists():
                Path("gateway").touch()
                return await Response(status_code=504)(scope, receive, send)
            if not Path("closed").exists():
                Path("closed").touch()
                return await Response(": ping\n\n", media_type="text/event-stream")(scope, receive, send)
        if scope["path"] == "/v1/redirect":
            return await RedirectResponse("/v1/sink")(scope, receive, send)
        if scope["path"] == "/v1/health" and Path("old").exists():
            return await JSONResponse({"service":"sm-client","version":2})(scope, receive, send)
        if scope["path"] == "/v1/health" and Path("legacy").exists():
            return await JSONResponse({"service":"sm-client","version":1})(scope, receive, send)
        if scope["method"] == "POST" and scope["path"].startswith("/v1/projects/"):
            replay = dict(scope["headers"]).get(b"x-sm-replay")
            with open("deliveries", "a") as log:
                print(scope["path"], "lookup" if replay == b"1" else "send", file=log)
            if Path("latency").exists():
                await asyncio.sleep(.3)
                Path("answering").touch()
            fault = Path("fault")
            if fault.exists() and not replay:
                mode = fault.read_text()
                fault.unlink()
                if mode == "forbidden":
                    return await JSONResponse({"error":"write_forbidden"}, status_code=403)(scope, receive, send)
                if mode == "unknown":
                    return await JSONResponse({"error":"receipt_missing"}, status_code=409)(scope, receive, send)
                if mode == "gateway":
                    return await Response(status_code=502)(scope, receive, send)
                if mode == "delay":
                    # Let the Mac time out and check the receipt before passing
                    # on the original bytes, even though its socket has closed.
                    message = await receive()
                    await asyncio.sleep(2)
                    async def late():
                        return message
                    async def outcome(message):
                        if message["type"] == "http.response.body":
                            assert json.loads(message["body"])["error"] == "request_not_received"
                            Path("late-refused").touch()
                    return await serve(scope, late, outcome)
                async def discard(message):
                    if message["type"] == "http.response.start":
                        assert message["status"] == 200
                await serve(scope, receive, discard)
                if mode == "quit":
                    Path("committed").touch()
                    await asyncio.sleep(3)
                if mode == "slow":
                    await asyncio.sleep(2)
                return await Response(b"{", media_type="application/json")(scope, receive, send)
    await serve(scope, receive, send)

uvicorn.run(app, host=bind.host, port=bind.port, access_log=False, log_level="error", timeout_graceful_shutdown=1)
"""


@contextmanager
def running(path, script=SERVER, *, python=sys.executable):
    bind = client_service.settings()
    listener = os.getenv("SM_TEST_LISTENER")
    with (path / "server.log").open("ab") as log:
        server = subprocess.Popen([python, "-c", script], cwd=path, stdout=log, stderr=log,
                                  pass_fds=(int(listener),) if listener else ())
        try:
            for _ in range(200):
                if client_service.healthy(bind):
                    break
                assert server.poll() is None, (path / "server.log").read_text()
                time.sleep(.05)
            else:
                pytest.fail("client service did not start")
            yield server
        finally:
            stop_process(server, timeout=6)


def stop_process(proc, timeout):
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise


def add_notice(cfg, subject):
    with closing(Store(cfg.db_path)) as db:
        db.append("research_finished", actor="test", subject=subject, payload={"state": "answered"})


def compile_client(compiler, script, log, binary):
    # Publish only a completed build. A failed build is final too.
    output = binary.with_name("building")
    with log.open("x") as errors, subprocess.Popen(
            [*compiler, script, "-o", output], cwd=script.parent,
            stdout=errors, stderr=subprocess.STDOUT) as build:
        try:
            build.wait(timeout=90)
        except subprocess.TimeoutExpired:
            # Let swiftc interrupt its separately grouped frontend.
            build.send_signal(signal.SIGINT)
            try:
                build.wait(timeout=2)
            except subprocess.TimeoutExpired:
                build.kill()
            print("Swift client compilation timed out after 90 seconds", file=errors)
            return
    if build.returncode == 0:
        output.replace(binary)


def swift_command(script, source, options):
    builds = os.getenv("SM_TEST_SWIFT_BUILD")
    if not builds:
        return ["xcrun", "swift", *options, script]

    # One private cache per run. A tagged checkout and the candidate
    # are distinct even when all their Swift files happen to match.
    compiler = ["xcrun", "swiftc", "-Onone", "-module-name", "client", *options]
    key = hashlib.sha256(json.dumps([str(source.resolve()), compiler]).encode())
    key.update(script.read_bytes())
    folder = Path(builds) / key.hexdigest()
    folder.mkdir(parents=True, exist_ok=True)
    binary = folder / "client"
    log = folder / "build.log"
    with (folder / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not log.exists():
            try:
                compile_client(compiler, script, log, binary)
            except OSError as exc:
                with log.open("a") as errors:
                    print(exc, file=errors)
        if not binary.exists():
            pytest.fail("Swift client compilation failed:\n" + log.read_text(errors="replace"), pytrace=False)
    return [binary]


@contextmanager
def swift_client(tmp_path, test, *, extra=(), source=ROOT):
    script = tmp_path / "client.swift"
    files = "Snapshot ClientService ConnectionLog ClientChanges ReadStore Workspace Inbox ClientUpdates Merges Banners SnapshotRefresh".split()
    # Releases before the connection log kept the same client in fewer files.
    if source != ROOT and not (source / "macos/ConnectionLog.swift").exists():
        files.remove("ConnectionLog")
    files.extend(extra)
    script.write_text("".join((source / "macos" / f"{name}.swift").read_text() for name in files)
                      + Path(__file__).with_name("client_fixture.swift").read_text()
                      + Path(__file__).with_name(test).read_text())
    options = ["-D", "SM_CLIENT_TESTS", "-module-cache-path",
               os.getenv("SM_TEST_MODULE_CACHE", str(ROOT / "dist/swift-module-cache"))]
    with (tmp_path / "swift.log").open("a") as log:
        app = subprocess.Popen(swift_command(script, source, options),
                               env=dict(os.environ, HOME=str(tmp_path), CFFIXED_USER_HOME=str(tmp_path)),
                               cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)

        def send(value="ok"):
            print(value, file=app.stdin, flush=True)

        def wait(phase):
            assert select.select([app.stdout], [], [], 90)[0], phase
            line = app.stdout.readline().strip()
            assert line == phase, (line, (tmp_path / "swift.log").read_text()[:2000])

        try:
            yield app, send, wait
        finally:
            if app.poll() is None:
                app.kill()
                app.wait()


def test_service_reads_and_resume(tmp_path):
    alpha, beta = project("alpha"), project("beta")
    odd = project("odd %?#")
    with closing(Store(odd.db_path)) as store:
        seed_arc(store)
    with (alpha.instance_dir / "config.toml").open("a") as f:
        f.write('\n[implementer.overrides.model]\nvalue = "active"\nuntil = 2099-01-01T00:00:00Z\n')
    port = free_port()
    registry = client_store.ClientStore()
    (client_store.directory() / "server.toml").write_text(f"port = {port}\n")
    with swift_client(tmp_path, "client_service.swift") as (app, send, wait):
        send(f"http://127.0.0.1:{port}")
        send(registry.mini_id)
        wait("unreachable")
        with running(tmp_path):
            (tmp_path / "old").touch()
            send()
            wait("incompatible")
            (tmp_path / "old").unlink()
            send(registry.pair("Disposable Mac"))
            wait("seeded")
            assert (tmp_path / "refresh").exists()
            add_notice(beta, "q-1")
            wait("seen")
            (alpha.instance_dir / "config.toml").touch()
            wait("config")
            cursor = registry.projects()["cursor"]
        add_notice(beta, "q-2")
        (alpha.instance_dir / "config.toml").touch()  # Replay includes an equal-sequence change.
        with running(tmp_path):
            wait("stopped")
            # Force retention loss and replace an instance with a *higher*
            # sequence, so sequence comparison alone cannot detect the reset.
            beta.db_path.rename(beta.db_path.with_suffix(".old"))
            with closing(Store(beta.db_path)) as db:
                for _ in range(15):
                    db.append("sync_due", actor="clock", subject="")
            client_service._observe(registry)
            with registry._connect() as db:
                db.execute("DELETE FROM updates WHERE seq < (SELECT max(seq) FROM updates)")
            send()
            wait("reloaded")
            alpha.db_path.rename(alpha.db_path.with_suffix(".old"))
            Store(alpha.db_path).close()
            wait("reset")
            registry.revoke(registry.devices()[0]["id"])
            wait("revoked")
            assert app.wait(timeout=10) == 0
    requests = [json.loads(line) for line in (tmp_path / "requests").read_text().splitlines()]
    paths = [path for _, path, _ in requests]
    assert "/v1/sink" not in paths and not any("heartbeat" in path for path in paths)
    assert [m for m, path, _ in requests if m != "GET" and path != "/v1/pair"] == []
    assert ["GET", "/v1/updates", cursor] in requests
    assert paths.count("/v1/projects") >= 3
    assert not any(b"sm-device." in (tmp_path / name).read_bytes() for name in ("requests", "swift.log", "server.log"))


def landing_packet(cfg, tmp_path):
    with config.edit_config(cfg.instance_dir / "config.toml") as doc:
        doc["project"]["repo_path"] = str(tmp_path)
    with closing(Store(cfg.db_path)) as db:
        db.append("packet_proposed", actor="shaper", subject="pkt_land",
                  payload={"handle": "land", "title": "Review", "body_md": "Brief", "execution": "handoff"})
        db.append("run_started", actor="dispatcher", subject="pkt_land",
                  payload={"merge_policy": "review", "base_branch": "main"})
        db.append("pr_opened", actor="harvester", subject="pkt_land",
                  payload={"pr_url": "https://example.test/pull/13", "branch": "candidate",
                           "pr_head": "a" * 40, "pr_state": "OPEN"})


def test_confirmed_changes_with_ssh_offline_and_relaunch(tmp_path):
    alpha = project("alpha")
    project("beta")
    landing_packet(alpha, tmp_path)
    with closing(Store(alpha.db_path)) as db:
        for name in ("failed", "rebase", "other", "denied", "gateway", "delay"):
            db.append("packet_proposed", actor="shaper", subject="pkt_" + name,
                      payload={"handle": name, "title": name, "body_md": "Brief", "execution": "handoff"})
        db.append("run_failed", actor="dispatcher", subject="pkt_failed")
        db.append("pr_merge_blocked", actor="harvester", subject="pkt_rebase",
                  payload={"pr_url": "https://example.test/pull/12", "branch": "topic"})
    port = free_port()
    registry = client_store.ClientStore()
    (client_store.directory() / "server.toml").write_text(f"port = {port}\n")
    issued = registry.exchange(registry.pair("Mac"))
    device = issued["device_id"]
    # Only the test build can launch this stub. Run the real remote shell line
    # with the pinned executable replaced by a local fixture.
    ssh = tmp_path / "ssh"
    ssh.write_text("""#!/bin/sh
for arg do remote=$arg; done
case "$remote" in *'/bin/cat'*) exit 255;; esac
export HOME="$PWD"
exec /bin/sh -c "$remote"
""")
    ssh.chmod(0o700)
    sm = tmp_path / ".local/bin/sm"
    sm.parent.mkdir(parents=True)
    sm.write_text("""#!/bin/sh
if [ "$1" = client ] && [ "$2" = mini-id ]; then
    [ ! -f offline ] || exit 255
    cat identity
    exit
fi
echo "$3" >> ssh-writes
[ ! -f offline ] || exit 255
if [ "$5" = land ]; then
    [ "$6" = --seen-through=30 ] && [ "$7" = --revision=v2.test ] || exit 2
    echo '{"state":"waiting","seq":31}'
elif [ "$5" = cancel-landing ]; then
    echo 'GitHub already received a merge request.' >&2
    exit 1
fi
if [ "$3" = handin ]; then echo '{"applied":true,"state":"accepted"}'; fi
""")
    sm.chmod(0o700)
    (tmp_path / "identity").write_text(registry.mini_id)
    with running(tmp_path):
        for phase in ("first", "resume"):
            with swift_client(tmp_path, "client_changes.swift") as (app, send, wait):
                send(phase)
                send(f"http://127.0.0.1:{port}")
                send(device)
                send(issued["token"])
                send(registry.mini_id)
                if phase == "first":
                    wait("reader")
                    assert registry.set_write(device, True) and registry.set_chat(device, True)
                    wait("writer")
                    assert registry.set_write(device, False) and registry.set_chat(device, False)
                    wait("removed")
                    assert registry.set_write(device, True)
                    wait("committed")
                    # Kill the process before it can read the save + restart result.
                    app.kill()
                    app.wait()
                    assert not (tmp_path / "ssh-writes").exists()
                else:
                    wait("recovered")
                    assert app.wait(timeout=15) == 0
    assert (tmp_path / "late-refused").exists()
    assert (tmp_path / "ssh-writes").read_text().splitlines() == ["decide"] * 3 + ["handin", "config"]
    assert (tmp_path / "restarts").read_text().splitlines() == ["restart", "restart"]
    deliveries = (tmp_path / "deliveries").read_text().splitlines()
    assert [d.rsplit(" ", 1)[1] for d in deliveries if "pkt_rebase" in d] == ["send", "lookup"]
    assert [d.rsplit(" ", 1)[1] for d in deliveries if "pkt_land" in d] == ["send", "lookup"] * 2
    for packet in ("denied", "gateway", "delay"):
        assert [d.rsplit(" ", 1)[1] for d in deliveries if f"pkt_{packet}/" in d] == ["send", "lookup", "send"]
    assert deliveries[-2:] == [
        "/v1/projects/alpha/settings send", "/v1/projects/alpha/settings lookup"]
    with closing(Store(alpha.db_path)) as db:
        assert sorted(e.subject for e in db.events(kinds=["packet_go"]) if e.actor == "human:app") == [
            "pkt_delay", "pkt_denied", "pkt_gateway", "pkt_open"]
        for kind in ("packet_deferred", "packet_undeferred", "packet_no_go",
                     "packet_dismissed", "pr_rebase_requested", "item_added", "pr_landing_approved", "pr_landing_cancelled"):
            assert len([e for e in db.events(kinds=[kind]) if e.actor == "human:app"]) == 1, kind
        assert len(db.events(kinds=["packet_reprioritized"])) == 2
        assert db.verify() == []
    assert config.load(alpha.instance_dir / "config.toml").handoff_lanes == 4
    for name in ("requests", "deliveries", "swift.log", "server.log"):
        log = (tmp_path / name).read_text()
        assert issued["token"] not in log and "private-words" not in log


def test_immediate_decisions_during_slow_and_stale_reads(tmp_path):
    cfg = project("alpha")
    with closing(Store(cfg.db_path)) as db:
        for name in ("park", "reject", "back", "failed", "stale", "denied", "unknown"):
            db.append("packet_proposed", actor="shaper", subject="pkt_" + name,
                      payload={"handle": name, "title": name, "body_md": "Brief"})
        db.append("packet_proposed", actor="shaper", subject="pkt_merge",
                  payload={"handle": "merge", "title": "Merge", "body_md": "Brief"})
        db.append("handin_received", actor="harvester:test", subject="hin_merge",
                  payload={"packet_id": "pkt_merge", "source": "Review", "summary": "Concern", "body": "Details"})
        db.append("packet_merged", actor="harvester", subject="pkt_merge",
                  payload={"completion": {"summary": "Done", "concerns": [
                      {"handin_id": "hin_merge", "summary": "Concern"}]}})
        db.append("packet_deferred", actor="chief", subject="pkt_back")
        db.append("run_failed", actor="dispatcher", subject="pkt_failed")
    port = free_port()
    registry = client_store.ClientStore()
    (client_store.directory() / "server.toml").write_text(f"port = {port}\n")
    issued = registry.exchange(registry.pair("Decisions"))
    assert registry.set_write(issued["device_id"], True)
    (tmp_path / "latency").touch()
    with running(tmp_path), swift_client(tmp_path, "client_decisions.swift") as (app, send, wait):
        for value in (f"http://127.0.0.1:{port}", issued["device_id"], issued["token"], registry.mini_id):
            send(value)
        wait("read")
        with closing(Store(cfg.db_path)) as db:
            db.append("packet_revised", actor="shaper", subject="pkt_stale", payload={"body_md": "New wording"})
        send()
        wait("recorded")
        paths = [json.loads(line)[1] for line in (tmp_path / "requests").read_text().splitlines()]
        assert paths.count("/v1/projects") == 1  # The initial live baseline only.
        deliveries = (tmp_path / "deliveries").read_text().splitlines()
        assert len(deliveries) == len(set(deliveries)) == 7
        assert all(line.endswith(" send") for line in deliveries)
        with closing(Store(cfg.db_path)) as db:
            events = [e for e in db.events() if e.actor == "human:app"]
            assert sorted(e.kind for e in events) == [
                "item_added", "packet_deferred", "packet_dismissed", "packet_go", "packet_no_go", "packet_undeferred"]
            db.append("packet_undeferred", actor="chief", subject="pkt_park")
            db.append("run_started", actor="dispatcher", subject="pkt_open")
        send()
        wait("caught-up")
        assert [d for d in (tmp_path / "deliveries").read_text().splitlines() if "pkt_unknown" in d] == [
            "/v1/projects/alpha/packets/pkt_unknown/decision send"]

        def baseline_count():
            return sum(json.loads(line)[1] == "/v1/projects" for line in (tmp_path / "requests").read_text().splitlines())

        before = baseline_count()
        send()
        wait("paused")
        assert baseline_count() == before + 1  # One shared fallback. No loop while unavailable.
        assert registry.set_write(issued["device_id"], False)
        send()
        wait("denied")
        assert app.wait(timeout=10) == 0
    with closing(Store(cfg.db_path)) as db:
        assert [e.subject for e in db.events(kinds=["packet_go"])] == ["pkt_open"]
        assert db.verify() == []


def test_offline_delivery_expiry_and_crash_recovery(tmp_path):
    alpha, beta = project("alpha"), project("beta")
    landing_packet(alpha, tmp_path)
    with closing(Store(alpha.db_path)) as db:
        for name in ("cancel", "sleep", "discard", "restart", "stale", "saved", "handover", "uncertain", "lastinstant"):
            db.append("packet_proposed", actor="shaper", subject="pkt_" + name,
                      payload={"handle": name, "title": name, "body_md": "Brief"})
    port = free_port()
    registry = client_store.ClientStore()
    (client_store.directory() / "server.toml").write_text(f"port = {port}\n")
    issued = registry.exchange(registry.pair("Delivery test"))
    assert registry.set_write(issued["device_id"], True)

    @contextmanager
    def launch(phase):
        with swift_client(tmp_path, "client_delivery.swift") as (app, send, wait):
            for value in (phase, f"http://127.0.0.1:{port}", issued["device_id"], issued["token"], registry.mini_id):
                send(value)
            yield send, wait
            if phase == "last":
                assert app.wait(timeout=10) == 0
            else:
                app.kill()
                app.wait()

    def deliveries():
        return (tmp_path / "deliveries").read_text().splitlines()

    with ExitStack() as clients:
        with running(tmp_path):
            # The binary can connect immediately. Start it only once the
            # service is healthy, then keep it alive through both outages.
            send, wait = clients.enter_context(launch("first"))
            wait("ready")
            add_notice(alpha, "unrelated")
        send()
        wait("waiting")
        assert not (tmp_path / "deliveries").exists()
        with running(tmp_path):
            wait("delivered")
        send()
        wait("quit")
        assert deliveries() == [
            "/v1/projects/alpha/packets/pkt_open/decision lookup",
            "/v1/projects/alpha/packets/pkt_open/decision send",
        ]

    with closing(Store(alpha.db_path)) as db:
        db.append("packet_revised", actor="shaper", subject="pkt_stale", payload={"body_md": "Edited brief"})
        db.append("handin_dismissed", actor="human:chief", subject=db.query_one("SELECT id FROM handins")[0],
                  payload={"reason": "Reviewed elsewhere"})
    beta.db_path.rename(beta.db_path.with_suffix(".old"))
    with closing(Store(beta.db_path)) as db:
        db.append("packet_proposed", actor="shaper", subject="pkt_open",
                  payload={"handle": "open", "title": "Other history", "body_md": "Brief"})
        for _ in range(20):
            db.append("sync_due", actor="clock", subject="")

    with launch("resume") as (send, wait):
        wait("restored")
        with running(tmp_path):
            send()
            wait("expired")
            assert not any("pkt_sleep" in d or "pkt_discard" in d or "/beta/" in d for d in deliveries())
            send()
            wait("handover")
    with running(tmp_path):
        with launch("handover") as (_, wait):
            wait("committed")
        with launch("last") as (send, wait):
            wait("paused")
            assert deliveries()[-1].endswith("/pkt_uncertain/decision send")
            send()
            wait("recovered")

    for packet, expected in {
        "open": ["lookup", "send"], "restart": ["send"], "saved": ["send"], "sleep": ["send"], "stale": ["send"],
        "cancel": [], "discard": [], "lastinstant": [], "handover": ["send", "lookup", "send"], "uncertain": ["send", "lookup"],
    }.items():
        assert [d.split()[-1] for d in deliveries() if f"/pkt_{packet}/" in d] == expected
    with closing(Store(alpha.db_path)) as db:
        assert sorted(e.subject for e in db.events(kinds=["packet_go"])) == [
            "pkt_handover", "pkt_open", "pkt_restart", "pkt_saved", "pkt_sleep", "pkt_uncertain"]
        assert not db.events(kinds=["item_added"]) and db.verify() == []
    with closing(Store(beta.db_path)) as db:
        assert not db.events(kinds=["packet_go"])
    for name in ("requests", "deliveries", "swift.log", "server.log"):
        assert issued["token"] not in (tmp_path / name).read_text()


def test_connection_upload(tmp_path):
    from shape_manipulator import connection_log

    port = free_port()
    registry = client_store.ClientStore()
    (client_store.directory() / "server.toml").write_text(f"port = {port}\n")
    pairing = registry.exchange(registry.pair("Disposable Mac"))
    faults = """
        if scope["path"] == "/v1/connections":
            if not Path("unsupported").exists():
                Path("unsupported").touch()
                return await Response(status_code=405)(scope, receive, send)
            if not Path("uploading").exists():
                Path("uploading").touch()
                while not Path("resume").exists():
                    await asyncio.sleep(.02)
                async def discard(message):
                    pass
                await serve(scope, receive, discard)
                return await Response(status_code=502)(scope, receive, send)
"""
    script = SERVER.replace('        if scope["path"] == "/v1/pair"', faults + '        if scope["path"] == "/v1/pair"')
    with running(tmp_path, script), swift_client(tmp_path, "client_connections.swift") as (app, send, wait):
        send(f"http://127.0.0.1:{port}")
        send(registry.mini_id)
        send(pairing["device_id"])
        send(pairing["token"])
        wait("read")
        (tmp_path / "resume").touch()
        for _ in range(200):
            if not list((tmp_path / "Connections").glob("*/*.json")):
                break
            time.sleep(.05)
        else:
            pytest.fail("Pending connection samples did not drain")
        send()
        assert app.wait(timeout=10) == 0
    rows = connection_log.report({})["rows"]
    assert sum(r["requests"] for r in rows) == 66
    assert sum(r["dropped"] for r in rows) == 64
    assert {r["device"] for r in rows} == {pairing["device_id"]}
    assert len(rows) == 2 and any(r["service"] == "unknown" and r["requests"] == 65 for r in rows)
