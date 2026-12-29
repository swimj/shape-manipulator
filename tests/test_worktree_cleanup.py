"""Packet retirement against real linked checkouts, private Git storage and terminal attach."""

import json
import os
import subprocess
import sys
import time

import pytest

from shape_manipulator import agents, cli, config, worktree_cleanup as cleanup, worktree_snapshot as snapshot
from shape_manipulator.dispatch import CommandError, Project, prepare_worktree
from shape_manipulator.harvest import harvest_once
from test_dispatch_harvest import FakeGh, approve, git, propose, work_on, world


@pytest.fixture
def packet(world, archive_codex):
    cfg, core, home, repo = world
    project = Project.from_config(cfg, home)

    def create(kind="packet_merged", *, archived=True, execution="handoff", joined=False):
        pid = approve(core, execution)
        wt = prepare_worktree(project, pid, cleanup.run_cmd)
        core.store.append("run_started", actor="dispatcher", subject=pid, payload={
            "worktree": str(wt), "thread_id": pid, "run_id": "run_" + pid,
        })
        if joined:
            core.store.append("run_joined", actor="human:attach", subject=pid)
        if kind:
            core.store.append(kind, actor="harvester", subject=pid)
        if archived:
            (archive_codex / "archived" / pid).touch()
        return pid, wt

    return create


DAY = 86400


@pytest.fixture
def activity(monkeypatch):
    """A listing with per-thread overrides. Only advance sm's cleanup clock."""
    now = int(time.time())
    threads = {}
    request = cleanup.codex_app.AppServer.request

    def read(server, method, *args, **kwargs):
        result = request(server, method, *args, **kwargs)
        if method == "thread/list":
            for thread in result["data"]:
                thread["updatedAt"] = now
                thread.update(threads.get(thread["id"], {}))
        return result

    monkeypatch.setattr(cleanup.codex_app.AppServer, "request", read)
    monkeypatch.setattr(cleanup, "time", lambda: now + 15 * DAY)
    monkeypatch.setattr(cleanup, "run_cmd", FakeGh())
    return threads


@pytest.mark.parametrize("detached, options", [
    (False, {}), (True, {}), (False, {"execution": "attached"}), (True, {"joined": True, "archived": False}),
])
def test_attach_after_cleanup(world, packet, detached, options, activity, codex_config, archive_codex, capsys):
    cfg, core, home, repo = world
    pid, wt = packet(**options)
    work_on(wt, "topic")
    if detached:
        git("checkout", "--detach", cwd=wt)
    head = git("rev-parse", "HEAD", cwd=wt)
    (wt / "README.md").write_text("staged\n")
    git("add", ".", cwd=wt)
    (wt / "README.md").write_text("unstaged\n")
    (wt / "done.txt").unlink()
    (wt / ".gitignore").write_text(".env\n.venv/\n")
    (wt / ".env").write_text("private")
    (wt / ".venv").mkdir()
    (wt / ".venv/bin").write_text("ignored")
    (wt / "new file").write_bytes(b"binary\x00file")
    (wt / "link").symlink_to("new file")
    status = git("status", "--porcelain", cwd=wt)
    seq, trust = core.store.max_seq(), codex_config.read_bytes()
    refs = git("show-ref", cwd=repo)
    assert cli.main(["worktree-cleanup", "--preview"]) == 0
    preview = capsys.readouterr().out
    assert f"would remove {wt}" in preview
    assert core.store.max_seq() == seq and codex_config.read_bytes() == trust
    assert not (repo / ".git/sm-snapshots.git").exists()
    assert git("status", "--porcelain", cwd=wt) == status
    assert cli.main(["worktree-cleanup"]) == 0
    assert capsys.readouterr().out == preview.replace("would remove", "removed")
    assert not wt.parent.exists() and str(wt) not in codex_config.read_text()
    event, = core.store.events(kinds=["worktree_removed"])
    assert event.payload["bytes_freed"] > 0
    assert event.payload["branches"] == ["topic"]
    assert git("show-ref", cwd=repo) == refs
    # Even an explicit project mirror cannot include snapshot refs or objects.
    mirror = home / "mirror.git"
    git("init", "--bare", str(mirror), cwd=repo)
    git("push", "--mirror", str(mirror), cwd=repo)
    with pytest.raises(subprocess.CalledProcessError):
        git("cat-file", "-e", event.payload["commit"], cwd=mirror)
    git("gc", "--prune=now", cwd=repo)
    after_cleanup = codex_config.read_bytes()
    result = subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "attach", pid],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(f"{wt}\nresume\n") and pid in result.stdout
    assert git("status", "--porcelain", cwd=wt) == status
    assert git("rev-parse", "HEAD", cwd=wt) == head
    assert git("branch", "--show-current", cwd=wt).strip() == ("" if detached else "topic")
    assert git("show", ":README.md", cwd=wt) == "staged\n"
    assert (wt / "README.md").read_text() == "unstaged\n"
    assert (wt / "new file").read_bytes() == b"binary\x00file" and (wt / "link").is_symlink()
    assert not (wt / ".env").exists() and not (wt / ".venv").exists()
    assert codex_config.read_bytes() == after_cleanup
    assert core._packet(pid)["joined"] and not (archive_codex / "archived" / pid).exists()
    assert core.store.verify() == []


def test_recent_limit_off_and_backlog(world, packet, capsys):
    cfg, core, home, repo = world
    recent = [packet(archived=False)[1] for _ in range(16)]
    archived = [packet("packet_dismissed")[1] for _ in range(cleanup.BATCH)]
    assert cli.main(["config", "policy.worktree_limit", "off"]) == 0
    assert cleanup.cleanup(config.load(), core.store) == []
    assert cli.main(["config", "policy.worktree_limit", "--clear"]) == 0
    assert cli.main(["config", "policy.worktree_limit", "-1"]) != 0
    assert config.load().policy["worktree_limit"] == 15
    with agents.locked(home, "dispatcher"), agents.locked(home, "harvester"):
        assert len(cleanup.cleanup(cfg, core.store)) == cleanup.BATCH
        assert len(cleanup.cleanup(cfg, core.store)) == 1
    assert all(not path.exists() for path in [recent[0], *archived])
    assert all(path.exists() for path in recent[1:])
    assert cli.main(["config", "policy.worktree_limit", "14"]) == 0
    assert len(cleanup.cleanup(config.load(), core.store)) == 1
    assert not recent[1].exists()


def test_protected_checkouts(world, packet, codex_config):
    cfg, core, home, repo = world
    cfg.policy["worktree_limit"] = 0
    paths = [packet(kind)[1] for kind in (None, "packet_queued", "run_blocked", "pr_opened", "pr_merge_blocked")]
    paths.extend([packet(joined=True)[1], packet(execution="attached")[1]])
    parent, wt = packet()
    propose(core, builds_on=parent)
    paths.append(wt)
    pid, wt = packet()
    core.store.append("pr_restack_pending", actor="harvester", subject=pid, payload={"job": {"stage": "agent"}})
    paths.append(wt)
    pin, wt = packet(archived=False)
    paths.append(wt)
    (codex_config.parent / ".codex-global-state.json").write_text(json.dumps({"pinned-thread-ids": [pin]}))
    assert cleanup.cleanup(cfg, core.store) == []
    assert all(path.exists() for path in paths)


@pytest.mark.parametrize("lock", ["thread", "join", "attach", "implementer"])
def test_busy(world, packet, lock):
    cfg, core, home, repo = world
    pid, wt = packet()
    with agents.locked(home, f"{lock}-{pid}", shared=lock == "attach"):
        assert cleanup.cleanup(cfg, core.store, preview=True) == []
        assert cleanup.cleanup(cfg, core.store) == []
    assert wt.exists()


def test_unregistered_and_outside(world, packet, tmp_path):
    cfg, core, home, repo = world
    pid, wt = packet()
    outside = tmp_path / "outside"
    git("worktree", "move", str(wt), str(outside), cwd=repo)
    core.store.append("run_failed", actor="dispatcher", subject=pid, payload={"worktree": str(outside)})
    pid, unregistered = packet()
    git("worktree", "remove", str(unregistered), cwd=repo)
    unregistered.mkdir()
    (unregistered / "keep").touch()
    pid, link = packet()
    git("worktree", "remove", str(link), cwd=repo)
    link.symlink_to(outside)
    notes = cleanup.cleanup(cfg, core.store)
    assert any("registered" in n for n in notes)
    assert (outside / ".git").exists() and link.is_symlink() and (unregistered / "keep").exists()
    assert not core.store.events(kinds=["worktree_removed"])


@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize("joined", [False, True])
def test_snapshot_failure_and_retry_after_git_remove(world, packet, monkeypatch, codex_config, restore, joined, activity):
    cfg, core, home, repo = world
    pid, wt = packet(joined=joined)
    (wt / "keep").write_text("unfinished")
    with monkeypatch.context() as patch:
        def fail(*args):
            raise CommandError("disk full")
        patch.setattr(snapshot, "_init_store", fail)
        assert "disk full" in cleanup.cleanup(cfg, core.store)[0]
    assert (wt / "keep").read_text() == "unfinished"
    assert core.store.events(kinds=["worktree_cleanup_failed"])
    with monkeypatch.context() as patch:
        def crash(*args):
            raise SystemExit
        patch.setattr(cleanup, "_finish", crash)
        with pytest.raises(SystemExit):
            cleanup.cleanup(cfg, core.store)
    assert not wt.exists() and str(wt) in codex_config.read_text()
    assert not core.store.events(kinds=["worktree_removed"])
    if restore:
        before = codex_config.stat()
        subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "attach", pid], check=True)
        assert (wt / "keep").read_text() == "unfinished"
        assert codex_config.stat().st_mtime_ns == before.st_mtime_ns
        assert len(core.store.events(kinds=["worktree_restored"])) == 1
    else:
        assert len(cleanup.cleanup(cfg, core.store)) == 1
        assert cleanup.cleanup(cfg, core.store) == []
        assert not wt.parent.exists() and str(wt) not in codex_config.read_text()
    assert len(core.store.events(kinds=["worktree_removed"])) == 1
    assert core.store.verify() == []


@pytest.mark.parametrize("rejoin", [False, True])
def test_harvest_after_failed_worktree_removed(world, packet, monkeypatch, rejoin):
    cfg, core, home, repo = world
    pid, wt = packet("run_failed")
    work_on(wt, "part-one")
    work_on(wt, "part-two", "second")
    gh = FakeGh()
    monkeypatch.setattr(cleanup, "run_cmd", gh)
    pr = gh.open("part-one")
    assert not cleanup.cleanup(cfg, core.store) and wt.exists()
    pr["state"] = "CLOSED"
    assert cleanup.cleanup(cfg, core.store) and not wt.exists()
    if rejoin:
        subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "attach", pid], check=True)
        assert git("branch", "--show-current", cwd=wt).strip() == "part-two"
        git("switch", "--detach", "origin/main", cwd=wt)
    pr["state"] = "OPEN"
    harvest_once(cfg, core.store, home, cmd=gh)
    assert core._packet(pid)["branch"] == "part-one"
    assert core._packet(pid)["state"] == "pr_open"


def test_modified_during_snapshot_and_interrupted_git_remove(world, packet, monkeypatch):
    cfg, core, home, repo = world
    pid, wt = packet("packet_abandoned")
    save = snapshot.save

    def edit(*args):
        saved = save(*args)
        (wt / "late").write_text("later")
        return saved

    with monkeypatch.context() as patch:
        patch.setattr(snapshot, "save", edit)
        assert "changed" in cleanup.cleanup(cfg, core.store)[0]
    assert (wt / "late").read_text() == "later"
    assert not core.store.events(kinds=["worktree_snapshot"])

    real_git = snapshot.git

    def stop_before_remove(path, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            raise SystemExit
        return real_git(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(snapshot, "git", stop_before_remove)
        with pytest.raises(SystemExit):
            cleanup.cleanup(cfg, core.store)
    assert wt.exists() and len(core.store.events(kinds=["worktree_snapshot"])) == 1
    assert "removed" in cleanup.cleanup(cfg, core.store)[0] and not wt.exists()
    assert len(core.store.events(kinds=["worktree_snapshot"])) == 1
    assert cli.main(["verify"]) == 0


def test_content_filter_and_git_lock_are_protected(world, packet):
    cfg, core, home, repo = world
    _, wt = packet()
    git("worktree", "lock", str(wt), cwd=repo)
    assert "locked" in cleanup.cleanup(cfg, core.store, preview=True)[0]
    assert "locked" in cleanup.cleanup(cfg, core.store)[0]
    git("worktree", "unlock", str(wt), cwd=repo)
    (wt / ".gitattributes").write_text("*.md filter=custom\n")
    assert "filter" in cleanup.cleanup(cfg, core.store)[0]
    assert wt.is_dir()


def test_codex_busy_or_unknown(world, packet, monkeypatch):
    cfg, core, home, repo = world
    pid, wt = packet()
    request = cleanup.codex_app.AppServer.request

    def busy(server, method, *args, **kwargs):
        if method == "thread/turns/list":
            return {"data": [{"status": "inProgress"}]}
        return request(server, method, *args, **kwargs)

    monkeypatch.setattr(cleanup.codex_app.AppServer, "request", busy)
    assert cleanup.cleanup(cfg, core.store) == []
    monkeypatch.setattr(cleanup.codex_app, "cleanup_threads", lambda *_: {})
    assert cleanup.cleanup(cfg, core.store) == []
    assert wt.exists()


def test_moved_branch_protected_on_attach(world, packet):
    cfg, core, home, repo = world
    pid, wt = packet()
    work_on(wt, "topic")
    assert "removed" in cleanup.cleanup(cfg, core.store)[0]
    git("branch", "-f", "topic", "main", cwd=repo)
    assert cli.main(["attach", pid]) == 2
    assert git("rev-parse", "topic", cwd=repo) == git("rev-parse", "main", cwd=repo)
    assert not wt.exists() and not core._packet(pid)["joined"]


def test_handed_back_is_ordinary(world, packet):
    cfg, core, home, repo = world
    cfg.policy["worktree_idle_days"] = "off"
    pid, wt = packet(None, joined=True)
    core.store.append("run_handback_requested", actor="codex:review", subject=pid,
                      payload={"turn_id": "done", "run_id": "run_" + pid})
    core.store.append("run_resumed", actor="dispatcher", subject=pid,
                      payload={"handback": True, "run_id": "again"})
    core.store.append("packet_merged", actor="harvester", subject=pid)
    assert not core._packet(pid)["joined"]
    assert "removed" in cleanup.cleanup(cfg, core.store)[0] and not wt.exists()
    assert core.store.verify() == []


def test_idle_period_policy_and_backlog(world, packet, activity, monkeypatch):
    cfg, core, home, repo = world
    ordinary = packet(archived=False)[1]
    paths = [packet(execution="attached", archived=False)[1] for _ in range(cleanup.BATCH + 1)]
    key = "policy.worktree_idle_days"
    for value in ("0", "-1", "1.5", "never"):
        assert cli.main(["config", key, value]) != 0
    for value in ("off", "16"):
        assert cli.main(["config", key, value]) == 0
        assert cleanup.cleanup(config.load(), core.store) == []
        if value == "off":
            assert "is off" in cleanup.cleanup(config.load(), core.store, preview=True)[0]
    assert cli.main(["config", key, "--clear"]) == 0
    assert config.load().policy["worktree_idle_days"] == 14
    cfg.policy["worktree_limit"] = "off"
    assert "disabled" in cleanup.cleanup(cfg, core.store, preview=True)[0]
    assert not cleanup.cleanup(cfg, core.store)
    cfg.policy["worktree_limit"] = 1
    seq = core.store.max_seq()
    with monkeypatch.context() as patch:
        patch.setattr(cleanup, "time", lambda: time.time() + 13 * DAY)
        assert "recent thread activity" in cleanup.cleanup(cfg, core.store, preview=True)[0]
        assert not cleanup.cleanup(cfg, core.store)
    with agents.locked(home, "dispatcher"), agents.locked(home, "harvester"):
        preview = cleanup.cleanup(cfg, core.store, preview=True)
        assert len(preview) == len(paths) and "batch full" in preview[-1]
        assert all("idle for at least 14 days" in line for line in preview[:-1])
        assert core.store.max_seq() == seq and all(path.exists() for path in paths)
        assert cleanup.cleanup(cfg, core.store) == [n.replace("would remove", "removed") for n in preview[:-1]]
        assert paths[-1].exists() and all(not path.exists() for path in paths[:-1])
        assert len(cleanup.cleanup(cfg, core.store)) == 1
    assert ordinary.exists() and not paths[-1].exists()


def test_joined_protections_and_preview(world, packet, activity, codex_config):
    cfg, core, home, repo = world
    cases = {}
    for reason, fields in [
        ("recent thread activity", {"updatedAt": cleanup.time() - DAY}),
        ("timestamp unavailable", {"updatedAt": None}),
        ("busy", {"status": {"type": "active"}}),
        ("pinned chat", {}),
        ("busy session", {}),
        ("outstanding child", {}),
        ("open or unverifiable PR", {}),
    ]:
        pid, wt = packet(joined=True)
        cases[reason] = wt
        activity[pid] = fields
        if reason == "pinned chat":
            (codex_config.parent / ".codex-global-state.json").write_text(json.dumps({"pinned-thread-ids": [pid]}))
        if reason == "busy session":
            terminal = agents.locked(home, f"attach-{pid}", shared=True)
        if reason == "outstanding child":
            propose(core, builds_on=pid)
        if reason == "open or unverifiable PR":
            work_on(wt, "follow-up")
            cleanup.run_cmd.open("follow-up")
    with terminal:
        preview = cleanup.cleanup(cfg, core.store, preview=True)
        for reason, wt in cases.items():
            assert any(str(wt) in line and reason in line and "keep" in line for line in preview)
        assert not cleanup.cleanup(cfg, core.store)
        assert all(wt.exists() for wt in cases.values())


@pytest.mark.parametrize("name", ["README.md", "nested/untracked"])
def test_recent_worktree_edit(world, packet, activity, name):
    cfg, core, home, repo = world
    pid, wt = packet(execution="attached")
    file = wt / name
    file.parent.mkdir(exist_ok=True)
    file.write_text("work in progress")
    os.utime(file, (cleanup.time(), cleanup.time()))
    assert "recent worktree activity" in cleanup.cleanup(cfg, core.store, preview=True)[0]
    assert not cleanup.cleanup(cfg, core.store)
    assert file.read_text() == "work in progress"


def test_activity_during_snapshot(world, packet, activity, monkeypatch):
    cfg, core, home, repo = world
    pid, wt = packet(joined=True)
    save = snapshot.save

    def message(*args):
        saved = save(*args)
        activity[pid] = {"updatedAt": cleanup.time()}
        return saved

    monkeypatch.setattr(snapshot, "save", message)
    assert not cleanup.cleanup(cfg, core.store)
    assert wt.exists() and not core.store.events(kinds=["worktree_snapshot"])


@pytest.mark.parametrize("source, reason", [
    ("turn", "recent thread activity"),
    ("missing", "cannot read thread activity"),
    ("worktree", "cannot read worktree activity"),
])
def test_inconclusive_or_newer_activity(world, packet, activity, monkeypatch, source, reason):
    cfg, core, home, repo = world
    pid, wt = packet(execution="attached")
    request = cleanup.codex_app.AppServer.request

    def read(server, method, *args, **kwargs):
        if method == "thread/turns/list":
            if source == "turn":
                return {"data": [{"status": "completed", "completedAt": cleanup.time()}]}
            if source == "missing":
                raise cleanup.codex_app.AppServerError("unavailable")
        return request(server, method, *args, **kwargs)

    def denied(*args):
        raise PermissionError

    monkeypatch.setattr(cleanup.codex_app.AppServer, "request", read)
    if source == "worktree":
        monkeypatch.setattr(snapshot, "_check_activity", denied)
    assert reason in cleanup.cleanup(cfg, core.store, preview=True)[0]
    assert not cleanup.cleanup(cfg, core.store)
    assert wt.exists() and not core.store.events(kinds=["worktree_snapshot"])
