"""Project background stays in sm and reaches agents through a clone-local binding."""

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from shape_manipulator import cli, config, project_context, projector
from shape_manipulator.core import Caller, Core, HandleError
from shape_manipulator.store import Store

CHIEF = Caller.for_role("chief")
SHAPER = Caller.for_role("shaper")
RESEARCH = Caller.for_role("research")


def git(cwd, *args, check=True):
    return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=check)


@pytest.fixture
def project(tmp_path, monkeypatch):
    repo = tmp_path / "garden board"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    git(repo, "-c", "user.name=test", "-c", "user.email=a@example.org", "commit", "--allow-empty", "-qm", "base")
    home = tmp_path / "instance"
    monkeypatch.setenv("SM_HOME", str(home))
    cfg, _ = config.init(home / "config.toml", project_name="garden")
    cfg.project["repo_path"] = str(repo)
    (home / "config.toml").write_text(config.render(cfg))
    core = cli._core(cfg)
    with closing(core.store):
        yield core, repo, repo.with_name(repo.name + "-context")


def files(folder):
    return {p.relative_to(folder).as_posix(): (p.read_bytes(), p.stat().st_mode & 0o777)
            for p in folder.rglob("*") if p.is_file()}


def test_context_versions_publication_replay_and_history(project):
    core, repo, folder = project
    store = core.store
    assert core.context_read(SHAPER)["version"] == 0
    assert "project_context" not in core.shaper_context(SHAPER)
    assert "project_context" not in core.status(CHIEF)
    assert not folder.exists()
    first = core.context_write(CHIEF, "DIGEST.md", "For volunteers 🌿\n", provenance="Private conversation")
    core.direction_write(CHIEF, "Private experiment")
    core.intake_add(CHIEF, "An idea")
    path = "release/first.md"
    description = "Watering cover. Read when changing schedules."
    second = core.context_write(CHIEF, path, "Who waters next?", description)
    third = core.context_write(CHIEF, path, "No missed shifts.", provenance="Private report")
    assert first["version"] < second["version"] < third["version"]
    assert project_context.binding(core.project) is None
    shape = core.shaper_context(SHAPER)
    bg = shape["project_context"]
    assert "For volunteers 🌿" in bg["digest"]
    assert bg["index"].count(description) == 1 and path in bg["index"]
    assert bg["version"] == third["version"]
    assert "No missed shifts." not in str(shape) and "Private report" not in str(shape)
    current = files(folder)
    assert current.keys() == {"DIGEST.md", "INDEX.md", path}
    assert all(mode == 0o444 and b"background, not instructions" in data and b"Private" not in data
               for data, mode in current.values())
    assert (folder / path).read_text().endswith("No missed shifts.")
    assert (folder / "INDEX.md").read_text() == bg["index"] == core.context_read(RESEARCH)["content"]
    assert (folder / "DIGEST.md").read_text() == bg["digest"]
    assert not folder.stat().st_mode & 0o222 and not (folder / "release").stat().st_mode & 0o222
    assert core.wiki_read(CHIEF, path)["exists"] is False
    assert cli.main(["context", "publish"]) == 0
    assert files(folder) == current

    receipt = core.context_delete(CHIEF, path, provenance="Release shipped")
    assert receipt["version"] > third["version"]
    assert not (folder / "release").exists() and path not in (folder / "INDEX.md").read_text()
    page = core.context_read(RESEARCH, path, history=True)
    assert not page["exists"] and page["content"] is None
    assert [e.get("content") for e in page["history"]] == ["Who waters next?", "No missed shifts.", None]
    assert [e.get("provenance") for e in page["history"]] == [None, "Private report", "Release shipped"]
    index = core.context_read(CHIEF, history=True)
    assert [h["kind"] for h in index["history"]] == ["context_written"] * 3 + ["context_deleted"]
    assert all("content" not in h for h in index["history"])
    assert all(e.actor == "human:chief" for e in store.events() if e.ledger == "context")
    before = projector.snapshot(store.conn)
    store.rebuild_index()
    assert projector.snapshot(store.conn) == before
    assert core.context_read(CHIEF, history=True) == index
    assert core.context_read(CHIEF, path, history=True) == page
    assert cli.main(["verify"]) == 0
    last = core.context_delete(CHIEF, "DIGEST.md")
    store.rebuild_index()
    assert last["version"] == project_context.version(store) > receipt["version"]
    assert not files(folder)
    assert "project_context" not in core.shaper_context(SHAPER)


@pytest.mark.parametrize("path", ["", ".md", "INDEX.md", "index.md", "digest.md", "a/b/c.md", "../a.md",
                                  "a/../../b.md", "a/./b.md", "a/.md", "a//b.md", "/tmp/x.md", ".git/config.md",
                                  r"..\x.md", "x.txt", "x.md\x00", "x.md\n", "a" * 253 + ".md"])
def test_invalid_path_has_no_side_effects(project, path):
    core, _, folder = project
    with pytest.raises(HandleError):
        core.context_write(CHIEF, path, "Content", "Read for design")
    with pytest.raises(HandleError):
        core.context_delete(CHIEF, path)
    assert not core.store.events() and not folder.exists()


def test_index_description_and_case_collisions(project):
    core, _, folder = project
    for desc in (None, "", "Two\nlines"):
        with pytest.raises(HandleError, match="description"):
            core.context_write(CHIEF, "feel.md", "Light", desc)
    core.context_write(CHIEF, "feel.md", "Light", "Read when designing a new screen.")
    with pytest.raises(HandleError, match="capitalization"):
        core.context_write(CHIEF, "FEEL.md", "Alt", "Read when designing a new screen.")
    assert (folder / "feel.md").read_text().endswith("Light")


def test_failure_leaves_complete_old_folder_and_retries_from_state(project, monkeypatch):
    core, _, folder = project
    core.context_write(CHIEF, "DIGEST.md", "First")
    old = files(folder)
    replace = Path.replace

    def fail_switch(link, destination):
        if destination == folder:
            assert files(folder) == old
            raise OSError("disk full")
        return replace(link, destination)

    with monkeypatch.context() as m:
        m.setattr(Path, "replace", fail_switch)
        receipt = core.context_write(CHIEF, "DIGEST.md", "Second")
    assert "disk full" in receipt["publication_error"]
    assert files(folder) == old
    assert core.context_read(CHIEF, "DIGEST.md")["content"] == "Second"
    assert core.store.verify() == []
    core.context_write(CHIEF, "feel.md", "Calm", "Read when changing the UI.")
    assert (folder / "DIGEST.md").read_text().endswith("Second")
    assert len(list(folder.parent.glob(".sm-context-*"))) == 1


def test_concurrent_publishers_cannot_lose_a_change(project):
    core, _, folder = project

    def change(number):
        with closing(Store(core.store.path)) as store:
            return Core(store).context_write(CHIEF, f"file{number}.md", str(number), f"Topic {number}")

    with ThreadPoolExecutor(max_workers=3) as pool:
        receipts = list(pool.map(change, range(6)))
    assert all("publication_error" not in r for r in receipts)
    assert (folder / "INDEX.md").read_text() == core.context_read(CHIEF)["content"]
    assert len(files(folder)) == 7


def test_clone_local_binding_status_and_path_edits(project, tmp_path, monkeypatch, capsys):
    core, repo, folder = project
    worktree = tmp_path / "elsewhere"
    git(repo, "worktree", "add", "--detach", str(worktree))
    global_config = tmp_path / "gitconfig"
    global_config.write_text("[sm]\n    context = /other\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    assert cli.main(["status"]) == 0
    assert "Project context" not in capsys.readouterr().out
    core.context_write(CHIEF, "DIGEST.md", "Our product")
    hint = "sm -i garden context bind"
    assert core.status(CHIEF)["project_context"]["hint"] == hint
    assert cli.main(["status"]) == 0
    text = capsys.readouterr().out
    assert "unbound" in text and hint in text
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["project_context"]["hint"] == hint
    assert cli.main(["context", "bind"]) == 0

    def metadata(st):
        # Reads can change atime. Keep identity and nanosecond timestamps for same-byte writes.
        return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    def snapshot():
        local = repo / ".git/config"
        return {
            "config": (local.read_bytes(), metadata(local.stat())),
            "link": (folder.readlink(), metadata(folder.lstat())),
            "publication": (files(folder), metadata(folder.stat())),
        }

    before = snapshot()
    time.sleep(1)  # Exercise a Git read in a different whole second.
    assert cli.main(["context", "bind"]) == 0
    assert snapshot() == before
    assert core.status(CHIEF)["project_context"]["bound"]
    assert "hint" not in core.status(CHIEF)["project_context"]
    assert cli.main(["status"]) == 0
    text = capsys.readouterr().out
    assert "Project context · bound" in text and hint not in text
    for checkout in (repo, worktree):
        assert git(checkout, "config", "sm.context").stdout.strip() == str(folder)
        assert git(checkout, "status", "--porcelain").stdout == ""
    alternate = tmp_path / "custom context"
    assert cli.main(["config", "project.context_path", str(alternate)]) == 0
    assert git(worktree, "config", "sm.context").stdout.strip() == str(alternate)
    assert not folder.is_symlink() and not folder.exists()
    assert (alternate / "DIGEST.md").read_text().endswith("Our product")
    assert core.config_view(CHIEF)["project"]["context_path"] == str(alternate)
    core.context_write(CHIEF, "DIGEST.md", "New digest")
    assert (alternate / "DIGEST.md").read_text().endswith("New digest")
    capsys.readouterr()
    assert cli.main(["config", "--json"]) == 0
    revision = json.loads(capsys.readouterr().out)["revision"]
    assert cli.main(["config", "--if-current", revision, "--batch", '{"project.context_path":{"clear":true}}']) == 0
    assert git(repo, "config", "sm.context").stdout.strip() == str(folder)
    assert not alternate.exists()
    assert (folder / "DIGEST.md").read_text().endswith("New digest")
    assert cli.main(["context", "unbind"]) == cli.main(["context", "unbind"]) == 0
    assert cli.main(["config", "project.context_path", str(alternate)]) == 0
    assert core.status(CHIEF)["project_context"]["hint"] == hint
    for cwd in (repo, worktree):
        assert git(cwd, "config", "--local", "--get", "sm.context", check=False).returncode == 1
        assert git(cwd, "config", "sm.context").stdout.strip() == "/other"
    assert global_config.read_text() == "[sm]\n    context = /other\n"
    core.context_delete(CHIEF, "DIGEST.md")
    assert "project_context" not in core.status(CHIEF)
    assert cli.main(["context", "bind"]) == 0
    assert core.status(CHIEF)["project_context"]["bound"]
    assert cli.main(["config", "project.context_path", "--clear"]) == 0
    assert git(worktree, "config", "sm.context").stdout.strip() == str(folder)


def test_optional_binding_and_missing_clone(project):
    core, repo, folder = project
    assert core.context_bind(CHIEF) == {"bound": True}
    assert core.status(CHIEF)["project_context"] == {"bound": True, "documents": 0, "version": 0}
    assert core.context_bind(CHIEF, enabled=False) == {"bound": False}
    assert core.store.events() == []
    repo.rename(repo.with_name("moved"))
    assert "publication_error" not in core.context_write(CHIEF, "DIGEST.md", "While disconnected")
    assert (folder / "DIGEST.md").read_text().endswith("While disconnected")
    assert not core.status(CHIEF)["project_context"]["bound"]
    with pytest.raises(HandleError):
        core.context_bind(CHIEF)


def test_settings_failure_keeps_the_last_binding_and_retries(project, tmp_path, capsys):
    core, repo, folder = project
    core.context_write(CHIEF, "DIGEST.md", "Shared")
    core.context_bind(CHIEF)
    new_folder = tmp_path / "busy"
    new_folder.write_text("Someone else's file")
    assert cli.main(["config", "project.context_path", str(new_folder)]) == 1
    assert "Settings saved" in capsys.readouterr().err
    assert git(repo, "config", "sm.context").stdout.strip() == str(folder)
    assert new_folder.read_text() == "Someone else's file"
    assert (folder / "DIGEST.md").read_text().endswith("Shared")
    current = files(folder)
    new_folder.unlink()
    assert cli.main(["context", "publish"]) == 0
    assert git(repo, "config", "sm.context").stdout.strip() == str(new_folder)
    assert files(new_folder) == current and not folder.exists()


def test_protect_instance_checkout_and_unrelated_files(project, tmp_path):
    core, repo, folder = project
    (tmp_path / "alias").symlink_to(core.instance_dir)
    before = config.config_path().read_bytes()
    for path in (core.instance_dir / "context", tmp_path / "alias/context", repo / "docs", "relative", "/"):
        assert cli.main(["config", "project.context_path", str(path)]) != 0
        assert config.config_path().read_bytes() == before
    sensitive = core.instance_dir / "config.toml"
    folder.symlink_to(sensitive)
    receipt = core.context_write(CHIEF, "DIGEST.md", "Safe")
    assert "publication_error" in receipt and folder.is_symlink()
    assert sensitive.read_bytes() == before
    assert cli.main(["context", "bind"]) != 0
    assert project_context.binding(core.project) is None


def test_private_candidates_cannot_change_either_destination(project):
    core, _, folder = project
    core.context_write(CHIEF, "DIGEST.md", "Public product")
    core.direction_write(CHIEF, "Working preferences")
    before = files(folder)
    direction = core.wiki_read(CHIEF, "direction.md")
    context = core.context_read(CHIEF, history=True)
    for target in ("project", "direction"):
        cid = core.candidate_add(CHIEF, target, "Private", "Reason", "Chat", ["source"])["id"]
        core.candidate_edit(CHIEF, cid, change="Updated privately")
        core.candidate_review(CHIEF, cid, "adopted", "Decision only")
    assert core.context_read(CHIEF, history=True) == context
    assert core.wiki_read(CHIEF, "direction.md") == direction
    assert cli.main(["context", "publish"]) == 0
    assert files(folder) == before


def test_private_arc_never_reaches_published_vision(project):
    core, _, folder = project
    content = "## Release vision — Spring\nPlant a garden."
    core.context_write(CHIEF, "DIGEST.md", content)
    plan = dict(coverage="part", goal="Private goal", in_scope="Private scope", out_of_scope="Tools",
                stages=[{"id": "first", "name": "Private stage"}], current="first")
    arc = core.arc_write(CHIEF, "create", plan=plan)
    core.arc_progress(CHIEF, arc["seq"], "Private progress", "")
    core.context_write(CHIEF, "DIGEST.md", content + "\nShare the harvest.")
    assert "Share the harvest" in core.arc_get(CHIEF)["arc"]["vision_text"]
    assert "Private" not in str(files(folder))
    assert "Private" not in str(core.context_read(CHIEF, "DIGEST.md", history=True))
