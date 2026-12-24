"""Release-only integration test against the same tag sm upgrade would install."""

import json
import os
import subprocess
import sys

import pytest

from shape_manipulator import client_store, config, upgrade
from test_mac_client import add_notice, running, swift_client
from test_mac_recovery import port

# Run setup and both grant changes under the tagged package. The candidate must
# not open the registry or project before the released service has shut down.
SETUP = """
from contextlib import closing
from shape_manipulator import client_store, config
from shape_manipulator.store import Store
cfg, _ = config.init(config.root() / "demo/config.toml", project_name="demo")
with closing(Store(cfg.db_path)) as db:
    db.append("sync_due", actor="clock", subject="")
registry = client_store.ClientStore()
print(registry.mini_id, registry.pair("Release Mac"))
"""

GRANT = """
from shape_manipulator import client_store
registry = client_store.ClientStore()
device, = registry.devices()
assert registry.set_write(device["id"], True)
assert registry.set_chat(device["id"], True)
print(device["id"])
"""

SERVICE = """
import uvicorn
from shape_manipulator import client_service
bind = client_service.settings()
uvicorn.run(client_service.application(bind), host=bind.host, port=bind.port, access_log=False, timeout_graceful_shutdown=1)
"""


@pytest.mark.skipif(sys.platform != "darwin", reason="Mac app and URLSession")
def test_previous_release(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    tag = upgrade.latest_tag()
    with capsys.disabled():
        print(f"\nUpgrading from {tag}", flush=True)
    source = tmp_path / "released"
    subprocess.run(["git", "clone", "--quiet", "--depth=1", "--branch", tag, upgrade.REPO, source],
                   check=True, timeout=60)
    python = source / ".venv/bin/python"
    subprocess.run(["uv", "sync", "--quiet", "--project", source, "--frozen", "--no-dev", "--python", sys.executable],
                   env=dict(os.environ, UV_PROJECT_ENVIRONMENT=str(source / ".venv")), check=True, timeout=90)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("PYTHONPATH", raising=False)

    def released(script):
        return subprocess.check_output([python, "-c", script], cwd=tmp_path, text=True, timeout=15).strip()

    mini_id, code = released(SETUP).split()
    http_port = port()
    (client_store.directory() / "server.toml").write_text(f"port = {http_port}\n")
    address = f"http://127.0.0.1:{http_port}"
    with running(tmp_path, SERVICE, python=python), swift_client(
            tmp_path, "client_release.swift", source=source) as (app, send, wait):
        for value in ("release", address, mini_id, code):
            send(value)
        wait("paired")
        device = released(GRANT)
        send()
        wait("done")
        assert app.wait(timeout=10) == 0
    cursor = released("from shape_manipulator.client_store import ClientStore; print(ClientStore().projects()['cursor'])")

    monkeypatch.setattr(upgrade.implementer, "settings", lambda *a, **kw: {})
    assert upgrade.prepare_instances() == 0
    registry = client_store.ClientStore()
    assert registry.mini_id == mini_id
    cfg = config.load(config.root() / "demo/config.toml")
    add_notice(cfg, "q-1")
    # Use the existing request recorder without its gateway and early EOF faults.
    for name in ("gateway", "closed"):
        (tmp_path / name).touch()
    with running(tmp_path), swift_client(tmp_path, "client_release.swift") as (app, send, wait):
        for value in ("candidate", address, mini_id):
            send(value)
        wait("restored")
        add_notice(cfg, "q-2")
        wait("done")
        assert app.wait(timeout=10) == 0
    requests = [json.loads(line) for line in (tmp_path / "requests").read_text().splitlines()]
    assert [c for _, path, c in requests if path == "/v1/updates"] == [cursor]
    assert all(method == "GET" for method, _, _ in requests)
    assert [row["id"] for row in registry.devices()] == [device]
