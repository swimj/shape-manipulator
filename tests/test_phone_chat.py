"""The Home Screen app, paired service, real host and SDK with a disposable Claude."""

import asyncio
import base64
import io
import json
import re
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from PIL import Image
from playwright.sync_api import expect

import test_chief_host
from shape_manipulator import chief_attach as wire, chief_reads, chief_supervision, client_chat, client_store
from shape_manipulator.store import Store
from test_chief_host import Client, binary, detached, instance, wait_for
from test_chief_supervision import installed
from test_client_chat import mini, serve
from test_phone_browser import (
    QUESTION, SUMMARY, TITLE, cancel_across_refresh, capture, check_warning, freeze_on_reopen,
    hide_during_warning, mini_https, phone, sample, seed,
)


@pytest.fixture(autouse=True)
def same_root(isolated_root, tmp_path, monkeypatch):
    # The client_chat fixture puts its disposable host under tmp_path.
    # Select that root before starting the HTTPS service and browser.
    monkeypatch.setenv("SM_ROOT", str(tmp_path))


def button(page, name):
    return page.get_by_role("button", name=name, exact=True)


def open_chat(page):
    button(page, "Projects").click()
    page.get_by_text("demo", exact=True).click()
    expect(page.get_by_text("Open conversation", exact=True)).to_be_visible()
    page.get_by_text("Chief", exact=True).click()


def background(page, hidden):
    event = "pagehide" if hidden else "pageshow"
    page.evaluate("event => dispatchEvent(new PageTransitionEvent(event, {persisted:true}))", event)


@pytest.fixture
def paired(phone, mini):
    registry = client_store.ClientStore()
    phone.set_default_timeout(8000)
    phone.get_by_label("Pairing code").fill(registry.pair("iPhone"))
    button(phone, "Sign in").click()
    expect(phone.get_by_text("Live", exact=True)).to_be_visible()
    device, = registry.devices()
    return phone, registry, device["id"]


@pytest.fixture
def granted(paired):
    page, registry, device = paired
    assert registry.set_chat(device, True)
    return page


def test_discuss_and_drafts(paired, mini, tmp_path):
    page, registry, device = paired
    with closing(Store(mini[0].db_path)) as notes, closing(sample("atlas")) as atlas:
        seed(notes, atlas)
        seqs = notes.max_seq(), atlas.max_seq()
        page.get_by_text(TITLE).click()
        button(page, "Discuss with Chief").click()
        expect(page.get_by_text("sm client grant-chat " + device)).to_be_visible()
        assert registry.set_chat(device, True)
        expect(button(page, "Start Chief")).to_be_visible()
        field = page.get_by_label("Message Chief")
        expect(field).to_have_value("Packet ab (pkt_ab)\n")
        field.fill("Before we decide")
        field.press("Enter")
        field.press_sequentially("one more thought")
        button(page, "Back").click()
        button(page, "Needs you").click()
        page.get_by_text(SUMMARY).click()
        button(page, "Discuss with Chief").click()
        expect(page.locator(".chat-title")).to_contain_text("atlas")
        expect(field).to_have_value(re.compile(r"^Hand-in hin_\w+\n$"))
        page.reload()
        page.get_by_text(QUESTION).click()
        button(page, "Discuss with Chief").click()
        expect(field).to_have_value("Before we decide\none more thought\n\nShaper question ten_time\n")
        expect(page.locator(".chat-title")).to_contain_text("demo")
        expect(button(page, "Start Chief")).to_be_visible()
        assert not (tmp_path / "kicks").exists()
        assert seqs == (notes.max_seq(), atlas.max_seq())
        assert registry.set_chat(device, False)
        expect(page.get_by_text("sm client grant-chat " + device)).to_be_visible()
        button(page, "Chat options").click()
        button(page, "Device and sign out").click()
        button(page, "Sign out").click()
        expect(page.get_by_label("Pairing code")).to_be_visible()
        assert page.evaluate("Object.keys(localStorage)") == []


def test_live_chat_and_recovery(granted, mini, binary, tmp_path):
    page = granted
    _, home, _ = mini
    sent, attaches = [], []

    def track(request):
        if request.url.endswith("/chat/message"):
            sent.append((request.post_data, request.headers.get("x-sm-replay")))
        if request.url.endswith("/chat/attach"):
            attaches.append(request.post_data_json)

    page.on("request", track)
    open_chat(page)
    expect(button(page, "Start Chief")).to_be_visible()
    assert not attaches and not (tmp_path / "kicks").exists()
    host = serve(mini)
    button(page, "Start Chief").click()
    field = page.get_by_label("Message Chief")
    send = button(page, "Send")
    expect(page.get_by_text("Talk to Chief")).to_be_visible()
    assert attaches == [{"mode": "start"}]
    field.fill("How should we handle duplicate titles in a day’s export?")
    first = "Keep both notes. **Use the recorded time** to tell them apart.\n"
    last = ("\nFor example, two notes from the same trail could look like this.\n\n"
            "```md\n## Ridge trail · 09:15\n## Ridge trail · 16:40\n```\n\n"
            "That keeps the [export guide](https://example.org/docs) simple. No extra numbering.")
    script = binary.with_name("reply")
    script.write_text(json.dumps([first, None, last]))
    send.click()
    expect(page.locator(".answer strong").last).to_have_text("Use the recorded time")
    expect(field).to_have_value("")
    field.fill("What about the timezone?")
    cursor = wire.query(home, "status")["stream"]
    background(page, True)
    wait_for(lambda: not wire.query(home, "status")["attached"])
    binary.with_name("go").touch()
    wait_for(lambda: not wire.query(home, "status")["busy"])
    background(page, False)
    expect(send).to_be_enabled()
    expect(page.locator(".answer")).to_have_count(1)
    expect(page.locator(".answer pre")).to_have_text("## Ridge trail · 09:15\n## Ridge trail · 16:40")
    assert page.locator(".answer").inner_text().count("Keep both notes.") == 1
    assert attaches[-1]["mode"] == "reconnect" and attaches[-1]["stream"] == cursor and attaches[-1]["after"] > 0
    expect(field).to_have_value("What about the timezone?")
    expect(page.locator(".answer a")).to_have_attribute("rel", "noopener noreferrer nofollow")
    capture(page, "conversation")
    page.set_viewport_size({"width": 320, "height": 410})
    field.focus()
    expect(field).to_be_in_viewport(ratio=1)
    expect(send).to_be_in_viewport(ratio=1)
    page.set_viewport_size({"width": 390, "height": 844})
    script.unlink()
    field.fill("Check the mini’s local time before we decide.")
    (tmp_path / "discard").touch()
    send.click()
    expect(page.get_by_text("Reply missing", exact=False)).to_be_visible()
    allow = button(page, "Allow")
    expect(allow).to_be_enabled(timeout=10000)
    assert len(sent) == 3 and sent[1] == (sent[2][0], None) and sent[2][1] == "1"
    assert page.locator(".mine").count() == 2
    expect(page.locator(".approval")).to_contain_text("Bash")
    expect(page.locator(".approval pre")).to_have_text("date")
    expect(page.locator(".approval")).to_contain_text("date needs approval")
    capture(page, "permission")
    allow.click()
    expect(allow).not_to_be_visible()
    expect(page.locator(".answer").last).to_contain_text("allow.")
    assert binary.with_name("answer").read_text() == "allow"
    field.fill("Ask again")
    send.click()
    button(page, "Deny").click()
    expect(page.locator(".answer").last).to_contain_text("deny.")
    field.fill("Another check")
    send.click()
    expect(allow).to_be_enabled()
    button(page, "Interrupt").click()
    expect(allow).not_to_be_visible()
    field.fill("One more")
    send.click()
    expect(allow).to_be_enabled()
    button(page, "Chat options").click()
    button(page, "Stop Chief").click()
    button(page, "Confirm stop").click()
    expect(button(page, "Resume conversation")).to_be_visible()
    assert host.wait(timeout=8) == 0
    assert page.evaluate("Object.keys(localStorage)") == []


def test_phone_follows_reload_and_shows_stopped_reason(granted, mini, installed, binary, monkeypatch):
    page = granted
    _, home, _ = mini
    modes = []
    page.on("request", lambda r: modes.append(r.post_data_json["mode"]) if r.url.endswith("/attach") else None)
    host = serve(mini)
    open_chat(page)
    button(page, "Start Chief").click()
    field = page.get_by_label("Message Chief")
    binary.with_name("reply").write_text(json.dumps(["One answer."]))
    field.fill("One question")
    button(page, "Send").click()
    expect(page.locator(".answer article")).to_have_text("One answer.")
    field.fill("My draft")
    wait_for(lambda: not wire.query(home, "status")["busy"])
    assert wire.query(home, "upgrade", sm_version="next")["reason"] == "upgrade"
    assert host.wait(timeout=8) == 0
    expect(page.get_by_text("Reconnecting…", exact=True)).to_be_visible()
    expect(button(page, "Send")).to_be_enabled()
    chief_supervision.check(home)
    expect(page.get_by_text("Reconnecting…", exact=True)).not_to_be_visible(timeout=10000)
    expect(button(page, "Send")).to_be_enabled(timeout=10000)
    expect(field).to_have_value("My draft")
    expect(page.locator(".mine")).to_have_text(["One question"])
    expect(page.locator(".answer article")).to_have_text(["One answer."])
    assert modes == ["start", "reconnect"]

    # Lose the host and all remaining attempts before the next discovery.
    installed[0].kill()
    installed[0].wait(timeout=5)
    monkeypatch.setenv("TEST_ACCOUNT", '{"apiProvider":"other"}')
    for _ in range(2):
        chief_supervision.check(home)
        assert installed[-1].wait(timeout=8) == 1
    expect(button(page, "Resume conversation")).to_be_visible(timeout=10000)
    expect(page.get_by_text("Chief stopped after 3 restart attempts.", exact=False)).to_be_visible()
    expect(field).to_have_value("My draft")


def test_mac_handover_permission_and_no_reconnect(granted, mini, detached, tmp_path, monkeypatch):
    page = granted
    _, home, spawn = mini
    # Shorten only the fixture's lease to exercise expiry without a minute's sleep.
    monkeypatch.setattr(test_chief_host, "HOST", [sys.executable, "-c", """
from shape_manipulator import cli, chief_devices
chief_devices.LEASE_SECONDS = 4
raise SystemExit(cli.main())
""", "chief-host"])
    held = tmp_path / "waiting-for-catchup"
    original = client_chat.Chat.events

    async def slow_replay(self, *args):
        async for frame in original(self, *args):
            if frame["event"] == "caught_up":
                while held.exists():
                    await asyncio.sleep(.02)
            yield frame

    monkeypatch.setattr(client_chat.Chat, "events", slow_replay)
    modes = []
    page.on("request", lambda r: modes.append(r.post_data_json["mode"]) if r.url.endswith("/attach") else None)
    host, mac = detached[0]()
    mac.read("ready")
    mac.send("message", text="Check the time on this Mac.")
    permission = mac.through("permission")[-1]
    open_chat(page)
    expect(page.get_by_text("Active on the Mac")).to_be_visible()
    expect(button(page, "Allow")).not_to_be_visible()
    capture(page, "takeover")
    held.touch()
    button(page, "Take over").click()
    mac.read("taken_over")
    expect(page.get_by_text("Catching up…")).to_be_visible()
    expect(button(page, "Allow")).not_to_be_visible()
    held.unlink()
    expect(button(page, "Allow")).to_be_enabled()
    field = page.get_by_label("Message Chief")
    field.fill("Draft for later")
    mac = Client(spawn("--reattach", "--stream", mac.stream))
    assert permission in mac.through("caught_up")
    expect(page.get_by_text("Active on the Mac")).to_be_visible()
    expect(button(page, "Allow")).not_to_be_visible()
    expect(button(page, "Send")).to_be_disabled()
    mac.send("permission", id=permission["id"], allow=False)
    mac.through("end")
    background(page, True)
    background(page, False)
    wait_for(lambda: wire.query(home, "client_status")["protected_seconds"] == 0)
    assert wire.query(home, "client_status")["owner"] == "mac"
    assert modes == ["follow", "takeover"]
    button(page, "Back").click()
    page.get_by_text("Chief", exact=True).click()
    expect(button(page, "Send")).to_be_enabled()
    expect(button(page, "Allow")).not_to_be_visible()
    expect(field).to_have_value("Draft for later")
    expect(page.locator(".answer").last).to_contain_text("deny.")
    assert modes == ["follow", "takeover", "follow"]
    mac.read("taken_over")
    # Output and heartbeat pings do not renew control. Editing the draft does.
    wait_for(lambda: wire.query(home, "client_status")["protected_seconds"] == 0)
    field.fill("Updated on the phone")
    wait_for(lambda: wire.query(home, "client_status")["protected_seconds"] > 0)
    assert host.poll() is None


def test_files_and_uncertain_delivery(granted, mini, binary, tmp_path, monkeypatch):
    page = granted
    host = serve(mini)
    open_chat(page)
    button(page, "Start Chief").click()
    field = page.get_by_label("Message Chief")
    expect(page.get_by_text("Talk to Chief")).to_be_visible()
    field.fill("Look at the field notes.")
    send = button(page, "Send")
    files = page.locator('input[type=file]')
    big = tmp_path / "large.pdf"
    with big.open("wb") as stream:
        stream.truncate(10 * 1024**2 + 1)
    files.set_input_files(big)
    expect(page.get_by_text("large.pdf is too large", exact=False)).to_be_visible()
    expect(field).to_have_value("Look at the field notes.")
    png = io.BytesIO()
    Image.new("RGB", (16, 8), "red").save(png, format="PNG")
    photo = {"name": "photo.png", "mimeType": "image/png", "buffer": png.getvalue()}
    note = {"name": "notes.md", "mimeType": "text/markdown", "buffer": b"trail notes"}
    files.set_input_files([photo, note])
    expect(page.locator(".files")).to_contain_text("photo.png")
    expect(page.locator(".files")).to_contain_text("notes.md")
    page.reload()
    open_chat(page)
    expect(page.get_by_text("Files weren’t kept", exact=False)).to_be_visible()
    expect(send).to_be_disabled()
    expect(field).to_have_value("Look at the field notes.")
    files.set_input_files([photo, note])
    (tmp_path / "discard").touch()
    send.click()
    expect(page.get_by_text("Upload interrupted", exact=False)).to_be_visible()
    expect(field).to_have_value("", timeout=10000)
    expect(page.locator(".mine")).to_have_count(1)
    expect(page.locator(".mine")).to_contain_text("photo.png")
    image, prompt = json.loads(binary.with_name("content").read_text())
    assert base64.b64decode(image["source"]["data"]) == png.getvalue()
    folder = chief_reads.session_uploads(wire.query(mini[1], "status")["session"])
    copy, = folder.glob("*notes.md")
    assert copy.read_bytes() == b"trail notes" and str(copy) in prompt["text"]
    assert "Look at the field notes." in prompt["text"]
    assert len(list(folder.iterdir())) == 2
    assert page.evaluate("Object.keys(localStorage)") == []

    # Lose a batch before admission. Its receipt-only repeat can't resend it.
    async def interrupted(request):
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(client_chat, "upload", interrupted)
        field.fill("Keep this text")
        files.set_input_files(note)
        send.click()
        expect(page.get_by_text("Upload interrupted", exact=False)).to_be_visible()
    expect(page.get_by_text("Nothing sent.", exact=False)).to_be_visible(timeout=10000)
    expect(field).to_have_value("Keep this text")
    button(page, "Remove notes.md").click()
    calls = []

    async def uncertain(self, frame, payload):
        if frame["request"]["type"] == "message":
            calls.append(frame)
            raise ConnectionError
        return {"outcome": "renewed"}

    monkeypatch.setattr(client_chat.Chat, "exchange", uncertain)
    send.click()
    expect(page.get_by_text("Delivery unconfirmed", exact=False)).to_be_visible()
    expect(send).to_be_disabled()
    page.reload()
    open_chat(page)
    expect(page.get_by_text("Delivery unconfirmed", exact=False)).to_be_visible()
    expect(field).to_have_value("Keep this text")
    button(page, "I’ve checked").click()
    expect(send).to_be_enabled()
    assert len(calls) == 1 and host.poll() is None


def test_resume_history_scroll_and_inert_markup(granted, mini, detached, tmp_path, monkeypatch, binary):
    page = granted
    _, home, _ = mini
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    first, mac = detached[0]()
    session = mac.read("ready")["session"]
    mac.send("stop")
    mac.read("ended")
    assert first.wait(timeout=8) == 0

    cwd = str(home.resolve() / "chief-code")
    path = tmp_path / "config/projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd) / f"{session}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"".join(wire.encode({"sessionId": session, "cwd": cwd, "type": role,
                                          "message": {"content": content}})
        for n in range(6) for role, content in [("user", f"Question {n}"), ("assistant", f"Reply {n}. " * 12)]))
    attaches = []
    page.on("request", lambda r: attaches.append(r.post_data_json) if r.url.endswith("/attach") else None)
    open_chat(page)
    expect(button(page, "Resume conversation")).to_be_visible()
    assert not attaches and not (tmp_path / "kicks").exists()
    host = serve(mini)
    button(page, "Resume conversation").click()
    expect(page.get_by_text("Question 5")).to_be_visible()
    assert attaches == [{"mode": "resume", "session": session, "stream": mac.stream}]
    expect(page.locator(".mine")).to_have_count(3)
    button(page, "Earlier messages").click()
    expect(page.locator(".mine")).to_have_text([f"Question {n}" for n in range(6)])
    expect(button(page, "Earlier messages")).not_to_be_visible()
    log = page.locator(".transcript")
    log.evaluate("s => s.scrollTop = 128")
    expect(button(page, "Latest")).to_be_visible()
    top = page.get_by_text("Question 1").bounding_box()["y"]
    unsafe = ("### Notes\n\n- **Check** `one`\n- [doc](https://example.org)\n\n"
              "<script>window.bad=1</script>\n<img src='https://example.org'>\n"
              "![image](https://example.org/image) [bad](javascript:alert(1))\n\n"
              "```text\n" + "wide line " * 40 + "\n```")
    binary.with_name("reply").write_text(json.dumps(["word "] * 2050 + [unsafe]))
    page.get_by_label("Message Chief").fill("A long reply")
    button(page, "Send").click()
    expect(page.locator(".answer pre")).to_have_count(1, timeout=15000)
    expect(page.locator(".answer article script, .answer article img")).to_have_count(0)
    expect(page.locator(".answer a[href]")).to_have_count(1)
    assert not page.evaluate("window.bad || document.documentElement.scrollWidth > innerWidth")
    assert page.get_by_text("Question 1").bounding_box()["y"] == pytest.approx(top, abs=2)
    button(page, "Latest").click()
    expect(page.locator(".answer pre")).to_be_in_viewport()
    page.context.set_offline(True)
    expect(page.get_by_text("Chat paused")).to_be_visible()
    page.context.set_offline(False)
    expect(page.get_by_text("Chat paused")).not_to_be_visible()
    expect(page.locator(".mine")).to_have_count(7)
    expect(page.locator(".answer pre")).to_be_in_viewport()
    assert page.locator(".answer").last.inner_text().count("word ") == 2050
    assert host.poll() is None


def test_reload_while_waiting_for_message_and_upload_receipts(granted, mini, tmp_path, monkeypatch):
    page = granted
    host = serve(mini)
    open_chat(page)
    button(page, "Start Chief").click()
    expect(page.get_by_text("Talk to Chief")).to_be_visible()
    # Let the mini accept the request, then hold the HTTP response while
    # the page goes away. Only the text request can be reconstructed.
    original = client_chat.Chat.command
    hold = tmp_path / "hold-reply"
    calls = []

    async def delayed(self, kind, data, payload, **options):
        reply = await original(self, kind, data, payload, **options)
        if kind == "message":
            calls.append((data, options["replay_only"]))
            if not options["replay_only"]:
                while hold.exists():
                    await asyncio.sleep(.02)
        return reply

    monkeypatch.setattr(client_chat.Chat, "command", delayed)
    field = page.get_by_label("Message Chief")
    hold.touch()
    field.fill("Try a time check")
    button(page, "Send").click()
    wait_for(lambda: len(calls) == 1)
    page.reload()
    hold.unlink()
    open_chat(page)
    expect(button(page, "Deny")).to_be_enabled()
    expect(field).to_have_value("")
    assert calls == [(calls[0][0], False), (calls[0][0], True)]
    expect(page.locator(".mine")).to_have_count(1)
    button(page, "Deny").click()
    expect(page.locator(".answer").last).to_contain_text("deny.")
    hold.touch()
    field.fill("Hold this draft")
    page.locator('input[type=file]').set_input_files(
        {"name": "draft.txt", "mimeType": "text/plain", "buffer": b"never persist file bytes"})
    button(page, "Send").click()
    wait_for(lambda: len(calls) == 3)
    assert "never persist" not in page.evaluate("JSON.stringify(localStorage)")
    page.reload()
    hold.unlink()
    open_chat(page)
    expect(page.get_by_text("Delivery unconfirmed", exact=False)).to_be_visible()
    expect(field).to_have_value("Hold this draft")
    expect(button(page, "Send")).to_be_disabled()
    expect(page.locator(".mine")).to_have_count(2)
    assert len(calls) == 3 and host.poll() is None


def test_waiting_text_reopens_without_taking_control(granted, mini, binary):
    page = granted
    _, home, spawn = mini
    host = serve(mini)
    open_chat(page)
    button(page, "Start Chief").click()
    expect(page.get_by_text("Talk to Chief")).to_be_visible()
    stream = wire.query(home, "status")["stream"]
    page.context.set_offline(True)
    expect(page.get_by_text("Chat paused")).to_be_visible()
    field = page.get_by_label("Message Chief")
    field.fill("Send after taking over")
    button(page, "Send").click()
    expect(page.get_by_text("Sending…", exact=True)).to_be_visible()
    expect(page.locator(".mine")).to_have_count(0)
    url = page.url
    page.goto("about:blank")
    mac = Client(spawn("--reattach", "--stream", stream))
    mac.through("caught_up")
    messages, modes = [], []

    def track(request):
        if request.url.endswith("/chat/message"):
            messages.append(request.post_data_json)
        if request.url.endswith("/chat/attach"):
            modes.append(request.post_data_json["mode"])

    page.on("request", track)
    page.context.set_offline(False)
    with page.expect_response("**/chat/attach") as attach:
        page.goto(url)
    assert attach.value.status == 409 and modes == ["reconnect"]
    expect(page.get_by_text("Sending…", exact=True)).to_be_visible(timeout=8000)
    open_chat(page)
    expect(page.get_by_text("Active on the Mac")).to_be_visible()
    expect(button(page, "Cancel")).to_be_enabled()
    assert wire.query(home, "client_status")["owner"] == "mac" and not messages
    binary.with_name("reply").write_text(json.dumps(["Received."]))
    button(page, "Take over").click()
    mac.read("taken_over")
    expect(page.locator(".answer article")).to_have_text("Received.")
    expect(page.locator(".mine")).to_have_text("Send after taking over")
    expect(field).to_have_value("")
    assert len(messages) == 1 and modes == ["reconnect", "takeover"] and host.poll() is None


def test_busy_time_pauses_limit_but_suspension_does_not(granted, mini, binary):
    page = granted
    host = serve(mini)
    open_chat(page)
    button(page, "Start Chief").click()
    expect(page.get_by_text("Talk to Chief")).to_be_visible()
    field = page.get_by_label("Message Chief")
    posts = []
    page.on("request", lambda r: posts.append(r) if r.url.endswith("/chat/message") else None)
    now = datetime.now(UTC)
    page.clock.set_fixed_time(now)
    field.fill("Ask for permission")
    button(page, "Send").click()
    expect(button(page, "Deny")).to_be_enabled()
    expect(field).to_have_value("")
    field.fill("Wait until you finish")
    button(page, "Send").click()
    expect(page.get_by_text("Sending…", exact=True)).to_be_visible()
    page.clock.set_fixed_time(now + timedelta(minutes=10))
    assert len(posts) == 1
    # The queued text must not lock the very approval that ends the busy turn.
    button(page, "Deny").click()
    expect(page.locator(".mine")).to_have_text(["Ask for permission", "Wait until you finish"])
    expect(field).to_have_value("")
    assert len(posts) == 2
    assert int(posts[1].headers["x-sm-deliver-by"]) - int(posts[0].headers["x-sm-deliver-by"]) == 600_000
    expect(button(page, "Deny")).to_be_enabled()
    field.fill("Check before sending")
    button(page, "Send").click()
    expect(page.get_by_text("Sending…", exact=True)).to_be_visible()
    background(page, True)
    page.clock.set_fixed_time(now + timedelta(minutes=16))
    background(page, False)
    expect(page.get_by_text("Five minutes passed", exact=False)).to_be_visible()
    button(page, "Deny").click()
    expect(page.locator(".answer").last).to_contain_text("deny.")
    assert len(posts) == 2
    binary.with_name("reply").write_text(json.dumps(["Done."]))
    button(page, "Send now").click()
    expect(page.locator(".answer").last).to_contain_text("Done.")
    assert len(posts) == 3 and host.poll() is None


@pytest.mark.parametrize("expire", [False, True])
def test_restored_text_cancel_or_expire(granted, mini, expire):
    page = granted
    host = serve(mini)
    open_chat(page)
    button(page, "Start Chief").click()
    expect(page.get_by_text("Talk to Chief")).to_be_visible()
    posts = []
    page.on("request", lambda r: posts.append(r) if r.url.endswith("/chat/message") else None)
    background(page, True)
    page.get_by_label("Message Chief").fill("Check the latest proposal")
    button(page, "Send").click()
    expect(page.get_by_text("Sending…", exact=True)).to_be_visible()
    freeze_on_reopen(page, 298 if expire else 0)
    with page.expect_response("**/chat/attach"):
        page.reload()
    check_warning(page, "Chief · demo · Check the latest proposal")
    if expire:
        page.clock.fast_forward(3000)
        expect(page.get_by_text("Five minutes passed", exact=False)).to_be_visible()
        page.clock.fast_forward(3000)
        assert not posts
        button(page, "Send now").click()
        expect(page.locator(".delivery")).to_have_count(0)
        assert len(posts) == 1
    else:
        page.clock.fast_forward(4000)
        cancel_across_refresh(page, posts)
        # A new Send on this page can reconnect without advancing the clock.
        open_chat(page)
        expect(page.get_by_text("Talk to Chief")).to_be_visible()
        background(page, True)
        page.get_by_label("Message Chief").fill("A different question")
        button(page, "Send").click()
        expect(button(page, "Cancel")).to_be_enabled()
        with page.expect_request("**/chat/message"):
            background(page, False)
        expect(page.locator(".delivery")).to_have_count(0)
        assert [req.post_data_json["text"] for req in posts] == ["A different question"]
    assert host.poll() is None


def test_cancel_and_missed_text_after_offline_reload(granted, mini, binary):
    page = granted
    host = serve(mini)
    open_chat(page)
    button(page, "Start Chief").click()
    expect(page.get_by_text("Talk to Chief")).to_be_visible()
    page.context.set_offline(True)
    expect(page.get_by_text("Chat paused")).to_be_visible()
    field = page.get_by_label("Message Chief")
    field.fill("Cancel this")
    button(page, "Send").click()
    button(page, "Cancel").click()
    expect(field).to_be_editable()
    field.fill("Keep this one")
    button(page, "Send").click()
    expect(page.get_by_text("Sending…", exact=True)).to_be_visible()
    url = page.url
    page.goto("about:blank")
    binary.with_name("reply").write_text(json.dumps(["Exactly once."]))
    calls = []

    def intercept(route):
        request = route.request
        calls.append((request.post_data_json, request.headers.get("x-sm-replay")))
        if len(calls) == 1:
            route.abort()
        else:
            route.continue_()

    page.route("**/chat/message", intercept)
    page.context.set_offline(False)
    freeze_on_reopen(page)
    page.goto(url)
    check_warning(page, "Chief · demo · Keep this one")
    hide_during_warning(page, calls)
    page.clock.fast_forward(1100)
    expect(page.get_by_text("Reply missing", exact=False)).to_be_visible()
    expect(button(page, "Cancel")).to_have_count(0)
    with page.expect_response(lambda r: r.url.endswith("/chat/message") and r.status == 200):
        page.reload()
    expect(page.locator(".delivery")).to_have_count(0)
    assert [lookup for _, lookup in calls] == [None, "1", None]
    assert calls[0][0] == calls[1][0] and calls[0][0]["request_id"] != calls[2][0]["request_id"]
    assert all(data["text"] == "Keep this one" for data, _ in calls)
    page.clock.resume()  # Let the transcript paint on animation frames.
    open_chat(page)
    expect(page.locator(".mine")).to_have_text(["Keep this one"])
    expect(page.locator(".answer article")).to_have_text("Exactly once.")
    expect(field).to_have_value("")
    assert host.poll() is None and page.evaluate("Object.keys(localStorage)") == []


def test_connected_busy_wait_survives_reload(granted, mini):
    page = granted
    host = serve(mini)
    open_chat(page)
    button(page, "Start Chief").click()
    expect(page.get_by_text("Talk to Chief")).to_be_visible()
    field = page.get_by_label("Message Chief")
    now = datetime.now(UTC)
    page.clock.set_fixed_time(now)
    field.fill("First question")
    button(page, "Send").click()
    expect(button(page, "Deny")).to_be_enabled()
    expect(field).to_have_value("")
    field.fill("Second question")
    button(page, "Send").click()
    expect(page.get_by_text("Sending…", exact=True)).to_be_visible()
    page.clock.set_fixed_time(now + timedelta(minutes=8))
    page.reload()
    open_chat(page)
    expect(button(page, "Deny")).to_be_enabled()
    expect(page.get_by_text("Sending…", exact=True)).to_be_visible(timeout=8000)
    button(page, "Deny").click()
    expect(page.locator(".mine")).to_have_text(["First question", "Second question"])
    assert host.poll() is None
