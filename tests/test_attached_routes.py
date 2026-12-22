"""Resume the attached plan with a disposable Codex home and local Responses provider."""

import subprocess
import time

import tomlkit

from shape_manipulator import config, dispatch

from test_dispatch_harvest import CHIEF, FakeGh, propose
from test_research_threads import instance
from test_research_turn import CODEX, SM, provider, terminal, tool_calls, wait_for


@CODEX
def test_attached_retry_and_rejoin_keep_thread_settings(instance, provider, codex_config):
    _, core = instance
    requests, progress, release = provider
    personal = tomlkit.loads(codex_config.read_text())
    del personal["notify"]
    defaults = {"model": "gpt-6.1-terra", "model_reasoning_effort": "medium", "service_tier": "priority"}
    personal.update(defaults)
    codex_config.write_text(tomlkit.dumps(personal))
    plan = {"model": "gpt-6.3-astra", "reasoning_effort": "high"}
    with config.edit_config(config.home() / "config.toml") as doc:
        doc["routes"] = {"complex": plan}
        doc["implementer"] = {"model": "gpt-6.1-terra", "reasoning_effort": "low", "service_tier": "default"}
    cfg = config.load()
    pid = propose(core, "attached")
    core.packet_decide(CHIEF, pid, "go", route="complex")
    progress.set()
    release.set()
    result = dispatch.dispatch_once(cfg, core.store, cfg.instance_dir, cmd=FakeGh())
    assert core._packet(pid)["stop_reason"] == "plan_ready", result
    started, = core.store.events(kinds=["run_started"])
    assert started.payload["requested_implementer"] == plan
    assert started.payload["applied_route"] == "complex"
    assert {key: started.payload[key] for key in plan} == plan
    assert started.payload["service_tier"] == "default"
    assert requests[0]["model"] == plan["model"] and requests[0]["reasoning"]["effort"] == "high"

    # No terminal. sm has already recorded run_joined when the client fails.
    failed = subprocess.run([*SM, "attach", pid], stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
    assert failed.returncode != 0 and core._packet(pid)["joined"]
    with config.edit_config(cfg.instance_dir / "config.toml") as doc:
        del doc["routes"]["complex"]

    def ask(send, prompt):
        count = len(requests)
        send(prompt)
        time.sleep(0.3)
        send(b"\r")
        wait_for(lambda: len(requests) > count)
        return requests[-1]

    with terminal(f"sm attach {pid}") as (expect, send):
        expect(b"Findings789")
        retry = ask(send, b"Continue123")
        assert retry["model"] == plan["model"] and retry["reasoning"]["effort"] == "high"
        assert retry.get("service_tier") is None
        expect(b"state=done")
        send(b"/model")
        time.sleep(0.3)
        send(b"\r")
        expect(b"Select Model and Effort")
        send(b"\x1b[B\r")
        expect(b"Select Reasoning Level")
        send(b"\r")
        expect(b"gpt-")
        changed = ask(send, b"Change456")
        assert changed["model"] != plan["model"]

    # Restore unrelated personal defaults even if the TUI saved the selection globally.
    personal = tomlkit.loads(codex_config.read_text())
    personal.update(defaults)
    codex_config.write_text(tomlkit.dumps(personal))
    with terminal(f"sm attach {pid}") as (expect, send):
        expect(b"Change456")
        later = ask(send, b"Rejoin789")
        assert later["model"] == changed["model"]
        assert later["reasoning"]["effort"] == changed["reasoning"]["effort"]
        expect(b"state=done")
    assert core.store.verify() == []
