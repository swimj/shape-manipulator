"""Exercise the installed app in Playwright's Chromium headless shell over loopback TLS."""

import base64
import hashlib
import os
import socket
import subprocess
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from playwright.sync_api import Error, expect, sync_playwright

from shape_manipulator import agents, client_service, client_store, config
from shape_manipulator.core import receive_handin
from shape_manipulator.store import Store, utc_iso
from test_arcs import seed_arc

HOST = "mini.test.ts.net"
BRIEF = """## Goal
Let readers download a day’s field notes as one Markdown file, including entries written offline.

## Scope
- Group notes by trail and keep them in time order.
- Preserve **headings**, lists and links.
- Use `YYYY-MM-DD.md` as the file name.

## Acceptance
- [x] A day with no entries shows an empty state.
- [ ] Duplicate titles stay separate.

```
notes export --day today
```

[Export guide](https://example.org/docs)
<script>window.bad = 1</script>
![remote](https://example.org/image)
<img src="https://example.org/image">
[bad](javascript:alert(1))
"""
TITLE = "Export a day of field notes"
QUESTION = "Should a shared notebook inherit its owner’s timezone?"
SUMMARY = "Keep photo captions when importing a trail log"


def sample(name):
    cfg, _ = config.init(config.root() / name / "config.toml", project_name=name, port=8787)
    return Store(cfg.db_path)


def seed(notes, atlas):
    def ago(minutes):
        return utc_iso(datetime.now(UTC) - timedelta(minutes=minutes))

    notes.append("packet_proposed", subject="pkt_ab", actor="shaper", ts=ago(18),
                 payload={"handle": "ab", "title": TITLE, "body_md": BRIEF, "size": "M", "execution": "handoff",
                          "rationale": "Reuse the **existing exporter** to keep file formats consistent."})
    atlas.append("packet_proposed", subject="pkt_k2", actor="shaper", ts=ago(85),
                 payload={"handle": "k2", "title": "Add elevation profiles to saved routes", "execution": "handoff"})
    atlas.append("run_blocked", subject="pkt_k2", actor="dispatcher", ts=ago(14),
                 payload={"question": "Which elevation source should we use for older routes?"})
    notes.append("tension_opened", subject="ten_time", actor="shaper", ts=ago(145),
                 payload={"title": QUESTION, "body": "Context. " * 200 + "End of the question."})
    receive_handin(atlas, SUMMARY, "Import review", b"## Evidence\nCaptions are missing.\n![bad](https://example.org/x)",
                   ["Import log"], ["mobile"])


@pytest.fixture
def mini_https(tmp_path, monkeypatch):
    key, cert = tmp_path / "key", tmp_path / "cert"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={HOST}", "-keyout", key, "-out", cert], stderr=subprocess.PIPE, check=True)
    monkeypatch.setattr(agents, "wake_after", lambda *a: None)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        service = client_service.application(client_service.Settings(port=port, serve_host=HOST))

        async def app(scope, receive, send):
            async def reply(message):
                if (scope.get("path", "").endswith(("/decision", "/chat/message")) and message["type"] == "http.response.body"
                        and (tmp_path / "discard").exists()):
                    (tmp_path / "discard").unlink()
                    # Lose the JSON after the request committed.
                    return await send({**message, "body": b" " * len(message["body"])})
                await send(message)

            await service(scope, receive, reply)

        server = uvicorn.Server(uvicorn.Config(app, ssl_keyfile=key, ssl_certfile=cert, ws="none",
                                              lifespan="on", access_log=False, proxy_headers=False,
                                              log_level="warning", timeout_graceful_shutdown=2))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            yield port
        finally:
            server.should_exit = True
            thread.join(5)


@pytest.fixture
def phone(mini_https, tmp_path):
    with sync_playwright() as pw:
        # Service worker installs use Chromium's own certificate checks.
        # Trust only this fixture's temporary key for the loopback server.
        cert = x509.load_pem_x509_certificate((tmp_path / "cert").read_bytes())
        spki = cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        pin = base64.b64encode(hashlib.sha256(spki).digest()).decode()
        args = [f"--host-resolver-rules=MAP {HOST}:443 127.0.0.1:{mini_https}, MAP * ~NOTFOUND",
                "--no-proxy-server", "--ignore-certificate-errors-spki-list=" + pin]
        if os.environ.get("SM_PHONE_SINGLE_PROCESS"):
            args.extend(["--single-process", "--disable-gpu"])
        try:
            browser = pw.chromium.launch(args=args)
        except Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Install Chromium with uv run playwright install chromium --only-shell")
            raise
        page = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
                                device_scale_factor=2, color_scheme="light")
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("console", lambda msg: errors.append(msg.text) if "Content Security Policy" in msg.text else None)
        def check_url(req):
            if not req.url.startswith(f"https://{HOST}/") or "sm-device." in req.url:
                errors.append("unexpected request")

        page.on("request", check_url)
        try:
            page.goto(f"https://{HOST}/")
            yield page
            assert not errors, errors
        finally:
            browser.close()


def capture(page, title):
    if folder := os.environ.get("SM_PHONE_SCREENSHOTS"):
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            page.wait_for_function("mode => matchMedia('(prefers-color-scheme: '+mode+')').matches", arg=scheme)
            # Wait for the fixed footer to repaint in the new color scheme.
            expect(page.locator("footer")).to_be_in_viewport()
            page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
            page.screenshot(path=Path(folder) / f"phone-{title}-{scheme}.png", animations="disabled")
        page.emulate_media(color_scheme="light")


def test_phone(phone, tmp_path):
    registry = client_store.ClientStore()
    page = phone
    page.set_default_timeout(8000)

    def click(name):
        page.get_by_role("button", name=name, exact=True).click()

    def shows(text):
        expect(page.get_by_text(text, exact=False).first).to_be_visible(timeout=8000)

    def pair(code):
        page.get_by_label("Pairing code").fill(code)
        click("Sign in")

    with closing(sample("field-notes")) as notes, closing(sample("atlas")) as atlas:
        seed(notes, atlas)
        seed_arc(notes)
        notes.append("packet_proposed", subject="pkt_pa", actor="shaper",
                     payload={"handle": "pa", "title": "Print an album", "execution": "attached"})
        notes.append("run_started", subject="pkt_pa", actor="dispatcher")
        notes.append("packet_shelved", subject="pkt_pa", actor="human:chief",
                     payload={"reason": "Wait for the photo edits", "from_state": "running"})
        pair("invalid")
        shows("Invalid or expired")
        pair(registry.pair("iPhone"))
        shows(TITLE)
        shows(QUESTION)
        shows(SUMMARY)
        shows("Live")
        expect(page.get_by_text("Print an album")).to_have_count(0)
        expect(page.get_by_text("Expire shared links")).to_have_count(0)
        assert page.evaluate("document.cookie") == ""
        cookie, = page.context.cookies()
        assert cookie["httpOnly"] and cookie["secure"] and cookie["sameSite"] == "Strict"
        assert cookie["expires"] > time.time() + 86400
        assert cookie["value"] not in page.content()
        assert page.evaluate("Object.keys(localStorage)") == []
        device, = registry.devices()
        capture(page, "inbox")
        page.reload()
        shows(TITLE)
        click("Projects")
        shows("field-notes")
        shows("atlas")
        page.get_by_text("field-notes", exact=True).click()
        shows("Shelved")
        page.get_by_text("Print an album").click()
        shows("Wait for the photo edits")
        click("Back")
        page.get_by_text(TITLE).click()
        shows("Read-only")
        assert not page.get_by_role("button", name="Go", exact=True).count()
        page.get_by_text("Read-only").click()
        shows("sm client grant-write " + device["id"])
        click("Done")
        assert registry.set_write(device["id"], True)
        shows("No-go")
        capture(page, "packet")
        shows("existing exporter")
        expect(page.locator("article h2")).to_have_count(3)
        expect(page.locator("article input:checked")).to_have_count(1)
        expect(page.locator("article pre")).to_have_text("notes export --day today")
        expect(page.locator("article a[href]")).to_have_count(1)
        expect(page.locator("article img, article script")).to_have_count(0)
        assert not page.evaluate("window.bad || document.documentElement.scrollWidth > innerWidth")
        click("Go")
        shows("Agents can start running code")
        expect(page.get_by_role("dialog")).to_contain_text(TITLE)
        assert registry.set_write(device["id"], False)
        shows("Read-only")
        expect(page.get_by_role("dialog")).not_to_be_visible()
        assert registry.set_write(device["id"], True)
        click("Go")
        notes.append("packet_revised", actor="shaper", subject="pkt_ab", payload={"body_md": "New brief."})
        shows("New brief.")
        shows("Packet changed")
        expect(page.get_by_role("dialog")).not_to_be_visible()
        click("Defer")
        page.get_by_label("Note (optional)").fill("Wait for review")
        click("Confirm Defer")
        shows("Bring back")
        shows("Wait for review")
        click("Bring back")
        click("Confirm Bring back")
        shows("Saved · Proposed")
        click("Back")
        click("Projects")
        page.get_by_role("button", name="Inbox", exact=False).click()
        # A broken neighbor keeps its last known rows and cannot report all clear.
        project_file = config.root() / "atlas" / "config.toml"
        original = project_file.read_bytes()
        project_file.write_text("[broken")
        shows("Unavailable · atlas")
        shows(SUMMARY)
        page.get_by_text(QUESTION).click()
        shows("End of the question.")
        shows("Continue with Chief")
        project_file.write_bytes(original)
        expect(page.get_by_text("Unavailable · atlas")).not_to_be_visible()
        click("Needs you")
        page.get_by_text("Add elevation profiles").click()
        shows("Which elevation source")
        shows("Continue with Chief")
        click("Needs you")
        page.get_by_text(SUMMARY).click()
        shows("Captions are missing")
        click("Accept")
        page.get_by_label("Intake summary").fill("Keep captions")
        click("Confirm Accept")
        shows("Saved · Accepted")
        assert atlas.query_one("SELECT text FROM items")[0] == "Keep captions"
        click("Needs you")
        receive_handin(atlas, "Duplicate report", "Review", b"Sample", [], [])
        page.get_by_text("Duplicate report").click()
        click("Dismiss")
        expect(page.get_by_role("button", name="Confirm Dismiss")).to_be_disabled()
        page.get_by_label("Reason").fill("Already done")
        click("Confirm Dismiss")
        shows("Saved · Dismissed")
        click("Needs you")
        # A suspended Home Screen app may miss discovery, changes and removals.
        page.evaluate("dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}))")
        with closing(sample("extra")) as extra:
            extra.append("packet_proposed", actor="shaper", subject="pkt_new",
                         payload={"handle": "22", "title": "While away"})
        page.evaluate("dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
        page.get_by_text("While away").click()
        click("No-go")
        page.get_by_label("Note (optional)").fill("Already handled")
        click("Confirm No-go")
        shows("Saved · Rejected")
        shows("Already handled")
        click("Needs you")
        page.get_by_text(TITLE).click()
        shows("No-go")
        page.context.set_offline(True)
        shows("Can’t reach the mini")
        expect(page.get_by_role("button", name="Go", exact=True)).to_be_disabled()
        notes.append("packet_revised", actor="shaper", subject="pkt_ab", payload={"body_md": "After reconnect."})
        page.context.set_offline(False)
        shows("After reconnect.")
        click("Go")
        # Discard a committed response, then reload before the recovery timer.
        sent = []
        page.on("request", lambda r: sent.append(r.post_data) if r.url.endswith("/decision") else None)
        (tmp_path / "discard").touch()
        click("Confirm Go")
        shows("Reply missing")
        with page.expect_request("**/decision") as replay:
            page.reload()
        shows("Recovered result · Approved")
        assert sent == [replay.value.post_data] * 2 and replay.value.headers["x-sm-replay"] == "1"
        assert notes.query_one("SELECT count(*) FROM events WHERE kind='packet_go'")[0] == 1
        assert page.evaluate("Object.keys(localStorage)") == []
        click("Device and sign out")
        click("Sign out")
        shows("Pairing code")
        assert registry.devices()[0]["revoked"]
        pair(registry.pair("new phone"))
        shows(QUESTION)
        assert registry.revoke(registry.devices()[-1]["id"])
        shows("Access ended")
        assert not page.get_by_text(QUESTION).count()
