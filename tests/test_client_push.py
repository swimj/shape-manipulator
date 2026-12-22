"""Private registration, live Inbox coverage and encrypted delivery to a fake Apple service."""

import asyncio
import base64
import json
import os
import ssl
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import http_ece
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from shape_manipulator import client_push, client_service, client_store, web_push
from shape_manipulator.core import receive_handin
from shape_manipulator.store import Store
from test_client_phone import HOST, ORIGIN, pair, phone
from test_client_service import mini, project

HEADERS = {"Origin": ORIGIN}


def raw(value):
    return base64.urlsafe_b64decode(value + "==")


@pytest.fixture
def apple(monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    dh = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = os.urandom(16)
    data = {"endpoint": web_push.ORIGIN + "/opaque_Apple-123",
            "keys": {"p256dh": web_push._encode(dh), "auth": web_push._encode(auth)}}
    service = SimpleNamespace(data=data, received=[], codes=[], connections=0, on_connect=lambda: None, tokens=[])

    class Connection:
        def __init__(self, host, timeout, context):
            assert host == "web.push.apple.com" and timeout <= 5
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname

        def connect(self):
            service.connections += 1
            service.on_connect()

        def request(self, method, path, *, body, headers):
            assert method == "POST" and path == "/opaque_Apple-123"
            assert headers["Content-Encoding"] == "aes128gcm"
            assert len(body) <= 4096 and 0 < int(headers["TTL"]) <= 120
            assert b"Chief" not in body and b"packet" not in body
            token, public = headers["Authorization"].removeprefix("vapid t=").split(", k=")
            signed = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw(public))
            claims = jwt.decode(token, signed, algorithms=["ES256"], audience=web_push.ORIGIN)
            assert claims["sub"].startswith("https://") and claims["exp"] < time.time() + 86400
            service.tokens.append((token, public))
            note = json.loads(http_ece.decrypt(body, private_key=key, auth_secret=auth))
            assert note["tag"] == headers["Topic"]
            service.received.append(note)

        def getresponse(self):
            code = service.codes.pop(0) if service.codes else 201
            if isinstance(code, Exception):
                raise code
            return SimpleNamespace(status=code, close=lambda: None)

        def close(self):
            pass

    monkeypatch.setattr(web_push, "HTTPSConnection", Connection)
    return service


def test_registration_lifecycle(phone, apple, caplog):
    store = client_store.ClientStore()
    assert phone.get("push").status_code == 401
    device, _, _ = pair(phone)
    settings = phone.get("push").json()
    assert settings["enabled"] is False and len(raw(settings["public_key"])) == 65
    assert phone.post("push/subscribe", json=apple.data).status_code == 403
    assert phone.post("push/subscribe", json=apple.data, headers={**HEADERS, "X-Sm-Device": "x"}).status_code == 401

    def post(action, data=None):
        result = phone.post("push/" + action, headers=HEADERS, json=data or {})
        for private in [*apple.data["keys"].values(), apple.data["endpoint"]]:
            assert private not in result.text + caplog.text
        return result

    assert post("test").status_code == 409
    assert post("subscribe", apple.data).json() == {}
    assert phone.get("push").json() == {**settings, "enabled": True}
    assert post("test").json() == {}
    assert apple.received == [{"title": "sm: Test notification", "tag": "sm-test", "open": {}}]
    assert apple.tokens[0][1] == settings["public_key"]
    assert store.path.stat().st_mode & 0o777 == 0o600
    assert store.path.parent.stat().st_mode & 0o777 == 0o700
    assert post("unsubscribe").json() == {}
    assert post("test").status_code == 409
    for code in [404, 410]:
        post("subscribe", apple.data)
        apple.codes.append(code)
        assert post("test").status_code == 409
        assert not phone.get("push").json()["enabled"]
    assert len(set(apple.tokens)) == 1
    post("subscribe", apple.data)
    assert phone.post("sign-out", json={}, headers=HEADERS).status_code == 200
    assert not client_push.Push(store, HOST).status(device)["enabled"]
    with store._connect() as db:
        assert not db.execute("SELECT * FROM push_delivery").fetchall()
        identity = db.execute("SELECT * FROM push_identity").fetchone()
        assert identity["token"] not in caplog.text
        assert web_push._encode(identity["signing_key"]) not in json.dumps(settings) + caplog.text


def test_only_apple_and_valid_keys(phone, apple):
    pair(phone)
    endpoints = ["https://127.0.0.1/", "https://push.apple.com/key", "http://web.push.apple.com/x",
                 "https://web.push.apple.com.evil.test/x", "https://lookalike.push.apple.com/x",
                 "https://evil@web.push.apple.com/x", *[web_push.ORIGIN + suffix for suffix in (
                     "@localhost/x", ".evil", ":8443/x", "/../x", "/%2fx", "//x", "/x?", "/x#foo",
                     "/x\n", "\\@host/x", "/x\r\nHost: localhost", "/")], 1, None]
    bad = [{**apple.data, "endpoint": endpoint} for endpoint in endpoints]
    bad += [{**apple.data, "keys": {**apple.data["keys"], key: value}} for key, value in [
        ("auth", "abc"), ("auth", "x"), ("auth", "???"), ("p256dh", web_push._encode(b"\x04" + bytes(64))),
        ("unexpected", ""), ("p256dh", None)]]
    for data in bad:
        response = phone.post("push/subscribe", json=data, headers=HEADERS)
        assert response.status_code == 400 and response.json() == {"error": "invalid_subscription"}
    assert not apple.connections
    assert phone.post("push/subscribe", json=apple.data, headers=HEADERS).is_success
    apple.codes.append(307)
    assert phone.post("push/test", json={}, headers=HEADERS).status_code == 503
    assert apple.connections == 1


def register(store, apple):
    issued = store.exchange(store.pair("iPhone"), phone=True)
    push = client_push.Push(store, HOST)
    client_service._observe(store)
    push.subscribe(issued["device_id"], apple.data)
    return push, issued["device_id"]


def poll(push):
    client_service._observe(push.store)
    for watch in push.watches():
        push.poll(watch)


def add(db, kind="packet_proposed", packet="pkt_ab", **fields):
    if kind == "packet_proposed":
        fields.update(handle=packet[4:], title="private proposal", execution="handoff")
    return db.append(kind, subject=packet, actor="test", payload=fields).seq


def test_live_work_bursts_reopening_and_restart(mini, apple, monkeypatch):
    store = client_store.ClientStore()
    push, device = register(store, apple)
    poll(push)
    assert not apple.received
    later = project("later")
    poll(push)
    assert not apple.received
    with closing(Store(later.db_path)) as db:
        add(db)
        add(db, "tension_opened", "ten_q", title="private question", body="private body")
        add(db, packet="pkt_zz")
        add(db, "sync_due", "")
        add(db, "packet_merged", "pkt_open")
        poll(push)
        assert not apple.received
        add(db, "packet_go", "pkt_zz")
        # Make the pending burst due, then restart.
        with store._connect() as client:
            client.execute("""UPDATE push_delivery SET state=json_set(state, '$.pending[0].due', 0)
                            WHERE json_array_length(state, '$.pending')>0""")
        push = client_push.Push(store, HOST)
        asyncio.run(push.scan(startup=True))
        poll(push)
        assert len(apple.received) == 1
        assert apple.received[0]["title"] == "later: 2 things need you"
        assert apple.received[0]["open"] == {"project": "later", "screen": "inbox", "id": None}
        monkeypatch.setitem(client_push.GROUP, "work", 0)
        add(db, "packet_revised")
        poll(push)
        assert len(apple.received) == 1
        add(db, "packet_discuss")
        add(db, "packet_revised")
        add(db, "packet_revised")
        poll(push)
        assert apple.received[-1]["open"] == {"project": "later", "screen": "packet", "id": "pkt_ab"}
        assert apple.received[-1]["title"] == "later: Proposal to decide"
        poll(client_push.Push(store, HOST))
        assert len(apple.received) == 2
        add(db, "run_blocked", question="private content")
        poll(push)
        add(db, "run_resumed")
        add(db, "run_blocked", question="private content")
        poll(push)
        assert [n["title"] for n in apple.received[2:]] == ["later: Run blocked"] * 2
        assert apple.received[2]["tag"] != apple.received[3]["tag"]
        add(db, "run_failed", reason="private failure")
        poll(push)
        assert apple.received[-1]["title"] == "later: Run failed"
        handin = receive_handin(db, "private hand-in", "test", b"private brief", [], [])
        before = db.max_seq()
        poll(push)
        assert apple.received[-1]["open"] == {"project": "later", "screen": "handin", "id": handin}
        assert "private" not in json.dumps(apple.received)
        assert db.max_seq() == before
        assert store.revoke(device)
        add(db, packet="pkt_xx")
        assert not push.watches()
        poll(push)
        assert len(apple.received) == 6


def test_restart_and_replacement_seed_existing_work(mini, apple, monkeypatch):
    push, device = register(client_store.ClientStore(), apple)
    monkeypatch.setitem(client_push.GROUP, "work", 0)
    with closing(Store(mini[0].db_path)) as db:
        add(db)
        client_service._observe(push.store)
        asyncio.run(push.scan(startup=True))
        poll(push)
        assert not apple.received
        add(db, packet="pkt_bb")
        poll(push)
        assert [n["open"]["id"] for n in apple.received] == ["pkt_bb"]
    mini[0].db_path.rename(mini[0].db_path.with_suffix(".retired"))
    with closing(Store(mini[0].db_path)) as db:
        add(db)
        poll(push)
        push.unsubscribe(device)
        add(db, packet="pkt_bb")
        push.subscribe(device, apple.data)
        poll(push)
        assert len(apple.received) == 1
        add(db, packet="pkt_cc")
        poll(push)
        assert apple.received[-1]["open"]["id"] == "pkt_cc"


def test_work_between_project_discovery_and_first_delivery_poll(mini, apple, monkeypatch):
    push, _ = register(client_store.ClientStore(), apple)
    monkeypatch.setitem(client_push.GROUP, "work", 0)
    new = project("new")
    client_service._observe(push.store)
    with closing(Store(new.db_path)) as db:
        add(db)
        poll(push)
        poll(push)
    assert [n["open"] for n in apple.received] == [{"screen": "packet", "project": "new", "id": "pkt_ab"}]


def test_recheck_after_connection_retries_and_expiry(mini, apple, monkeypatch):
    store = client_store.ClientStore()
    push, device = register(store, apple)
    monkeypatch.setitem(client_push.GROUP, "work", 0)
    monkeypatch.setattr(client_push, "BACKOFF", (0, 0))
    with closing(Store(mini[0].db_path)) as db:
        add(db)
        apple.on_connect = lambda: add(db, "packet_no_go")
        poll(push)
        assert not apple.received
        apple.on_connect = lambda: None
        apple.codes.extend([TimeoutError("subscription error"), 503, 429])
        add(db, "tension_opened", "ten_q", title="question", body="private")
        for _ in range(5):
            poll(push)
        assert len(apple.received) == 3 and len({n["tag"] for n in apple.received}) == 1
        assert apple.received[0]["title"] == "alpha: Shaper question"
        add(db, packet="pkt_xx")
        monkeypatch.setitem(client_push.LIFETIME, "work", 0)
        poll(push)
        poll(push)
        assert len(apple.received) == 3
        monkeypatch.setitem(client_push.LIFETIME, "work", 120)
        apple.on_connect = lambda: push.unsubscribe(device)
        add(db, packet="pkt_yy")
        poll(push)
        assert len(apple.received) == 3


def test_slow_push_does_not_block_reads_or_writes(phone, mini, apple, monkeypatch):
    device, _, _ = pair(phone)
    store = client_store.ClientStore()
    store.set_write(device, True)
    entered, release = threading.Event(), threading.Event()

    def slow():
        entered.set()
        release.wait(10)
    apple.on_connect = slow
    monkeypatch.setattr(client_push, "POLL", .05)
    monkeypatch.setitem(client_push.GROUP, "work", 0)
    phone.post("push/subscribe", headers=HEADERS, json=apple.data).raise_for_status()
    try:
        with closing(Store(mini[0].db_path)) as db:
            seq = add(db)
        assert entered.wait(6)
        assert phone.get("projects/alpha/work").is_success
        assert phone.post("projects/alpha/packets/pkt_ab/decision", headers=HEADERS, json={
            "action": "no-go", "seen_through": seq, "confirmed": True, "request_id": "decline"}).is_success
    finally:
        release.set()
    assert not apple.received


def test_chat_identities_visibility_and_live_grants(mini, apple, monkeypatch):
    from uuid import uuid4

    from shape_manipulator import chief_attach

    store = client_store.ClientStore()
    push, device = register(store, apple)
    monkeypatch.setitem(client_push.GROUP, "work", 0)
    monkeypatch.setitem(client_push.GROUP, "chat", 0)
    home = mini[0].instance_dir
    (home / chief_attach.SOCKET).touch()
    queries = []
    status = {"type": "client_alerts", "stream": str(uuid4()), "active": False, "viewer": None}

    def ask(path, kind, **kwargs):
        queries.append((path, kind))
        return status

    def permission():
        status["items"] = [{"kind": "permission", "id": str(uuid4()), "at": time.time(),
                            "viewer": None, "active": False}]

    monkeypatch.setattr(chief_attach, "query", ask)
    permission()
    with closing(Store(mini[0].db_path)) as db:
        add(db)
    poll(push)
    assert not queries and apple.received.pop()["title"] == "alpha: Proposal to decide"
    store.set_chat(device, True)
    poll(push)
    assert not apple.received and queries == [(home, "client_alerts")]
    # A new identity at the same pending count remains eligible.
    permission()
    poll(push)
    poll(push)
    assert len(apple.received) == 1
    permission()
    asyncio.run(push.scan(startup=True))
    poll(push)
    assert len(apple.received) == 1
    with store._connect() as db:
        grant = db.execute("SELECT grant_id FROM chat_grants").fetchone()[0]
    permission()
    status["viewer"] = grant  # Own chat, even after the activity lease expired.
    poll(push)
    status["viewer"] = None
    poll(push)
    assert len(apple.received) == 1
    # Resolved or displaced during TLS setup. Check again before posting.
    permission()
    apple.on_connect = lambda: status.update(items=[])
    poll(push)
    assert len(apple.received) == 1
    permission()
    apple.on_connect = lambda: status.update(active=True)
    poll(push)
    status["active"] = False
    poll(push)
    assert len(apple.received) == 1
    permission()
    apple.on_connect = lambda: store.set_chat(device, False)
    poll(push)
    store.set_chat(device, True)
    apple.on_connect = lambda: None
    poll(push)
    assert len(apple.received) == 1
    permission()
    poll(push)
    assert len(apple.received) == 2
    assert all(n["title"] == "alpha: Chief needs permission" for n in apple.received)
