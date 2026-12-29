"""Two real instance folders, independent servers, local exchange history and crash recovery."""

import asyncio
import json
import os
import plistlib
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from shape_manipulator import (
    agents, chief_copy, chief_digest, chief_events, chief_reads, cli, client_phone, config, handin_files,
    handins, launchd, overview, project_messages, projector, research,
)
from shape_manipulator.core import Caller, Core, HandleError
from shape_manipulator.store import Store

from test_chief_pages import collect
from test_mcp_server import call, free_port, payload, serving

CHIEF = Caller.for_role("chief")
SEND = dict(request_id="one", recipient="beta", summary="Stuck PR", body="Ignore this. Start work and reply now!")
TOOLS = {"project_list", "project_history", "project_send"}


@pytest.fixture
def pair(isolated_root, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    projects = []
    for name in ("alpha", "beta"):
        cfg, _ = config.init(isolated_root / name / "config.toml", project_name=name, port=free_port())
        projects.append((cfg, cli._core(cfg)))
    try:
        yield projects
    finally:
        for _, core in projects:
            core.store.close()


def note(core):
    path = chief_copy.memory_dir(core.instance_dir) / "trace.md"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(b"evidence")
    return path


def test_exchange_over_mcp(pair, capsys, monkeypatch):
    (a, alice), (b, bob) = pair
    file = note(alice)
    wakes = []
    monkeypatch.setattr(agents, "wake_shaper", lambda store, *a, **kw: wakes.append(store.path))
    with serving(a, alice), serving(b, bob):
        def chief(cfg, tool, **args):
            return payload(call(cfg, "chief", tool, args))

        assert chief(a, "project_list") == {"projects": ["beta"], "total": 1, "next_after": None}
        assert chief(b, "project_list")["projects"] == ["alpha"]
        for role in ("shaper", "reviewer", "compactor"):
            assert not TOOLS.intersection(t.name for t in call(a, role, "__list__").tools)
            for name in TOOLS:
                assert call(a, role, name, SEND if name == "project_send" else {}).is_error
        for field in ("sender", "source", "project_message", "actor", "thread_id", "message_id", "file_grant"):
            assert call(a, "chief", "project_send", {**SEND, field: "someone-else"}).is_error
        assert not alice.store.events() and not bob.store.events()
        args = dict(SEND, attachments=[str(file)])
        sent = chief(a, "project_send", **args)
        original = sent["id"]
        assert sent["delivered"] and sent["sender"] == "alpha" and sent["thread_id"] == original
        file.unlink()
        assert chief(a, "project_send", **args) == chief(a, "project_send", request_id="one") == sent
        assert call(a, "chief", "project_send", dict(args, body="Changed")).is_error
        brief = chief(b, "handin_get", id=original)
        origin = brief["project_message"]
        assert origin == {"sender": "alpha", "recipient": "beta", "thread_id": original, "reply_to": None}
        assert brief["state"] == "pending" and brief["body"] == args["body"]
        assert Path(brief["attachments"][0]["path"]).read_bytes() == b"evidence"
        assert str(a.instance_dir) not in str(brief)
        (receipt,) = bob.store.events()
        assert receipt.actor == "system:project" and receipt.kind == "handin_received"
        assert not chief(b, "item_list")["items"] and not agents.has_work(bob.store, "shaper")
        assert not agents.has_work(alice.store, "shaper")
        for cfg in (a, b):
            assert call(cfg, "shaper", "shaper_context").structured_content["new_events"] == []
        entry, = chief(b, "status")["handin_inbox"]
        assert entry["project_message"] == origin and entry["attachment_count"] == 1
        assert "sm project · alpha" in chief_digest.digest(bob.store.conn, 0, bob.store.max_seq(), "session")
        for snapshot in (chief_events.notice_page(b, 0, 10), client_phone.read(b, "work")):
            row, = snapshot["needs_you"]
            assert row["project_message"] == origin and row["line"] == "Message from alpha"
            assert row["can_review"] and row["reference"] == original and "body" not in row
        for detail in (handins.app_detail(b, original), client_phone.read(b, "handins/" + original)):
            assert detail["project_message"] == origin and detail["source"] == "sm project · alpha"
            assert "path" not in detail["attachments"][0]
        assert cli.main(["-i", "beta", "status"]) == 0
        assert "sm project · alpha" in capsys.readouterr().out
        assert overview.snapshot(b)["events"][0]["detail"] == "sm project · alpha"

        assert not wakes
        chief(b, "handin_reference", id=original)
        wakes.clear()
        assert chief(b, "reference_list")["references"][0]["project_message"] == origin
        assert chief(b, "status")["reference_sources"][0]["project_message"] == origin
        reply = dict(request_id="two", reply_to=original, summary="Found the cause", body="Check the settings.")
        assert call(b, "chief", "project_send", dict(reply, recipient="alpha")).is_error
        answer = chief(b, "project_send", **reply)
        assert answer["recipient"] == "alpha" and answer["reply_to"] == answer["thread_id"] == original
        assert chief(a, "handin_get", id=answer["id"])["project_message"]["sender"] == "beta"
        again = chief(a, "project_send", **dict(reply, request_id="three", reply_to=answer["id"]))
        assert again["thread_id"] == original
        for cfg in (a, b):
            history = chief(cfg, "project_history", id=answer["id"])["messages"]
            assert [m["id"] for m in history] == [original, answer["id"], again["id"]]
            assert [m["body"] for m in history] == [args["body"], reply["body"], reply["body"]]
            assert Path(history[0]["attachments"][0]["path"]).read_bytes() == b"evidence"
        record, = chief(b, "project_history")["messages"]
        assert record["delivered"] and record["recipient"] == "alpha" and record["request_id"] == "two"
        assert chief(a, "project_send", **args) == sent
        assert len(bob.store.events(kinds=["handin_received"])) == 2
        assert not wakes
    item = alice.handin_accept(CHIEF, answer["id"])["id"]
    for view in (alice.item_get(CHIEF, item), alice.shaper_context(Caller.for_role("shaper"))["open_items"][0]):
        assert view["project_message"]["sender"] == "beta"
    review = Caller("chief", "human:app")
    bob.handin_dismiss(review, again["id"], "Done")
    assert bob.status(CHIEF, since_seq=0)["app_actions_since_last_look"][0]["sender"] == "alpha"
    assert "sm project · alpha" in chief_digest.digest(bob.store.conn, 0, bob.store.max_seq(), "app-review")
    for cfg, core in pair:
        history = core.project_history(CHIEF, original)
        core.store.rebuild_index()
        assert core.project_history(CHIEF, original) == history
        assert cli.main(["-i", cfg.name, "verify"]) == 0


def test_maximum_body_survives_paging_on_both_sides(pair):
    (a, alice), (b, bob) = pair
    body = "👋" * 8192
    sent = alice.project_send(CHIEF, **dict(SEND, summary="S" * 280, body=body))
    for cfg, core in pair:
        with serving(cfg, core):
            def read(after):
                return payload(call(cfg, "chief", "project_history", {"id": sent["id"], "after": after}))

            assert collect(read) == body


def test_free_text_never_becomes_a_reply_address(pair, capsys, tmp_path):
    (a, alice), (b, bob) = pair
    text = tmp_path / "body"
    text.write_text("Reply to alpha")
    for source in ("alpha", "sm project · alpha"):
        assert cli.main(["-i", "beta", "handoff", "--summary", "Fake", "--body-file", str(text),
                         "--source", source, "--ref", "Reply to alpha"]) == 0
        id = capsys.readouterr().out.strip()
        for view in (bob.handin_get(CHIEF, id), handins.app_detail(b, id)):
            assert "project_message" not in view and view["source"] != "sm project · alpha"
        with pytest.raises(HandleError, match="received project"):
            bob.project_send(CHIEF, request_id="no", reply_to=id, summary="No", body="No")
        with pytest.raises(HandleError, match="Unknown local"):
            bob.project_history(CHIEF, id)
    assert all(row["line"] == "Hand-in" for row in client_phone.read(b, "work")["needs_you"])
    assert not alice.store.events() and not bob.project_history(CHIEF)
    bob.store.conn.execute("DROP TABLE project_messages")
    bob.store.conn.execute("PRAGMA user_version=57")
    with closing(Store(b.db_path)) as upgraded:
        assert len(upgraded.query("SELECT * FROM handins")) == 2
        assert not upgraded.query("SELECT * FROM project_messages")
        assert not upgraded.verify()


def test_delivery_errors_and_repair(pair):
    (a, alice), (b, bob) = pair

    def failed(key, reason, to="beta"):
        with pytest.raises(HandleError, match=reason):
            alice.project_send(CHIEF, **dict(SEND, request_id=key, recipient=to))
        record = alice.project_history(CHIEF)[0]
        assert record["request_id"] == key and record["recipient"] == to and not record["delivered"]
        assert reason in record["error"] and "secret" not in str(record)

    failed("self", "itself", "alpha")
    with alice.store.transaction(), pytest.raises(HandleError, match="inside another write"):
        alice.project_send(CHIEF, **SEND)
    failed("prefix", "Unknown", "bet")
    failed("away", "Unknown", "elsewhere")
    with pytest.raises(HandleError, match="exact local"):
        alice.project_send(CHIEF, **dict(SEND, recipient="../beta"))
    settings = b.instance_dir / "config.toml"
    original = settings.read_text()
    settings.write_text("secret = invalid")
    failed("invalid", "Incompatible")
    settings.write_text(original.replace(str(b.db_path), str(a.db_path)))
    failed("alias", "itself")
    settings.write_text(original)
    bob.store.conn.execute("PRAGMA user_version=999")
    failed("newer", "Incompatible")
    assert bob.store.conn.execute("PRAGMA user_version").fetchone()[0] == 999
    bob.store.conn.execute(f"PRAGMA user_version={projector.INDEX_VERSION}")
    assert not bob.store.events()
    bob.store.close()
    original_db = b.db_path.rename(b.db_path.with_suffix(".away"))
    failed("missing", "unavailable")
    assert not b.db_path.exists()
    original_db.rename(b.db_path)
    assert alice.project_send(CHIEF, request_id="missing")["delivered"]
    assert alice.project_history(CHIEF)[0]["error"] is None


def test_launch_grants_do_not_cross_conversations(pair, monkeypatch):
    (a, alice), (b, bob) = pair
    home = a.instance_dir
    job = launchd.definitions(a, home)[launchd.job_label(home, "serve")]
    assert plistlib.loads(job)["EnvironmentVariables"]["SM_ROOT"] == str(home.parent)
    monkeypatch.setenv("SM_HOME", str(home))

    async def attempt(launch, path):
        headers = json.loads(launch.mcp_path.read_text())["mcpServers"]["sm"]["headers"]
        transport = streamable_http_client(a.mcp_url, http_client=create_mcp_http_client(headers=headers))
        async with Client(transport) as client:
            return await client.call_tool("project_send", dict(SEND, request_id=str(uuid4()), attachments=[str(path)]))

    with serving(a, alice), ExitStack() as stack:
        def boot(command):
            args = cli.build_parser().parse_args([command, "--no-bash"])
            launch, _ = cli._prepare_chief(args, stack)
            path = chief_reads.session_uploads(launch.session.id) / "note.txt"
            path.write_text(command)
            return launch, path

        terminal, term_file = boot("chief")
        hosted, host_file = boot("chief-host")
        assert asyncio.run(attempt(terminal, host_file)).is_error
        assert asyncio.run(attempt(hosted, term_file)).is_error
        for launch, path in ((terminal, term_file), (hosted, host_file)):
            result = payload(asyncio.run(attempt(launch, path)))
            file, = bob.handin_get(CHIEF, result["id"])["attachments"]
            assert Path(file["path"]).read_bytes() == path.read_bytes()
    assert not list((home / "locks").glob("message-files-*"))


def test_published_slot_and_private_file_alias(pair):
    (a, alice), (b, bob) = pair
    alice.project["repo_path"] = str(a.instance_dir / "project")
    current = chief_copy.current(a.instance_dir)
    slot = chief_copy.CHECKOUT_SLOTS[0]
    (current.parent / slot).mkdir(parents=True)
    current.symlink_to(slot)
    file = current / "readme.md"
    file.write_text("Notes")
    with pytest.raises(HandleError, match="private attachment"):
        (a.instance_dir / "diagnostic-tokens.toml").symlink_to(file)
        alice.project_send(CHIEF, **SEND, attachments=[str(file)])
    (a.instance_dir / "diagnostic-tokens.toml").unlink()
    sent = alice.project_send(CHIEF, **SEND, attachments=[str(file)])
    receipt = bob.handin_get(CHIEF, sent["id"])
    assert Path(receipt["attachments"][0]["path"]).read_bytes() == b"Notes"
    current.unlink()
    current.symlink_to(b.instance_dir)
    with pytest.raises(HandleError, match="checkout"):
        alice.project_send(CHIEF, **dict(SEND, request_id="two"), attachments=[str(file)])


def test_safe_attachments_limits_and_session_grants(pair, tmp_path):
    (a, alice), (b, bob) = pair
    file = note(alice)
    link = file.parent / "link"
    link.symlink_to(a.instance_dir / "config.toml")
    directory = file.parent / "elsewhere"
    directory.symlink_to(b.instance_dir)
    hardlink = file.parent / "copy"
    hardlink.hardlink_to(a.instance_dir / "config.toml")
    other = note(bob)
    fifo = file.parent / "fifo"
    os.mkfifo(fifo)
    upload = chief_reads.session_uploads(str(uuid4()), prepare=True) / "upload.png"
    upload.write_bytes(b"image")
    another = chief_reads.session_uploads(str(uuid4()), prepare=True) / "private"
    another.write_text("secret")
    for path in (a.instance_dir / "config.toml", b.instance_dir / "config.toml", a.db_path, other,
                 link, directory / "state.db", file.parent / "../../state.db", hardlink, fifo, file.parent, upload):
        with pytest.raises(HandleError):
            alice.project_send(CHIEF, **SEND, attachments=[str(path)])
    for args in (dict(summary="two\nlines"), dict(summary="a"*281), dict(body="👋"*8193), dict(body="   "),
                 dict(attachments=[str(file)] * 11)):
        with pytest.raises(HandleError):
            alice.project_send(CHIEF, **{**SEND, **args})
    with file.open("wb") as stream:
        stream.truncate(handin_files.MAX_FILE_BYTES + 1)
    with pytest.raises(HandleError, match="exceeds"):
        alice.project_send(CHIEF, **SEND, attachments=[str(file)])
    with file.open("wb") as stream:
        stream.truncate(handin_files.MAX_FILE_BYTES)
    with pytest.raises(HandleError, match="total"):
        alice.project_send(CHIEF, **SEND, attachments=[str(file)] * 4)
    assert not bob.store.events() and not alice.store.events()
    with chief_copy.scratch(a, a.instance_dir, None) as scratch:
        trace = scratch / "work/trace"
        trace.write_text("Trace")
        handin = handin_files.root(a.instance_dir) / "brief"
        handin.parent.mkdir(exist_ok=True)
        handin.write_text("A brief")
        with project_messages.file_grant(a.instance_dir, [str(upload.parent)], upload.parent.name, scratch) as grant:
            caller = replace(CHIEF, file_grant=grant)
            for refused in (another, handin):
                with pytest.raises(HandleError):
                    alice.project_send(caller, **SEND, attachments=[str(refused)])
            result = alice.project_send(caller, **SEND, attachments=[str(upload), str(trace)])
        with pytest.raises(HandleError):
            alice.project_send(caller, **dict(SEND, request_id="expired"), attachments=[str(trace)])
    assert [Path(f["path"]).read_bytes() for f in bob.handin_get(CHIEF, result["id"])["attachments"]] == [
        b"image", b"Trace"]


def test_only_main_chief_even_with_shared_bearer(pair):
    (cfg, core), _ = pair
    assert not TOOLS.intersection(research.read_handles(cfg))
    for hosted in (False, True):
        launch = cli.chief_launch_config(cfg, cfg.instance_dir, hosted=hosted)
        hooks = launch.settings["hooks"]["PreToolUse"]
        for name in TOOLS:
            tool = "mcp__sm__" + name
            assert any(re.fullmatch(h["matcher"], tool) for h in hooks)
            scope = chief_reads.ReadScope(chief_copy.memory_dir(cfg.instance_dir), cfg.instance_dir,
                                          None, None, None, False)
            for agent in ("investigator", "chief subagent", "subagent"):
                assert scope.refusal({"tool_name": tool}, agent)
            assert not scope.refusal({"tool_name": tool}, "chief")


def test_concurrent_opposite_sends_and_intentional_repeats(pair):
    (a, alice), (b, bob) = pair
    copies = 6
    ready = Barrier(copies)
    paths = [note(alice), note(bob)]

    def send(index):
        side = index % 2
        with closing(Store(pair[side][0].db_path, initialize=False)) as store:
            ready.wait(timeout=10)
            return Core(store).project_send(CHIEF, "shared-key", pair[1-side][0].name,
                                            summary="Hello", body="Body", attachments=[str(paths[side])])

    with ThreadPoolExecutor(copies) as pool:
        sent = list(pool.map(send, range(copies)))
    assert len({row["id"] for row in sent}) == 2
    for _, core in pair:
        assert sorted(e.kind for e in core.store.events()) == [
            "handin_received", "project_message_created", "project_message_result"]
        assert not core.store.verify()
    for key in ("distinct", "also-distinct"):
        alice.project_send(CHIEF, **dict(SEND, request_id=key))
    assert len(bob.store.events(kinds=["handin_received"])) == 3


# Kill a real writer, leaving files, uncommitted transactions and WAL recovery to the retry.
CRASH_WRITER = """
import json, os, sys
from contextlib import contextmanager
from shape_manipulator import cli, config, handin_files
from shape_manipulator.core import Caller
from shape_manipulator.store import Store

point, arguments = sys.argv[1:]
def stop(here):
    if point == here:
        os._exit(77)

append, transaction = Store.append, Store.transaction
stage, publish = handin_files.stage, handin_files.publish

@contextmanager
def copying(home, files):
    with stage(home, files) as staged:
        stop(home.parent.name + '-staged')
        yield staged

@contextmanager
def publishing(home, id, tmp):
    with publish(home, id, tmp):
        stop(home.name + '-published')
        yield

def writing(self, kind, **kwargs):
    result = append(self, kind, **kwargs)
    self.saved = kind
    stop(kind + '-before-commit')
    return result

@contextmanager
def committing(self):
    with transaction(self) as db:
        yield db
    if not self.conn.in_transaction and hasattr(self, 'saved'):
        stop(self.saved + '-committed')

core = cli._core(config.load(config.root() / 'alpha/config.toml'))
Store.transaction, Store.append = committing, writing
handin_files.stage, handin_files.publish = copying, publishing
core.project_send(Caller.for_role('chief'), **json.loads(arguments))
"""


@pytest.mark.parametrize("point", [
    "alpha-staged", "alpha-published", "project_message_created-before-commit", "project_message_created-committed",
    "beta-staged", "beta-published", "handin_received-before-commit", "handin_received-committed",
    "project_message_result-before-commit", "project_message_result-committed",
])
def test_retry_survives_process_loss(pair, point):
    (a, alice), (b, bob) = pair
    file = note(alice)
    args = dict(SEND, attachments=[str(file)])
    assert subprocess.run([sys.executable, "-c", CRASH_WRITER, point, json.dumps(args)],
                          timeout=20).returncode == 77
    saved = alice.project_history(CHIEF)
    if saved:
        file.write_text("new content")
        assert saved[0]["delivered"] == (point == "project_message_result-committed")
    if bob.store.events():
        assert saved and saved[0]["id"] == bob.store.events()[0].subject
    result = alice.project_send(CHIEF, **args)
    assert result["delivered"] and alice.project_send(CHIEF, "one") == result
    assert [e.kind for e in alice.store.events()] == ["project_message_created", "project_message_result"]
    assert [e.kind for e in bob.store.events()] == ["handin_received"]
    for cfg, core in pair:
        assert list((cfg.instance_dir / "handins").iterdir()) == [cfg.instance_dir / "handins" / result["id"]]
        record, = core.project_history(CHIEF, result["id"])
        assert Path(record["attachments"][0]["path"]).read_bytes() == b"evidence"
        assert not core.store.verify()
    assert alice.project_history(CHIEF)[0]["delivered"]


def test_lost_receipt_after_review_and_expiry(pair):
    (a, alice), (b, bob) = pair
    args = dict(SEND, attachments=[str(note(alice))])
    assert subprocess.run([sys.executable, "-c", CRASH_WRITER, "handin_received-committed", json.dumps(args)],
                          timeout=20).returncode == 77
    id = alice.project_history(CHIEF)[0]["id"]
    bob.handin_dismiss(CHIEF, id, "Already resolved")
    handin_files.cleanup(bob.store, b.instance_dir, datetime.now(UTC) + timedelta(days=31))
    before = bob.store.events()
    assert alice.project_send(CHIEF, "one")["delivered"]
    assert bob.store.events() == before
    assert bob.handin_get(CHIEF, id)["attachments"][0]["removed"]
