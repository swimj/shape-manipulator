"""Milestone 3: the MCP server over real streamable HTTP with role tokens."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from shape_manipulator.config import Config
from shape_manipulator.core import HANDLES, Core
from shape_manipulator.mcp_server import http_app
from shape_manipulator.store import Store

TOKENS = {"chief": "tok-chief", "shaper": "tok-shaper", "compactor": "tok-compactor"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server():
    cfg = Config(port=free_port(), tokens=dict(TOKENS))
    cfg.policy["shape_on_request"] = False  # never launch real shaper runs from tests
    core = Core(Store(":memory:"))
    srv = uvicorn.Server(uvicorn.Config(http_app(core, cfg), host=cfg.host, port=cfg.port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        try:
            if httpx.get(f"http://127.0.0.1:{cfg.port}/healthz").status_code == 200:
                break
        except httpx.ConnectError:
            time.sleep(0.05)
    yield cfg, core
    srv.should_exit = True
    thread.join(timeout=5)


async def _call(cfg: Config, role: str | None, tool: str, args: dict | None = None, run_id: str | None = None):
    headers = {}
    if role:
        headers["Authorization"] = f"Bearer {TOKENS.get(role, role)}"
    if run_id:
        headers["X-SM-Run"] = run_id
    transport = streamable_http_client(cfg.mcp_url, http_client=create_mcp_http_client(headers=headers))
    async with Client(transport) as client:
        if tool == "__list__":
            return await client.list_tools()
        return await client.call_tool(tool, args or {})


def call(cfg, role, tool, args=None, run_id=None):
    return asyncio.run(_call(cfg, role, tool, args, run_id))


def payload(result) -> object:
    assert not result.is_error, result.content[0].text
    if result.structured_content is not None:
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    return json.loads(result.content[0].text)


def test_unauthenticated_requests_get_401(server):
    cfg, _ = server
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    hdrs = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    assert httpx.post(cfg.mcp_url, json=body, headers=hdrs).status_code == 401
    bad = {**hdrs, "Authorization": "Bearer not-a-token"}
    assert httpx.post(cfg.mcp_url, json=body, headers=bad).status_code == 401


def test_lists_every_handle(server):
    cfg, _ = server
    tools = call(cfg, "shaper", "__list__")
    assert {t.name for t in tools.tools} == set(HANDLES)


def test_compactor_publishes_summary_over_mcp(server):
    cfg, core = server
    run_id = "run_summary"
    start = core.store.append("compaction_started", actor=f"compactor:{run_id}", subject=run_id)
    summary = "The wiki now explains how to review a compaction."
    args = {"through_seq": start.seq, "seqs": [], "summary": summary,
            "pages": [{"path": "index.md", "content": "Open each compaction to review its pages.", "source_seqs": []}]}
    published = payload(call(cfg, "compactor", "wiki_publish", args, run_id=run_id))
    event = core.store.events(kinds=["wiki_compacted"])[-1]
    assert event.seq == published["seq"] and event.payload["summary"] == summary


def test_chief_can_add_intake_and_read_status(server):
    cfg, core = server
    out = payload(call(cfg, "chief", "intake_add", {"text": "try a dark mode toggle"}))
    assert out["id"].startswith("itm_")
    ev = core.store.events()[-1]
    assert (ev.kind, ev.actor) == ("item_added", "human:chief")

    status = payload(call(cfg, "chief", "status", {}))
    assert status["items"]["open"] >= 1


def test_shaper_is_refused_packet_decide(server):
    cfg, core = server
    before = core.store.max_seq()
    result = call(cfg, "shaper", "packet_decide", {"id": "pkt_x", "decision": "go"})
    assert result.is_error
    assert "refused" in result.content[0].text and "packet_decide" in result.content[0].text
    assert core.store.max_seq() == before


def test_shaper_flow_records_run_id_as_actor(server):
    cfg, core = server
    item = payload(call(cfg, "chief", "intake_add", {"text": "rename the settings page"}))["id"]
    ctx = payload(call(cfg, "shaper", "shaper_context", {}, run_id="run_abc"))
    assert any(i["id"] == item for i in ctx["open_items"])
    pkt = payload(
        call(
            cfg, "shaper", "packet_propose",
            {"title": "Rename settings", "size": "S", "body_md": "## Goal\nx", "item_ids": [item], "rationale": "small"},
            run_id="run_abc",
        )
    )["id"]
    assert core.store.events()[-1].actor == "shaper:run_abc"
    payload(call(cfg, "shaper", "run_complete", {"role": "shaper", "through_seq": ctx["through_seq"]}))

    late = payload(call(cfg, "chief", "intake_add", {"text": "Update the settings breadcrumb too"}))["id"]
    revised = payload(call(cfg, "shaper", "packet_revise", {
        "id": pkt, "body_md": "Rename settings and update its breadcrumb.", "rationale": "Same rename", "item_ids": [late],
    }))
    assert revised["state"] == "proposed"
    assert payload(call(cfg, "chief", "packet_get", {"id": pkt}))["item_ids"] == [item, late]
    decided = payload(call(cfg, "chief", "packet_decide", {"id": pkt, "decision": "go"}))
    assert decided["state"] == "approved"


def test_handle_errors_surface_as_tool_errors(server):
    cfg, _ = server
    result = call(cfg, "chief", "packet_get", {"id": "pkt_missing"})
    assert result.is_error and "no packet" in result.content[0].text


def test_shaper_abandons_and_reproposes_over_mcp(server):
    cfg, core = server
    item = payload(call(cfg, "chief", "intake_add", {"text": "Export my notes"}))["id"]
    brief = {"title": "Export notes", "size": "S", "body_md": "Export JSON.", "item_ids": [item], "rationale": "r"}
    original = payload(call(cfg, "shaper", "packet_propose", brief))
    core.store.append("run_failed", actor="dispatcher", subject=original["id"])
    args = {"id": original["handle"], "reason": "Justin needs CSV for his spreadsheet."}
    assert call(cfg, "shaper", "packet_abandon", {"id": original["handle"]}).is_error
    assert call(cfg, "chief", "packet_abandon", args).is_error
    assert payload(call(cfg, "shaper", "packet_abandon", args))["state"] == "abandoned"
    replacement = payload(call(cfg, "shaper", "packet_propose",
                               {**brief, "body_md": "Export CSV.", "supersedes": original["handle"]}))
    packet = payload(call(cfg, "chief", "packet_get", {"id": replacement["id"]}))
    assert packet["supersedes"] == original["id"] and packet["state"] == "proposed"


def test_implementer_has_no_token(server):
    cfg, _ = server
    assert "implementer" not in cfg.tokens  # the implementer never reaches the control plane


def test_chief_lists_banked_followups(server):
    cfg, _ = server
    assert not call(cfg, "chief", "followup_list", {}).is_error
    assert call(cfg, "shaper", "followup_list", {}).is_error
