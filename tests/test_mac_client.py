"""Drive the Mac's real URLSession reader and stream against a disposable mini."""

import json
import select
import socket
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from shape_manipulator import client_service, client_store
from shape_manipulator.store import Store
from test_client_service import project

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Mac app and URLSession")
ROOT = Path(__file__).resolve().parents[1]

# Keep catalog discovery local and record only methods, paths and stream positions.
SERVER = r"""
import json
import uvicorn
from pathlib import Path
from starlette.responses import RedirectResponse, JSONResponse, Response
from shape_manipulator import client_service as service
service.settings_view.catalog_view = lambda *_: {"models": {"fixture": {}}}
service.settings_view.research_catalog = lambda *_: {"codex": {"models": {"fixture": {}}}}
bind = service.settings()
serve = service.application(bind)

async def app(scope, receive, send):
    if scope["type"] == "http":
        cursor = dict(scope["headers"]).get(b"last-event-id", b"").decode()
        with open("requests", "a") as log:
            print(json.dumps([scope["method"], scope["path"], cursor]), file=log)
        if scope["path"] == "/v1/pair" and not Path("paired-once").exists():
            Path("paired-once").touch()
            return await Response("gateway-test", status_code=502)(scope, receive, send)
        if scope["path"] in ("/v1/gateway", "/v1/unavailable"):
            error = "project_unavailable" if scope["path"].endswith("unavailable") else "gateway"
            return await JSONResponse({"error": error}, status_code=503)(scope, receive, send)
        if scope["path"] == "/v1/updates":
            if not Path("gateway").exists():
                Path("gateway").touch()
                return await Response(status_code=504)(scope, receive, send)
            if not Path("closed").exists():
                Path("closed").touch()
                return await Response(": ping\n\n", media_type="text/event-stream")(scope, receive, send)
        if scope["path"] == "/v1/redirect":
            return await RedirectResponse("/v1/sink")(scope, receive, send)
        if scope["path"] == "/v1/health" and Path("old").exists():
            return await JSONResponse({"service":"sm-client","version":2})(scope, receive, send)
    await serve(scope, receive, send)

uvicorn.run(app, host=bind.host, port=bind.port, access_log=False, log_level="error", timeout_graceful_shutdown=1)
"""


@contextmanager
def running(path):
    bind = client_service.settings()
    with (path / "server.log").open("ab") as log:
        server = subprocess.Popen([sys.executable, "-c", SERVER], cwd=path, stdout=log, stderr=log)
        try:
            for _ in range(200):
                if client_service.healthy(bind):
                    break
                assert server.poll() is None, (path / "server.log").read_text()
                time.sleep(.05)
            else:
                pytest.fail("client service did not start")
            yield
        finally:
            server.terminate()
            server.wait(timeout=6)


def add_notice(cfg, subject):
    with closing(Store(cfg.db_path)) as db:
        db.append("research_finished", actor="test", subject=subject, payload={"state": "answered"})


def test_service_reads_and_resume(tmp_path):
    alpha, beta = project("alpha"), project("beta")
    project("odd %?#")
    with (alpha.instance_dir / "config.toml").open("a") as f:
        f.write('\n[implementer.overrides.model]\nvalue = "active"\nuntil = 2099-01-01T00:00:00Z\n')
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    registry = client_store.ClientStore()
    (client_store.directory() / "server.toml").write_text(f"port = {port}\n")
    script = tmp_path / "client.swift"
    files = "Snapshot ClientService ReadStore Workspace Inbox ClientUpdates Merges Banners SnapshotRefresh".split()
    script.write_text("".join((ROOT / "macos" / f"{name}.swift").read_text() for name in files)
                      + Path(__file__).with_name("client_service.swift").read_text())
    with (tmp_path / "swift.log").open("w") as log:
        app = subprocess.Popen(["xcrun", "swift", "-D", "SM_CLIENT_TESTS", "-module-cache-path",
                                str(ROOT / "dist/swift-module-cache"), script],
                               cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)

        def send(value="ok"):
            print(value, file=app.stdin, flush=True)

        def wait(phase):
            assert select.select([app.stdout], [], [], 90)[0], phase
            line = app.stdout.readline().strip()
            assert line == phase, (line, (tmp_path / "swift.log").read_text()[:2000])

        try:
            send(f"http://127.0.0.1:{port}")
            wait("unreachable")
            with running(tmp_path):
                (tmp_path / "old").touch()
                send()
                wait("incompatible")
                (tmp_path / "old").unlink()
                send(registry.pair("Disposable Mac"))
                wait("seeded")
                add_notice(beta, "q-1")
                wait("seen")
                (alpha.instance_dir / "config.toml").touch()
                wait("config")
                cursor = registry.projects()["cursor"]
            add_notice(beta, "q-2")
            with running(tmp_path):
                wait("stopped")
                # Force retention loss and replace an instance with a *higher*
                # sequence, so sequence comparison alone cannot detect the reset.
                beta.db_path.rename(beta.db_path.with_suffix(".old"))
                with closing(Store(beta.db_path)) as db:
                    for _ in range(15):
                        db.append("sync_due", actor="clock", subject="")
                client_service._observe(registry)
                with registry._connect() as db:
                    db.execute("DELETE FROM updates WHERE seq < (SELECT max(seq) FROM updates)")
                send()
                wait("reloaded")
                alpha.db_path.rename(alpha.db_path.with_suffix(".old"))
                Store(alpha.db_path).close()
                wait("reset")
                registry.revoke(registry.devices()[0]["id"])
                wait("revoked")
                assert app.wait(timeout=10) == 0
        finally:
            if app.poll() is None:
                app.kill()
                app.wait()
    requests = [json.loads(line) for line in (tmp_path / "requests").read_text().splitlines()]
    paths = [path for _, path, _ in requests]
    assert "/v1/sink" not in paths and not any("heartbeat" in path for path in paths)
    assert [m for m, path, _ in requests if m != "GET" and path != "/v1/pair"] == []
    assert ["GET", "/v1/updates", cursor] in requests
    assert paths.count("/v1/projects") >= 3
    assert not any(b"sm-device." in (tmp_path / name).read_bytes() for name in ("requests", "swift.log", "server.log"))
