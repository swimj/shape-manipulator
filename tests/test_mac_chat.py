"""The Mac model, HTTP transport, phone and SSH relay share a real disposable Chief host."""

import base64
import json
import os
import re
import socket
import subprocess
import sys
from contextlib import contextmanager

import httpx
import pytest

import test_chief_host
from shape_manipulator import chief_attach as wire, chief_reads, client_phone, client_store, config
from test_chief_host import binary, detached, instance, wait_for
from test_client_chat import CHAT, attach, mini, serve
from test_mac_client import running, swift_client

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Mac app and URLSession")

# Drop a real SSE stream at a text delta. Lose command responses on either
# side of admission. Record only verbs, never request bodies or credentials.
SERVER = r"""
import asyncio
from pathlib import Path
import uvicorn
from starlette.responses import Response
from shape_manipulator import client_chat, client_service
bind = client_service.settings()
serve = client_service.application(bind)
exchange = client_chat.Chat.exchange

async def uncertain(self, frame, payload=None):
    if Path("unknown").exists() and frame["type"] == "client_command":
        Path("unknown").unlink()
        raise ConnectionError
    return await exchange(self, frame, payload)

client_chat.Chat.exchange = uncertain

open_chat = client_chat.Chat.attach

async def attach(self, data):
    if Path("modes").exists():
        with open("modes", "a") as log:
            print(data["mode"], file=log)
    return await open_chat(self, data)

client_chat.Chat.attach = attach

async def app(scope, receive, send):
    if scope["type"] != "http" or not scope["path"].startswith("/v1/projects/demo/chat"):
        return await serve(scope, receive, send)
    op = scope["path"].split("/")[-1]
    headers = dict(scope["headers"])
    replay = headers.get(b"x-sm-replay") == b"1"
    with open("requests", "a") as log:
        print(op, "lookup" if replay else "request", file=log)
    if op == "attach" and Path("unavailable").exists():
        return await Response(b'{"error":"host_unavailable"}', status_code=503,
                              media_type="application/json")(scope, receive, send)
    if op == "attach":
        async def stream(message):
            if (message["type"] == "http.response.body" and Path("drop").exists()
                    and b"event: text" in message["body"]):
                Path("drop").unlink()
                await send({**message, "more_body": False})
                raise asyncio.CancelledError
            await send(message)
        return await serve(scope, receive, stream)
    if op == "message" and not replay and Path("lose-upload").exists():
        Path("lose-upload").unlink()
        Path("fault").write_text("gateway")
    if op in ("message", "stop", "permission", "interrupt") and not replay and Path("fault").exists():
        fault = Path("fault").read_text()
        Path("fault").unlink()
        if fault == "miss":
            return await Response(status_code=502)(scope, receive, send)
        async def lost(message):
            if message["type"] == "http.response.start":
                assert message["status"] == 200
        await serve(scope, receive, lost)
        if fault == "gateway":
            # Even a familiar code on a gateway error proves nothing.
            return await Response(b'{"error":"request_not_received"}', status_code=502,
                                  media_type="application/json")(scope, receive, send)
        if fault == "quit":
            Path("committed").touch()
            await receive()  # HTTP disconnect when the app exits
        if fault == "slow":
            await asyncio.sleep(.75)  # The end of the stream beats the Stop receipt.
        return await Response(b"{", media_type="application/json")(scope, receive, send)
    await serve(scope, receive, send)

uvicorn.run(app, host=bind.host, port=bind.port, access_log=False, log_level="error", timeout_graceful_shutdown=1)
"""


@contextmanager
def terminal(binary):
    # The terminal launch holds its real conversation lock throughout.
    binary.write_text(binary.read_text().replace('if "--resume" in sys.argv and', '''
if "--session-id" in sys.argv:
    Path(__file__).with_name("terminal").write_text(sys.argv[sys.argv.index("--session-id")+1])
    sys.stdin.readline()
    sys.exit()
if "--resume" in sys.argv and''').replace('"command":"date","private"', '"command":"cat /tmp/note","private"'))
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_OAUTH_TOKEN" and not k.startswith("ANTHROPIC_")}
    env["PATH"] = str(binary.parent) + ":" + env["PATH"]
    with subprocess.Popen([sys.executable, "-m", "shape_manipulator.cli", "chief"],
                          env=env, stdin=subprocess.PIPE) as term:
        try:
            wait_for(binary.with_name("terminal").exists)
            yield binary.with_name("terminal").read_text()
            assert term.poll() is None
        finally:
            term.stdin.close()
            term.wait(timeout=5)


def test_mac_hosted_chat(mini, binary, tmp_path, monkeypatch):
    cfg, home, _ = mini
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    # Exercise both protected and expired leases in a few seconds.
    monkeypatch.setattr(test_chief_host, "HOST", [sys.executable, "-c", """
from shape_manipulator import cli, chief_devices
chief_devices.LEASE_SECONDS = 2
raise SystemExit(cli.main())
""", "chief-host"])
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    registry = client_store.ClientStore()
    hostname = "mini.test.ts.net"
    (client_store.directory() / "server.toml").write_text(f'port = {port}\nserve_host = "{hostname}"\n')
    issued = registry.exchange(registry.pair("Mac"))
    device = issued["device_id"]
    assert registry.set_write(device, True)
    phone = registry.exchange(registry.pair("Phone"), phone=True)
    assert registry.set_chat(phone["device_id"], True)
    headers = {"Host": hostname, "Sec-Fetch-Site": "same-origin", "Origin": "https://" + hostname,
               "X-Sm-Phone": client_phone.App().build, "X-Sm-Device": phone["device_id"],
               "Cookie": client_phone.COOKIE + "=" + phone["token"], "X-Sm-Mini": registry.mini_id}
    requests = tmp_path / "requests"

    def open_mac():
        return swift_client(tmp_path, "client_chat.swift",
                            extra=["Markdown", "ChiefAttachments", "ClientChat", "ChiefOutbox", "ChiefChat"])

    def login(send, phase):
        for value in (phase, url, device, issued["token"], registry.mini_id, sys.executable):
            send(value)

    with terminal(binary) as other, running(tmp_path, SERVER), httpx.Client(base_url=url + "/v1/phone/") as client:
        with open_mac() as (app, send, wait):
            login(send, "first")
            wait("writer")
            assert not requests.exists()
            assert registry.set_write(device, False) and registry.set_chat(device, True)
            wait("launch")
            wait_for((tmp_path / "kicks").exists)
            host = serve(mini)
            wait("prompt")
            status = client.get(CHAT, headers=headers).json()
            sid = status["session"]
            assert sid != other and status["pending"] == 1 and not binary.with_name("answer").exists()
            assert requests.read_text().count("attach request") == 2 and not (tmp_path / "drop").exists()
            assert registry.set_chat(device, False)
            wait("removed")
            assert host.poll() is None and wire.query(home, "status")["pending"] == 1
            assert registry.set_chat(device, True)
            wait("back")
            with attach(client, headers, "takeover", stream=status["stream"]) as mobile:
                frames = mobile.through("caught_up")
                assert [f["text"] for f in frames if f["type"] == "permission"] == ["cat [local path]"]
                assert "[local path]" in next(f["text"] for f in frames if f["type"] == "user")
                wait("displaced")
                count = requests.read_text().count("attach request")
                wait_for(lambda: client.get(CHAT, headers=headers).json()["protected_seconds"] == 0)
                assert requests.read_text().count("attach request") == count
                send()
                wait("occupied")
                assert not binary.with_name("answer").exists()
                send()
                mobile.read("taken_over")
            wait("upload")
            assert binary.with_name("answer").read_text() == "allow"
            assert len(list(chief_reads.session_uploads(sid).iterdir())) == 2
            assert requests.read_text().count("renew request") == 1
            wait("switched")
            assert wire.query(home, "status")["session"] == sid
            send()
            wait("stopped")
            assert host.wait(timeout=10) == 0
            end = home / wire.LAST_END
            record = json.loads(end.read_bytes())
            assert record["deliberate_stop"]
            count = requests.read_text().count("attach request")
            send()
            wait("legacy")
            del record["deliberate_stop"]
            end.write_bytes(wire.encode(record))
            send()
            wait("failures")
            assert requests.read_text().count("attach request") == count
            end.write_bytes(wire.encode({**record, "deliberate_stop": False}))
            (tmp_path / "unavailable").touch()
            send()
            wait("manual")
            assert requests.read_text().count("attach request") == count + 3
            (tmp_path / "unavailable").unlink()
            end.write_bytes(wire.encode({**record, "deliberate_stop": True}))
            # Fake Claude doesn't write a transcript. Supply the resume boundary.
            cwd = str(home.resolve() / "chief-code")
            path = tmp_path / "config/projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd) / f"{sid}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"".join(wire.encode({"sessionId": sid, "cwd": cwd, "type": "user",
                "message": {"content": f"history {n} /tmp/example {cfg.tokens['chief']}"}}) for n in range(15)))
            send()
            host = serve(mini)
            wait("idle")
            wait_for(lambda: client.get(CHAT, headers=headers).json()["protected_seconds"] == 0)
            send()
            wait("passive")
            assert client.get(CHAT, headers=headers).json()["protected_seconds"] == 0
            send()
            wait("history")
            assert wire.query(home, "upgrade", sm_version="new")["reason"] == "upgrade"
            assert host.wait(timeout=10) == 0
            wait("upgrade")
            host = serve(mini)
            wait("restart")
            assert host.wait(timeout=10) == 0
            host = serve(mini)
            wait("fresh")
            assert wire.query(home, "status")["session"] not in (sid, other)
            wait_for((tmp_path / "committed").exists)
            app.kill()
            app.wait()
            journal = tmp_path / "journal"
            record, = [p for p in (journal / "Chief").rglob("*") if p.is_file()]
            grant = journal / record.parent.parent.name / ".writer"
            chat_grant = grant.with_name(".chat")
            assert {p for p in journal.rglob("*") if p.is_file()} == {record, grant, chat_grant}
            assert chat_grant.read_bytes() == b"true" and chat_grant.stat().st_mode & 0o777 == 0o600
            assert grant.read_bytes() == b"false" and grant.stat().st_mode & 0o777 == 0o600
            assert record.stat().st_mode & 0o777 == 0o600
            assert record.parent.stat().st_mode & 0o777 == 0o700
            message, = json.loads(record.read_text())
            assert message["text"] == "private-draft" and "lease" not in message
            receipt = json.loads(base64.b64decode(message["attempt"]["receipt"]))
            assert receipt.keys() == {"text_sha256", "request_id", "stream"}
        with open_mac() as (app, send, wait):
            login(send, "recover")
            wait("recovered")
            assert not record.exists() and app.wait(timeout=10) == 0
            assert host.wait(timeout=10) == 0
    calls = requests.read_text().splitlines()
    for op, count in (("message", 5), ("permission", 1), ("interrupt", 1), ("stop", 3)):
        assert calls.count(op + " request") == count
        assert calls.count(op + " lookup") == (2 if op == "stop" else count)
    for log in ("requests", "swift.log", "server.log"):
        assert issued["token"] not in (tmp_path / log).read_text()


def test_mac_message_delivery(mini, binary, tmp_path):
    # Short, permission-free turns exercise the race between SSE end and
    # the independent HTTP receipt for each entry in the queue.
    binary.with_name("reply").write_text('["done"]')
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    registry = client_store.ClientStore()
    (client_store.directory() / "server.toml").write_text(f"port = {port}\n")
    issued = registry.exchange(registry.pair("Mac"))
    device = issued["device_id"]
    assert registry.set_chat(device, True)

    @contextmanager
    def mac(phase):
        with swift_client(tmp_path, "client_messages.swift",
                          extra=["Markdown", "ChiefAttachments", "ClientChat", "ChiefOutbox", "ChiefChat"]) as client:
            for value in (phase, f"http://127.0.0.1:{port}", device, issued["token"], registry.mini_id):
                client[1](value)
            yield client

    def messages():
        return [line for line in (tmp_path / "requests").read_text().splitlines() if line.startswith("message ")]

    with running(tmp_path, SERVER):
        with mac("first") as (app, send, wait):
            wait("launch")
            wait_for((tmp_path / "kicks").exists)
            host = serve(mini)
            wait("quit")
            assert app.wait(timeout=10) == 0
        index, = (tmp_path / "journal" / "Chief").rglob("messages")
        waiting, upload = json.loads(index.read_text())
        assert "attempt" not in waiting and "attempt" not in upload
        payload = index.parent / upload["id"]
        assert payload.read_bytes() == b"only inside the attachment"
        assert index.parent.stat().st_mode & 0o777 == 0o700
        assert all(path.stat().st_mode & 0o777 == 0o600 for path in (index, payload))
        with mac("resume") as (app, send, wait):
            wait("expired")
            assert messages() == ["message request", "message lookup", "message request", "message request"]
            send()
            wait("committed")
            app.kill()
            app.wait()
            assert index.exists() and not payload.exists()
        with mac("lookup") as (app, send, wait):
            wait("done")
            assert app.wait(timeout=10) == 0
            assert host.wait(timeout=10) == 0
        assert messages()[4:] == ["message request"] * 5 + ["message lookup"]
        assert not payload.exists() and not index.exists()
        for log in ("requests", "swift.log", "server.log"):
            contents = (tmp_path / log).read_text()
            for private in ("only inside the attachment", "queued.txt", "saved text", issued["token"]):
                assert private not in contents


def test_mac_hidden_chat_delivery(mini, binary, tmp_path, monkeypatch):
    _, home, spawn = mini
    second = tmp_path / "second"
    config.init(second / "config.toml", project_name=second.name)
    monkeypatch.setattr(test_chief_host, "HOST", [sys.executable, "-c", """
from shape_manipulator import cli, chief_devices
chief_devices.LEASE_SECONDS = 2
raise SystemExit(cli.main())
""", "chief-host"])

    def start(project):
        with monkeypatch.context() as env:
            env.setenv("SM_HOME", str(project))
            host = serve((None, project, spawn))
            relay = test_chief_host.Client(spawn("--attach"))
            relay.through("ready")
            relay.proc.stdin.close()
            assert relay.proc.wait(timeout=5) == 0
            wait_for(lambda: not wire.query(project, "status")["attached"])
            return host

    start(home)
    other = start(second)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    registry = client_store.ClientStore()
    (client_store.directory() / "server.toml").write_text(f"port = {port}\n")
    mac, phone = [registry.exchange(registry.pair(name)) for name in ("Mac", "Phone")]
    for device in (mac, phone):
        assert registry.set_chat(device["device_id"], True)
    go, reply = binary.with_name("go"), binary.with_name("reply")
    reply.write_text('["done"]')
    modes = tmp_path / "modes"
    modes.touch()
    requests = tmp_path / "requests"
    url = f"http://127.0.0.1:{port}"
    with swift_client(tmp_path, "client_hidden_chat.swift", extra=[
            "Markdown", "ChiefAttachments", "ClientChat", "ChiefOutbox", "ChiefChat", "ShapeMonitor"
    ]) as (app, send, wait):
        with running(tmp_path, SERVER) as server:
            for value in (url, mac["device_id"], mac["token"], registry.mini_id):
                send(value)
            wait("hidden")
            for project in (home, second):
                status = wire.query(project, "status")
                assert status["attached"] and status["busy"]
            server.kill()
            server.wait(timeout=5)

        with running(tmp_path, SERVER), httpx.Client(base_url=url + "/v1/") as client:
            send()
            wait("recovered")
            assert modes.read_text().splitlines() == ["reconnect"] * 4
            assert "renew" not in requests.read_text()
            (tmp_path / "fault").write_text("gateway")
            go.touch()
            send()
            wait("drained")
            for project in (home, second):
                wait_for(lambda: not wire.query(project, "status")["attached"])
                wait_for(lambda: not wire.query(project, "status")["busy"])
            assert modes.read_text().splitlines() == ["reconnect"] * 4
            calls = requests.read_text().splitlines()
            assert calls.count("chat request") == calls.count("attach request") == 2
            assert calls.count("message request") == 3 and calls.count("message lookup") == 1
            send()
            wait("returned")
            reply.unlink()
            go.unlink()
            send()
            wait("waiting")
            wait_for(lambda: wire.query(home, "client_status")["protected_seconds"] == 0)
            go.touch()
            send()
            wait("permission")
            alerts = wire.query(home, "client_alerts")
            assert not alerts["active"] and not alerts["items"][0]["active"]
            assert alerts["items"][0]["kind"] == "permission"
            assert "permission request" not in requests.read_text() and "renew" not in requests.read_text()
            assert modes.read_text().splitlines() == ["reconnect"] * 6
            auth = {"Authorization": "Bearer " + phone["token"]}
            with attach(client, auth, "follow", stream=alerts["stream"]) as mobile:
                mobile.through("caught_up")
                send()
                wait("displaced")
                assert modes.read_text().splitlines() == ["reconnect"] * 6 + ["follow"]
                assert not binary.with_name("answer").exists()
                answer = {**mobile.control, "id": alerts["items"][0]["id"], "allow": True, "request_id": "phone"}
                assert client.post(CHAT + "/permission", headers=auth, json=answer).json() == {"delivered": True}
                mobile.through("end")

            reply.write_text('["done"]')
            go.unlink()
            send()
            wait("expired")
            wait_for(lambda: not wire.query(second, "status")["attached"])
            assert modes.read_text().splitlines()[7:] == ["reconnect"]
            send()
            wait("asleep")
            go.touch()
            wait_for(lambda: not wire.query(second, "status")["busy"])
            assert wire.query(second, "upgrade", sm_version="new")["reason"] == "upgrade"
            assert other.wait(timeout=10) == 0
            assert wire.stopped_status(second)["deliberate_stop"] is False
            before = modes.read_text()
            send()
            wait("stopped")
            assert modes.read_text() == before
            start(second)
            go.unlink()
            send()
            wait("changed")
            assert modes.read_text() == before
            send()
            wait("quit")
            assert app.wait(timeout=10) == 0
            wait_for(lambda: not wire.query(home, "status")["attached"])
            assert not (tmp_path / "kicks").exists()
