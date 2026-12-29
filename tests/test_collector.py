"""An authenticated HTTPS app, fetched Git declaration and disposable sm instance."""

import ipaddress
import json
import sqlite3
import ssl
import subprocess
import threading
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from PIL import Image

from shape_manipulator import agents, chief_digest, chief_events, cli, collector, config, diagnostics, handin_files
from shape_manipulator.core import HANDIN_BODY_BYTES, HandleError, receive_handin
from shape_manipulator.overview import snapshot
from test_diagnostics import CHIEF, TOKEN, declaration, publish
from test_research_threads import instance


def tls_server(tmp_path, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    host = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(host).issuer_name(host).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(minutes=10)).add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    path = tmp_path / "site.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(path)
    # Trust the test certificate only inside this fixture's isolated HTTP children.
    run = subprocess.run

    def trusted(argv, **kwargs):
        if "shape_manipulator.diagnostic_http" in argv:
            assert kwargs["env"] == {} and TOKEN not in str(argv)
            kwargs["env"] = {"SSL_CERT_FILE": str(path)}
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", trusted)
    monkeypatch.setenv("HTTPS_PROXY", "https://127.0.0.1:1")
    return tls


class App(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, data):
        self.send_response(status, TOKEN)
        self.send_header("Content-Length", str(len(data)))
        if status == 302:
            self.send_header("Location", "/followed/" + TOKEN)
        self.end_headers()
        with suppress(OSError):
            self.wfile.write(data)

    def check(self):
        app = self.server
        app.requests.append((self.command, self.path))
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            self.reply(403, TOKEN.encode())
            return False
        # A writer can enter during every read, binary transfer and confirm.
        with closing(sqlite3.connect(app.cfg.db_path, timeout=0)) as db:
            db.execute("BEGIN IMMEDIATE")
            if self.command == "POST":
                app.saved = {row[0] for row in db.execute(
                    "SELECT json_extract(payload, '$.entry_id') FROM events WHERE kind='handin_received'")}
        if self.path in app.fixed:
            self.reply(*app.fixed[self.path])
            return False
        return True

    def do_GET(self):
        if not self.check():
            return
        app = self.server
        if self.path == "/entries":
            entries = [e for e in app.entries if not isinstance(e, dict) or e.get("id") not in app.confirmed]
            page = json.dumps({"entries": entries[:20]}, ensure_ascii=False)
            self.reply(200, page.encode(errors="backslashreplace"))  # Escape lone surrogates.
        else:
            self.reply(404, TOKEN.encode())

    def do_POST(self):
        if not self.check():
            return
        app = self.server
        assert self.path == "/confirm" and self.headers.get_content_type() == "application/json"
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        ids = message["ids"]
        assert set(message) == {"ids"} and ids and set(ids) <= app.saved
        app.confirmations.append(ids)
        app.confirmed.update(ids)
        if not app.lose_reply:
            self.reply(204, b"")


def routes(origin):
    return f"""
[reports]
kind = "collection"
read = "{origin}/entries"
confirm = "{origin}/confirm"
credential = "stats"
"""


def enable(app, names=None, bindings=None):
    with config.edit_config(app.cfg.instance_dir / "config.toml") as doc:
        doc["diagnostics"] = {"declaration": "endpoints.toml", "origins": bindings or {app.origin: ["stats"]}}
        if names is not None:
            doc["diagnostics"]["collections"] = names
    app.cfg = config.load()


@pytest.fixture
def app(instance, tmp_path, monkeypatch):
    cfg, core = instance
    with ThreadingHTTPServer(("127.0.0.1", 0), App) as server:
        server.socket = tls_server(tmp_path, monkeypatch).wrap_socket(server.socket, server_side=True)
        server.origin = f"https://127.0.0.1:{server.server_port}"
        server.cfg, server.core = cfg, core
        server.requests, server.entries, server.confirmations = [], [], []
        server.confirmed = set()
        server.lose_reply = False
        image = BytesIO()
        Image.new("RGB", (12, 9), "green").save(image, "JPEG")
        server.fixed = {"/image": (200, image.getvalue()), "/visits": (200, b"7")}
        publish(cfg, routes(server.origin) + declaration(server.origin + "/visits"))
        enable(server, ["reports"])
        token = cfg.instance_dir / diagnostics.TOKEN_FILE
        token.touch(mode=0o600)
        token.write_text(f'stats = "{TOKEN}"')
        thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def entry(key, *urls, **fields):
    return {"id": key, "summary": f"Observation {key}", "body": "Look here",
            "at": "2026-12-28T21:14:03Z", "attachments": [{"url": url, "type": "image/jpeg"} for url in urls],
            **fields}


def receipts(app):
    return app.core.store.events(kinds=["handin_received"])


def state(app):
    row, = app.core.status(CHIEF, peek=True)["collections"]
    return row


def inbox(app):
    return chief_events.notice_page(app.cfg, 0, 20, waiting_only=True)["needs_you"]


def test_image_receipt_inbox_status_and_late_arrival(app, capsys):
    assert state(app)["last_success"] is None
    app.entries = [entry("142", "/image")]
    assert cli.main(["collect"]) == 0
    assert app.requests == [("GET", "/entries"), ("GET", "/image"), ("POST", "/confirm"), ("GET", "/entries")]
    assert app.confirmations == [["142"]]
    receipt, = receipts(app)
    assert (receipt.payload["collection"], receipt.payload["entry_id"]) == ("reports", "142")
    notice, = inbox(app)
    assert notice["kind"] == "handin_received" and notice["reference"] == receipt.subject
    assert "reports" in notice["detail"] and app.origin in notice["detail"]
    brief = app.core.handin_get(CHIEF, receipt.subject)
    assert brief["body"] == "Look here" and "142" in brief["refs"][0]
    file, = brief["attachments"]
    assert file["type"] == "image/jpeg" and Path(file["path"]).read_bytes() == app.fixed["/image"][1]
    assert state(app)["last_entry"] == "142" and state(app)["handin_id"] == receipt.subject
    assert state(app)["last_success"] and state(app)["problem"] is None
    assert cli.main(["status"]) == 0
    output = capsys.readouterr().out
    assert "last entry 142" in output and state(app)["last_success"] in output
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["collections"] == [state(app)]
    app.entries.insert(0, entry("141", at="2026-12-27T21:14:03Z"))
    assert cli.main(["collect"]) == 0
    assert app.confirmations == [["142"], ["141"]] and state(app)["last_entry"] == "141"
    assert len(inbox(app)) == 2 and not app.core.store.query("SELECT id FROM items")
    assert cli.main(["verify"]) == 0


@pytest.mark.parametrize("stop", ["before_save", "after_save", "after_confirm", "lost_reply"])
def test_interruptions_replay_and_review(app, stop, monkeypatch):
    app.entries = [entry("142", "/image")]
    request = diagnostics.request

    def interrupted(url, token, **kwargs):
        if stop == "after_save" and kwargs["confirm"]:
            raise KeyboardInterrupt
        reply = request(url, token, **kwargs)
        if stop == "after_confirm" and kwargs["confirm"]:
            raise KeyboardInterrupt
        return reply

    def crash(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(diagnostics, "request", interrupted)
        if stop == "before_save":
            patch.setattr(collector, "receive_handin", crash)
        if stop == "lost_reply":
            app.lose_reply = True
            assert cli.main(["collect"]) == 0
            assert state(app)["problem"]
        else:
            with pytest.raises(KeyboardInterrupt):
                collector.run_once(app.cfg, app.core.store)
    if stop == "before_save":
        assert not receipts(app) and not app.confirmed
    else:
        receipt, = receipts(app)
        app.core.handin_dismiss(CHIEF, receipt.subject, "reviewed")
        assert bool(app.confirmed) == (stop != "after_save")
    assert cli.main(["rebuild-index"]) == 0
    assert cli.main(["collect"]) == 0
    receipt, = receipts(app)
    assert app.confirmations == [["142"]] and state(app)["problem"] is None
    assert app.requests.count(("GET", "/image")) == (2 if stop == "before_save" else 1)
    # Even a stale replica listing this ID after review must only get a confirm.
    app.confirmed.clear()
    app.lose_reply = False
    assert cli.main(["collect"]) == 0
    assert receipts(app) == [receipt] and app.confirmations == [["142"], ["142"]]
    assert cli.main(["verify"]) == 0


def test_unprintable_summary_keeps_normal_delivery(app):
    emoji = "\U0001fae9"
    app.entries = [
        entry("emoji", "/image", summary=f"Before {emoji} after", body="One\n\nTwo 🙂"),
        entry("controls", summary="two\nlines\tand\x00more"),
        entry("only", summary="\x01\x02"),
    ]
    assert cli.main(["collect"]) == 0
    assert app.confirmations == [["emoji", "controls", "only"]]
    first, controls, only = receipts(app)
    expected = emoji if emoji.isprintable() else "\ufffd"
    assert first.payload["summary"] == f"Before {expected} after"
    assert first.payload["entry_at"] == app.entries[0]["at"]
    brief = app.core.handin_get(CHIEF, first.subject)
    assert brief["body"] == app.entries[0]["body"]
    image, = brief["attachments"]
    assert Path(image["path"]).read_bytes() == app.fixed["/image"][1]
    assert controls.payload["summary"] == "two\ufffdlines\ufffdand\ufffdmore"
    assert only.payload["summary"] == "\ufffd\ufffd"
    assert controls.payload["body"] == only.payload["body"] == "Look here"


def test_malformed_entries_keep_readable_fields_and_skip_downloads(app):
    app.entries = [
        entry("date", "/image", at="yesterday", summary="Original\nsummary \U0001fae9"),
        entry("long", summary="a" * 280 + "!"),
        entry("files", attachments={"url": "/image"}),
        entry("nul", body="before\0after"),
        entry("unicode", summary="a\ud800b", body="left\udfffright"),
        {"id": "missing", "at": entry("a")["at"], "body": "Still here"},
        entry("wrong", summary=["not text"]),
        entry("object", body={"private": "not text"}),
        {"id": "empty"},
        entry("valid"),
    ]
    assert cli.main(["collect"]) == 0
    assert app.confirmations == [[e["id"] for e in app.entries]]
    assert ("GET", "/image") not in app.requests and state(app)["problem"] is None
    bodies = {r.payload["entry_id"]: r.payload["body"] for r in receipts(app)}
    assert "timestamp" in bodies["date"]
    assert bodies["date"].endswith(
        "Untrusted app summary:\nOriginal\nsummary \U0001fae9\n\nUntrusted app body:\nLook here")
    assert "280" in bodies["long"] and app.entries[1]["summary"] in bodies["long"]
    assert "array" in bodies["files"] and "Observation files" in bodies["files"]
    for key in ("date", "files"):
        assert "not collected" in bodies[key]
    for key in ("date", "long", "files", "wrong"):
        assert "Look here" in bodies[key]
    assert "NUL" in bodies["nul"] and "before\ufffdafter" in bodies["nul"]
    assert "UTF-8" in bodies["unicode"] and "left\ufffdright" in bodies["unicode"]
    assert "a\ufffdb" in bodies["unicode"]
    assert "summary" in bodies["missing"] and "Still here" in bodies["missing"]
    assert "Observation object" in bodies["object"] and "not text" not in str(bodies)
    assert "timestamp" in bodies["empty"] and bodies["valid"] == "Look here"
    assert app.core.store.verify() == []


def test_malformed_entry_requires_durable_save_before_confirmation(app, monkeypatch):
    app.entries = [entry("retry", "/image", summary="x" * HANDIN_BODY_BYTES)]

    def fail(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(handin_files, "publish", fail)
        assert cli.main(["collect"]) == 0
    assert "save" in state(app)["problem"] and not receipts(app) and not app.confirmations
    assert cli.main(["collect"]) == 0
    receipt, = receipts(app)
    full, = app.core.handin_get(CHIEF, receipt.subject)["attachments"]
    saved = Path(full["path"]).read_text()
    assert app.entries[0]["summary"] in saved and "Look here" in saved
    assert "not collected" in receipt.payload["body"]
    app.confirmed.clear()
    assert cli.main(["collect"]) == 0
    assert receipts(app) == [receipt] and app.confirmations == [["retry"], ["retry"]]
    assert ("GET", "/image") not in app.requests


def test_malformed_missing_id_and_broken_files_do_not_block_others(app, capsys):
    app.fixed["/temporary"] = (503, TOKEN.encode())
    app.fixed["/broken"] = (500, b"")
    app.entries = [entry("bad", summary=""), {}, entry("missing", "/gone"),
                   entry("retry", "/temporary"), entry("broken", "/broken", "/image"), entry("later")]
    assert cli.main(["collect"]) == 0
    assert app.confirmations == [["bad", "missing", "later"]]
    bad, missing, later = receipts(app)
    assert "bad" in bad.payload["summary"] and "summary" in bad.payload["body"]
    assert "Missing attachment 1" in missing.payload["body"] and "404" in missing.payload["body"]
    assert "usable id" in state(app)["problem"] and later.payload["entry_id"] == "later"
    assert cli.main(["status"]) == 0 and "usable id" in capsys.readouterr().out
    app.fixed["/temporary"] = app.fixed["/image"]
    assert cli.main(["rebuild-index"]) == cli.main(["collect"]) == 0
    assert app.confirmations[-1] == ["retry"] and receipts(app)[-1].payload["attachments"]
    assert cli.main(["collect"]) == 0
    assert app.confirmations[-1] == ["broken"]
    broken = receipts(app)[-1]
    assert "Missing attachment 1" in broken.payload["body"] and len(broken.payload["attachments"]) == 1
    assert app.requests.count(("GET", "/broken")) == 3
    assert app.requests.count(("GET", "/gone")) == 1
    assert len(receipts(app)) == 5 and state(app)["notice_seq"]
    assert all(event["kind"] == "handin_received" for event in snapshot(app.cfg)["events"])
    app.entries.remove({})
    assert cli.main(["collect"]) == 0 and state(app)["problem"] is None
    assert cli.main(["verify"]) == 0


def test_retry_budget_per_file(app):
    app.entries = [entry("1", "/a", "/b", "/never")]
    app.fixed["/never"] = (500, b"")
    app.fixed["/a"], app.fixed["/b"] = (503, b""), app.fixed["/image"]
    assert cli.main(["collect"]) == 0
    app.fixed["/b"] = (503, b"")
    assert cli.main(["collect"]) == 0
    app.fixed["/a"] = app.fixed["/image"]
    assert cli.main(["collect"]) == 0 and not app.confirmed
    app.fixed["/b"] = app.fixed["/image"]
    assert cli.main(["collect"]) == 0 and app.confirmations == [["1"]]
    receipt, = receipts(app)
    assert len(receipt.payload["attachments"]) == 2 and state(app)["problem"] is None
    assert "Missing attachment 3" in receipt.payload["body"]
    assert app.requests.count(("GET", "/never")) == collector.FILE_ATTEMPTS


def test_multi_page_backlog_and_run_cap(app):
    count = 20 * collector.MAX_PAGES
    app.entries = [entry(str(i)) for i in range(count + 23)]
    assert cli.main(["collect"]) == 0
    assert len(receipts(app)) == count and len(app.confirmations) == collector.MAX_PAGES
    assert cli.main(["collect"]) == 0
    assert [key for page in app.confirmations for key in page] == [e["id"] for e in app.entries]
    assert len(receipts(app)) == count + 23 and app.requests[-1] == ("GET", "/entries")
    assert app.core.store.verify() == []


def test_one_notice_until_recovery_then_rearm(app, capsys):
    assert cli.main(["collect"]) == 0
    last = state(app)["last_success"]
    app.fixed["/entries"] = (503, TOKEN.encode())
    store = app.core.store
    for _ in range(collector.NOTICE_AFTER - 1):
        assert cli.main(["collect"]) == 0
        assert not inbox(app)
    assert state(app)["last_success"] == last and "503" in state(app)["problem"]
    assert cli.main(["status"]) == 0 and "503" in capsys.readouterr().out
    assert cli.main(["collect"]) == 0
    alert, = inbox(app)
    assert alert["title"] == "reports" and alert["seq"] == state(app)["notice_seq"]
    assert "503" in alert["detail"]
    assert cli.main(["rebuild-index"]) == cli.main(["collect"]) == 0
    assert inbox(app) == [alert]
    assert sum(bool(e.payload.get("notify")) for e in store.events()) == 1
    assert len(chief_events.notices(store, 0, store.max_seq())) == 1
    assert "App collection problem" in chief_digest.digest(store.conn, 0, store.max_seq(), "test")
    assert not chief_digest.digest(store.conn, alert["seq"], store.max_seq(), "test")
    del app.fixed["/entries"]
    assert cli.main(["collect"]) == 0
    assert not inbox(app) and not chief_events.notices(store, 0, store.max_seq())
    assert not chief_digest.digest(store.conn, 0, store.max_seq(), "test")
    assert state(app)["problem"] is None and state(app)["last_success"] > last
    app.fixed["/entries"] = (403, TOKEN.encode())
    for _ in range(collector.NOTICE_AFTER):
        assert cli.main(["collect"]) == 0
    again, = inbox(app)
    assert again["seq"] > alert["seq"] and "403" in again["detail"]
    before = list(app.requests)
    enable(app, [])
    assert cli.main(["collect"]) == 0
    assert app.requests == before and not inbox(app)
    assert cli.main(["verify"]) == 0


def test_approval_revocation_lock_and_no_diagnostic_alias(app, monkeypatch):
    enable(app)
    assert cli.main(["collect"]) == 0 and not app.requests
    assert not app.core.store.events()
    alias = declaration(app.origin + "/entries").replace("[activity]", "[alias]")
    other = declaration(app.origin + "/confirm").replace("[activity]", "[other]")
    publish(app.cfg, routes(app.origin) + alias + other + declaration(app.origin + "/visits"))
    listing = app.core.diagnostic_list(CHIEF)
    assert [e["endpoint"] for e in listing] == ["activity"]
    assert "/entries" not in str(listing) and "/confirm" not in str(listing)
    for name in ("reports", "alias", "other"):
        with pytest.raises(HandleError, match="Undeclared"):
            app.core.diagnostic_call(CHIEF, name)
    assert not app.requests
    assert app.core.diagnostic_call(CHIEF, "activity")["body"] == "7"
    app.requests.clear()
    app.entries = [entry("1")]
    enable(app, ["reports"], {app.origin: []})
    assert cli.main(["collect"]) == 0 and "credential" in state(app)["problem"] and not app.requests
    enable(app, ["reports"])
    with agents.locked(app.cfg.instance_dir, "collect-reports"):
        assert cli.main(["collect"]) == 0 and not app.requests
    assert cli.main(["collect"]) == 0 and app.confirmed == {"1"}
    app.entries.append(entry("2", "/image"))
    app.requests.clear()
    enable(app, [])
    assert cli.main(["collect"]) == 0 and not app.requests
    enable(app, ["reports"])
    request = diagnostics.request

    def revoke(*args, **kwargs):
        reply = request(*args, **kwargs)
        enable(app, [])
        return reply

    with monkeypatch.context() as patch:
        patch.setattr(diagnostics, "request", revoke)
        assert cli.main(["collect"]) == 0
    assert app.requests == [("GET", "/entries")] and app.confirmed == {"1"}
    enable(app, ["reports"])
    assert cli.main(["collect"]) == 0
    assert app.confirmations == [["1"], ["2"]] and len(receipts(app)) == 2
    assert state(app)["problem"] is None
    for invalid in ("reports", ["reports", "reports"], [42], ["../bad"]):
        with pytest.raises(ValueError, match="collection"):
            diagnostics.validate_settings({**app.cfg.diagnostics, "collections": invalid})


def test_independent_lists_and_fetched_declaration_change(app, monkeypatch):
    other = routes(app.origin).replace("[reports]", "[second]").replace("/entries", "/unavailable")
    publish(app.cfg, routes(app.origin) + other)
    enable(app, ["reports", "second"])
    with agents.locked(app.cfg.instance_dir, "collect-second"):
        assert cli.main(["collect"]) == 0
    assert app.requests == [("GET", "/entries")]
    app.entries = [entry("1")]
    request = diagnostics.request

    def change_route(url, *args, **kwargs):
        reply = request(url, *args, **kwargs)
        if url == app.origin + "/entries":
            publish(app.cfg, routes(app.origin).replace("/confirm", "/different") + other)
        return reply

    with monkeypatch.context() as patch:
        patch.setattr(diagnostics, "request", change_route)
        assert cli.main(["collect"]) == 0
    assert not app.confirmed and all(method == "GET" for method, _ in app.requests)
    reports, second = app.core.status(CHIEF, peek=True)["collections"]
    assert "changed" in reports["problem"] and "404" in second["problem"]
    publish(app.cfg, routes(app.origin) + other)
    assert cli.main(["collect"]) == 0
    assert app.confirmations == [["1"]] and len(receipts(app)) == 1


def test_unsafe_destinations_and_credential_echoes(app, capsys, caplog):
    origin = app.origin
    for bad in (routes(origin).replace(origin, origin.replace("https:", "http:")),
                routes(origin).replace(origin + "/confirm", "https://example.org/confirm"),
                routes(origin).replace("/entries", "/entries?key=123")):
        publish(app.cfg, bad)
        assert cli.main(["collect"]) == 0 and state(app)["problem"]
    assert not app.requests
    publish(app.cfg, routes(origin))
    assert not app.core.diagnostic_list(CHIEF)
    app.fixed["/entries"] = (302, TOKEN.encode())
    assert cli.main(["collect"]) == 0 and "redirect" in state(app)["problem"]
    for exposed in (entry("echo", body=TOKEN), entry("bad", at=None, body=TOKEN)):
        echo = json.dumps({"entries": [entry("valid"), exposed]})
        for text in (echo, echo.replace(TOKEN, TOKEN.replace(".", r"\u002e"))):
            app.fixed["/entries"] = (200, text.encode())
            assert cli.main(["collect"]) == 0 and "withheld" in state(app)["problem"]
    assert not receipts(app) and not app.confirmed
    del app.fixed["/entries"]
    app.fixed["/echo"] = (200, b"\xff" + TOKEN.encode())
    app.fixed["/away"] = app.fixed["/confirm"] = (302, TOKEN.encode())
    app.entries = [entry("no", "https://example.org/image", "//example.org/image", "/away", "/echo",
                         origin + "/image")]
    assert cli.main(["collect"]) == 0 and "redirect" in state(app)["problem"]
    assert not app.confirmed
    receipt, = receipts(app)
    assert receipt.payload["body"].count("Missing attachment") == 4
    assert len(receipt.payload["attachments"]) == 1
    assert set(app.requests) == {("GET", p) for p in ("/entries", "/away", "/echo", "/image")} | {("POST", "/confirm")}
    del app.fixed["/confirm"]
    assert cli.main(["collect"]) == 0 and app.confirmed == {"no"} and len(receipts(app)) == 1
    assert cli.main(["status"]) == 0
    assert TOKEN not in str((app.core.store.events(), capsys.readouterr(), caplog.text, inbox(app), state(app)))
    assert TOKEN not in (app.cfg.instance_dir / "commands.jsonl").read_text()


def test_page_body_and_combined_file_limits(app):
    oversized = json.dumps({"entries": [entry("oversized")]}).encode().ljust(collector.PAGE_BYTES + 1)
    for data in (oversized, b"\xff", b"[]", json.dumps({"entries": [entry("a")] * 21}).encode()):
        app.fixed["/entries"] = (200, data)
        assert cli.main(["collect"]) == 0 and state(app)["problem"]
    assert not app.confirmed and not receipts(app)
    del app.fixed["/entries"]
    app.fixed["/big"] = (200, b"x" * handin_files.MAX_FILE_BYTES)
    app.fixed["/huge"] = (200, app.fixed["/big"][1] + b"x")
    text = "🙂" * (collector.ENTRY_BYTES // 4)
    app.entries = [entry("long", *(["/image"] * 10), body=text),
                   entry("exact", body="x" * HANDIN_BODY_BYTES),
                   entry("malformed", body=text + "!"),
                   entry("total", "/huge", "/big", "/big", "/big", "/big", body="a" * (HANDIN_BODY_BYTES + 1))]
    assert cli.main(["collect"]) == 0 and len(app.confirmed) == 4
    long, exact, malformed, total = receipts(app)
    assert len(long.payload["body"].encode()) <= HANDIN_BODY_BYTES
    assert long.payload["body"].startswith(text[:8000]) and "full-text.txt" in long.payload["body"]
    files = app.core.handin_get(CHIEF, long.subject)["attachments"]
    assert len(files) == 10 and Path(files[0]["path"]).read_text() == text
    assert "Missing 1" in long.payload["body"] and app.requests.count(("GET", "/image")) == 9
    assert "attachments" not in exact.payload and len(exact.payload["body"]) == HANDIN_BODY_BYTES
    assert "256 KiB" in malformed.payload["body"]
    assert len(malformed.payload["body"].encode()) <= HANDIN_BODY_BYTES
    assert text[:8000] in malformed.payload["body"] and "full-text.txt" in malformed.payload["body"]
    full, = app.core.handin_get(CHIEF, malformed.subject)["attachments"]
    saved = Path(full["path"]).read_text()
    assert "Observation malformed" in saved and text + "!" in saved
    assert len(total.payload["attachments"]) == 4 and total.payload["body"].count("Missing attachment") == 2
    assert sum(f["size"] for f in total.payload["attachments"]) <= handin_files.MAX_TOTAL_BYTES
    assert app.core.store.verify() == []


def test_unique_key_per_collection_and_rollback(app, monkeypatch):
    store = app.core.store
    args = (store, "Test", "App", b"Test body", [], [])
    files = [handin_files.Attachment("image.jpg", b"test")]
    first = receive_handin(*args, collection="one", entry_id="42", attachments=files)
    assert receive_handin(*args, collection="one", entry_id="42", attachments=files) == first
    assert receive_handin(*args, collection="two", entry_id="42") != first
    home = app.cfg.instance_dir
    with pytest.raises(sqlite3.IntegrityError):
        store.append("handin_received", actor="system:collector", subject="duplicate",
                     payload={"collection": "one", "entry_id": "42"})
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError()
        patch.setattr(store, "append", fail)
        with pytest.raises(OSError):
            receive_handin(*args, collection="one", entry_id="43", attachments=files)
    assert sorted((home / "handins").iterdir()) == [home / "handins" / first]
    assert not list(home.glob(".handoff-*")) and store.verify() == []


def test_private_origin_collection_saves_image_and_confirms(app):
    publish(app.cfg, routes(""))
    app.entries = [entry("142", "/image")]
    assert cli.main(["collect"]) == 0
    assert app.confirmations == [["142"]]
    receipt, = receipts(app)
    file, = app.core.handin_get(CHIEF, receipt.subject)["attachments"]
    assert Path(file["path"]).read_bytes() == app.fixed["/image"][1]
    assert app.origin in inbox(app)[0]["detail"]


def test_mixed_collection_routes_are_reserved_before_opt_in(app):
    enable(app)
    mixed = routes("").replace('"/confirm"', f'"{app.origin}/confirm"')
    alias = declaration(app.origin + "/entries").replace("[activity]", "[alias]")
    publish(app.cfg, mixed + alias + declaration("/confirm"))
    assert cli.main(["collect"]) == 0 and not app.requests
    assert not app.core.diagnostic_list(CHIEF)
    for name in ("alias", "activity"):
        with pytest.raises(HandleError, match="Undeclared"):
            app.core.diagnostic_call(CHIEF, name)
    assert not app.requests
    enable(app, ["reports"])
    app.entries = [entry("1")]
    assert cli.main(["collect"]) == 0 and app.confirmations == [["1"]]


def test_collection_paths_require_binding_and_distinct_https_routes(app, monkeypatch):
    monkeypatch.setattr(diagnostics, "request", lambda *a, **kw: pytest.fail("unexpected request"))
    for spec, reason in [
        (routes("").replace('credential = "stats"', ""), "credential"),
        (routes("").replace('"stats"', '"unknown"'), "diagnostics.origins"),
        (routes("").replace("/confirm", app.origin + "/entries"), "distinct"),
        (routes("").replace("/confirm", "https://example.org/confirm"), "same HTTPS origin"),
        (routes("").replace("/entries", "//example.org/entries"), "path"),
    ]:
        publish(app.cfg, spec)
        assert cli.main(["collect"]) == 0
        assert reason in state(app)["problem"] and app.origin not in state(app)["problem"]
    enable(app, ["reports"], {"http://127.0.0.1": ["stats"]})
    publish(app.cfg, routes(""))
    assert cli.main(["collect"]) == 0 and "HTTPS" in state(app)["problem"]


def test_moving_private_binding_stops_before_next_request(app, monkeypatch):
    publish(app.cfg, routes(""))
    app.entries = [entry("1", "/image")]
    request = diagnostics.request

    def move(url, *args, **kwargs):
        assert url == app.origin + "/entries"
        reply = request(url, *args, **kwargs)
        enable(app, ["reports"], {app.origin: [], "https://example.org": ["stats"]})
        return reply

    monkeypatch.setattr(diagnostics, "request", move)
    assert cli.main(["collect"]) == 0
    assert "changed" in state(app)["problem"]
    assert app.requests == [("GET", "/entries")] and not receipts(app)
