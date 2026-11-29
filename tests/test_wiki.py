import json
import sys

import pytest

from shape_manipulator import agents, cli, config, wiki
from shape_manipulator.core import Caller, publish_wiki_batch


@pytest.fixture
def core():
    assert cli.main(["init", "scratch"]) == 0
    return cli._core(config.load())


WRITER = Caller.for_role("compactor")


def agent_output(monkeypatch, candidate):
    monkeypatch.setattr(wiki, "export_merged_source", lambda *args: "revision")
    monkeypatch.setattr(agents, "execute", lambda cfg, run, timeout:
                        agents.RunResult(run.run_id, 0, json.dumps(candidate), 1))


@pytest.mark.parametrize("candidate", [
    {"index.md": '{"index.md":"Contents","topic.md":"Details"}'},
    {"pages": [{"path": "index.md", "content": "Contents"}, {"path": "topic.md", "content": '{"sub.md":"Details"}'}]},
])
def test_nested_page_map_invalidates_entire_rebuild(core, monkeypatch, capsys, candidate):
    core.wiki_write(WRITER, "index.md", "Original", [])
    core.wiki_write(WRITER, "kept.md", "Detail", [])
    before = core.store.max_seq()
    agent_output(monkeypatch, candidate)
    assert cli.main(["wiki-rebuild", "--apply", "--yes", "--allow-removals"]) == 1
    assert "nested page map" in capsys.readouterr().out
    record, = core.store.events(after=before)
    assert record.kind == "run_recorded" and record.payload["exit_code"] == 1
    assert core.store.get_cursor("compactor") == 0


@pytest.mark.parametrize("entries", [
    [{"path": "topics.md", "content": "Missing index"}],
    [{"path": "index.md", "content": "First"}, {"path": "index.md", "content": "Second"}],
    [{"path": "index.md"}],
    [{"path": "index.md", "content": {}}],
    [{"path": "index.md", "content": "Ok"}, {"path": "dir/../bad.md", "content": ""}],
])
def test_invalid_page_entries(entries):
    with pytest.raises(ValueError):
        wiki._candidate_pages(json.dumps({"pages": entries}))


def test_plain_map_keeps_existing_wiki_paths_and_markdown_examples():
    pages = {"index.md": "Contents", "notes: search.md": '```json\n{"example.md":"Example"}\n```'}
    assert wiki._candidate_pages(f"```json\n{json.dumps(pages)}\n```") == pages


@pytest.mark.parametrize("flags,applied", [([], True), (["--yes"], False), (["--yes", "--allow-removals"], True)])
def test_majority_removal_warns_before_prompt_and_requires_explicit_override_with_yes(
    core, monkeypatch, capsys, flags, applied
):
    for path in ("index.md", "a.md", "b.md"):
        core.wiki_write(WRITER, path, "Old", [])
    # Count removed paths even if new pages keep the total size the same.
    candidate = {"index.md": "New", "c.md": "C", "d.md": "D"}
    agent_output(monkeypatch, candidate)
    warning = "Warning: this rebuild would remove 2 of 3 existing wiki pages:\n  a.md\n  b.md"

    def confirm(prompt):
        assert not flags
        assert warning in capsys.readouterr().out
        return "yes"

    monkeypatch.setattr(sys.stdin, "isatty", lambda: not flags)
    monkeypatch.setattr("builtins.input", confirm)
    assert cli.main(["wiki-rebuild", "--apply", *flags]) == (0 if applied else 1)
    output = capsys.readouterr()
    if flags:
        assert warning in output.out
    if applied:
        assert dict(core.store.query("SELECT path,content FROM wiki_pages")) == candidate
    else:
        assert "--allow-removals" in output.err
        assert not core.store.events(kinds=["wiki_compacted", "page_deleted"])
        assert core.store.get_cursor("compactor") == 0


@pytest.mark.parametrize("flags", [[], ["--yes"]])
def test_unwrap_publishes_one_replayable_batch(core, monkeypatch, capsys, flags):
    pages = {"index.md": "# Contents\n", "topics/search.md": "# Search\n", "empty.md": ""}
    cursor = core.wiki_write(WRITER, "topics/search.md", "Pre-rebuild text", [])["seq"]
    flattened = [{"path": "index.md", "content": json.dumps(pages), "source_seqs": []}]
    index_seq = publish_wiki_batch(core.store, WRITER, cursor, flattened, ["topics/search.md"], [], "Rebuilt")
    core.store.rebuild_index()
    assert dict(core.store.query("SELECT path,content FROM wiki_pages")) == {"index.md": json.dumps(pages)}
    core.wiki_write(WRITER, "later.md", "Added after flattening", [])
    gap = core.wiki_gap(Caller.for_role("chief"), "Missing detail", "README.md")["seq"]

    def confirm(prompt):
        assert not flags
        assert "+++ b/topics/search.md\n" in capsys.readouterr().out
        assert core.store.max_seq() == gap
        return "y"

    monkeypatch.setattr(sys.stdin, "isatty", lambda: not flags)
    monkeypatch.setattr("builtins.input", confirm)
    assert cli.main(["-i", "scratch", "wiki-unwrap", *flags]) == 0
    batch, = core.store.events(after=gap)
    assert batch.kind == "wiki_compacted" and batch.actor.startswith("compactor:")
    core.store.rebuild_index()
    assert core.store.verify() == []
    for path, content in pages.items():
        page = core.wiki_read(WRITER, path)
        assert page["content"] == content and page["updated_seq"] == batch.seq
        assert page["source_seqs"] == [index_seq]
    assert core.wiki_read(WRITER, "later.md")["content"] == "Added after flattening"
    assert [row["seq"] for row in core.wiki_pending(WRITER)["gaps"]] == [gap]
    assert core.store.get_cursor("compactor") == cursor
    assert cli.main(["wiki-unwrap"]) == 0
    assert "Nothing to unwrap" in capsys.readouterr().out
    assert core.store.max_seq() == batch.seq


@pytest.mark.parametrize("content", [
    None, "# Contents", '```json\n{"index.md":"example"}\n```', '{"other.md":"missing index"}',
    '{"index.md":"ok","../bad.md":"bad path"}', '{"index.md":"ok","topic.md":123}',
    json.dumps({"index.md": json.dumps({"index.md": "still wrapped"})}),
    json.dumps({"pages": [{"path": "index.md", "content": "array envelope"}]}),
])
def test_unwrap_requires_a_stored_page_map(core, capsys, content):
    if content is not None:
        core.wiki_write(WRITER, "index.md", content, [])
    before = core.store.max_seq()
    assert cli.main(["wiki-unwrap"]) == 0
    assert "Nothing to unwrap" in capsys.readouterr().out
    assert core.store.max_seq() == before
