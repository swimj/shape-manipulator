"""Confirmed device actions, including lost connections and interrupted file replacements."""

import json
import os
import re
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event

import httpx
import pytest
from starlette.testclient import TestClient

from shape_manipulator import (
    agents, client_service, client_store, client_timing, config, launchd, server_restart, settings_batch,
)
from shape_manipulator.core import receive_handin, unseen_app_actions
from shape_manipulator.store import Store

from test_client_service import event, login, mini, running
from test_dispatch_harvest import git, world
from test_restack import commit_file, handoffs, open_handoff


DECIDE = "projects/alpha/packets/pkt_open/decision"
SETTINGS = "projects/alpha/settings"


def timing(reply):
    header = reply.headers["server-timing"]
    assert re.fullmatch(r"mini;dur=\d+, sm;dur=\d+, git;dur=\d+, processing;dur=\d+(, age;dur=\d+)?", header)
    parts = {key: int(ms) for key, ms in (part.split(";dur=") for part in header.split(", "))}
    assert parts["sm"] + parts["git"] + parts["processing"] == parts["mini"]
    return parts


def write_access(client, name="Writer"):
    auth = login(client, name)
    store = client_store.ClientStore()
    device = next(d["id"] for d in store.devices() if d["name"] == name)
    assert store.set_write(device, True)
    return auth, device


def decision(seq, action="go", **fields):
    return {"request_id": action, "confirmed": True, "action": action, "seen_through": seq, **fields}


def batch(client, **fields):
    revision = client.get(SETTINGS).json()["revision"]
    return {"request_id": "save", "confirmed": True, "revision": revision,
            "edits": {"policy.handoff_lanes": {"value": "3"}}, **fields}


@pytest.fixture
def app(mini, monkeypatch):
    monkeypatch.setattr(launchd, "kick_dispatcher", lambda home: None)
    monkeypatch.setattr(agents, "wake_shaper", lambda *a: None)
    with TestClient(client_service.application(client_service.Settings()), base_url="http://127.0.0.1:8736/v1/") as client:
        auth, client.device = write_access(client)
        client.headers.update(auth)
        yield client


@contextmanager
def unread_reply(client, path, auth, data):
    body = json.dumps(data).encode()
    with socket.create_connection(("127.0.0.1", client.base_url.port)) as conn:
        conn.sendall((f"POST /v1/{path} HTTP/1.1\r\nHost: 127.0.0.1:{client.base_url.port}\r\n"
                      f"Authorization: {auth['Authorization']}\r\nContent-Type: application/json\r\n"
                      f"Content-Length: {len(body)}\r\n\r\n").encode() + body)
        yield


def test_packet_actions_and_lost_reply_over_loopback(mini, tmp_path, monkeypatch):
    alpha, beta = mini
    kicks = tmp_path / "kicks"
    fake = tmp_path / "launchctl"
    release = tmp_path / "release"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{kicks}"\nwhile [ ! -f "{release}" ]; do sleep .05; done\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:" + os.environ["PATH"])
    with closing(Store(alpha.db_path)) as db, running(tmp_path) as client:
        reader = login(client, "Reader")
        auth, device = write_access(client)
        initial = client.get("projects/alpha/snapshot", headers=auth).json()["through_seq"]
        go = decision(initial)
        assert client.post(DECIDE, json=go, headers=reader).status_code == 403
        with client.stream("GET", "updates", headers=reader) as stream:
            lines = stream.iter_lines()
            baseline = event(lines)[2]["projects"][0]
            with unread_reply(client, DECIDE, auth, go):
                assert event(lines)[2] == [{**baseline, "through_seq": initial + 1}]
            release.touch()  # Let the wake finish only after disconnecting.
        first = client.post(DECIDE, json=go, headers=auth)
        assert first.json() == {"state": "approved", "applied": True, "seq": initial + 1}
        assert len(kicks.read_text().splitlines()) == 1 and "dispatcher" in kicks.read_text()
        assert first.headers["cache-control"] == "no-store"
        assert db.query_one("SELECT device FROM client_receipts")[0] == device
        for urgent in (True, False):
            payload = decision(db.max_seq(), "urgent" if urgent else "not-urgent")
            with ThreadPoolExecutor(2) as pool:
                responses = list(pool.map(lambda _: client.post(DECIDE, json=payload, headers=auth), range(2)))
            assert responses[0].status_code == 200 and responses[0].content == responses[1].content
            assert db.events()[-1].payload == {"action": "run-next" if urgent else "not-urgent"}
            assert not db.query_one("SELECT urgent FROM packets WHERE id='pkt_open'")[0]
        assert len(kicks.read_text().splitlines()) == 3
        db.append("run_failed", actor="dispatcher", subject="pkt_open")
        dismissed = decision(db.max_seq(), "dismiss", note="Deliberately closed")
        assert client.post(DECIDE, json=dismissed, headers=auth).json()["state"] == "dismissed"
        assert [a["action"] for a in unseen_app_actions(db)] == ["go", "run-next", "not-urgent", "dismiss"]
        assert db.verify() == []
        high = db.rebuild_index()
        assert high == db.max_seq()

    with running(tmp_path) as client, closing(Store(alpha.db_path)) as db, closing(Store(beta.db_path)) as other:
        assert client.post(DECIDE, json=dict(reversed(go.items())), headers=auth).content == first.content
        assert db.max_seq() == high and len(kicks.read_text().splitlines()) == 3
        path = DECIDE.replace("alpha", "beta")
        second, _ = write_access(client, "Other")
        for url, data, headers in ((DECIDE, {**go, "action": "defer"}, auth), (path, go, auth), (DECIDE, go, second)):
            reply = client.post(url, json=data, headers=headers)
            assert reply.status_code == 409 and reply.json() == {"error": "request_conflict"}
        for action, state in (("defer", "deferred"), ("undefer", "proposed"), ("no-go", "rejected")):
            note = {} if action == "undefer" else {"note": "Not ready"}
            data = decision(other.max_seq(), action, **note)
            assert client.post(path, json=data, headers=auth).json()["state"] == state
            assert other.events()[-1].actor == "human:app" and other.events()[-1].payload == {"note": note.get("note")}
        assert other.verify() == []
        registry = client_store.ClientStore()
        with registry._connect() as conn:
            conn.execute("UPDATE requests SET created='2000-01-01' WHERE operation='packet.go'")
        expired = client.post(DECIDE, json=go, headers=auth)
        assert expired.status_code == 410 and expired.json() == {"error": "request_expired"}
        assert registry.set_write(device, False)
        assert client.get("projects", headers=auth).status_code == 200
        assert client.post(DECIDE, json=go, headers=auth).status_code == 403
        assert registry.revoke(device)
        assert client.post(DECIDE, json=go, headers=auth).status_code == 401
        assert db.max_seq() == high


@pytest.mark.parametrize("stopped", [False, True])
def test_rebase_replays_the_request_after_real_git_push(handoffs, tmp_path, monkeypatch, stopped):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    commit_file(gh.repo, "base", "update")
    git("push", "origin", "main", cwd=gh.repo)
    if stopped:
        core.store.append("pr_restack_pending", actor="dispatcher", subject=pid, payload={
            "attention": True, "note": "Could not resume", "job": {"stage": "manual", "lease": "stale"}})
    monkeypatch.setenv("SM_ROOT", str(home.parent))
    monkeypatch.setenv("PATH", f"{tmp_path}:" + os.environ["PATH"])
    fake = tmp_path / "gh"
    fake.write_text(f"""#!{sys.executable}
import json, subprocess, sys
if sys.argv[1:3] == ["repo", "view"]:
    print("https://gh/o/demo")
elif sys.argv[1:3] == ["pr", "view"]:
    pr = json.loads({json.dumps(gh.prs[0])!r})
    pr["headRefOid"] = subprocess.check_output(
        ["git", "ls-remote", "--refs", "origin", "refs/heads/" + pr["headRefName"]], text=True).split()[0]
    print(json.dumps(pr))
elif sys.argv[1:3] == ["pr", "comment"]:
    with open({str(tmp_path / "comments")!r}, "a") as log:
        print("comment", file=log)
else:
    sys.exit(1)
""")
    fake.chmod(0o755)
    with running(tmp_path) as client:
        auth, _ = write_access(client)
        path = f"projects/instance/packets/{pid}/decision"
        seq = core.store.max_seq()
        assert client.post(path, json=decision(seq-1, "rebase"), headers=auth).json() == {"error": "stale_packet"}
        data = decision(seq, "rebase", request_id="confirmed")
        for attempt in range(2):
            reply = client.post(path, json=data, headers=auth)
            assert (timing(reply)["git"] > 0) == (attempt == 0)
            assert reply.json() == {
                "state": "requested", "applied": True, "seq": seq + 1}
        assert git("rev-parse", "HEAD^", cwd=core._packet(pid)["worktree"]).strip() == gh.head("main")
        assert (tmp_path / "comments").read_text().splitlines() == ["comment"]
        request, = core.store.events(kinds=["pr_rebase_requested"])
        assert request.actor == "human:app" and core.store.verify() == []


def test_review_over_loopback(mini, tmp_path):
    cfg, _ = mini
    with config.edit_config(cfg.instance_dir / "config.toml") as doc:
        doc.setdefault("policy", {})["shape_on_request"] = False
    with closing(Store(cfg.db_path)) as db, running(tmp_path) as client:
        client.headers.update(write_access(client)[0])
        original = db.query_one("SELECT id FROM handins")[0]
        second = receive_handin(db, "New", "test", b"body", [], [])
        third = receive_handin(db, "Third", "test", b"body", [], [])
        seq = db.max_seq()
        for ident, action, fields in ((original, "accept", {}), (second, "accept", {"summary": "Clarified"}),
                                       (third, "dismiss", {"reason": "Duplicate"})):
            path = f"projects/alpha/handins/{ident}/review"
            data = {"request_id": ident, "confirmed": True, "action": action, **fields}
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda _: client.post(path, json=data), range(2)))
            assert all(r.status_code == 200 for r in results) and results[0].json() == results[1].json()
            result = results[0].json()
            assert result["applied"] and result["seq"] == seq + 1
            seq += 1
            assert db.events()[-1].actor == "human:app"
            if action == "accept":
                assert result["item_id"] == db.events()[-1].subject and result["state"] == "accepted"
                assert db.events()[-1].payload["text"] == fields.get("summary", "alpha hand-in")
            else:
                assert result["state"] == "dismissed" and db.events()[-1].payload["reason"] == "Duplicate"
            conflict = client.post(path, json={**data, "request_id": ident + "-again"})
            assert conflict.status_code == 409 and conflict.json()["error"] == "handin_reviewed"
        assert db.events(after=seq-3)[0].payload["labels"] == ["tag"]
        assert db.verify() == [] and db.max_seq() == seq


def test_settings_confirm_before_notification(mini, tmp_path):
    launcher = """
import sys, time
from pathlib import Path
from shape_manipulator import client_service, settings_batch

def notify(*args, **kwargs):
    for _ in range(150):
        if Path(sys.argv[1]).exists():
            return True
        time.sleep(.05)
    return False

settings_batch.notify_change = notify
client_service.serve(client_service.settings())
"""
    release = tmp_path / "release"
    with running(tmp_path, launcher=["-c", launcher, str(release)]) as client:
        client.headers.update(write_access(client)[0])
        data = batch(client)
        try:
            reply = client.post(SETTINGS, json=data, headers={"X-Sm-Confirm-Save": "1"})
            assert reply.json() == {"changed": True, "saved": True, "restart": "not_requested",
                                    "notification": "pending"}
            assert config.load(mini[0].instance_dir / "config.toml").handoff_lanes == 3
            assert client.post(SETTINGS, json=data, headers={"X-Sm-Replay": "1"}).json()["notification"] == "unknown"
        finally:
            release.touch()
        for _ in range(50):
            if client.post(SETTINGS, json=data, headers={"X-Sm-Replay": "1"}).json()["notification"] == "succeeded":
                break
            time.sleep(.05)
        else:
            pytest.fail("Notification receipt did not settle")


def test_settings_loopback_stream_stale_and_no_duplicate_restart(mini, tmp_path, monkeypatch):
    cfg, _ = mini
    path = cfg.instance_dir / "config.toml"
    monkeypatch.setenv("HOME", str(tmp_path))
    jobs = tmp_path / "Library/LaunchAgents"
    jobs.mkdir(parents=True)
    (jobs / (launchd.job_label(cfg.instance_dir, "serve") + ".plist")).touch()
    fake = tmp_path / "launchctl"
    kicks = tmp_path / "kicks"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{kicks}"\necho private-launchctl-error >&2\nexit 1\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:" + os.environ["PATH"])
    with running(tmp_path) as client:
        reader = login(client, "Reader")
        auth, device = write_access(client)
        client.headers.update(auth)
        data = batch(client, restart=True)
        with client.stream("GET", "updates", headers=reader) as stream:
            lines = stream.iter_lines()
            baseline = event(lines)[2]["projects"][0]
            with ThreadPoolExecutor(2) as pool:
                replies = list(pool.map(lambda _: client.post(SETTINGS, json=data), range(2)))
            result = {"changed": True, "saved": True, "restart": "failed", "notification": "succeeded"}
            assert all(r.status_code == 200 and r.json() == result for r in replies)
            assert replies[0].content == replies[1].content
            assert event(lines)[2] == [baseline]  # Settings-only update at the same project sequence.
        assert config.load(path).handoff_lanes == 3
        stale = client.post(SETTINGS, json={**data, "request_id": "stale"})
        assert stale.status_code == 409 and stale.json() == {"error": "stale_revision"}
        assert client.post(SETTINGS, json={**data, "restart": False}).json() == {"error": "request_conflict"}
        other, _ = write_access(client, "Another writer")
        assert client.post(SETTINGS, json=data, headers=other).json() == {"error": "request_conflict"}
        reuse = decision(baseline["through_seq"], request_id=data["request_id"])
        assert client.post(DECIDE, json=reuse).json() == {"error": "request_conflict"}
        with client_store.ClientStore()._connect() as db:
            row = db.execute("SELECT * FROM requests WHERE operation='settings' ORDER BY created").fetchone()
            assert row["device"] == device and json.loads(row["settings"])["body"] == result
        with config.edit_config(path) as doc:
            doc["policy"]["handoff_lanes"] = 4
    with running(tmp_path) as client:
        assert client.post(SETTINGS, json=data, headers=auth).json() == result
        assert config.load(path).handoff_lanes == 4
        assert len(kicks.read_text().splitlines()) == 1 and "-k" in kicks.read_text()
    assert "private-launchctl-error" not in (tmp_path / "logs").read_text()


def test_settings_use_public_rules_and_restart_outside_the_lock(mini, app, monkeypatch):
    cfg, _ = mini
    home = cfg.instance_dir
    path = home / "config.toml"
    before = path.read_bytes()
    called = []

    def restart(homes, *, quiet):
        with config.lock_config_directory(home, wait=False):
            called.append((homes, config.load(path).merge_policy, quiet))
        return 0

    monkeypatch.setattr(launchd, "job_installed", lambda *_: True)
    monkeypatch.setattr(server_restart, "restart_servers", restart)
    data = batch(app, restart=True)
    for i, edits in enumerate([{}, {"roles.chief": {"value": cfg.tokens["chief"]}},
                               {"server.port": {"value": "1234"}}, {"policy.handoff_lanes": {"value": 1}},
                               {"policy.handoff_lanes": {"clear": 1}},
                               {**data["edits"], "project.merge_policy": {"value": "auto"}}]):
        reply = app.post(SETTINGS, json={**data, "edits": edits, "request_id": str(i)})
        assert reply.status_code == 400 and reply.json() == {"error": "invalid_request"}
        assert path.read_bytes() == before and not called

    data["edits"] = {"policy.handoff_lanes": {"value": "1"}, "project.merge_policy": {"value": "auto"}}
    assert app.post(SETTINGS, json=data).json()["restart"] == "succeeded"
    assert app.post(SETTINGS, json=data).json()["restart"] == "succeeded"
    noop = batch(app, request_id="apply", restart=True, edits=data["edits"])
    for _ in range(2):
        assert app.post(SETTINGS, json=noop).json() == {"saved": True, "changed": False, "restart": "succeeded"}
    assert called == [([home.resolve()], "auto", True)] * 2


# Kill a real server with no unwinding, before/after rename and during a restart.
CRASH = """
import os, sys
from pathlib import Path
from shape_manipulator import client_service, launchd, server_restart

stage = sys.argv[1]
rename = os.replace
def replace(source, dest):
    if Path(dest).name == "config.toml" and stage == "before":
        os._exit(20)
    rename(source, dest)
    if Path(dest).name == "config.toml" and stage == "after":
        os._exit(21)

def restart(homes, **options):
    (homes[0] / "restarted").touch()
    os._exit(22)

os.replace = replace
launchd.job_installed = lambda *_: True
server_restart.restart_servers = restart
client_service.serve(client_service.settings())
"""


@pytest.mark.parametrize("stage", ["before", "after", "later-edit", "restart"])
def test_interrupted_settings_save_is_discoverable_without_redelivery(mini, tmp_path, stage):
    cfg, _ = mini
    path = cfg.instance_dir / "config.toml"
    original = path.read_bytes()
    with running(tmp_path, launcher=["-c", CRASH, "after" if stage == "later-edit" else stage]) as client:
        auth, _ = write_access(client)
        client.headers.update(auth)
        data = batch(client, restart=True)
        with pytest.raises(httpx.RemoteProtocolError):
            client.post(SETTINGS, json=data)
    assert (cfg.instance_dir / "restarted").exists() == (stage == "restart")
    assert (path.read_bytes() == original) == (stage == "before")
    if stage in ("later-edit", "restart"):
        with config.edit_config(path) as doc:
            doc["policy"]["handoff_lanes"] = 4
    saved = path.stat()
    with running(tmp_path) as client:
        for headers in ({**auth, "X-Sm-Replay": "1"}, auth):
            response = client.post(SETTINGS, json=data, headers=headers)
            result = response.json()
            if stage in ("before", "later-edit"):
                assert response.status_code == 409
                assert result["error"] == ("save_interrupted" if stage == "before" else "save_unknown")
                assert result["saved"] is (False if stage == "before" else None)
            else:
                assert response.status_code == 200 and result["saved"] and result["changed"]
            assert result["restart"] == ("unknown" if stage == "restart" else "not_started")
            assert path.stat().st_ino == saved.st_ino
            assert path.stat().st_mtime_ns == saved.st_mtime_ns


def test_admission_rechecks_access_after_slow_validation_and_isolates_projects(mini, app, monkeypatch):
    alpha, beta = mini
    entered, release = Event(), Event()
    real = settings_batch.stage_batch
    data = batch(app)
    path = alpha.instance_dir / "config.toml"
    original = path.read_bytes()

    def slow(*args, **kwargs):
        real(*args, **kwargs)
        entered.set()
        assert release.wait(10)

    monkeypatch.setattr(settings_batch, "stage_batch", slow)
    with ThreadPoolExecutor(4) as pool:
        save = pool.submit(app.post, SETTINGS, json=data)
        assert entered.wait(3)
        try:
            # No registry, event-loop or other-project lock during validation.
            read = pool.submit(app.get, "projects/beta/snapshot")
            seq = read.result(timeout=3).json()["through_seq"]
            other = pool.submit(app.post, DECIDE.replace("alpha", "beta"), json=decision(seq))
            assert other.result(timeout=3).json()["state"] == "approved"
            assert app.get(SETTINGS).json()["revision"] == data["revision"]
            assert client_store.ClientStore().set_write(app.device, False)
        finally:
            release.set()
        assert save.result(timeout=3).status_code == 403
    assert path.read_bytes() == original


def test_timing_separates_project_queue_from_work_in_another_request(mini, app, monkeypatch):
    entered, waiting, release = Event(), Event(), Event()
    change = client_service.client_writes.change
    queue = client_timing.queue

    def slow(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return change(*args, **kwargs)

    @asynccontextmanager
    async def observe(lock):
        if lock.locked():
            waiting.set()
        async with queue(lock):
            yield

    monkeypatch.setattr(client_service.client_writes, "change", slow)
    monkeypatch.setattr(client_timing, "queue", observe)
    with ThreadPoolExecutor(2) as pool:
        save = pool.submit(app.post, SETTINGS, json=batch(app))
        try:
            assert entered.wait(3)
            seq = app.get("projects/alpha/snapshot").json()["through_seq"]
            go = pool.submit(app.post, DECIDE, json=decision(seq))
            assert waiting.wait(3)
            time.sleep(.15)
        finally:
            release.set()
        first, second = save.result(), go.result()
    assert first.status_code == second.status_code == 200
    assert timing(first)["processing"] >= 100
    assert timing(second)["sm"] >= 100 and timing(second)["git"] == 0


def test_native_timing_is_optional_and_uses_mini_clock(mini, app, monkeypatch):
    alpha, _ = mini
    with closing(Store(alpha.db_path)) as db:
        ts = (datetime.now(UTC) - timedelta(minutes=7)).isoformat()
        db.append("sync_due", actor="clock", subject="", ts=ts)
        db.append("sync_due", actor="human:app", subject="")
    snapshot = app.get("projects/alpha/snapshot")
    assert 420_000 <= timing(snapshot)["age"] < 425_000
    assert "age" not in timing(app.get(SETTINGS))

    def broken(self):
        raise ValueError("diagnostics unavailable")

    monkeypatch.setattr(client_timing.Timing, "header", broken)
    result = app.post(DECIDE, json=decision(snapshot.json()["through_seq"]))
    assert result.json()["state"] == "approved" and "server-timing" not in result.headers


def test_project_writer_wait_rechecks_revocation(mini, app, monkeypatch):
    alpha, _ = mini
    opened = Event()
    init = Store.__init__

    def opening(self, *args, **kwargs):
        init(self, *args, **kwargs)
        if kwargs.get("initialize") is False:
            opened.set()

    monkeypatch.setattr(Store, "__init__", opening)
    with closing(Store(alpha.db_path)) as db, ThreadPoolExecutor(2) as pool:
        with db.transaction():
            seq = db.max_seq()
            pending = pool.submit(app.post, DECIDE, json=decision(seq))
            assert opened.wait(2)
            time.sleep(.15)
            assert client_store.ClientStore().revoke(app.device)
        reply = pending.result(timeout=3)
        assert reply.status_code == 401
        parts = timing(reply)
        assert parts["sm"] >= 100 and parts["git"] == 0
        assert db.max_seq() == seq


def test_stale_writes_replay_and_a_failed_receipt_rolls_back_the_action(mini, app):
    cfg, _ = mini
    with closing(Store(cfg.db_path)) as db:
        before = db.max_seq()
        db.append("packet_revised", actor="shaper", subject="pkt_open", payload={"body_md": "Changed"})
        for seq in (before, db.max_seq() + 1):
            stale = app.post(DECIDE, json=decision(seq, request_id=str(seq)))
            assert stale.status_code == 409 and stale.json() == {"error": "stale_packet"}
        data = decision(db.max_seq())
        db.conn.execute("""CREATE TRIGGER fail BEFORE INSERT ON client_receipts
                           BEGIN SELECT RAISE(ABORT, 'secret diagnostic'); END""")
        result = app.post(DECIDE, json=data)
        assert result.status_code == 503 and result.json() == {"error": "project_unavailable"}
        db.conn.execute("DROP TRIGGER fail")
        assert app.post(DECIDE, json=data).json() == {"error": "receipt_missing"}
        assert db.max_seq() == before + 1 and not db.events(kinds=["packet_go"])
        db.append("sync_due", actor="clock", subject="")  # Unrelated changes are fine.
        assert app.post(DECIDE, json=decision(before + 1, request_id="fresh")).json()["state"] == "approved"
        assert app.post(DECIDE, json=decision(before, request_id=str(before))).json() == {"error": "stale_packet"}
        assert db.verify() == []


def test_offline_mac_run_next_reorders_without_an_extra_lane(mini, app):
    from shape_manipulator.dispatch import next_packet

    cfg, _ = mini
    app.headers["X-Sm-History"] = "1"
    with closing(Store(cfg.db_path)) as db:
        db.append("packet_proposed", actor="shaper", subject="running")
        db.append("run_started", actor="dispatcher", subject="running")
        db.append("packet_proposed", actor="shaper", subject="first")
        for pid in ("first", "pkt_open"):
            db.append("packet_go", actor="chief", subject=pid)
        snap = app.get("projects/alpha/snapshot").json()
        saved = decision(snap["through_seq"], "urgent", device_id=app.device, history_id=snap["history_id"],
                         mini_id=app.get("projects").json()["mini_id"], deliver_by=int(time.time() * 1000) + 300_000)
        db.rebuild_index()
        response = app.post(DECIDE, json=saved)
        assert response.status_code == 200
        assert response.json() == app.post(DECIDE, json=saved).json()
        assert next_packet(db) is None
        db.append("run_blocked", actor="dispatcher", subject="running")
        packet = next_packet(db)
        assert packet["id"] == "pkt_open" and not packet["urgent"]
        assert len(db.events(kinds=["packet_reprioritized"])) == 1 and db.verify() == []


def test_mac_delivery_bound_to_device_deadline_and_history(mini, app):
    cfg, _ = mini
    app.headers["X-Sm-History"] = "1"
    baseline = app.get("projects").json()
    snapshot = app.get("projects/alpha/snapshot").json()
    assert baseline["mac_delivery"] and snapshot["history_id"] == baseline["projects"][0]["history_id"]
    with closing(Store(cfg.db_path)) as db:
        handin = db.query_one("SELECT id FROM handins")[0]
        assert app.get(f"projects/alpha/handins/{handin}").json()["history_id"] == snapshot["history_id"]
        original = decision(snapshot["through_seq"], mini_id=baseline["mini_id"], device_id=app.device,
                            history_id=snapshot["history_id"], deliver_by=int(time.time() * 1000) + 300_000)
        for fields in ({"deliver_by": True}, {"history_id": None}, {"history_id": "bad"}):
            assert app.post(DECIDE, json={**original, **fields}).status_code == 400
        assert app.post(DECIDE, json={**original, "device_id": "other"}).status_code == 401
        expired = {**original, "deliver_by": 1, "request_id": "expired"}
        assert app.post(DECIDE, json=expired).json() == {"error": "delivery_expired"}
        assert app.post(DECIDE, json=expired, headers={"X-Sm-Replay": "1"}).json() == {"error": "delivery_expired"}
        assert db.max_seq() == snapshot["through_seq"]

    # The same packet ID and sequence in a replacement store are not the same proposal.
    cfg.db_path.rename(cfg.db_path.with_suffix(".old"))
    with closing(Store(cfg.db_path)) as db:
        db.append("packet_proposed", actor="shaper", subject="pkt_open",
                  payload={"handle": "open", "title": "Replacement", "body_md": "Another brief"})
        for _ in range(snapshot["through_seq"]):
            db.append("sync_due", actor="clock", subject="")
        assert app.post(DECIDE, json=original).json() == {"error": "history_changed"}
        assert not db.events(kinds=["packet_go"])
        client_service._observe(client_store.ClientStore())
        current = app.get("projects/alpha/snapshot").json()
        assert current["history_id"] != snapshot["history_id"]
        assert app.post(DECIDE, json={**original, "request_id": "retry"}).json() == {"error": "history_changed"}
        confirmed = {**original, "request_id": "new", "history_id": current["history_id"],
                     "seen_through": current["through_seq"]}
        assert app.post(DECIDE, json=confirmed).json()["state"] == "approved"
        assert len(db.events(kinds=["packet_go"])) == 1


def test_native_receipt_only_never_admits_a_late_original(mini, app, monkeypatch):
    registry = client_store.ClientStore()
    cfg, _ = mini
    path = cfg.instance_dir / "config.toml"
    before = path.stat()
    monkeypatch.setattr(settings_batch, "stage_public", lambda *_: pytest.fail("staged on lookup"))
    with closing(Store(cfg.db_path)) as db:
        seq = db.max_seq()
        handin = db.query_one("SELECT id FROM handins")[0]
        review = f"projects/alpha/handins/{handin}/review"
        for url, data in ((DECIDE, decision(seq)), (SETTINGS, batch(app, restart=True)),
                          (review, {"request_id": "accept", "confirmed": True, "action": "accept"})):
            data["mini_id"] = registry.mini_id
            assert app.post(url, json={**data, "mini_id": "other"}).status_code == 400
            assert app.post(url, json=data, headers={"X-Sm-Replay": "0"}).status_code == 400
            missed = app.post(url, json=data, headers={"X-Sm-Replay": "1"})
            assert missed.status_code == 409 and missed.json() == {"error": "request_not_received"}
            assert app.post(url, json=data).json() == missed.json()
        assert db.max_seq() == seq
        assert path.stat().st_ino == before.st_ino and path.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.parametrize("fields", [{}, {"reason": ""}, {"reason": " "}])
def test_native_dismissal_without_reason(mini, app, fields):
    with closing(Store(mini[0].db_path)) as db:
        handin = db.query_one("SELECT id FROM handins")[0]
        url = f"projects/alpha/handins/{handin}/review"
        data = {"request_id": "review", "confirmed": True, "action": "dismiss", **fields}
        result = app.post(url, json=data)
        assert result.json()["state"] == "dismissed" and db.events()[-1].payload["reason"] == ""
        assert app.post(url, json=data, headers={"X-Sm-Replay": "1"}).json() == result.json()
        assert len(db.events(kinds=["handin_dismissed"])) == 1


def test_strict_routes_and_private_inputs(mini, app):
    cfg, _ = mini
    with closing(Store(cfg.db_path)) as db:
        seq = db.max_seq()
        data = decision(seq)
        for fields in ({"confirmed": 1}, {"confirmed": False}, {"request_id": ""}, {"request_id": 1},
                       {"seen_through": None}, {"seen_through": True}, {"seen_through": -1},
                       {"action": "discuss"}, {"action": "before"}, {"action": "service_deploy"},
                       {"agent": "chief"}, {"execution": "handoff"}, {"note": "on go"},
                       {"action": "defer", "note": cfg.tokens["chief"]},
                       {"action": "defer", "note": app.headers["Authorization"]}):
            result = app.post(DECIDE, json={**data, **fields})
            assert result.status_code == 400 and result.json() == {"error": "invalid_request"}
        for field in ("request_id", "confirmed", "seen_through"):
            assert app.post(DECIDE, json={k: v for k, v in data.items() if k != field}).status_code == 400
        assert app.post(DECIDE, content=b"{}").status_code == 415
        for raw in (b"{", b'{"action":"go","action":"defer"}', b'{"f":NaN}', b'{"f":"\\udfff"}'):
            assert app.post(DECIDE, content=raw, headers={"Content-Type": "application/json"}).status_code == 400
        assert app.post(DECIDE, json={**data, "padding": "x"*65536}).status_code == 413
        assert app.post(DECIDE, json=data, headers={"Origin": "null"}).status_code == 403
        assert app.post(DECIDE, json=data, headers={"Authorization": "Bearer " + cfg.tokens["chief"]}).status_code == 401
        assert app.post("projects/alpha/call", json=data).status_code == 405
        assert app.post(DECIDE + "?action=go", json=data).status_code == 400
        assert app.post(DECIDE.replace("alpha", "al"), json=data).status_code == 404
        assert app.post(DECIDE.replace("pkt_open", "open"), json=data).status_code == 405
        assert app.post(SETTINGS, json=batch(app, restart="yes")).status_code == 400
        handin = db.query_one("SELECT id FROM handins")[0]
        url = f"projects/alpha/handins/{handin}/review"
        for fields in ({"action": "dismiss", "reason": None}, {"action": "dismiss", "summary": " "},
                       {"action": "accept", "summary": 42}, {"action": "accept", "reason": "do it"}):
            assert app.post(url, json={"confirmed": True, "request_id": "review", **fields}).status_code == 400
        assert db.max_seq() == seq and not (cfg.instance_dir / "commands.jsonl").exists()
    for path in client_store.directory().glob("*db*"):
        assert app.headers["Authorization"].split()[1].encode() not in path.read_bytes()
        assert all(t.encode() not in path.read_bytes() for t in cfg.tokens.values())


def test_unavailable_project_on_write_never_recreates_store(mini, app):
    alpha, beta = mini
    data = batch(app)
    with config.lock_config_directory(alpha.instance_dir):
        assert app.post(SETTINGS, json=data).status_code == 503
    alpha.db_path.unlink()
    for url, body in ((DECIDE, decision(5)), (SETTINGS, data)):
        reply = app.post(url, json=body)
        assert reply.status_code == 503 and reply.json() == {"error": "project_unavailable"}
    assert not alpha.db_path.exists()
    path = beta.instance_dir / "config.toml"
    path.write_text("invalid private TOML")
    assert app.post(DECIDE.replace("alpha", "beta"), json=decision(5)).json() == {"error": "project_unavailable"}


def test_wake_sees_committed_acceptance_only_once(mini, app, monkeypatch):
    cfg, _ = mini
    wakes = []
    with closing(Store(cfg.db_path)) as observer:
        def wake(store, current, home):
            wakes.append((home, observer.events()[-1].kind, observer.query_one(
                "SELECT device FROM client_receipts")[0]))

        monkeypatch.setattr(agents, "wake_shaper", wake)
        ident = observer.query_one("SELECT id FROM handins")[0]
        path = f"projects/alpha/handins/{ident}/review"
        data = {"request_id": "accept", "confirmed": True, "action": "accept"}
        first = app.post(path, json=data)
        assert first.status_code == 200 and app.post(path, json=data).content == first.content
        assert wakes == [(cfg.instance_dir, "item_added", app.device)]


def test_replaced_project_cannot_replay_a_lost_receipt_as_new_work(mini, app):
    cfg, _ = mini
    data = decision(app.get("projects/alpha/snapshot").json()["through_seq"])
    assert app.post(DECIDE, json=data).json()["state"] == "approved"
    cfg.db_path.rename(cfg.db_path.with_suffix(".old"))
    with closing(Store(cfg.db_path)) as empty:
        empty.append("packet_proposed", actor="shaper", subject="pkt_open")
        for _ in range(data["seen_through"] - 1):
            empty.append("sync_due", actor="clock", subject="")
        assert app.post(DECIDE, json=data).json() == {"error": "receipt_missing"}
        assert not empty.events(kinds=["packet_go"])


def test_replacement_invalidates_offline_go_and_connects_packet_pages(mini, app):
    from shape_manipulator import client_phone
    from shape_manipulator.core import Caller, Core

    cfg, _ = mini
    with closing(Store(cfg.db_path)) as db:
        core = Core(db)
        item = core.intake_add(Caller.for_role("chief"), "Better approach")["id"]
        queued = decision(db.max_seq())
        new = core.packet_propose(Caller.for_role("shaper", "run_test"), "Better", "S", "Build it",
                                  [item], "Simpler", supersedes="pkt_open")
        assert app.post(DECIDE, json=queued).json() == {"error": "stale_packet"}
        snap = app.get("projects/alpha/snapshot?selected_packet=pkt_open").json()
        assert new["handle"] in snap["selected_rejection"]["replacement_note"]
        page = next(p for p in snap["packets"] if p["id"] == new["id"])
        assert page["replacement_note"].startswith("Replaces ")
        assert client_phone.read(cfg, "packets/pkt_open")["replacement_note"].startswith("Replaced by ")
        assert db.verify() == []
