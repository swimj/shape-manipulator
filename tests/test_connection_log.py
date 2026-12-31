import json
from pathlib import Path
from uuid import uuid4

import httpx
from starlette.testclient import TestClient

from shape_manipulator import client_service, client_store, connection_log, diagnostics
from test_client_service import login
from test_diagnostics import approve, instance, publish
from test_mcp_server import serving


def sample(**changes):
    return dict(id=str(uuid4()).upper(), app="1.2.3", service="1.2.4", dropped=0,
                entry=dict(time=5000, stream="read", event="snapshot", reason="ok", milliseconds=300,
                           timing=dict(link=dict(reused=False, proxy=True, connect=100),
                                       mini=dict(total=50, sm=15, git=25, processing=10)))) | changes


def test_native_batches_are_atomic_and_scoped():
    app = client_service.application(client_service.Settings())
    with TestClient(app, base_url="http://127.0.0.1:8736/v1/") as client:
        good = sample()
        assert client.post("connections", json={"rows": [good]}).status_code == 401
        client.headers.update(login(client))
        entry = good["entry"]
        for bad in [sample(device="local"), sample(app="mini.ts.net"), sample(service="127.0.0.1"),
                    sample(entry=entry | {"project": "alpha"}), sample(entry=entry | {"reason": "message text"}),
                    sample(entry=entry | {"timing": {"link": {"reused": 1, "proxy": False}}}),
                    sample(entry=entry | {"timing": {"mini": entry["timing"]["mini"] | {"other": 1}}})]:
            assert client.post("connections", json={"rows": [good, bad]}).status_code == 400
        assert connection_log.report({})["rows"] == []
        for _ in range(2):
            assert client.post("connections", json={"rows": [good]}).status_code == 204
        client.headers.update(login(client, "Second Mac"))
        assert client.post("connections", json={"rows": [good]}).status_code == 204
        rows = connection_log.report({"mode": "raw"})["rows"]
        assert [r["device"] for r in rows] == [d["id"] for d in client_store.ClientStore().devices()]
        assert (client_store.directory() / "connections.db").stat().st_mode & 0o777 == 0o600


def test_retention_and_paging(monkeypatch):
    client_store.prepare()
    monkeypatch.setattr(connection_log, "LIMIT", 52)
    connection_log.save("mac", {"rows": [sample() for _ in range(55)]})
    first = connection_log.report({"mode": "raw"})
    assert len(first["rows"]) == 50 and first["rows"][0]["seq"] == 4
    second = connection_log.report({"mode": "raw", "offset": str(first["next_offset"])})
    assert [r["seq"] for r in second["rows"]] == [54, 55] and second["next_offset"] is None
    monkeypatch.setattr(connection_log.time, "time", lambda: first["end"] + connection_log.KEEP)
    assert connection_log.report({"start": str(first["start"]), "end": str(first["end"])})["rows"] == []


def test_agent_breakdown(instance):
    cfg, core = instance
    origin = f"http://127.0.0.1:{cfg.port}"
    declaration = (Path(__file__).parents[1] / "ops/diagnostics.toml").read_text()
    publish(cfg, declaration.replace("http://127.0.0.1:8738", origin))
    cfg = approve(cfg, {origin: []})
    client_store.prepare()
    connection_log.save("mac", {"rows": [
        sample(dropped=64), sample(entry=sample()["entry"] | {"timing": {}}),
        sample(entry=dict(time=1, stream="work", event="change", reason="ok", milliseconds=123)),
        sample(app="2.0.0"), sample(service="unknown")]})
    with serving(cfg, core):
        assert httpx.get(origin + "/diagnostics/connections", headers={"Host": "elsewhere"}).status_code == 403
        assert httpx.get(origin + "/diagnostics/connections?end=bad").status_code == 400
        result = diagnostics.call(cfg, "connections", {})
        rows = json.loads(result["body"])["rows"]
        assert len(rows) == 3
        assert rows[0] == dict(device="mac", app="1.2.3", service="1.2.4", dropped=64, events=3,
                               requests=2, unknown_setup=1, unknown_mini=1, unknown_network=1,
                               mean_setup_ms=100, mean_mini_ms=50, mean_network_ms=250)
        raw = json.loads(diagnostics.call(cfg, "connections", {"mode": "raw"})["body"])
        assert len(raw["rows"]) == 5
