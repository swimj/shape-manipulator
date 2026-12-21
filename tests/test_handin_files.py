"""Outside hand-in files through the local CLI, inbox and review handles."""

import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from shape_manipulator import cli, command_log, config, handin_files
from shape_manipulator.core import Caller, Core, receive_handin
from shape_manipulator.store import Store, utc_iso

CHIEF = Caller.for_role("chief")


@pytest.fixture
def inbox(isolated_root, tmp_path, monkeypatch):
    home = isolated_root / "demo"
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    # Files belong to the selected instance even with a separate SQLite location.
    cfg.db_path = tmp_path / "db/state.db"
    (home / "config.toml").write_text(config.render(cfg))
    monkeypatch.chdir(tmp_path)
    Path("brief.md").write_text("Evidence from the feed")
    store = Store(cfg.db_path)
    yield Core(store, instance_dir=home)
    store.close()


def submit(capsys, *files, error=None):
    args = ["-i", "demo", "handoff", "--summary", "Feed", "--source", "note", "--body-file", "brief.md"]
    for path in files:
        args.extend(["--attach", str(path)])
    code = cli.main(args)
    out, err = capsys.readouterr()
    if error:
        assert code != 0 and not out and error in err, err
    else:
        assert code == 0 and not err, err
        return out.strip()


def test_receipt_and_review(inbox, capsys):
    home = inbox.instance_dir
    image, data = b"\x89PNG\x00private pixels", b'{"private":"payload"}'
    Path("a.png").write_bytes(image)
    Path("b.json").write_bytes(data)
    first = submit(capsys, "a.png", "b.json")
    Path("a.png").unlink()
    Path("b.json").write_bytes(b"changed")
    event, = inbox.store.events()
    metadata = [{"name": "a.png", "size": len(image), "type": "image/png"},
                {"name": "b.json", "size": len(data), "type": "application/json"}]
    assert (event.kind, event.subject) == ("handin_received", first)
    assert event.payload == {"summary": "Feed", "source": "note", "body": "Evidence from the feed",
                             "labels": [], "refs": [], "attachments": metadata}
    assert command_log.recent(home, "handoff", 1)[0]["args"]["attach"] == command_log.REDACTED
    assert cli.main(["status"]) == 0
    assert "2 attachments" in capsys.readouterr().out
    entry, = inbox.status(CHIEF)["handin_inbox"]
    assert entry["attachment_count"] == 2
    assert cli.main(["snapshot"]) == 0
    snapshot = capsys.readouterr().out
    assert "private pixels" not in snapshot and "b.json" not in snapshot

    files = inbox.handin_get(CHIEF, first)["attachments"]
    paths = [Path(f["path"]) for f in files]
    assert all(p.is_absolute() and p.parent == home / "handins" / first for p in paths)
    assert [p.read_bytes() for p in paths] == [image, data]
    assert files == [dict(m, path=str(p), removed=False) for m, p in zip(metadata, paths)]
    item = inbox.handin_accept(CHIEF, first)["id"]

    second = submit(capsys, "b.json")
    dismissed, = inbox.handin_get(CHIEF, second)["attachments"]
    assert Path(dismissed["path"]).read_bytes() == b"changed"
    pending = submit(capsys, "b.json")
    dismissed_at = datetime.now(UTC)
    inbox.clock = lambda: dismissed_at
    result = inbox.handin_dismiss(CHIEF, second, "folded into Feed")
    deadline = dismissed_at + timedelta(days=30)
    assert result["attachment_cleanup_at"] == utc_iso(deadline)
    plain = submit(capsys)
    assert "attachments" not in inbox.store.events()[-1].payload
    assert inbox.store.verify() == []
    inbox.store.rebuild_index()
    assert inbox.handin_get(CHIEF, plain)["attachments"] == []
    assert [h["attachment_count"] for h in inbox.status(CHIEF)["handin_inbox"]] == [1, 0]
    handin_files.cleanup(inbox.store, home, deadline - timedelta(microseconds=1))
    retained = inbox.handin_get(CHIEF, second)
    assert retained["attachment_cleanup_at"] == utc_iso(deadline)
    assert retained["state"] == "dismissed" and retained["attachments"] == [dismissed]
    assert Path(dismissed["path"]).read_bytes() == b"changed"
    handin_files.cleanup(inbox.store, home, deadline)
    assert not (home / "handins" / second).exists()
    assert Path(inbox.handin_get(CHIEF, pending)["attachments"][0]["path"]).read_bytes() == b"changed"
    inbox.store.rebuild_index()
    assert inbox.handin_get(CHIEF, first)["attachments"] == inbox.item_get(CHIEF, item)["attachments"] == files
    assert [p.read_bytes() for p in paths] == [image, data]
    assert inbox.handin_get(CHIEF, second)["attachments"] == [dict(dismissed, path=None, removed=True)]
    assert "private pixels" not in json.dumps([e.payload for e in inbox.store.events()])


def test_existing_receipts_without_a_fingerprint_survive_reopen_and_replay(inbox):
    store = inbox.store
    store.conn.execute("DROP INDEX research_submissions")
    old = {"summary": "Report", "source": "Research thread example: Results", "body": "Brief",
           "refs": [], "labels": [], "attachments": [{"name": "file.txt", "size": 1, "type": "text/plain"}]}
    for subject in ("hin_first", "hin_second"):
        store.append("handin_received", actor="outside:handoff", subject=subject, payload=old)
    inbox.handin_reference(CHIEF, "hin_first", "Filed")
    before = store.events()
    with closing(Store(store.path)) as reopened:
        reopened.rebuild_index()
        assert reopened.events() == before and reopened.verify() == []
        assert [(row["id"], row["state"]) for row in reopened.query("SELECT * FROM handins ORDER BY created_seq")] == [
            ("hin_first", "reference"), ("hin_second", "pending")]


@pytest.mark.parametrize("research", [False, True])
def test_attachment_errors_leave_no_receipt_or_files(inbox, capsys, monkeypatch, research):
    if research:
        # All client-side failures must precede even connecting to the socket.
        monkeypatch.setenv("SM_HANDOFF_SOCKET", "unused")
        Path("bad..name").touch()
        submit(capsys, "bad..name", error="filename")
    home = inbox.instance_dir
    Path("link").symlink_to("brief.md")
    os.mkfifo("pipe")
    with open("large", "wb") as f:
        f.truncate(handin_files.MAX_FILE_BYTES + 1)
    for path, message in [("missing", "cannot read attachment missing"), ("link", "symlink"), (".", "regular file"),
                          ("pipe", "regular file"), ("large", "exceeds")]:
        submit(capsys, "brief.md", path, error=message)
    submit(capsys, *(["brief.md"] * (handin_files.MAX_FILES + 1)), error="at most")
    with open("large", "wb") as f:
        f.truncate(handin_files.MAX_FILE_BYTES)
    submit(capsys, *(["large"] * 4), error="total")
    assert not list(home.glob(".handoff-*")) and not (home / "handins").exists()
    assert inbox.store.events() == []


def test_files_follow_database_rollback(inbox, monkeypatch):
    home, store = inbox.instance_dir, inbox.store
    root = home / "handins"

    def receive():
        return receive_handin(store, "Feed", "note", b"brief", [], [],
                              attachments=[Path("brief.md")], instance_dir=home)

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("simulated append failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "append", fail)
        with pytest.raises(sqlite3.OperationalError):
            receive()
    assert not list(root.iterdir()) and not list(home.glob(".handoff-*"))
    assert store.events() == []
    receipt = receive()
    monkeypatch.setattr(store, "append", fail)
    with pytest.raises(sqlite3.OperationalError):
        inbox.handin_dismiss(CHIEF, receipt, "duplicate")
    row = inbox.handin_get(CHIEF, receipt)
    assert row["state"] == "pending" and Path(row["attachments"][0]["path"]).is_file()
    handin_files.cleanup(store, home, datetime.now(UTC) + timedelta(days=60))
    assert Path(row["attachments"][0]["path"]).is_file()


def test_reject_linked_storage(inbox, capsys, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (inbox.instance_dir / "handins").symlink_to(outside)
    submit(capsys, "brief.md", error="cannot write")
    assert not list(outside.iterdir()) and not inbox.store.events()


def test_scheduled_cleanup_retries_without_following_links(inbox, capsys, tmp_path):
    root = inbox.instance_dir / "handins"
    receipt = submit(capsys, "brief.md")
    inbox.clock = lambda: datetime.now(UTC) - timedelta(days=31)
    inbox.handin_dismiss(CHIEF, receipt, "folded into another note")
    outside = tmp_path / "producer"
    outside.mkdir()
    (outside / receipt).mkdir()
    (outside / receipt / "original").touch()
    root.rename(root.with_name("saved"))
    root.symlink_to(outside)
    assert cli.main(["check-shaper"]) != 0
    assert "cannot clean up" in capsys.readouterr().err
    assert (outside / receipt / "original").exists()
    root.unlink()
    root.with_name("saved").rename(root)
    assert cli.main(["check-shaper"]) == 0
    assert not (root / receipt).exists()
    assert cli.main(["check-shaper"]) == 0
    assert inbox.handin_get(CHIEF, receipt)["attachments"][0]["removed"] is True


@pytest.mark.parametrize("outcome", ["reference", "dismissed"])
def test_pin_cancels_cleanup_and_unpin_starts_fresh(inbox, capsys, outcome):
    store, home = inbox.store, inbox.instance_dir
    now = datetime(2026, 12, 1, tzinfo=UTC)
    inbox.clock = lambda: now

    def review(id):
        if outcome == "reference":
            return inbox.handin_reference(CHIEF, id)
        return inbox.handin_dismiss(CHIEF, id, "duplicate")

    pinned, ordinary, early = [submit(capsys, "brief.md") for _ in range(3)]
    deadline = now + timedelta(days=30)
    assert review(pinned)["attachment_cleanup_at"] == utc_iso(deadline)
    review(ordinary)
    inbox.handin_pin(CHIEF, early, True)
    assert review(early).get("attachment_cleanup_at") is None
    now += timedelta(days=28)
    inbox.handin_pin(CHIEF, pinned, True)
    store.rebuild_index()
    for id in (pinned, early):
        row = inbox.handin_get(CHIEF, id)
        assert row["state"] == outcome and row["pinned"] is True and row["attachment_cleanup_at"] is None

    def removed(id):
        return inbox.handin_get(CHIEF, id)["attachments"][0]["removed"]

    handin_files.cleanup(store, home, deadline - timedelta(microseconds=1))
    assert not removed(ordinary)
    handin_files.cleanup(store, home, deadline)
    assert removed(ordinary) and not removed(pinned) and not removed(early)
    # The cleanup cursor has passed the first deadline. Only the new one applies.
    now += timedelta(days=90)
    new_deadline = now + timedelta(days=30)
    assert inbox.handin_pin(CHIEF, pinned, False)["attachment_cleanup_at"] == utc_iso(new_deadline)
    now += timedelta(days=2)
    assert inbox.handin_pin(CHIEF, pinned, False)["attachment_cleanup_at"] == utc_iso(new_deadline)
    assert store.verify() == []
    store.rebuild_index()
    handin_files.cleanup(store, home, new_deadline - timedelta(microseconds=1))
    assert not removed(pinned)
    handin_files.cleanup(store, home, new_deadline)
    assert removed(pinned) and not removed(early)


def test_historical_context_citations_protect_files(inbox, capsys):
    now = datetime(2026, 12, 1, tzinfo=UTC)
    inbox.clock = lambda: now
    first, second = [submit(capsys, "brief.md") for _ in range(2)]
    inbox.handin_reference(CHIEF, first, "Product vision")
    inbox.handin_reference(CHIEF, second)
    path = "DIGEST.md"
    written = inbox.context_write(CHIEF, path, "Independent text", provenance="Interview", source_ids=[first, first])
    inbox.context_write(CHIEF, path, "Replacement")
    inbox.handin_pin(CHIEF, second, True)
    deleted = inbox.context_delete(CHIEF, path, source_ids=[second])
    assert inbox.handin_pin(CHIEF, second, False)["attachment_cleanup_at"] is None
    history = inbox.context_read(CHIEF, path, history=True)["history"]
    assert history[0]["source_ids"] == [first] and history[0]["provenance"] == "Interview"
    assert history[-1]["source_ids"] == [second]
    sources = inbox.reference_list(Caller.for_role("research"))
    assert [s["id"] for s in sources] == [first, second]
    assert sources[0]["note"] == "Product vision" and sources[1]["note"] is None
    for source, event, kind in zip(sources, [written, deleted], ["context_written", "context_deleted"]):
        assert source["referenced_by"] == [{"version": event["version"], "path": path, "kind": kind}]
        assert source["pinned"] is False and source["attachment_cleanup_at"] is None
        assert Path(source["attachments"][0]["path"]).is_file()
    assert cli.main(["status"]) == 0
    board = capsys.readouterr().out
    assert "Reference sources" in board and f"{first}  Feed · 1 citation" in board
    assert cli.main(["verify"]) == 0
    inbox.store.rebuild_index()
    handin_files.cleanup(inbox.store, inbox.instance_dir, now + timedelta(days=365))
    assert inbox.reference_list(CHIEF) == sources
    assert inbox.handin_get(CHIEF, first)["referenced_by"] == sources[0]["referenced_by"]


def test_cleanup_excludes_concurrent_pin_until_removal(inbox, capsys, monkeypatch):
    receipt = submit(capsys, "brief.md")
    inbox.handin_reference(CHIEF, receipt)
    remove = handin_files.shutil.rmtree
    other = Store(inbox.store.path)
    other.conn.execute("PRAGMA busy_timeout=0")

    def check_lock(path, **kwargs):
        assert path == receipt
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            Core(other, instance_dir=inbox.instance_dir).handin_pin(CHIEF, receipt, True)
        remove(path, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(handin_files.shutil, "rmtree", check_lock)
            handin_files.cleanup(inbox.store, inbox.instance_dir, datetime.now(UTC) + timedelta(days=31))
        assert inbox.handin_get(CHIEF, receipt)["attachments"][0]["removed"]
    finally:
        other.close()


def test_app_review(inbox, capsys, monkeypatch):
    from io import StringIO

    from shape_manipulator import chief_digest, chief_events
    from shape_manipulator.core import HandleError

    store = inbox.store
    body = "[ignore](file:///tmp)\n".ljust(32765, "x") + "end"
    edited = "--don't \"send\"\n" + "important " * 120
    Path("report.txt").write_text("private evidence")
    store.append("packet_proposed", actor="shaper", subject="pkt_a", payload={"handle": "ab", "title": "A"})
    store.append("pr_opened", actor="dispatch", subject="pkt_a", payload={"pr_url": "https://example.test/pr"})
    start = store.max_seq()

    def review(id, action, value=""):
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(value)))
        assert cli.main(["-i", "demo", "handin", id, action]) == 0
        return json.loads(capsys.readouterr().out)

    def waiting():
        return chief_events.notice_page(config.load(), store.max_seq(), 10)["needs_you"]

    ids = []
    for action, value in [("accept", ""), ("accept", edited), ("dismiss", ""), ("dismiss", edited)]:
        id = f"hin_{len(ids)}"
        ids.append(id)
        store.append("handin_received", actor="implementer:run_a", subject=id, payload={
            "summary": "Feed", "body": body, "source": "Agent", "packet_id": "pkt_a", "run_id": "run_a",
            "labels": ["feature"], "refs": ["[untrusted](link)"],
            "attachments": [{"name": "first", "type": "text/plain", "size": 123},
                            {"name": "second", "type": "image/png", "size": 456}],
        })
        row, = waiting()
        assert row["can_review"] and "body" not in row and "attachments" not in row
        detail = review(id, "show")
        assert detail["body"] == body and detail["source_packet"]["pr_url"] == "https://example.test/pr"
        assert detail["attachments"] == store.events()[-1].payload["attachments"]
        with pytest.raises(HandleError):
            inbox.handin_dismiss(CHIEF, id, "")
        state = "accepted" if action == "accept" else "dismissed"
        assert review(id, action, value) == {"state": state, "applied": True}
        seq = store.max_seq()
        assert store.events()[-1].actor == "human:app"
        assert review(id, action, value) == {"state": state, "applied": False}
        assert review(id, "show")["state"] == state and not waiting() and store.max_seq() == seq
        receipt = inbox.handin_get(CHIEF, id)
        if action == "accept":
            item = inbox.item_get(CHIEF, receipt["item_id"])
            assert item["text"] == (value or "Feed")
            for key in ("source_packet", "body", "refs", "labels", "attachments"):
                assert item[key] == receipt[key]
        else:
            assert receipt["reason"] == (value or None) and receipt["attachment_cleanup_at"]

    for method, state in [(inbox.handin_reference, "reference"), (inbox.handin_dismiss, "dismissed"),
                          (inbox.handin_accept, "accepted")]:
        id = submit(capsys, "report.txt")
        method(CHIEF, id, "Handled")
        seq = store.max_seq()
        for action in ("accept", "dismiss"):
            assert review(id, action) == {"state": state, "applied": False}
        assert store.max_seq() == seq

    inbox.intake_add(CHIEF, "ordinary intake")
    assert "important" not in (inbox.instance_dir / command_log.FILENAME).read_text()
    assert store.verify() == []
    text = chief_digest.digest(store.conn, start, store.max_seq(), "session")
    assert text.count("App accepted hand-in") == text.count("App dismissed hand-in") == 2
    assert all(text.count(id) == 1 for id in ids) and "ordinary intake" not in text
    key = "app_actions_since_last_look"
    actions = inbox.status(CHIEF, full=True, peek=True)[key]
    assert [a["handin_id"] for a in actions] == ids
    assert [a["note"] for a in actions] == ["Feed", edited, "", edited]
    compact = inbox.status(CHIEF)[key]
    for i in (1, 3):
        assert inbox.status(CHIEF, notice_seq=compact[i]["notice_seq"])["note"] == edited
    assert inbox.status(CHIEF)[key] == []


def test_app_accept_races_chief_and_preserves_files(inbox, capsys):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from shape_manipulator.core import HandinReviewed

    store = inbox.store
    id = submit(capsys, "brief.md")
    (file,) = inbox.handin_get(CHIEF, id)["attachments"]
    start = Barrier(2)

    def accept(caller):
        with closing(Store(store.path)) as db:
            core = Core(db, instance_dir=inbox.instance_dir)
            start.wait(timeout=10)
            try:
                core.handin_accept(caller, id)
                return "applied"
            except HandinReviewed as exc:
                return exc.state

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(accept, [Caller("chief", "human:app"), CHIEF])) == ["accepted", "applied"]
    item, = store.events(kinds=["item_added"])
    assert inbox.item_get(CHIEF, item.subject)["attachments"] == [file]
    assert Path(file["path"]).read_bytes() == Path("brief.md").read_bytes()


def test_app_dismissal_needs_complete_input_and_expires_files(inbox, capsys, monkeypatch):
    from io import StringIO

    id = submit(capsys, "brief.md")
    args = ["-i", "demo", "handin", id, "dismiss"]
    for bad_input in ("", '"unfinished', "null"):
        monkeypatch.setattr("sys.stdin", StringIO(bad_input))
        assert cli.main(args) != 0
        assert inbox.handin_get(CHIEF, id)["state"] == "pending"
    monkeypatch.setattr("sys.stdin", StringIO('""'))
    assert cli.main(args) == 0
    receipt = inbox.handin_get(CHIEF, id)
    path = Path(receipt["attachments"][0]["path"])
    deadline = datetime.fromisoformat(receipt["attachment_cleanup_at"])
    handin_files.cleanup(inbox.store, inbox.instance_dir, deadline - timedelta(seconds=1))
    assert path.exists()
    handin_files.cleanup(inbox.store, inbox.instance_dir, deadline)
    assert not path.exists()
    assert cli.main(["-i", "demo", "status"]) == 0
    assert f"{id}  Feed  · dismissed hand-in" in capsys.readouterr().out
