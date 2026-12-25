"""Packet retirement against real linked checkouts, private Git storage and terminal attach."""

import json
import subprocess
import sys

import pytest

from shape_manipulator import agents, cli, config, worktree_cleanup as cleanup, worktree_snapshot as snapshot
from shape_manipulator.dispatch import CommandError, Project, prepare_worktree
from shape_manipulator.harvest import harvest_once
from test_dispatch_harvest import FakeGh, Writer, approve, git, propose, work_on, world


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


@pytest.mark.parametrize("detached", [False, True])
def test_attach_after_cleanup(world, packet, detached, codex_config, archive_codex, capsys):
    cfg, core, home, repo = world
    pid, wt = packet()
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
def test_snapshot_failure_and_retry_after_git_remove(world, packet, monkeypatch, codex_config, restore):
    cfg, core, home, repo = world
    pid, wt = packet()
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
    harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())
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
