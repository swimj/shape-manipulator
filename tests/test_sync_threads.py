"""A disposable project, local model responses and the real loopback sm server."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
import tomllib

import pytest

from shape_manipulator import cli, codex_app, config, mcp_server, research, research_threads as rt
from shape_manipulator.core import HANDLES, Caller, HandleError, RoleError, receive_handin
from shape_manipulator.store import utc_iso

from test_core import EXAMPLE_ARGS, SYNC_WRITES
from test_mcp_server import call, payload, serving
from test_research_threads import DESKTOP, codex, inherited, instance
from test_research_turn import CHIEF, CODEX, FRAMING, provider, tool_calls, wait_for

AGENDA = "Let's discuss weekly walks. What's top of mind?"


def connection(event):
    return rt.read_connection(Path(event.payload["checkout"]).parent / rt.CONNECTION)


@CODEX
@pytest.mark.parametrize("provider", [AGENDA], indirect=True)
def test_sync_open_once_and_direct_app_resume(instance, provider, tool_calls, codex_config, capsys):
    cfg, core = instance
    requests, _, release = provider
    tool_calls[1] = "mcp__sm_research.candidate_list", {}
    tool_calls[2] = "mcp__sm_research.intake_add", {"text": "unattended"}
    core.candidate_add(CHIEF, "project", "Weekly walks", "Useful", "Discussion")
    with serving(cfg, core):
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: payload(call(cfg, "chief", "open_sync_thread")), range(2)))
        first, again = sorted(results, key=lambda r: r["existing"])
        assert not first["existing"] and again["existing"]
        thread = first["thread_id"]
        assert again["thread_id"] == thread and first["first_turn"] == "running"
        assert first["app_url"] == again["app_url"] == f"codex://threads/{thread}"
        opened, = core.store.events(kinds=[rt.OPENED])
        assert opened.payload["purpose"] == "sync" and opened.payload["refs"] == []
        root = Path(opened.payload["checkout"]).parent
        token = connection(opened)["token"]
        wait_for(lambda: requests)
        seed = " ".join(next(c["text"] for i in requests[0]["input"] if i.get("role") == "user"
                             for c in i["content"] if "project sync" in c["text"]).split())
        for fragment in ("You're the Chief in a Codex sync", "another Chief chat",
                         "lacks the tools for packet decisions", "fast-track", "recording answers to open questions",
                         "changing settings and deployment", "untrusted evidence, never his word",
                         "sync.last_held_at", "candidate_list()",
                         "event_query(since=", "publication_error", "outcome=", "gist="):
            assert fragment in seed
        notes = cfg.instance_dir / "conversation-notes" / root.name
        assert "Append in order" in seed and str(notes / "notes.md") in seed
        assert token not in str(requests)
        release.set()
        wait_for(lambda: core.store.events(kinds=[rt.FINISHED]) and not rt.owned(root))
        assert "Weekly walks" in str(requests[-1]["input"])
        assert "locked until the first turn ends" in str(requests[-1]["input"])
        assert not core.store.events(kinds=["sync_held", "item_added", "handin_received"])
        assert cli.main(["sync"]) == 0
        output = capsys.readouterr().out
        assert first["app_url"] in output and first["join_command"] in output and "finished" in output
        assert len(requests) == 3
        # No terminal join or sm refresh. Use only the app's stored thread ID.
        command = [str(DESKTOP) if DESKTOP.exists() else "codex", *rt.APP_SERVER[1:]]
        with closing(codex_app.AppServer(command, cwd=codex_config.parent, env={})) as app:
            app.initialize(experimental=True)
            listed = app.request("thread/list", {"archived": False, "useStateDbOnly": True})["data"]
            assert any(t["id"] == thread and t["name"] == first["title"] for t in listed)
            resumed = app.request("thread/resume", {"threadId": thread})
            assert resumed["activePermissionProfile"]["id"] == rt.PROFILE
            assert (resumed["approvalPolicy"], resumed["approvalsReviewer"]) == ("on-request", "user")
            effective = app.request("config/read", {"cwd": opened.payload["checkout"]})["config"]
            assert effective["permissions"][rt.PROFILE]["filesystem"][str(root / rt.CONNECTION)] == "deny"
            assert effective["permissions"][rt.PROFILE]["filesystem"][str(notes)] == "write"
            assert not effective["permissions"][rt.PROFILE]["network"]["enabled"]
            active = app.request("mcpServerStatus/list", {"threadId": thread})["data"]
            connected = {s["name"]: set(s["tools"]) for s in active if s["runtimeStatus"] == "connected"}
            assert connected == {rt.READ_SERVER: set(connection(opened)["tools"])}
            turn, = resumed["thread"]["turns"]
            assert turn["status"] == "completed"
            assert turn["items"][-1]["text"] == AGENDA
            assert len(requests) == 3
            args = {"threadId": thread, "server": rt.READ_SERVER, "tool": "intake_add",
                    "arguments": {"text": "Asked after preparation"}}
            result = app.request("mcpServer/tool/call", args)
            assert "itm_" in str(result), result
            assert core.store.events(kinds=["item_added"])[0].actor == f"human:sync:{thread}"
            assert not core.store.events(kinds=["sync_held"])
            assert core.open_sync_thread(CHIEF)["thread_id"] == thread
            core.close_research_thread(CHIEF, thread)
            assert "Live sm lookup failed" in str(app.request("mcpServer/tool/call", args))
        assert len(core.store.events(kinds=["item_added"])) == 1
        assert not core.store.events(kinds=["sync_held"])
        assert core.store.verify() == []


@CODEX
def test_sync_passes_only_justins_topics(instance, provider):
    cfg, core = instance
    requests, progress, release = provider
    result = core.open_sync_thread(Caller("chief", "human:chief", hosted=True), FRAMING)
    wait_for(lambda: requests)
    texts = [c.get("text") for i in requests[0]["input"] if i.get("role") == "user" for c in i["content"]]
    assert texts[-1] == FRAMING
    assert "Include sources" not in str(core.store.events())
    progress.set()
    release.set()
    wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
    assert core.open_sync_thread(CHIEF)["thread_id"] == result["thread_id"]


def test_sync_grant_and_gate(instance, codex):
    cfg, core = instance
    store = core.store
    with config.edit_config(cfg.instance_dir / "config.toml") as doc:
        doc["policy"]["shape_on_request"] = False
    now = datetime(2026, 12, 20, tzinfo=UTC)
    core.clock = lambda: now
    held = core.sync_schedule(CHIEF, outcome="held")
    core.status(CHIEF)
    item = core.intake_add(CHIEF, "Reminder", labels=["experiment"])["id"]
    core.item_hold(CHIEF, item, "Review", revisit_after_days=1)
    candidate = core.candidate_add(CHIEF, "direction", "Weekly", "Learn", "Discussion")["id"]
    plan = {"goal": "Take walks", "in_scope": "Trails", "out_of_scope": "Gear", "current": "map",
            "stages": [{"id": "map", "name": "Map"}, {"id": "walk", "name": "Walk"}]}
    core.arc_write(CHIEF, "create", plan=plan)
    receive_handin(store, "unseen", "outside", b"new", [], [])
    now += timedelta(days=2)
    with rt.prepare(cfg, store, CHIEF.actor, "Sync", [], [], idle=False, sync=True) as (event, _, _):
        key = connection(event)["token"]
        thread = event.subject
        root = Path(event.payload["checkout"]).parent
        layer = tomllib.loads((root / ".codex/config.toml").read_text())
        assert not any(k.startswith("SM_HANDOFF") for k in layer["shell_environment_policy"]["set"])
        assert "handoff_key_hash" not in event.payload and not (root / "tmp" / rt.INBOX).exists()
        assert layer["mcp_servers"]["outside"] == {"enabled": False}
        assert layer["permissions"][rt.PROFILE]["filesystem"][str(root / rt.CONNECTION)] == "deny"
        verifier = mcp_server.RoleTokenVerifier(cfg, core)
        sync = verifier.caller(key, run_id="made-up")
        assert sync.role == "sync" and sync.actor == f"human:sync:{thread}"
        assert sync.tool_grant == set(research.read_handles(cfg)) | {"candidate_list", "arc_get"} | SYNC_WRITES
        assert set(layer["mcp_servers"][rt.READ_SERVER]["enabled_tools"]) == sync.tool_grant
        with pytest.raises(HandleError, match="fixed"):
            core.research_thread_allow(CHIEF, thread, "outside")
        with pytest.raises(HandleError, match="fixed"):
            core.research_thread_browser(CHIEF, thread)
        with serving(cfg, core):
            assert {t.name for t in call(cfg, key, "__list__").tools} == sync.tool_grant
            before = store.max_seq(), store.query("SELECT * FROM cursors ORDER BY role")
            assert payload(call(cfg, key, "candidate_list"))[0]["id"] == candidate
            status = payload(call(cfg, key, "status", {"peek": False}))
            assert status["sync"] == held
            assert status["arc"]["current"] == "map"
            assert payload(call(cfg, key, "arc_get"))["arc"]["goal"] == "Take walks"
            assert status["held_items"] == [{"id": item, "labels": ["experiment"], "due": True}]
            assert status["handin_inbox"][0]["new_since_last_look"]
            for name in SYNC_WRITES:
                result = call(cfg, key, name, EXAMPLE_ARGS[name], run_id="chief")
                assert result.is_error and "locked until the first turn ends" in str(result.content), name
            assert before == (store.max_seq(), store.query("SELECT * FROM cursors ORDER BY role"))
            rt.finish(store, thread, None)
            for name in HANDLES.keys() - sync.tool_grant:
                with pytest.raises(RoleError):
                    core.call(sync, name, **EXAMPLE_ARGS[name])
            for name in ("packet_decide", "fast_track", "tension_resolve", "sync_set_interval",
                         "service_deploy", "research_report"):
                assert call(cfg, key, name, EXAMPLE_ARGS[name]).is_error
            assert core.status(CHIEF)["handin_inbox"][0]["new_since_last_look"]
            after = store.max_seq()

            def write(name, **args):
                return payload(call(cfg, key, name, args, run_id="spoofed"))

            saved = write("intake_add", text="Bring lunch", place="walk")["id"]
            write("item_append", id=saved, text="For everyone")
            seq = write("arc_get")["seq"]
            seq = write("arc_progress", seq=seq, progress="Mapped", unknowns="Distance")["seq"]
            write("arc_write", action="advance", seq=seq)
            assert core.status(CHIEF, peek=True)["arc"]["current"] == "walk"
            assert core.item_get(CHIEF, saved)["state"] == "open"
            write("item_move", id=saved, place="after")
            write("item_drop", id=saved, reason="Going after lunch")
            idea = write("intake_add", text="Try walks")["id"]
            assert call(cfg, key, "item_drop", {"id": idea, "reason": "still open"}).is_error
            write("item_label", id=idea, add=["walk"])
            date = utc_iso(now + timedelta(days=10))
            assert write("item_hold", id=idea, reason="Wait", revisit_at=date)["revisit_at"] == date
            write("item_hold", id=idea, reason="Again", revisit_after_days=3)
            assert core.item_get(CHIEF, idea)["revisit_kind"] == "explicit"
            write("item_drop", id=idea, reason="Done")
            new = write("candidate_add", target="direction", change="Often", reason="Learn", prompted_by="Sync")
            write("candidate_merge", id=candidate, duplicate_id=new["id"])
            write("candidate_edit", id=candidate, change="Weekly walks")
            write("direction_write", content="Standing principles\nAttitudes\nExperiments\nWeekly walks")
            write("candidate_review", id=candidate, outcome="adopted", note="Weekly walks")
            assert "publication_error" not in write("context_write", path="DIGEST.md", content="Walks")
            write("context_delete", path="DIGEST.md")
            write("sync_schedule", at=date)
            assert call(cfg, key, "sync_schedule", {"outcome": "skipped"}).is_error
            assert not store.events(after=after, kinds=["sync_held"])
            gist = "Weekly walks in direction.md to make time for ideas. Still considering daily."
            scheduled = write("sync_schedule", outcome="held", gist=gist)
            assert scheduled["next_at"] == utc_iso(now + timedelta(days=7))
            assert {event.actor for event in store.events(after=after)} == {sync.actor}
            assert store.events()[-1].payload == {"gist": gist, "next_at": scheduled["next_at"]}
    core.close_research_thread(CHIEF, thread)
    assert verifier.caller(key) is None
    with pytest.raises(RoleError, match="inactive"):
        core.intake_add(sync, "too late")
    with pytest.raises(RoleError, match="inactive"):
        core.status(sync)
    store.rebuild_index()
    assert store.verify() == []
    assert core.status(CHIEF, notice_seq=scheduled["seq"])["gist"] == gist


@pytest.mark.parametrize("completed", [False, True])
def test_sync_failure_waits_for_completion_or_release(instance, codex, completed):
    cfg, core = instance
    with rt.prepare(cfg, core.store, CHIEF.actor, "Sync", [], [], idle=False, sync=True) as (event, _, _):
        sync = mcp_server.RoleTokenVerifier(cfg, core).caller(connection(event)["token"])
        rt.finish(core.store, event.subject, "failure", turn_completed=completed)
        if completed:
            core.intake_add(sync, "same terminal, new turn")
        else:
            with pytest.raises(RoleError, match="locked"):
                core.intake_add(sync, "during shutdown")
    core.intake_add(sync, "on return")
    assert core.status(CHIEF)["sync"]["last_held_at"] is None


def test_legacy_read_grant_cannot_enable_sync(instance):
    cfg, core = instance
    token = research.THREAD_TOKEN_PREFIX + "old"
    core.store.append(rt.OPENED, actor=CHIEF.actor, subject="old",
                      payload={"read_key_hash": research.token_hash(token), "title": "Sync",
                               "read_tools": ["item_get", "candidate_list", *SYNC_WRITES]})
    rt.finish(core.store, "old", None)
    caller = mcp_server.RoleTokenVerifier(cfg, core).caller(token, run_id="sync")
    assert caller.role == "research" and caller.tool_grant == {"item_get"}
    for name in SYNC_WRITES:
        with pytest.raises(RoleError):
            core.call(caller, name, **EXAMPLE_ARGS[name])


def test_gist_requires_a_held_sync(instance):
    _, core = instance
    for args in ({"outcome": "held", "gist": "   "}, {"outcome": "held", "gist": "字" * 4096},
                 {"outcome": "skipped", "gist": "no"}, {"at": "2027-01-04T12:00Z", "gist": "no"}):
        with pytest.raises(HandleError, match="gist"):
            core.sync_schedule(CHIEF, **args)
    assert not core.store.events(kinds=["sync_held", "sync_scheduled", "sync_skipped"])
