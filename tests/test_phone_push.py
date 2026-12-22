"""Real Home Screen app and Chief host, disposable Claude and encrypted fake Web Push."""

import json
from contextlib import closing

import pytest
from playwright.sync_api import expect

from shape_manipulator import chief_attach as wire, client_push, client_store
from shape_manipulator.store import Store
from test_chief_host import Client, binary, detached, instance, wait_for
from test_client_chat import mini, serve
from test_client_push import HOST as PUSH_HOST, add, apple, poll, register
from test_phone_browser import HOST, capture, mini_https, phone
from test_phone_chat import background, button, open_chat, paired, same_root


@pytest.fixture(autouse=True)
def timing(monkeypatch):
    monkeypatch.setattr(client_push, "POLL", .08)
    monkeypatch.setitem(client_push.GROUP, "chat", .3)
    monkeypatch.setitem(client_push.GROUP, "work", .1)


def settings(page):
    button(page, "Device and sign out").click()
    button(page, "Notifications").click()


def enable(page, apple):
    # Use the real service worker. Replace only the browser's permission
    # and subscription, so nothing contacts an external push service.
    page.evaluate("""data => {
        Object.defineProperty(navigator, 'standalone', {value:true});
        Object.defineProperty(Notification, 'permission', {get: () => window.permission || 'default'});
        PushManager.prototype.subscribe = async options => {
          window.tapped = navigator.userActivation.isActive && options.userVisibleOnly &&
            options.applicationServerKey.length === 65;
          window.permission = 'granted';
          return window.sub = {endpoint:data.endpoint, toJSON:()=>data, unsubscribe:async()=>window.sub=null};
        };
        PushManager.prototype.getSubscription = async () => window.sub;
    }""", apple.data)
    settings(page)
    button(page, "Turn on notifications").click()
    expect(button(page, "Send test notification")).to_be_enabled()
    assert page.evaluate("window.tapped")
    capture(page, "notifications")
    button(page, "Done").click()


def test_settings_worker_and_taps(paired, apple, mini):
    page, registry, device = paired
    Store(mini[0].db_path).close()
    wait_for(lambda: registry.projects()["projects"] and registry.projects()["projects"][0]["status"] == "ready")
    settings(page)
    expect(page.get_by_text("In Safari, tap Share", exact=False)).to_be_visible()
    button(page, "Done").click()
    enable(page, apple)
    settings(page)
    button(page, "Send test notification").click()
    expect(page.get_by_text("Test sent.", exact=False)).to_be_visible()
    assert apple.received.pop()["tag"] == "sm-test"
    button(page, "Done").click()
    with closing(Store(mini[0].db_path)) as db:
        add(db)
        wait_for(lambda: apple.received)
        note, = apple.received
        add(db, "packet_go")
    worker, = page.context.service_workers
    displayed = worker.evaluate("""async note => {
      let done;
      self.registration.showNotification = async (title, options) => ({title,...options});
      self.fire = async (type, fields) => {
        const event = Object.assign(new Event(type), fields, {waitUntil: p => done=p});
        self.dispatchEvent(event);
        return await done;
      };
      return await fire('push', {data:{json:()=>note}});
    }""", note)
    assert displayed["title"] == "demo: Proposal to decide" and displayed["tag"] == note["tag"]
    assert displayed["data"] == note["open"]
    assert (worker.evaluate("fire('push', {})"))["title"] == "sm: Needs you"

    def tap(target, cold=False):
        return worker.evaluate("""async ([target, cold]) => {
          const windows = await clients.matchAll({includeUncontrolled:true, type:'window'});
          clients.matchAll = async () => cold ? [] : windows;
          if (!cold) windows[0].focus = async () => windows[0];
          let url;
          clients.openWindow = next => { url = next; };
          await fire('notificationclick', {notification:{close(){}, data:target}});
          return url;
        }""", [target, cold])

    tap(displayed["data"])
    expect(page.locator(".detail .state")).to_contain_text("Approved")
    url = tap(note["open"], cold=True)
    assert url.startswith("https://" + HOST + "/#open=")
    settings(page)
    button(page, "Turn off notifications").click()
    expect(button(page, "Turn on notifications")).to_be_enabled()
    assert not client_push.Push(registry, HOST).status(device)["enabled"]
    page.evaluate("""() => {
        PushManager.prototype.subscribe = async () => {
          window.permission = 'denied';
          throw new DOMException('Refused', 'NotAllowedError');
        };
    }""")
    button(page, "Turn on notifications").click()
    expect(page.get_by_text("Allow notifications for sm", exact=False)).to_be_visible()
    page.goto("about:blank")
    page.goto(url)
    expect(page.locator(".detail .state")).to_contain_text("Approved")
    expect(page).to_have_url("https://" + HOST + "/")


def test_lock_during_reply_then_permission(paired, mini, apple, binary, tmp_path):
    page, registry, device = paired
    home = mini[1]
    enable(page, apple)
    registry.set_chat(device, True)
    open_chat(page)
    expect(button(page, "Start Chief")).to_be_visible()
    assert not (tmp_path / "kicks").exists()
    host = serve(mini)
    button(page, "Start Chief").click()
    field = page.get_by_label("Message Chief")
    script = binary.with_name("reply")
    script.write_text(json.dumps(["private partial reply", None, "secret finish"]))
    field.fill("private question")
    button(page, "Send").click()
    expect(page.locator(".answer")).to_contain_text("private partial")
    background(page, True)
    wait_for(lambda: not wire.query(home, "status")["attached"])
    assert not wire.query(home, "client_alerts")["items"] and not apple.received
    binary.with_name("go").touch()
    wait_for(lambda: apple.received)
    assert not wire.query(home, "status")["attached"]
    assert apple.received[0]["title"] == "demo: Chief replied"
    assert apple.received[0]["open"] == {"project": "demo", "screen": "chief", "id": None}
    background(page, False)
    expect(page.locator(".answer")).to_contain_text("secret finish")
    script.unlink()
    binary.with_name("go").unlink()
    field.fill("wait")
    button(page, "Send").click()
    wait_for(lambda: wire.query(home, "status")["busy"])
    background(page, True)
    wait_for(lambda: not wire.query(home, "status")["attached"])
    binary.with_name("go").touch()
    wait_for(lambda: len(apple.received) >= 2)
    assert apple.received[-1]["title"] == "demo: Chief needs permission"
    assert not wire.query(home, "status")["attached"]
    for private in ["private", "secret", "wait", "Bash", "date", "approval"]:
        assert private not in json.dumps(apple.received)
    page.evaluate("""target => navigator.serviceWorker.dispatchEvent(
        new MessageEvent('message', {data:{type:'notification', target}}))""", apple.received[-1]["open"])
    expect(button(page, "Allow")).to_be_enabled()
    button(page, "Interrupt").click()
    wait_for(lambda: not wire.query(home, "status")["busy"])
    assert not wire.query(home, "client_alerts")["items"]
    field.fill("foreground only")
    button(page, "Send").click()
    expect(button(page, "Deny")).to_be_enabled()
    button(page, "Deny").click()
    expect(page.locator(".answer").last).to_contain_text("deny.")
    button(page, "Chat options").click()
    button(page, "Stop Chief").click()
    assert host.wait(timeout=10) == 0
    assert len(apple.received) == 2


def test_active_mac_then_detached_answer_and_grant_check(mini, detached, apple, binary, monkeypatch):
    _, home, spawn = mini
    push, device = register(client_store.ClientStore(), apple)
    push.store.set_chat(device, True)
    monkeypatch.setitem(client_push.GROUP, "chat", 0)
    host, first = detached[0]()
    first.read("ready")
    first.send("message", text="wait")
    first.read("user")
    first.read("init")
    first.proc.kill()
    first.proc.wait(timeout=5)
    wait_for(lambda: not wire.query(home, "status")["attached"])
    binary.with_name("go").touch()
    wait_for(lambda: wire.query(home, "status")["pending"] == 1)
    poll(push)
    poll(client_push.Push(push.store, PUSH_HOST))
    assert len(apple.received) == 1
    assert not wire.query(home, "status")["attached"]
    second = Client(spawn("--reattach", "--stream", first.stream, "--after", "0"))
    pending = next(e for e in second.through("caught_up") if e["type"] == "permission")
    second.send("permission", id=pending["id"], allow=False)
    second.through("end")
    before = wire.query(home, "client_status")["protected_seconds"]
    poll(push)
    assert wire.query(home, "client_status")["protected_seconds"] <= before
    second.send("message", text="another")
    question = second.through("permission")[-1]
    assert wire.query(home, "client_alerts")["items"][0]["active"]
    poll(push)
    second.send("permission", id=question["id"], allow=True)
    second.through("end")
    second.send("stop")
    assert host.wait(timeout=10) == 0
    assert len(apple.received) == 1
