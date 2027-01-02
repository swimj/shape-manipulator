"""Native client protocol over real loopback HTTP, with a disposable mini."""

import asyncio
import json
import os
import plistlib
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from loopback import free_port
from shape_manipulator import (
    cli, client_service, client_store, config, implementer, launchd, research, upgrade,
)
from shape_manipulator.core import receive_handin
from shape_manipulator.store import Store


def project(name):
    pending = config.root() / name / "pending.toml"
    cfg, _ = config.init(pending, project_name=name, port=8855)
    with closing(Store(cfg.db_path)) as store:
        for packet in ("done", "open", "closed"):
            store.append("packet_proposed", actor="shaper", subject=f"pkt_{packet}",
                         payload={"handle": packet, "title": f"{name} {packet}", "body_md": "The brief."})
        store.append("packet_no_go", actor="chief", subject="pkt_closed")
        store.append("packet_merged", actor="harvester", subject="pkt_done",
                     payload={"completion": {"summary": "Complete", "blurb": "Read it here."}})
        store.append("page_written", actor="compactor", subject="index.md",
                     payload={"content": f"# {name}", "source_seqs": [1]})
        evidence = cfg.instance_dir / "note.txt"
        evidence.write_text("file bytes stay on the mini")
        receive_handin(store, f"{name} hand-in", "test", b"longer text", ["index.md"], ["tag"],
                       attachments=[evidence])
        store.set_cursor("chief:status", 2)
        store.set_cursor("shaper", 1)
    pending.rename(pending.with_name("config.toml"))
    return cfg


def append(cfg, count=1):
    with closing(Store(cfg.db_path)) as store, store.transaction():
        for _ in range(count):
            store.append("sync_due", actor="clock", subject="")
        return store.max_seq()


@pytest.fixture
def mini():
    return project("alpha"), project("beta")


@contextmanager
def running(tmp_path, *, launcher=None):
    port = free_port()
    (client_store.prepare() / "server.toml").write_text(f'port = {port}\nserve_host = "mini.tail.ts.net"\n')
    bind = client_service.settings()
    with (tmp_path / "logs").open("ab") as log:
        proc = subprocess.Popen([sys.executable, *(launcher or ["-m", "shape_manipulator.cli", "client", "serve"])],
                                stdout=log, stderr=log)
        try:
            for _ in range(200):
                if client_service.healthy(bind):
                    break
                assert proc.poll() is None, (tmp_path / "logs").read_text()
                time.sleep(.05)
            else:
                pytest.fail("client service did not start")
            with httpx.Client(base_url=f"http://127.0.0.1:{port}/v1/", trust_env=False, timeout=6) as client:
                yield client
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


def login(client, name="Laptop"):
    code = client_store.ClientStore().pair(name)
    response = client.post("pair", json={"code": code})
    assert response.status_code == 200
    return {"Authorization": "Bearer " + response.json()["token"]}


def command(capsys, *args):
    assert cli.main(list(args)) == 0
    return capsys.readouterr().out.strip()


def test_mini_id_is_read_only_and_available_before_pairing(capsys):
    assert cli.main(["client", "mini-id"]) == 1
    assert not client_store.directory().exists()
    store = client_store.ClientStore()
    before = store.path.read_bytes()
    ident = command(capsys, "client", "mini-id")
    assert store.path.read_bytes() == before
    assert len(ident) == 32 and ident == store.exchange(store.pair("Mac"))["mini_id"]
    assert client_store.ClientStore().mini_id == ident


def test_write_permission_is_local_and_opt_in_across_upgrade(capsys):
    store = client_store.ClientStore()
    device = store.exchange(store.pair("Laptop"))
    key = client_store.bearer_hash("Bearer " + device["token"])
    ident = device["device_id"]
    with store._connect() as db:
        db.executescript("DROP TABLE writers; DROP TABLE requests;")
    store = client_store.ClientStore()
    assert store.authorize(key) and "read-only" in command(capsys, "client", "devices")
    with pytest.raises(client_store.WriteRefused):
        store.writer(key)
    command(capsys, "client", "grant-write", ident)
    assert store.writer(key) == ident and "can write" in command(capsys, "client", "devices")
    command(capsys, "client", "remove-write", ident)
    assert store.authorize(key) and "read-only" in command(capsys, "client", "devices")
    command(capsys, "client", "grant-write", ident)
    command(capsys, "client", "revoke", ident)
    assert not store.authorize(key) and not store.devices()[0]["can_write"]
    assert cli.main(["client", "grant-write", ident]) == 2


def event(lines):
    fields = {}
    for line in lines:
        if line:
            key, _, value = line.partition(":")
            fields[key] = value.strip()
        elif "event" in fields:
            return fields["event"], fields.get("id"), json.loads(fields["data"])
    pytest.fail("stream ended early")


def test_reads_match_cli_across_projects(mini, tmp_path, capsys, monkeypatch):
    with running(tmp_path) as client:
        assert "ready" in command(capsys, "client", "status")
        client.headers.update(login(client))
        listed = client.get("projects").json()
        assert listed["mini_id"] == client.get("health").json()["mini_id"] == command(capsys, "client", "mini-id")
        assert listed["receipt_only"] and not listed["can_write"] and not listed["can_chat"]
        assert listed["device_id"] == client_store.ClientStore().devices()[0]["id"]
        names = [line.split()[0] for line in command(capsys, "instances").splitlines()]
        assert [p["project"] for p in listed["projects"]] == names == ["alpha", "beta"]
        for cfg in mini:
            with closing(Store(cfg.db_path)) as store:
                receipt = store.query_one("SELECT id FROM handins")[0]
                seq = store.max_seq()
                before = store.query("SELECT * FROM cursors")

                def check(url, *args):
                    response = client.get(f"projects/{cfg.name}/{url}")
                    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
                    assert all(token not in response.text for token in cfg.tokens.values())
                    assert response.json() == json.loads(command(capsys, "-i", cfg.name, *args))
                    return response.json()

                check("heartbeat", "heartbeat")
                check("snapshot?view=full", "snapshot")
                with monkeypatch.context() as env:
                    env.setenv("SM_SNAPSHOT_SLIM", "1")
                    env.setenv("SM_SNAPSHOT_PACKET", "pkt_closed")
                    env.setenv("SM_SNAPSHOT_REVISIONS_AFTER", "2")
                    page = check("snapshot?selected_packet=pkt_closed&revisions_after=2", "snapshot")
                    assert page["selected_rejection"]["body_md"] == "The brief."
                check("wiki", "snapshot", "--wiki")
                check("merges?after=1&before=7&limit=1", "merges", "--json", "--after", "1", "--before", "7", "--limit", "1")
                check("notices?after=1&limit=1", "notices", "--json", "--after", "1", "--limit", "1")
                check("notices?waiting=true", "notices", "--json", "--waiting")
                detail = check(f"handins/{receipt}", "handin", receipt, "show")
                assert detail["attachments"] == [{"name": "note.txt", "type": "text/plain", "size": 27}]
                check("settings", "config", "--json")
                assert store.max_seq() == seq and store.query("SELECT * FROM cursors") == before


def test_catalogs_and_redaction(mini, monkeypatch, capsys):
    cfg, _ = mini
    key = "sk-ant-api03-test-private-secret"
    monkeypatch.setenv("OPENAI_API_KEY", "private-value")
    with closing(Store(cfg.db_path)) as store:
        store.append("page_written", actor="compactor", subject="index.md", payload={
            "content": f"content {cfg.tokens['chief']} private-value sm-device.dontreturnme\n{key}\nBearer\texample",
            "source_seqs": [1]})
    monkeypatch.setattr(implementer, "read_catalog", lambda *a: ([], {"model": "test"}))
    monkeypatch.setattr(type(research.FLOW), "models", lambda *a: {})
    with TestClient(client_service.application(client_service.Settings()), base_url="http://127.0.0.1:8736/v1/") as client:
        client.headers.update(login(client))
        for path, args in [("catalog", []), ("research-catalog", ["policy.research_model"])]:
            response = client.get(f"projects/alpha/settings/{path}")
            assert response.json() == json.loads(command(capsys, "-i", "alpha", "config", "--json", "--catalog", *args))
        response = client.get("projects/alpha/wiki")
        assert response.json()["wiki"][0]["content"] == (
            "content [redacted] [redacted] [redacted]\n[redacted]\nBearer\t[redacted]")


def test_pair_once_expiry_boundaries_and_logs(mini, tmp_path, capsys, monkeypatch):
    alpha, beta = mini
    store = client_store.ClientStore()
    with running(tmp_path) as client:
        with monkeypatch.context() as env:
            env.setattr(client_store, "PAIR_MINUTES", -1)
            expired = store.pair("expired")
        assert client.post("pair", json={"code": expired}).status_code == 401
        code = command(capsys, "client", "pair", "MacBook")
        assert client.get("pair", params={"code": code}).status_code == 401
        assert client.post("pair", content=b"{" * 1025, headers={"Content-Type": "application/json"}).status_code == 413
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: client.post("pair", json={"code": code}), range(2)))
        assert sorted(r.status_code for r in results) == [200, 401]
        issued = next(r for r in results if r.status_code == 200)
        assert issued.headers["cache-control"] == "no-store"
        token = issued.json()["token"]
        auth = {"Authorization": f"Bearer {token}"}
        assert "last used never" in command(capsys, "client", "devices")
        for invalid in ({}, {"Tailscale-User-Login": "Justin", "X-Forwarded-For": "127.0.0.1"},
                        {"Authorization": "Bearer " + alpha.tokens["chief"]}, {"Authorization": "Bearer " + code}):
            for path in ("projects", "updates", "projects/beta/wiki", "projects/alpha/settings"):
                response = client.get(path, headers=invalid)
                assert response.status_code == 401 and "alpha" not in response.text
        assert client.get("projects", params={"token": token}).status_code == 401
        assert client.get("projects", headers={**auth, "Host": "mini.tail.ts.net"}).status_code == 200
        for invalid in ({"Host": "wrong.tail.ts.net"}, {"Host": "localhost.evil"}, {"Host": "127.0.0.1:1"},
                        {"Origin": "null"}, {"Origin": "https://mini.tail.ts.net"}, {"Sec-Fetch-Site": "cross-site"}):
            assert client.get("projects", headers={**auth, **invalid}).status_code == 403
            assert client.post("pair", headers=invalid, json={"code": code}).status_code == 403
        assert client.get("http://127.0.0.1:" + str(client.base_url.port) + "/v2/projects", headers=auth).json() == {
            "error": "unsupported_version", "supported": [1]}
        assert client.post("projects/alpha/decide", headers=auth).status_code == 405
        for bad in ("notices?limit=501", "notices?after=-1", "merges?before=0", "snapshot?view=other",
                    "merges?after=1&after=2", "settings?token=missing"):
            assert client.get("projects/alpha/" + bad, headers=auth).status_code == 400
        for bad in ("a/wiki", "beta/handins/hin_missing", "%2E%2E/settings", "alpha/config.toml"):
            assert client.get("projects/" + bad, headers=auth).status_code == 404
        devices = command(capsys, "client", "devices")
        assert "MacBook" in devices and "never" not in devices and issued.json()["device_id"] in devices
        assert issued.json()["mini_id"] == store.exchange(store.pair("Phone"))["mini_id"]
    assert store.path.stat().st_mode & 0o777 == 0o600
    assert store.path.parent.stat().st_mode & 0o777 == 0o700
    for path in tmp_path.rglob("*"):
        if path.is_file():
            for secret in (code, token, expired):
                assert secret.encode() not in path.read_bytes()
    for cfg in (alpha, beta):
        assert not (cfg.instance_dir / "commands.jsonl").exists()
        assert cfg.tokens["chief"] not in (tmp_path / "logs").read_text()


def test_publication_wakes_all_streams_even_during_send(mini, monkeypatch):
    alpha, _ = mini
    store = client_store.ClientStore()
    observer = client_service._Observer(store)
    # Make the timed fallback impossible within the test deadline.
    monkeypatch.setattr(client_service, "POLL_SECONDS", 60)

    async def run():
        await observer.scan()
        cursor = store.projects()["cursor"]
        streams = []
        for name in ("Laptop", "Desktop", "Tablet"):
            device = store.exchange(store.pair(name))
            digest = client_store.bearer_hash("Bearer " + device["token"])
            streams.append(client_service._events(observer, digest, cursor))

        # Synchronize with the actual waits, independent of worker scheduling.
        waiting = set()
        signal = observer.published
        wait = signal.wait
        all_waiting = asyncio.Event()

        async def tracked_wait():
            task = asyncio.current_task()
            waiting.add(task)
            if len(waiting) == 3:
                all_waiting.set()
            try:
                await wait()
            finally:
                waiting.remove(task)

        monkeypatch.setattr(signal, "wait", tracked_wait)
        tasks = [asyncio.create_task(anext(stream)) for stream in streams]
        await all_waiting.wait()
        tasks[-1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks.pop()
        assert waiting == set(tasks)
        await observer.scan()
        assert not signal.is_set()  # A quiet scan has nothing to publish.
        first = append(alpha)
        await observer.scan()
        for event in await asyncio.gather(*tasks):
            assert json.loads(event["data"])[0]["through_seq"] == first
        assert not waiting

        # Both generators are suspended at yield, after reading a short batch
        # and before waiting. Several signals can coalesce without losing data.
        later = []
        for _ in range(2):
            later.append(append(alpha))
            await observer.scan()
        for stream in streams[:2]:
            for expected in later:
                event = await anext(stream)
                assert json.loads(event["data"])[0]["through_seq"] == expected
            await stream.aclose()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_stream_recovers_publication_without_signal(mini, monkeypatch):
    alpha, _ = mini
    store = client_store.ClientStore()
    observer = client_service._Observer(store)
    device = store.exchange(store.pair("Mac"))
    digest = client_store.bearer_hash("Bearer " + device["token"])
    monkeypatch.setattr(client_service, "POLL_SECONDS", .05)

    async def run():
        await observer.scan()
        cursor = store.projects()["cursor"]
        stream = client_service._events(observer, digest, cursor)
        append(alpha)
        await observer.scan()
        first = await anext(stream)
        high = append(alpha)
        client_service._observe(store)  # Publish independently, as from another process.
        second = await anext(stream)
        assert first["id"] != second["id"]
        assert json.loads(second["data"])[0]["through_seq"] == high
        await stream.aclose()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_native_reconnect_baseline_preserves_replay_and_grant_changes(mini, tmp_path):
    alpha, _ = mini
    store = client_store.ClientStore()
    with running(tmp_path) as client:
        client.headers.update(login(client))
        saved = client.get("projects").json()["cursor"]
        high = append(alpha)
        client_service._observe(store)
        listed = client.get("projects").json()
        assert listed["cursor"] != saved and listed["stream_baseline"]
        assert listed["projects"][0]["through_seq"] == high
        headers = {"Last-Event-ID": saved, "X-Sm-Access": "1"}
        access = {k: listed[k] for k in ("device_id", "can_write", "can_chat")}
        with client.stream("GET", "updates", headers=headers) as old:
            assert event(old.iter_lines()) == ("access", None, access)
        with client.stream("GET", "updates", headers={**headers, "X-Sm-Baseline": "1"}) as stream:
            lines = stream.iter_lines()
            assert event(lines) == ("baseline", None, listed)
            assert event(lines) == ("changes", listed["cursor"], [listed["projects"][0]])
            assert store.set_chat(listed["device_id"], True)
            assert event(lines) == ("access", None, {**access, "can_chat": True})


def test_live_clients_replay_restart_and_revoke(mini, tmp_path, capsys):
    alpha, beta = mini
    with running(tmp_path) as client:
        first, second = login(client, "Phone"), login(client, "Mac")
        with (client.stream("GET", "updates", headers=first) as slow,
              client.stream("GET", "updates", headers=second) as fast):
            assert slow.status_code == fast.status_code == 200
            lines = fast.iter_lines()
            kind, initial, baseline = event(lines)
            assert kind == "ready" and initial == baseline["cursor"]
            a, b = baseline["projects"]
            assert a["history_id"] and a["history_id"] != b["history_id"]
            start = time.monotonic()
            high = append(alpha)
            kind, saved, changes = event(lines)
            assert time.monotonic() - start < 4
            assert kind == "changes" and changes == [{**a, "through_seq": high}]
            high = append(beta, 3)
            missed = event(lines)
            assert missed[2] == [{**b, "through_seq": high}]
            project("later")
            added = event(lines)
            assert added[2][0]["project"] == "later"
            assert client.get("projects/later/heartbeat", headers=second).status_code == 200
    # No server running. Several events arrive before startup reconciliation.
    high = append(alpha, 4)
    with running(tmp_path) as client:
        with (client.stream("GET", "updates", headers={**first, "Last-Event-ID": saved}) as phone,
              client.stream("GET", "updates", headers={**second, "Last-Event-ID": added[1]}) as mac):
            lines = phone.iter_lines()
            assert event(lines) == missed
            assert event(lines) == added
            latest = event(lines)
            assert latest[2] == [{**a, "through_seq": high}]
            assert client.get("projects/alpha/snapshot", headers=first).json()["through_seq"] == high
            other = mac.iter_lines()
            assert event(other) == latest
            device = next(d for d in client_store.ClientStore().devices() if d["name"] == "Phone")
            start = time.monotonic()
            command(capsys, "client", "revoke", device["id"])
            assert list(lines) == []
            assert time.monotonic() - start < 4
            assert client.get("projects", headers=first).status_code == 401
            assert client.get("updates", headers=first).status_code == 401
            high = append(beta)
            assert event(other)[2][0]["through_seq"] == high
        with client.stream("GET", "updates", headers={**second, "Last-Event-ID": "stale"}) as stream:
            assert event(stream.iter_lines()) == ("reload", "", {"reason": "unknown_cursor"})


def test_broken_project_stays_local_and_recovers(mini, tmp_path):
    alpha, beta = mini
    path = alpha.instance_dir / "config.toml"
    original = path.read_bytes()
    path.write_text("[roles]\nfront='private value'")
    with running(tmp_path) as client:
        client.headers.update(login(client))
        with client.stream("GET", "updates") as stream:
            lines = stream.iter_lines()
            assert event(lines)[2]["projects"][0]["status"] == "unavailable"
            assert client.get("projects/alpha/settings").json() == {"error": "project_unavailable"}
            with closing(Store(beta.db_path)) as db, db.transaction():
                before = db.max_seq()
                db.append("sync_due", actor="clock", subject="")
                assert client.get("projects/beta/snapshot").json()["through_seq"] == before
            assert event(lines)[2][0]["through_seq"] == before + 1
            path.write_bytes(original)
            assert event(lines)[2][0]["status"] == "ready"
            alpha.db_path.unlink()
            assert client.get("projects/alpha/heartbeat").status_code == 503
            assert not alpha.db_path.exists()
            assert event(lines)[2][0]["status"] == "unavailable"
            path.unlink()
            assert event(lines)[2] == [{"project": "alpha", "status": "removed"}]
    assert "private value" not in (tmp_path / "logs").read_text()


def test_retention_and_database_replacement(mini, monkeypatch):
    monkeypatch.setattr(client_store, "HISTORY", 2)
    store = client_store.ClientStore()
    client_service._observe(store)
    cursor = store.projects()["cursor"]
    a, b = store.projects()["projects"]
    alpha, _ = mini
    append(alpha)
    client_service._observe(store)
    saved = store.projects()["cursor"]
    client_service._observe(store)
    assert store.after(saved) == []
    alpha.db_path.rename(alpha.db_path.with_suffix(".old"))
    Store(alpha.db_path).close()
    client_service._observe(store)
    assert store.after(cursor) is None
    change, = json.loads(store.after(saved)[0][1])
    replacement, other = store.projects()["projects"]
    assert change == {**replacement, "reset": True}
    assert replacement["through_seq"] == 0 and replacement["history_id"] != a["history_id"]
    append(alpha, a["through_seq"] + 5)
    client_service._observe(store)
    append(alpha)
    client_service._observe(store)
    assert store.after(saved) is None
    assert store.projects()["projects"][0]["history_id"] == replacement["history_id"]
    assert other == b


def test_loopback_only_and_one_launch_agent(tmp_path, launchctl, monkeypatch, capsys):
    for host in ("0.0.0.0", "::", "example.com", "192.168.0.1", "100.64.0.1"):
        assert cli.main(["client", "serve", "--host", host]) == 2
    assert not client_store.directory().exists()
    loaded, actions = launchctl
    preview = tmp_path / "preview"
    command(capsys, "client", "install", "--render-only", str(preview))
    path, = preview.glob("*.plist")
    job = plistlib.loads(path.read_bytes())
    assert not actions and not client_store.directory().exists()
    assert job["EnvironmentVariables"] == {"SM_ROOT": str(config.root().resolve())}
    assert job["ProgramArguments"][-2:] == ["client", "serve"]
    assert job["RunAtLoad"] and job["KeepAlive"]
    for _ in range(2):
        command(capsys, "client", "install")
    assert loaded == {launchd.job_label(config.root(), "client")} and len(actions) == 1
    actions.clear()
    command(capsys, "client", "restart")
    monkeypatch.setattr(upgrade, "configured_homes", lambda: [])
    assert upgrade.finish() == 0
    assert actions == [["kickstart", "-k", f"gui/{os.getuid()}/{job['Label']}"]] * 2


def test_stalled_send_has_no_project_or_device_lock(mini, monkeypatch):
    """Force real ASGI backpressure instead of relying on a particular TCP buffer size."""
    from sse_starlette.sse import SendTimeoutError

    alpha, _ = mini
    monkeypatch.setattr(client_service, "POLL_SECONDS", .02)
    monkeypatch.setattr(client_service, "SEND_TIMEOUT", 1)
    store = client_store.ClientStore()
    device = store.exchange(store.pair("Laptop"))
    app = client_service.application(client_service.Settings())

    async def exercise():
        blocked = asyncio.Event()

        async def receive():
            await asyncio.Future()

        async def send(message):
            if message["type"] == "http.response.body":
                blocked.set()
                await asyncio.Future()

        auth = "Bearer " + device["token"]
        scope = {"type": "http", "method": "GET", "path": "/v1/updates", "query_string": b"",
                 "headers": [(b"host", b"127.0.0.1:8736"), (b"authorization", auth.encode())]}
        async with app.lifespan_context(app):
            task = asyncio.create_task(app(scope, receive, send))
            await asyncio.wait_for(blocked.wait(), timeout=2)
            high = append(alpha)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8736",
                                         headers={"Authorization": auth}) as client:
                response = await client.get("/v1/projects/alpha/heartbeat")
                assert response.json()["seq"] == high
            assert store.revoke(device["device_id"]) and not task.done()
            with pytest.raises(SendTimeoutError):
                await asyncio.wait_for(task, timeout=2)

    asyncio.run(exercise())


def test_unreadable_directory_and_fresh_activity(mini, monkeypatch):
    alpha, beta = mini
    original = Path.stat

    def inaccessible(path, **kwargs):
        if path == alpha.instance_dir / "config.toml":
            raise PermissionError
        return original(path, **kwargs)

    monkeypatch.setattr(Path, "stat", inaccessible)
    with closing(Store(beta.db_path)) as store:
        store.append("run_started", actor="dispatcher", subject="pkt_open",
                     payload={"run_id": "run_test", "worktree": "/wt", "thread_id": "t"})
    with TestClient(client_service.application(client_service.Settings()), base_url="http://127.0.0.1:8736/v1/") as client:
        client.headers.update(login(client))
        assert client.get("projects").json()["projects"][0]["status"] == "unavailable"
        client.headers.update({"X-Sm-Refresh": "1", "X-Sm-History": "1"})
        before = client.get("projects/beta/snapshot").json()
        client.headers["X-Sm-Base"] = before["_refresh"]["token"]
        activity = {"ts": "2026-12-12T00:00:00Z", "kind": "agent", "text": "Editing"}
        (beta.instance_dir / "runs/run_test.activity.jsonl").write_text(json.dumps(activity) + "\n")
        after = client.get("projects/beta/snapshot").json()
        assert after["through_seq"] == before["through_seq"]
        assert before["packets"][0]["activity"] == []
        assert after["packets"][0]["activity"] == [activity]


def test_live_refresh(mini):
    alpha, _ = mini
    with closing(Store(alpha.db_path)) as store:
        store.append("item_added", actor="human:chief", subject="idea", payload={"text": "Review"})
    with TestClient(client_service.application(client_service.Settings()), base_url="http://127.0.0.1:8736/v1/") as client:
        client.headers.update(login(client))
        client.headers.update({"X-Sm-History": "1", "Accept-Encoding": "br, gzip;q=0"})
        path = "projects/alpha/snapshot"
        legacy = client.get(path)
        assert "content-encoding" not in legacy.headers and "_refresh" not in legacy.json()
        client.headers.update({"X-Sm-Refresh": "1", "Accept-Encoding": "br, gzip"})
        full = client.get(path)
        assert full.headers["content-encoding"] == "gzip"
        original = full.json()
        client.headers["X-Sm-Base"] = original["_refresh"]["token"]
        same = client.get(path)
        assert "server-timing" in same.headers and same.headers["cache-control"] == "no-store"
        assert same.json()["packets"] == list(range(len(original["packets"])))
        assert "events" not in same.json() and "backlog" not in same.json()
        assert len(same.json()["_refresh"]["ages"]) == 1
        selected = client.get(path + "?selected_packet=pkt_closed").json()
        assert selected["selected_rejection"]["id"] == "pkt_closed"
        append(alpha)
        changed = client.get(path).json()
        assert changed["events"][0]["kind"] == "sync_due" and changed["packets"] == same.json()["packets"]
        alpha.db_path.rename(alpha.db_path.with_suffix(".old"))
        Store(alpha.db_path).close()
        client_service._observe(client_store.ClientStore())
        reset = client.get(path).json()
        assert reset["history_id"] != original["history_id"]
        assert "base" not in reset["_refresh"] and reset["backlog"] == reset["packets"] == []
