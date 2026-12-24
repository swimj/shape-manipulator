"""Chief through the private client service and the SSH relay on a disposable mini."""

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from shape_manipulator import chief_attach as wire, chief_reads, chief_uploads, cli, client_service, client_store, launchd
from shape_manipulator import chief_supervision
from test_chief_host import Client, binary, detached, instance, wait_for
from test_chief_supervision import installed, ready
from test_client_service import command, login, running
from test_client_writes import unread_reply


def test_chat_grant_is_independent_and_does_not_revive_old_connections(capsys):
    store = client_store.ClientStore()
    device = store.exchange(store.pair("Laptop"))
    key = client_store.bearer_hash("Bearer " + device["token"])
    ident = device["device_id"]
    with store._connect() as db:
        db.executescript("DROP TABLE chat_grants; DROP TABLE chat_results;")
    store = client_store.ClientStore()
    command(capsys, "client", "grant-write", ident)
    with pytest.raises(client_store.WriteRefused):
        store.chat(key)
    command(capsys, "client", "grant-chat", ident)
    assert "can write and chat" in command(capsys, "client", "devices")
    command(capsys, "client", "remove-write", ident)
    with pytest.raises(client_store.WriteRefused):
        store.writer(key)
    assert "can chat" in command(capsys, "client", "devices")
    _, grant = store.chat(key)
    command(capsys, "client", "grant-chat", ident)
    assert store.chat(key) == (ident, grant)
    command(capsys, "client", "remove-chat", ident)
    assert store.authorize(key) and "read-only" in command(capsys, "client", "devices")
    command(capsys, "client", "grant-chat", ident)
    with pytest.raises(client_store.WriteRefused):
        store.chat(key, grant)
    command(capsys, "client", "revoke", ident)
    assert not store.devices()[0]["can_chat"]
    assert cli.main(["client", "grant-chat", ident]) == 2


CHAT = "projects/demo/chat"
ATTACH = CHAT + "/attach"
DELIVERED = {"delivered": True}


@pytest.fixture
def mini(instance, detached, tmp_path, monkeypatch):
    cfg, home = instance
    monkeypatch.setenv("SM_ROOT", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path}:" + os.environ["PATH"])
    # Only a kickstart through this disposable scheduler can start the test host.
    fake = tmp_path / "launchctl"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{tmp_path}/kicks"\n')
    fake.chmod(0o755)
    return cfg, home, detached[1]


def grant(client, name="phone"):
    auth = login(client, name)
    store = client_store.ClientStore()
    device = next(d["id"] for d in store.devices() if d["name"] == name)
    assert store.set_chat(device, True)
    return auth, device


class Stream:
    def __init__(self, response):
        assert response.status_code == 200, response.read()
        assert response.headers["cache-control"] == "no-store"
        self.lines = response.iter_lines()
        self.hello = hello = self.read("attached")
        self.control = {key: hello[key] for key in ("stream", "lease")}
        self.stream = hello["stream"]

    def read(self, kind=None):
        line = next(line for line in self.lines if line.startswith("data: "))
        assert not any(s in line for s in ("private@example", "never on wire", "synthetic-secret",
                                            "apiKeySource", "Claude Pro", "grant", ".claude/uploads/"))
        frame = json.loads(line[6:])
        assert kind is None or frame["type"] == kind, frame
        return frame

    def through(self, kind):
        frames = []
        while True:
            frames.append(self.read())
            if frames[-1]["type"] == kind:
                return frames


@contextmanager
def attach(client, auth, mode, **fields):
    with client.stream("POST", ATTACH, json={"mode": mode, **fields}, headers=auth) as response:
        yield Stream(response)


def serve(mini):
    _, home, spawn = mini
    host = spawn("--serve")
    wait_for(lambda: (home / wire.SOCKET).is_socket() or host.poll() is not None)
    assert host.poll() is None
    return host


def test_client_launch_drop_resume_and_answer(mini, tmp_path, binary):
    _, home, _ = mini
    store = client_store.ClientStore()
    kicks = tmp_path / "kicks"

    def scheduler():
        wait_for(kicks.exists)
        assert kicks.read_text().strip() == f"kickstart gui/{os.getuid()}/{launchd.job_label(home, 'chief-host')}"
        return serve(mini)

    with running(tmp_path) as client, ThreadPoolExecutor() as pool:
        phone, device = grant(client)
        reader = login(client, "laptop")
        assert client.get(CHAT, headers=phone).json() == {"type": "status", "running": False}
        assert client.get(CHAT).status_code == 401
        assert client.get(CHAT, headers=reader).status_code == 403
        assert client.post(ATTACH, json={"mode": "start"}, headers=reader).status_code == 403
        assert client.get("projects/de/chat", headers=phone).status_code == 404
        follow = {"mode": "follow", "stream": str(uuid4())}
        assert client.post(ATTACH, json=follow, headers=phone).status_code == 409
        assert not kicks.exists() and not (home / wire.SOCKET).exists()
        job = pool.submit(scheduler)
        with attach(client, phone, "start") as chat:
            host = job.result(timeout=10)
            chat.read("caught_up")
            sid = chat.read("ready")["session"]
            assert client.post(CHAT + "/renew", json=chat.control, headers=phone).json() == {"renewed": True}
            data = {**chat.control, "request_id": "first-send", "text": "wait"}
            assert client.post(CHAT + "/message", json=data, headers=reader).status_code == 403
            with unread_reply(client, CHAT + "/message", phone, data):
                assert chat.read("user")["text"] == "wait"
                after = chat.read("init")["seq"]
            assert client.post(CHAT + "/message", json=data, headers=phone).json() == DELIVERED
        wait_for(lambda: not wire.query(home, "status")["attached"])
        binary.with_name("go").touch()
        wait_for(lambda: wire.query(home, "status")["pending"] == 1)
    # The host (with a pending permission) outlives the HTTP process.
    with running(tmp_path) as client:
        status = client.get(CHAT, headers=phone).json()
        assert status["busy"] and status["session"] == sid and status["stream"] == chat.stream
        assert client.post(CHAT + "/message", json=data, headers=phone).json() == DELIVERED
        with attach(client, phone, "reconnect", stream=chat.stream, after=after) as second:
            reply = second.through("caught_up")
            assert [f["seq"] for f in reply[:-1]] == [after + 1, after + 2]
            assert [f["text"] for f in reply if f["type"] == "text"] == ["checking."]
            question, = [f for f in reply if f["type"] == "permission"]
            cursor = reply[-1]["through"]
        assert not binary.with_name("answer").exists()
        with attach(client, phone, "follow", stream=chat.stream, after=cursor) as last:
            assert last.read("permission") == {k: v for k, v in question.items() if k != "seq"}
            assert last.read("caught_up")["through"] == cursor
            answer = {**last.control, "id": question["id"], "request_id": "answer", "allow": True}
            post = lambda **edits: client.post(CHAT + "/permission", headers=phone, json={**answer, **edits})
            assert post(id=str(uuid4()), request_id="wrong").json() == {"error": "permission_gone"}
            assert not binary.with_name("answer").exists()
            with unread_reply(client, CHAT + "/permission", phone, answer):
                end = last.through("end")
            assert post().json() == DELIVERED
            assert post(allow=False).json() == {"error": "request_conflict"}
            assert post(request_id="late").json() == {"error": "permission_gone"}
            assert [f["text"] for f in end if f["type"] == "text"] == ["allow."]
            assert binary.with_name("answer").read_text() == "allow"
            stop = {**last.control, "request_id": "done"}
            assert client.post(CHAT + "/stop", json=stop, headers=phone).json() == DELIVERED
            assert last.through("ended")[-1]["session"] == sid
        assert host.wait(timeout=8) == 0
        assert client.post(CHAT + "/stop", json=stop, headers=phone).json() == DELIVERED
        assert client.get(CHAT, headers=phone).json() == {
            "type": "status", "running": False, "stream": chat.stream, "session": sid, "deliberate_stop": True}
        assert store.set_chat(device, False)
        assert client.post(CHAT + "/message", json=data, headers=phone).status_code == 403
    assert len(kicks.read_text().splitlines()) == 1


def test_lease_transfers_between_devices_and_ssh(mini, tmp_path, monkeypatch, binary):
    import sys
    import test_chief_host

    _, home, spawn = mini
    with monkeypatch.context() as patch:
        patch.setattr(test_chief_host, "HOST", [sys.executable, "-c", """
from shape_manipulator import cli, chief_devices
chief_devices.LEASE_SECONDS = 2
raise SystemExit(cli.main())
""", "chief-host"])
        host = serve(mini)
    with running(tmp_path) as client:
        phone, _ = grant(client)
        tablet, _ = grant(client, "tablet")

        def post(auth, action, **data):
            return client.post(CHAT + "/" + action, headers=auth, json=data).json()

        with attach(client, phone, "start") as first:
            first.through("ready")
            stream = first.stream
            message = {**first.control, "text": "fixture", "request_id": "msg"}
            assert post(phone, "message", **message) == DELIVERED
            prompt = first.through("permission")[-1]
            assert post(tablet, "message", **message) == {"error": "request_conflict"}
            assert post(tablet, "renew", **first.control) == {"error": "lease_lost"}
            assert post(tablet, "attach", mode="follow", stream=stream) == {"error": "occupied"}
            wait_for(lambda: client.get(CHAT, headers=tablet).json()["protected_seconds"] == 0)
            assert post(tablet, "attach", mode="reconnect", stream=stream) == {"error": "occupied"}
            # Even a fresh socket on the original device cannot renew an idle
            # lease as a side effect of automatic network recovery.
            with (attach(client, phone, "reconnect", stream=stream, after=prompt["seq"]) as restored,
                  attach(client, tablet, "follow", stream=stream) as second):
                first.read("taken_over")
                assert restored.control["lease"] != first.control["lease"]
                restored.through("taken_over")
                frames = second.through("caught_up")
                assert [f["text"] for f in frames if f["type"] == "user"] == ["fixture"]
                assert prompt in frames
                assert post(phone, "stop", **first.control, request_id="stale") == {"error": "lease_lost"}
                assert not binary.with_name("answer").exists()
                with attach(client, phone, "takeover", stream=stream, after=prompt["seq"]) as third:
                    second.read("taken_over")
                    assert third.read("permission")["id"] == prompt["id"]
                    third.read("caught_up")
                    ssh = Client(spawn("--reattach", "--stream", stream))
                    third.read("taken_over")
                    assert prompt in ssh.through("caught_up")
                    assert post(phone, "permission", **third.control, id=prompt["id"], allow=True,
                                request_id="old") == {"error": "lease_lost"}
                    assert post(phone, "attach", mode="follow", stream=stream) == {"error": "occupied"}
                    with attach(client, tablet, "takeover", stream=stream) as last:
                        ssh.read("taken_over")
                        assert prompt in last.through("caught_up")
                        assert post(tablet, "permission", **last.control, id=prompt["id"], allow=False,
                                    request_id="deny") == DELIVERED
                        assert last.read("resolved")["id"] == prompt["id"]
                        last.through("end")
                        assert binary.with_name("answer").read_text() == "deny"
                        assert post(tablet, "stop", **last.control, request_id="stop") == DELIVERED
        assert host.wait(timeout=8) == 0


@pytest.mark.parametrize("revoke", [False, True])
def test_live_access_ends_without_answering(mini, tmp_path, binary, revoke):
    _, home, spawn = mini
    host = serve(mini)
    store = client_store.ClientStore()
    with running(tmp_path) as client:
        phone, ident = grant(client)
        with attach(client, phone, "start") as chat:
            chat.through("ready")
            assert client.post(CHAT + "/message", json={**chat.control, "request_id": "send", "text": "fixture"},
                               headers=phone).json() == DELIVERED
            question = chat.through("permission")[-1]
            start = time.monotonic()
            if revoke:
                assert store.revoke(ident)
            else:
                assert store.set_chat(ident, False)
            assert not any(chat.lines) and time.monotonic() - start < 4
        assert client.get(CHAT, headers=phone).status_code == (401 if revoke else 403)
        wait_for(lambda: not wire.query(home, "status")["attached"])
        assert wire.query(home, "status")["pending"] == 1 and not binary.with_name("answer").exists()
        ssh = Client(spawn("--reattach", "--if-detached", "--stream", chat.stream))
        assert question in ssh.through("caught_up")
        ssh.send("stop")
        assert host.wait(timeout=8) == 0


CRASH = """
import os
from shape_manipulator import client_service, client_store
def die(*args):
    os._exit(27)
client_store.ClientStore.record_chat = die
client_service.serve(client_service.settings())
"""


@pytest.mark.parametrize("lose_host", [False, True])
def test_crash_between_host_acceptance_and_durable_ack(mini, tmp_path, binary, lose_host):
    _, home, _ = mini
    host = serve(mini)
    with running(tmp_path, launcher=["-c", CRASH]) as client:
        auth, _ = grant(client)
        with attach(client, auth, "start") as first:
            sid = first.through("ready")[-1]["session"]
            data = {**first.control, "request_id": "synthetic-msg-id", "text": "wait"}
            with pytest.raises(httpx.RemoteProtocolError):
                client.post(CHAT + "/message", json=data, headers=auth)
    wait_for(lambda: wire.query(home, "status")["busy"])
    if lose_host:
        host.kill()
        host.wait(timeout=5)
    with running(tmp_path) as client:
        status = client.get(CHAT, headers=auth).json()
        assert status["session"] == sid and status["running"] is not lose_host
        retry = client.post(CHAT + "/message", json=data, headers=auth)
        changed = client.post(CHAT + "/message", json={**data, "text": "another"}, headers=auth)
        assert changed.json() == {"error": "request_conflict"}
        if lose_host:
            assert retry.status_code == 409 and retry.json() == {"error": "delivery_unknown"}
            assert not (tmp_path / "kicks").exists()
            return
        assert retry.json() == DELIVERED
        binary.with_name("go").touch()
        wait_for(lambda: wire.query(home, "status")["pending"])
        with attach(client, auth, "follow", stream=first.stream) as live:
            assert client.post(CHAT + "/message", json={**data, **live.control}, headers=auth).json() == DELIVERED
            frames = live.through("caught_up")
            assert [f["text"] for f in frames if f["type"] == "user"] == ["wait"]
            assert not any(f["type"] == "error" for f in frames)
            assert client.post(CHAT + "/stop", json={**live.control, "request_id": "end"}, headers=auth).json() == DELIVERED
            live.through("ended")
    assert host.wait(timeout=8) == 0
    assert b"synthetic-msg-id" not in client_store.ClientStore().path.read_bytes()


def test_upload_is_one_message_or_nothing(mini, tmp_path, binary):
    host = serve(mini)
    with running(tmp_path) as client:
        phone, _ = grant(client)
        with attach(client, phone, "start") as chat:
            sid = chat.through("ready")[-1]["session"]
            folder = chief_reads.session_uploads(sid)
            png = io.BytesIO()
            Image.new("RGB", (16, 8), "red").save(png, format="PNG")
            image = png.getvalue()
            note = b'\n{"type":"stop"}\n\xff' + b"x" * wire.FRAME_LIMIT
            files = [{"name": "screen.png", "size": len(image)}, {"name": "note.md", "size": len(note)}]
            data = {**chat.control, "text": "", "request_id": "upload-one", "files": files}
            header, payload = wire.encode(data), image + note
            url = CHAT + "/message"

            def upload(content):
                return client.post(url, headers={**phone, "Content-Type": "application/octet-stream"}, content=content)

            with socket.create_connection(("127.0.0.1", client.base_url.port)) as conn:
                conn.sendall((f"POST /v1/{url} HTTP/1.1\r\nHost: 127.0.0.1:{client.base_url.port}\r\n"
                              f"Authorization: {phone['Authorization']}\r\nContent-Type: application/octet-stream\r\n"
                              f"Content-Length: {len(header) + len(payload)}\r\n\r\n").encode() + header + image)
            assert upload(header + payload[:-1]).status_code == 400
            assert upload(header + payload + b"x").status_code == 413
            for invalid in ([], [files[0]] * 11, [{"name": "a", "size": 11 * 1024**2}],
                            [{"name": "a", "size": 8 * 1024**2}] * 3, [{"name": "b", "size": True}]):
                assert upload(wire.encode({**data, "files": invalid})).status_code == 400
            assert client.post(url, json=data, headers=phone).status_code == 400
            assert client.post(url, json={**data, "files": None, "attachments": ["a"]}, headers=phone).status_code == 400
            assert not list(folder.iterdir()) and not binary.with_name("content").exists()

            assert upload(iter([header[:8], header[8:] + image, note])).json() == DELIVERED
            assert chat.read("user")["text"] == "📎 `screen.png`\n\n📎 `note.md`"
            chat.through("end")
            assert upload(header + payload).json() == DELIVERED
            assert upload(header + payload[:-1] + b"y").json() == {"error": "request_conflict"}
            assert upload(wire.encode({**data, "text": "new"}) + payload).json() == {"error": "request_conflict"}
            assert len(list(folder.iterdir())) == 2
            block, text = json.loads(binary.with_name("content").read_text())
            assert base64.b64decode(block["source"]["data"]) == image
            path, = folder.glob("*note.md")
            assert path.read_bytes() == note and str(path) in text["text"]
            assert path.stat().st_mode & 0o777 == 0o600
            assert client.post(CHAT + "/stop", headers=phone, json={**chat.control, "request_id": "end"}).json() == DELIVERED
            chat.read("ended")
    assert host.wait(timeout=8) == 0
    assert b"screen.png" not in client_store.ClientStore().path.read_bytes()


def test_resume_only_last_conversation_and_read_redacted_history(mini, tmp_path, detached, monkeypatch):
    cfg, home, _ = mini
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    first, ssh = detached[0]()
    sid = ssh.read("ready")["session"]
    # The pinned SDK fixture keeps no transcript. Supply one in Claude's documented workspace.
    cwd = str(home.resolve() / "chief-code")
    path = tmp_path / "config/projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd) / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"".join(wire.encode({"sessionId": sid, "cwd": cwd, "type": role, "message": {"content": content}})
        for role, content in [
            ("user", f"past {cfg.tokens['chief']} sk-ant-oat01-abcdefghijklmn"),
            ("assistant", [{"type": "tool_use", "name": "Read", "input": {"file": "/hidden"}},
                           {"type": "thinking", "text": "private"}]),
            ("user", [{"type": "tool_result", "content": "private"}]),
            ("user", "📎 `note.txt`\n\nLocal attachment paths for Read:\n/hidden/sm-" + "0"*32 + "-note.txt"),
            *[("assistant", f"{n}.") for n in range(8)],
        ]))
    ssh.send("stop")
    ssh.read("ended")
    assert first.wait(timeout=8) == 0
    with running(tmp_path) as client:
        phone, _ = grant(client)
        end = client.get(CHAT, headers=phone).json()
        assert not end["running"] and end["session"] == sid and end["deliberate_stop"]
        automatic = {"mode": "auto_resume", "session": sid, "stream": ssh.stream}
        assert client.post(ATTACH, headers=phone, json=automatic).json() == {"error": "stream_changed"}
        assert not (tmp_path / "kicks").exists()
        host = serve(mini)
        bad = {"mode": "resume", "session": str(uuid4()), "stream": end["stream"]}
        assert client.post(ATTACH, headers=phone, json=bad).json() == {"error": "stream_changed"}
        assert not wire.query(home, "status")["running"]
        with attach(client, phone, "resume", session=sid, stream=ssh.stream) as chat:
            ready = chat.through("ready")[-1]
            assert ready["session"] == sid and chat.stream != ssh.stream
            assert ready["before"] == path.stat().st_size
            cursor, frames = ready["before"], []
            while cursor:
                body = {**chat.control, "before": cursor}
                page = client.post(CHAT + "/history", headers=phone, json=body).json()
                assert page == client.post(CHAT + "/history", headers=phone, json=body).json()
                assert 0 <= page["next_before"] < page["before"] == cursor
                frames = page["frames"] + frames
                cursor = page["next_before"]
            assert frames[:3] == [{"type": "user", "text": "past [redacted] [redacted]"},
                                  {"type": "tool", "tool": "Read"}, {"type": "user", "text": "📎 `note.txt`"}]
            assert "".join(f["text"] for f in frames[3:]) == "0.1.2.3.4.5.6.7."
            assert wire.query(home, "upgrade", sm_version="test-upgrade")["reason"] == "upgrade"
            assert chat.read("ended")["reason"] == "upgrade"
        assert host.wait(timeout=8) == 0
        assert client.get(CHAT, headers=phone).json()["reason"] == "upgrade"
        next_host = serve(mini)
        automatic["stream"] = chat.stream
        assert client.get(CHAT, headers=phone).json()["deliberate_stop"] is False
        with attach(client, phone, "auto_resume", session=sid, stream=chat.stream) as live:
            assert client.post(ATTACH, headers=phone, json=automatic).json() == {"error": "occupied"}
            assert live.through("ready")[-1]["session"] == sid
            assert client.post(CHAT + "/stop", headers=phone, json={**live.control, "request_id": "stop"}).json() == DELIVERED
        assert next_host.wait(timeout=8) == 0


def test_background_reload_beats_automatic_device_resume(mini, installed, tmp_path, detached):
    _, home, _ = mini
    host, mac = detached[0]()
    sid = mac.read("ready")["session"]
    assert wire.query(home, "upgrade", sm_version="next")["reason"] == "upgrade"
    assert mac.read("ended")["stream"] == mac.stream
    assert host.wait(timeout=8) == 0
    with running(tmp_path) as client:
        phone, _ = grant(client)
        old = client.get(CHAT, headers=phone).json()
        assert old["restarting"] and old["reason"] == "upgrade"
        request = {"mode": "auto_resume", "session": sid, "stream": old["stream"]}
        chief_supervision.check(home)
        new = ready(home)
        with attach(client, phone, **request) as live:
            assert live.stream == new["stream"] and live.hello["continued_from"] == mac.stream
            assert [f["type"] for f in live.through("caught_up")] == ["ready", "caught_up"]
            assert client.get(CHAT, headers=phone).json()["protected_seconds"] == 0
            assert client.post(ATTACH, headers=phone, json=request).json() == {"error": "occupied"}
            assert client.post(CHAT + "/stop", headers=phone, json={
                **live.control, "request_id": "stop"}).json() == DELIVERED
            assert live.read("ended")["deliberate_stop"]
        assert installed[0].wait(timeout=8) == 0
        chief_supervision.check(home)
        assert len(installed) == 1
        # A failed automatic launch still needs deliberate recovery on a fresh device.
        failure = {**wire.last_end(home), "deliberate_stop": False}
        chief_supervision.failed(failure, "No confirmed Claude subscription.")
        launchd._replace_file(home / wire.LAST_END, wire.encode(failure))
        stopped = client.get(CHAT, headers=phone).json()
        assert stopped["reason"] == "failed" and stopped["text"] == failure["text"]
        assert client.post(ATTACH, headers=phone, json={
            **request, "stream": stopped["stream"]}).json() == {"error": "stream_changed"}
        assert not (tmp_path / "kicks").exists()


def test_public_frames_redact_split_values_and_ignore_private_fields(mini):
    from shape_manipulator import chief_host, client_chat

    cfg, _, _ = mini
    bridge = client_chat.Chat(client_store.ClientStore(), b"", "demo")
    bridge.cfg = cfg
    text = []
    def delta(kind, **fields):
        frame = bridge.public({"type": kind, "input": "secret", **fields})
        assert set(frame) == {"type", "text"}
        text.append(frame["text"])

    chat = chief_host.Conversation(cfg.tokens.values(), delta)
    for c in ("reply " + cfg.tokens["chief"] + " sk-ant-oat01-synthetic-abcdef sm-device.never-send "
              "Bearer private-credential /Users/private/file ~/secret file:///tmp/path "
              "src/shape_manipulator/cli.py https://example.org/docs"):
        chat.text(c)
    chat.text("", flush=True)
    assert "".join(text) == ("reply [redacted] [redacted] [redacted] Bearer [redacted] "
                             "[local path] [local path] [local path] src/shape_manipulator/cli.py https://example.org/docs")
    assert bridge.public({"type": "permission", "text": "cat /private/data", "input": "secret",
                          "reason": "Read /tmp/key", "result": "hidden"}) == {
        "type": "permission", "text": "cat [local path]", "reason": "Read [local path]"}
    mac = client_chat.Chat(client_store.ClientStore(), b"", "demo", mac=True)
    mac.cfg = cfg
    prompt = mac.public({"type": "permission", "text": "cat /private/data " + cfg.tokens["chief"],
                         "reason": "Read /tmp/key Bearer hidden", "input": "secret", "result": "hidden"})
    assert prompt == {"type": "permission", "text": "cat /private/data [redacted]",
                      "reason": "Read /tmp/key Bearer [redacted]"}


def test_mac_receipts_block_late_requests_without_text_or_file_bytes(mini, tmp_path, binary):
    host = serve(mini)
    store = client_store.ClientStore()
    with running(tmp_path) as client:
        auth, device = grant(client, "Mac")
        assert client.get("projects", headers=auth).json()["mac_chat"]
        assert client.get(CHAT, headers={**auth, "X-Sm-Mini": "wrong"}).json() == {"error": "different_mini"}
        mac = {**auth, "X-Sm-Mini": store.mini_id}
        replay = {**mac, "X-Sm-Replay": "1"}
        assert client.post(ATTACH, headers=replay, json={"mode": "start"}).status_code == 400
        with attach(client, mac, "start") as chat:
            sid = chat.through("ready")[-1]["session"]
            text = "private input"
            content = b"private contents"
            files = [{"name": "data", "size": len(content)}]
            missing = {"error": "request_not_received"}
            for action, fields in [
                ("message", {"text": text}), ("message", {"text": text, "files": files}),
                ("permission", {"id": str(uuid4()), "allow": True}), ("interrupt", {}), ("stop", {}),
            ]:
                url = CHAT + "/" + action
                request = {**chat.control, "request_id": str(uuid4()), **fields}
                receipt = {k: v for k, v in request.items() if k not in ("lease", "text")}
                if action == "message":
                    receipt["text_sha256"] = hashlib.sha256(text.encode()).hexdigest()
                if "files" in fields:
                    receipt["sha256"] = hashlib.sha256(content).hexdigest()
                assert client.post(url, headers=mac, json=receipt).status_code == 400
                assert client.post(url, headers={**mac, "X-Sm-Replay": "0"}, json=request).status_code == 400
                assert client.post(url, headers=replay, json=receipt).json() == missing
                if "files" in fields:
                    upload = {**mac, "Content-Type": "application/octet-stream"}
                    assert client.post(url, headers=upload, content=wire.encode(request) + content).json() == missing
                    mismatch = {**receipt, "sha256": "0" * 64}
                    assert client.post(url, headers=replay, json=mismatch).json() == {"error": "request_conflict"}
                else:
                    assert client.post(url, headers=mac, json=request).json() == missing
                if action == "message":
                    # Even an upload which arrives after the deadline gets
                    # a durable refusal. Replaying cannot extend its window.
                    request["request_id"] = receipt["request_id"] = str(uuid4())
                    late = {**mac, "X-Sm-Deliver-By": "1"}
                    if "files" in fields:
                        late["Content-Type"] = "application/octet-stream"
                        response = client.post(url, headers=late, content=wire.encode(request) + content)
                    else:
                        response = client.post(url, headers=late, json=request)
                        assert client.post(url, headers=mac, json=request).json() == {"error": "delivery_expired"}
                    assert response.status_code == 409 and response.json() == {"error": "delivery_expired"}
                    assert client.post(url, headers=replay, json=receipt).json() == response.json()
            assert not list(chief_reads.session_uploads(sid).iterdir())
            assert not binary.with_name("answer").exists()
            url = CHAT + "/stop"
            stop = {**chat.control, "request_id": "stop"}
            assert client.post(url, headers=mac, json=stop).json() == DELIVERED
            assert chat.read("ended")["session"] == sid
        assert host.wait(timeout=8) == 0
        assert client.post(url, headers=replay, json=stop).json() == DELIVERED
        assert store.set_chat(device, False)
        assert client.post(url, headers=replay, json=stop).status_code == 403


def test_stalled_attachment_does_not_block_host_or_http(mini, monkeypatch):
    """Block the actual ASGI write while the host receives input and the service serves other requests."""
    from sse_starlette.sse import SendTimeoutError
    from test_client_service import project

    _, home, _ = mini
    host = serve(mini)
    project("other")
    store = client_store.ClientStore()
    device = store.exchange(store.pair("Laptop"))
    store.set_chat(device["device_id"], True)
    auth = "Bearer " + device["token"]
    monkeypatch.setattr(client_service, "SEND_TIMEOUT", 2)
    app = client_service.application(client_service.Settings())

    async def exercise():
        blocked = asyncio.Event()
        updated = asyncio.Event()
        control = {}
        body = wire.encode({"mode": "start"})

        async def receive():
            nonlocal body
            if body:
                part, body = body, None
                return {"type": "http.request", "body": part, "more_body": False}
            await asyncio.Future()

        async def send(message):
            if message["type"] == "http.response.body" and message["body"]:
                frame = json.loads(message["body"].decode().split("data: ", 1)[-1])
                if frame["type"] == "attached":
                    control.update(stream=frame["stream"], lease=frame["lease"])
                if frame["type"] == "ready":
                    blocked.set()
                    await asyncio.Future()

        async def updates(message):
            if message["type"] == "http.response.body" and b"event: ready" in message["body"]:
                updated.set()

        scope = {"type": "http", "method": "POST", "path": "/v1/" + ATTACH, "query_string": b"",
                 "headers": [(b"host", b"127.0.0.1:8736"), (b"content-type", b"application/json"),
                             (b"authorization", auth.encode())]}
        async with app.lifespan_context(app):
            task = asyncio.create_task(app(scope, receive, send))
            await asyncio.wait_for(blocked.wait(), timeout=6)
            events = asyncio.create_task(app({**scope, "method": "GET", "path": "/v1/updates"}, receive, updates))
            await asyncio.wait_for(updated.wait(), timeout=1)
            events.cancel()
            await asyncio.gather(events, return_exceptions=True)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8736/v1/",
                                         headers={"Authorization": auth}) as client:
                message = {**control, "text": "fixture", "request_id": "stalled"}
                assert (await client.post(CHAT + "/message", json=message)).json() == DELIVERED
                assert (await client.get("projects/other/heartbeat")).status_code == 200
                assert (await client.get("projects/other/chat")).json()["running"] is False
                await asyncio.to_thread(wait_for, lambda: wire.query(home, "status")["pending"] == 1)
                assert not task.done()
                with pytest.raises(SendTimeoutError):
                    await asyncio.wait_for(task, timeout=4)
                await asyncio.to_thread(wait_for, lambda: not wire.query(home, "status")["attached"])
                assert (await client.get(CHAT)).json()["pending"] == 1

    asyncio.run(exercise())
    assert host.poll() is None


def test_dropped_mid_reply_replays_only_missing_deltas_beyond_memory(mini, tmp_path):
    _, home, _ = mini
    host = serve(mini)
    with running(tmp_path) as client:
        phone, _ = grant(client)
        with attach(client, phone, "start") as chat:
            chat.through("ready")
            data = {**chat.control, "request_id": "overflow", "text": "overflow"}
            assert client.post(CHAT + "/message", json=data, headers=phone).json() == DELIVERED
            start = chat.through("text")[-1]
        wait_for(lambda: wire.query(home, "status")["pending"] == 1)
        with attach(client, phone, "reconnect", stream=chat.stream, after=start["seq"]) as resumed:
            frames = resumed.through("caught_up")
            assert [f["seq"] for f in frames[:-1]] == list(range(start["seq"] + 1, frames[-1]["through"] + 1))
            assert start["text"] + "".join(f["text"] for f in frames if f["type"] == "text") == "word " * 2050 + "checking."
            assert sum(f["type"] == "permission" for f in frames) == 1
            stop = {**resumed.control, "request_id": "stop"}
            assert client.post(CHAT + "/stop", json=stop, headers=phone).json() == DELIVERED
            resumed.through("ended")
    assert host.wait(timeout=8) == 0


def test_validate_before_admission_and_recheck_grant_at_end_of_upload(mini, tmp_path):
    host = serve(mini)
    store = client_store.ClientStore()
    with running(tmp_path) as client:
        auth, ident = grant(client)
        with attach(client, auth, "start") as chat:
            sid = chat.through("ready")[-1]["session"]
            request = {**chat.control, "text": "fixture", "request_id": "one"}
            path = CHAT + "/message"
            for invalid in ({"type": "stop"}, {"text": "  "}, {"request_id": "../abc"}, {"lease": False},
                            {"path": "/tmp/test"}, {"attachments": ["sm-" + "0"*32 + "-note.md"]}):
                result = client.post(path, json={**request, **invalid}, headers=auth)
                assert result.status_code == 400
            assert client.post(path + "?stream=x", json=request, headers=auth).status_code == 400
            assert client.post(ATTACH, json={"mode": "resume", "session": sid}, headers=auth).status_code == 400
            assert client.post(ATTACH, headers=auth, json={
                "mode": "follow", "stream": chat.stream, "after": 100}).json() == {"error": "invalid_cursor"}

            def upload():
                yield wire.encode({**request, "files": [{"name": "one.md", "size": 3}]})
                assert store.set_chat(ident, False)
                yield b"abc"

            assert client.post(path, content=upload(), headers={
                **auth, "Content-Type": "application/octet-stream"}).status_code == 403
            assert not list(chief_reads.session_uploads(sid).iterdir())
            with store._connect() as db:
                assert db.execute("SELECT count(*) FROM requests").fetchone()[0] == 0
        assert store.set_chat(ident, True)
        with attach(client, auth, "takeover", stream=chat.stream) as fresh:
            fresh.through("caught_up")
            data = {**request, **fresh.control}
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: client.post(path, json=data, headers=auth).json(), range(2)))
            assert results == [DELIVERED, DELIVERED]
            frames = fresh.through("permission")
            assert [f["type"] for f in frames].count("user") == 1
            assert all(f["type"] != "error" for f in frames)
            with store._connect() as db:
                db.execute("UPDATE requests SET created='2000-01-01'")
            assert client.post(path, json=data, headers=auth).status_code == 410
            stop = {**fresh.control, "request_id": "stop"}
            assert client.post(CHAT + "/stop", json=stop, headers=auth).json() == DELIVERED
            fresh.through("ended")
    assert host.wait(timeout=8) == 0
