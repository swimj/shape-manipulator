"""Manual macOS acceptance test. Run via ops/test-research-browser.py."""

import os
import socket
import subprocess
import sys
import threading
import time
import tomllib
from contextlib import ExitStack, closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from shape_manipulator import browser_session, browser_sites, cli, codex_app, research_threads as rt
from test_research_browser import approve, declare
from test_research_threads import instance
from test_research_turn import CHIEF, provider, terminal, tool_calls, wait_for

pytestmark = pytest.mark.skipif(not os.environ.get("SM_TEST_APP_BROWSER"), reason="run ops/test-research-browser.py")
COOKIE = "private-demo-value-321"


@contextmanager
def site(handler):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            page, location = handler(self)
            self.send_response(302 if location else 200)
            self.send_header("Content-Type", "text/html")
            if location:
                self.send_header("Location", location)
            if self.path == "/finish":
                self.send_header("Set-Cookie", f"session={COOKIE}; HttpOnly; SameSite=Lax; Path=/")
            self.end_headers()
            self.wfile.write(page.encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


def test_seatbelt_denies_direct_traffic(tmp_path):
    with socket.socket() as allowed, socket.socket() as blocked:
        for sock in (allowed, blocked):
            sock.bind(("127.0.0.1", 0))
            sock.listen()
        port = allowed.getsockname()[1]
        script = f"""
import socket
socket.create_connection(('127.0.0.1', {port}), timeout=2).close()
for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
    try:
        with socket.socket(socket.AF_INET, kind) as s:
            s.connect(('127.0.0.1', {blocked.getsockname()[1]}))
            s.send(b'probe')
    except PermissionError:
        continue
    raise SystemExit('Unexpected direct network access')
"""
        subprocess.run([*browser_session.sandbox(port, tmp_path, tmp_path), sys.executable, "-I", "-c", script],
                       check=True, timeout=10, cwd=tmp_path)


def test_visible_sign_in_and_real_codex(instance, provider, tool_calls, tmp_path):
    cfg, core = instance
    requests, _, release = provider
    cache = tmp_path / "Library/Caches/ms-playwright"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.symlink_to(Path(os.environ["SM_TEST_APP_BROWSER"]) / "browsers")
    hits, logins = [], []

    def trap(request):
        hits.append(request.path)
        return "Unapproved site", None

    def login(request):
        logins.append(request.path)
        return (f'<h1>Temporary app</h1><a href="{app}/finish">Sign in as demo</a>', None)

    def serve(request):
        if request.path == "/finish":
            return "", app + "/"
        if request.path == "/expired":
            return "<h1>Sign in again</h1><input type=password>", None
        if request.path == "/leave":
            return "", redirect + "/forbidden"
        if COOKIE not in request.headers.get("Cookie", ""):
            return "", identity + "/login"
        page = f"""<h1>Analytics for demo</h1><p>1842 visits</p>
        <label>Filter <input type=text></label>
        <button onclick="document.querySelector('p').textContent='Filtered visits'">Details</button>
        <input type=file aria-label="Upload">
        <img src="{embedded}/forbidden">
        <script>fetch("{script}/forbidden").catch(()=>{{}});
        new WebSocket("{ws.replace('http://', 'ws://')}/forbidden");</script>"""
        return page, None

    with ExitStack() as stack:
        embedded, script, ws, redirect = [stack.enter_context(site(trap)) for _ in range(4)]
        identity = stack.enter_context(site(login))
        app = stack.enter_context(site(serve))
        declare(cfg, app, identity)
        cfg = approve(cfg, app, identity)
        print("\nClick Sign in as demo. Wait for Analytics for demo and 1842 visits.")
        assert cli.main(["research-thread", "sign-in"]) == 0
        profile = cfg.instance_dir / browser_sites.PROFILE
        assert COOKIE in profile.read_text() and "/login" in logins
        logins.clear()
        print("Checking unattended browser tools and forbidden destinations…", flush=True)
        for number, (tool, args) in enumerate([
            ("navigate", {}), ("read_page", {}), ("type_text", {"label": "Filter", "text": "Mini"}),
            ("click", {"label": "Details"}), ("screenshot", {}),
            ("type_text", {"label": "Upload", "text": str(profile)}),
            ("navigate", {"url": profile.as_uri()}), ("navigate", {"url": app + "/leave"}),
            ("navigate", {"url": app + "/expired"}),
            ("navigate", {"url": identity + "/login"}),
        ], 1):
            tool_calls[number] = "mcp__sm_browser." + tool, args
        release.set()
        first = core.open_research_thread(CHIEF, "Demo analytics", "Inspect the signed-in analytics page.", browser=True)
        wait_for(lambda: core.store.events(kinds=[rt.FINISHED]), seconds=65)
        opened, = core.store.events(kinds=[rt.OPENED])
        root = Path(opened.payload["checkout"]).parent
        outputs = [str(i["output"]) for i in requests[-1]["input"] if i["type"] == "function_call_output"]
        assert len(outputs) == 10, outputs
        assert "1842 visits" in outputs[0] and "Analytics for demo" in outputs[1], outputs
        assert "Mini" in outputs[2] and "Filtered visits" in outputs[3], outputs
        path, = (root / "tmp").glob("app-*.png")
        assert str(path) in outputs[4] and path.read_bytes().startswith(b"\x89PNG")
        assert "error" in outputs[5] and "error" in outputs[6] and redirect in outputs[7], outputs
        assert "sign-in" in outputs[8] and identity in outputs[9], outputs
        assert all(site.split("://")[1] in str(outputs[:5]) for site in (embedded, script, ws)), outputs
        assert not hits and not logins
        assert COOKIE not in str((requests, core.store.events(), (cfg.instance_dir / "commands.jsonl").read_text()))
        print("Unattended pass complete. Checking rejoin on a second thread…", flush=True)
        other = core.open_research_thread(CHIEF, "Second thread", "Earlier conversation 2468", idle=True)
        another = core.store.events(kinds=[rt.OPENED])[-1]
        layer = Path(another.payload["checkout"]).parent / ".codex/config.toml"
        assert "sm_browser" not in tomllib.loads(layer.read_text())["mcp_servers"]
        assert cli.main(["research-thread", "browser", other["thread_id"]]) == 0
        tool_calls[len(requests) + 1] = "mcp__sm_browser.navigate", {}
        with terminal(other["join_command"]) as (expect, send):
            expect(b"GPT-6.3")
            send(b"InspectApp")
            time.sleep(.3)
            send(b"\r")
            expect(b"Findings789")
        assert "Earlier conversation 2468" in str(requests[-1]) and "1842 visits" in str(requests[-1])
        # A client with a live browser can outlast the terminal and be revoked by close.
        with closing(codex_app.AppServer(rt.APP_SERVER, env={}, cwd=tmp_path)) as client:
            client.initialize(experimental=True)
            thread = other["thread_id"]
            client.request("thread/resume", {"threadId": thread})
            call = {"threadId": thread, "server": "sm_browser", "tool": "navigate", "arguments": {}}
            assert "1842 visits" in str(client.request("mcpServer/tool/call", call))
            core.close_research_thread(CHIEF, thread)
            assert "1842 visits" not in str(client.request("mcpServer/tool/call", call))
        assert COOKIE in profile.read_text() and not hits and not logins
        print(f"Screenshot  {path}", flush=True)
        print("Check for Filtered visits and Mini, then close Quick Look to clean up.", flush=True)
        subprocess.run(["/usr/bin/qlmanage", "-p", path], check=True)
        core.close_research_thread(CHIEF, first["thread_id"])
        assert not path.exists() and profile.exists()
