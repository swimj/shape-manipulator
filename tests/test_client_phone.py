"""Browser and native authentication must remain separate even on one Serve host."""

import json
import time
from contextlib import closing
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from shape_manipulator import agents, chief_events, client_phone, client_service, client_store
from shape_manipulator.store import Store
from test_client_service import mini

HOST = "mini.tail.ts.net"
ORIGIN = "https://" + HOST
PREFIX = "/v1/phone/"
DECIDE = "projects/alpha/packets/pkt_open/decision"
GO = {"action": "go", "seen_through": 7, "request_id": "r", "confirmed": True}


@pytest.fixture
def phone(mini, monkeypatch):
    monkeypatch.setattr(agents, "wake_after", lambda *a: None)
    bind = client_service.Settings(serve_host=HOST)
    with TestClient(client_service.application(bind), base_url=ORIGIN + PREFIX) as client:
        shell = client.get(ORIGIN, headers={"Sec-Fetch-Site": "none"})
        assert shell.status_code == 200
        client.headers.update({"Sec-Fetch-Site": "same-origin", "X-Sm-Phone": shell.headers["x-sm-build"]})
        yield client


def pair(phone):
    registry = client_store.ClientStore()
    code = registry.pair("Phone")
    response = phone.post("pair", headers={"Origin": ORIGIN}, json={"code": code})
    assert response.status_code == 200
    assert set(response.json()) == {"device_id"}
    device = response.json()["device_id"]
    phone.headers["x-sm-device"] = device
    return device, code, response


def test_shell_and_build_pinning(phone, monkeypatch, tmp_path):
    for path in ("/", "/app.webmanifest", "/icon.png"):
        response = phone.get(ORIGIN + path)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.headers["cross-origin-resource-policy"] == "same-origin"
        assert phone.get(ORIGIN + path, headers={"Origin": "null"}).status_code == 403
        assert phone.get(ORIGIN + path, headers={"Host": "127.0.0.1:8736"}).status_code == 403
    shell = phone.get(ORIGIN)
    csp = shell.headers["content-security-policy"]
    for directive in ("default-src 'none'", "base-uri 'none'", "script-src 'sha256-", "style-src 'sha256-",
                      "frame-ancestors 'none'", "form-action 'none'", "connect-src 'self'"):
        assert directive in csp
    assert "unsafe-" not in csp and "<script src" not in shell.text
    assert "alpha" not in shell.text
    assert phone.get(ORIGIN + "/app.webmanifest").json()["display"] == "standalone"
    assert phone.get(ORIGIN + "/icon.png").content.startswith(b"\x89PNG")
    for path in client_phone.FILES.iterdir():
        (tmp_path / path.name).write_bytes(path.read_bytes())
    monkeypatch.setattr(client_phone, "FILES", tmp_path)
    with (tmp_path / "views.js").open("a") as js:
        js.write("// new release")
    with TestClient(client_service.application(client_service.Settings(serve_host=HOST)), base_url=ORIGIN) as new:
        assert new.get("/").headers["x-sm-build"] != shell.headers["x-sm-build"]
        response = new.get(PREFIX + "projects", headers=phone.headers)
        assert response.status_code == 409 and response.json()["error"] == "app_updated"


def test_phone_cookie_and_native_bearer_are_disjoint(phone, tmp_path):
    registry = client_store.ClientStore()
    expired = registry.pair("Expired")
    with registry._connect() as db:
        db.execute("UPDATE codes SET expires='2000-01-01'")
    for value in ("invalid", expired):
        r = phone.post("pair", headers={"Origin": ORIGIN}, json={"code": value})
        assert r.status_code == 401 and r.json()["error"] == "invalid_code"
    device, code, response = pair(phone)
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("__Host-sm=") and "Domain" not in cookie
    for attribute in ("HttpOnly", "Secure", "Max-Age=31536000", "SameSite=strict", "Path=/"):
        assert attribute in cookie
    token = phone.cookies[client_phone.COOKIE]
    assert client_store.bearer_hash("Bearer " + token) is None
    assert token not in response.text and response.headers["cache-control"] == "no-store"
    assert phone.post("pair", headers={"Origin": ORIGIN}, json={"code": code}).status_code == 401
    assert phone.get("projects").json()["can_write"] is False
    assert phone.post(DECIDE, json=GO, headers={"Origin": ORIGIN}).status_code == 403
    assert registry.set_write(device, True)
    assert phone.get("projects").json()["can_write"] is True
    native = registry.exchange(registry.pair("Mac"))
    bearer = {"Authorization": "Bearer " + native["token"]}
    assert phone.get("projects", headers=bearer).status_code == 403
    assert phone.get("projects", headers={"Cookie": "__Host-sm=" + native["token"]}).status_code == 401
    assert phone.get("projects", headers={"Cookie": f"__Host-sm={token}; __Host-sm={token}"}).status_code == 401
    for stem in ("settings", "wiki", "chief", "snapshot", "merges"):
        assert phone.get("projects/alpha/" + stem).status_code == 404
    for path, action in ((DECIDE, "rebase"), (DECIDE, "urgent"), ("projects/alpha/settings", "go")):
        assert phone.post(path, headers={"Origin": ORIGIN}, json={**GO, "action": action}).status_code == 400
    assert phone.post("sign-out", headers={"Origin": ORIGIN, "X-Sm-Device": "other"}, json={}).status_code == 401
    out = phone.post("sign-out", headers={"Origin": ORIGIN}, json={})
    assert out.status_code == 200 and "Max-Age=0" in out.headers["set-cookie"]
    assert phone.get("projects", headers={"Cookie": "__Host-sm=" + token}).status_code == 401
    assert registry.devices()[0]["revoked"]
    phone.headers.clear()
    assert phone.get(ORIGIN + "/v1/projects", headers=bearer).status_code == 200
    assert phone.get(ORIGIN + "/v1/projects", headers={**bearer, "Origin": ORIGIN}).status_code == 403
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert all(value.encode() not in path.read_bytes() for value in (code, token))


def test_cross_site_requests_cannot_read_pair_or_change(phone):
    registry = client_store.ClientStore()
    device, _, _ = pair(phone)
    assert registry.set_write(device, True)
    assert registry.set_chat(device, True)
    code = registry.pair("Unused")
    base = dict(phone.headers)
    phone.headers.clear()
    same = {**base, "origin": ORIGIN}
    bad = [
        {},
        {k: v for k, v in same.items() if k != "x-sm-phone"},
        {k: v for k, v in same.items() if k != "sec-fetch-site"},
        *({**same, "sec-fetch-site": site} for site in ("same-site", "cross-site", "none")),
        *({**same, "origin": value} for value in ("null", "", "https://other.tail.ts.net", "https://outside.test",
                                                  "http://" + HOST, ORIGIN + ":1234", ORIGIN + ".evil.test")),
        {**same, "host": "127.0.0.1:8736", "x-forwarded-host": HOST, "x-forwarded-proto": "https"},
        {**same, "host": "other.tail.ts.net", "tailscale-user-login": "Justin"},
        [*same.items(), ("origin", ORIGIN)],
        [*same.items(), ("sec-fetch-site", "same-origin")],
        [*same.items(), ("host", HOST), ("host", HOST)],
    ]
    for headers in bad:
        for path in ("projects", "projects/alpha/work", "updates", "projects/alpha/chat"):
            response = phone.get(path, headers=headers)
            assert response.status_code == 403 and "access-control-allow-origin" not in response.headers
    for path, body in (("pair", {"code": code}), ("sign-out", {}), (DECIDE, GO),
                       ("projects/alpha/chat/attach", {"mode": "start"})):
        for headers in [*bad, base]:  # Even a same-origin POST with missing Origin fails closed.
            assert phone.post(path, json=body, headers=headers).status_code == 403
        for mime in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            for origin, status in (("https://other.tail.ts.net", 403), (ORIGIN, 415)):
                response = phone.post(path, content=json.dumps(body),
                                      headers={**same, "content-type": mime, "origin": origin})
                assert response.status_code == status
        assert phone.post(path, data=body, headers={"Origin": "https://other.tail.ts.net"}).status_code == 403
        preflight = phone.options(path, headers={"Origin": "https://other.tail.ts.net",
                                                "Access-Control-Request-Headers": "X-Sm-Phone"})
        assert preflight.status_code == 405 and "access-control-allow-origin" not in preflight.headers
    assert phone.post(ORIGIN + "/v1/pair", json={"code": code}, headers=same).status_code == 403
    assert registry.exchange(code)
    assert phone.get("projects", headers=base).status_code == 200  # Browser GET without Origin.
    packet = phone.get("projects/alpha/packets/pkt_open", headers=same).json()
    assert packet["state"] == "proposed" and packet["reasoning_effort"] == "medium"


def test_phone_chat_grant_and_receipt_only_retry(phone, monkeypatch):
    from shape_manipulator import client_chat

    device, _, _ = pair(phone)
    registry = client_store.ClientStore()
    path = "projects/alpha/chat"
    phone.headers["origin"] = ORIGIN
    assert not phone.get("projects").json()["can_chat"]
    assert phone.get(path).json() == {"error": "chat_forbidden"}
    assert phone.post(path + "/attach", json={"mode": "start"}).status_code == 403
    assert registry.set_chat(device, True)
    access = phone.get("projects").json()
    assert access["can_chat"] and not access["can_write"]
    assert phone.get(path).json() == {"type": "status", "running": False}
    assert phone.post(path + "/attach", json={}, headers={"X-Sm-Device": "other"}).status_code == 401
    replay = {"X-Sm-Replay": "1"}
    assert phone.post(path + "/attach", json={"mode": "start"}, headers=replay).status_code == 400
    sent = []

    async def deliver(self, frame, payload):
        sent.append(frame)
        return {"outcome": "delivered"}

    monkeypatch.setattr(client_chat.Chat, "exchange", deliver)
    data = {"stream": str(uuid4()), "lease": str(uuid4()), "request_id": "missed", "text": "hello"}
    send = path + "/message"
    missed = phone.post(send, json=data, headers=replay)
    assert missed.status_code == 409 and missed.json() == {"error": "request_not_received"}
    assert phone.post(send, json=data).json() == missed.json()
    assert not sent
    late = {"X-Sm-Deliver-By": "1"}
    data["request_id"] = "late"
    assert phone.post(send, json=data, headers=late).json() == {"error": "delivery_expired"}
    assert phone.post(send, json=data, headers=replay).json() == {"error": "delivery_expired"}
    assert phone.post(send, json=data, headers={**late, **replay}).status_code == 400
    assert not sent
    data["request_id"] = "received"
    assert phone.post(send, json=data).json() == {"delivered": True}
    assert phone.post(send, json=data, headers=replay).json() == {"delivered": True}
    assert len(sent) == 1
    assert sent[0]["phone"] is True
    assert registry.set_chat(device, False)
    assert phone.post(send, json=data, headers=replay).status_code == 403
    assert phone.get("projects/alpha/work").status_code == 200


def test_timed_phone_decision_checks_displayed_history_and_deadline_before_admission(phone, mini):
    device, _, _ = pair(phone)
    assert client_store.ClientStore().set_write(device, True)
    phone.headers["origin"] = ORIGIN
    detail = phone.get(DECIDE.removesuffix("/decision"), headers={"X-Sm-History": "1"}).json()
    data = {**GO, "seen_through": detail["through_seq"], "history_id": detail["history_id"],
            "device_id": device, "deliver_by": int(time.time() * 1000) + 300_000}
    with closing(Store(mini[0].db_path)) as db:
        for error, override in (("delivery_expired", {"deliver_by": 1}), ("history_changed", {"history_id": "0" * 32})):
            late = {**data, **override, "request_id": error}
            assert phone.post(DECIDE, json=late).json() == {"error": error}
            assert phone.post(DECIDE, json=late, headers={"X-Sm-Replay": "1"}).json() == {"error": error}
        assert phone.post(DECIDE, json={**data, "device_id": "wrong"}).status_code == 401
        for action in ("land", "cancel-landing"):
            assert phone.post(DECIDE, json={**data, "action": action}).status_code == 400
        assert db.max_seq() == detail["through_seq"]
        assert phone.post(DECIDE, json=data).json()["state"] == "approved"
        assert db.max_seq() == detail["through_seq"] + 1


def test_current_work_and_full_text(phone, mini):
    pair(phone)
    alpha, _ = mini
    with closing(Store(alpha.db_path)) as db:
        before = db.get_cursor("chief:status")
        def add(kind, subject, **fields):
            return db.append(kind, actor="test", subject=subject, payload=fields).seq

        long = "More text. " * 180 + "Final question?"
        add("packet_proposed", "pkt_aa", handle="aa", title="Review", body_md="## Scope\n- [x] done",
            rationale="Full rationale", execution="handoff")
        stop = add("run_blocked", "pkt_aa", question=long)
        add("tension_opened", "ten_link", packet_id="pkt_aa", blocked_seq=stop, title="Same question")
        add("tension_opened", "ten_other", title="New question", body=long)
        add("packet_proposed", "pkt_bb", handle="bb", title="Blocked")
        add("run_blocked", "pkt_bb")
        for i in range(220):
            add("handin_received", f"hin_{i}", summary="Hand-in", source="Owner", body="Private body")
        work = phone.get("projects/alpha/work").json()
        mac = chief_events.notice_page(alpha, db.max_seq(), 1)
        assert work["attention"] == mac["attention"] and work["attention"]
        assert [r["seq"] for r in work["needs_you"]] == [r["seq"] for r in mac["needs_you"]]
        assert len(work["needs_you"]) > 200 and "Same question" not in str(work)
        assert "Private body" not in str(work) and "Final question?" in str(work)
        detail = phone.get("projects/alpha/packets/pkt_aa").json()
        assert detail["question"] == long and "Full rationale" in str(detail["rationale"])
        assert detail["through_seq"] == work["through_seq"] == db.max_seq()
        assert db.get_cursor("chief:status") == before


def test_stale_and_receipt_only_recovery(phone, mini):
    device, _, _ = pair(phone)
    registry = client_store.ClientStore()
    assert registry.set_write(device, True)
    phone.headers["origin"] = ORIGIN
    alpha, _ = mini
    replay = {"X-Sm-Replay": "1"}
    with closing(Store(alpha.db_path)) as db:
        seq = db.max_seq()
        db.append("packet_revised", actor="shaper", subject="pkt_open", payload={"body_md": "Changed"})
        assert phone.post(DECIDE, json={**GO, "seen_through": seq}).json()["error"] == "stale_packet"
        data = {**GO, "seen_through": db.max_seq(), "request_id": "new"}
        # When the initial POST never arrived, a reload must not start work.
        missed = phone.post(DECIDE, json=data, headers=replay)
        assert missed.status_code == 409 and missed.json()["error"] == "request_not_received"
        assert phone.post(DECIDE, json=data).json() == missed.json()
        assert db.max_seq() == seq + 1
        data.update(action="no-go", request_id="confirmed", note="Hold off")
        saved = phone.post(DECIDE, json=data)
        assert saved.json()["state"] == "rejected"
        assert phone.post(DECIDE, json=data, headers=replay).json() == saved.json()
        assert db.max_seq() == seq + 2 and db.events()[-1].payload["note"] == "Hold off"
        assert db.verify() == []
