"""Chief transcript pages have a fixed upper bound independent of live replay."""

import os
import re
from contextlib import ExitStack
from uuid import uuid4

import pytest

from shape_manipulator import chief_attach as wire, chief_history, chief_host
from shape_manipulator.chief_history import History

CHAT = chief_host.Conversation(["role-secret"])


def row(role, content, **fields):
    return {"type": role, "message": {"role": role, "content": content}, **fields}


def user(text, **fields):
    return wire.encode(row("user", text, **fields))


def test_display_allowlist_and_live_redaction(transcript):
    path, capture = transcript

    def display(record):
        path.write_bytes(wire.encode(record))
        page, = pages(capture())
        return page

    secret = "role-secret sk-test_0123456789abcdef"
    assert display(row("user", secret)) == [{"type": "user", "text": CHAT.clean(secret)}]
    parts = [{"type": "text", "text": "role-"}, {"type": "text", "text": "secret"}]
    assert display(row("user", parts)) == [{"type": "user", "text": "[redacted]"}]
    assistant = row("assistant", [
        {"type": "thinking", "thinking": "private"}, *parts,
        {"type": "tool_use", "name": "Read", "input": {"file_path": "private"}},
        {"type": "tool_use", "name": "role-secret", "id": "private"},
        {"type": "tool_result", "content": "private"},
        {"type": "text", "text": secret}, {"type": "image", "source": "private"},
    ])
    assert display(assistant) == [
        {"type": "text", "text": "[redacted]"}, {"type": "tool", "tool": "Read"},
        {"type": "tool", "tool": "[redacted]"}, {"type": "text", "text": "[redacted] [redacted]"},
    ]
    for hidden in [
        row("user", [{"type": "tool_result", "content": "private"}, *parts]),
        row("user", "<task-notification>private"), row("user", "<local-command-stdout>private"),
        row("user", "private", isCompactSummary=True), row("user", "private", isMeta=True),
        row("assistant", "private", isSidechain=True), row("assistant", "private", parent_tool_use_id="t"),
        row("progress", "private"), {"type": "user", "message": {"role": "system", "content": "private"}},
        {"type": "assistant", "message": {"model": "<synthetic>", "content": "private"}},
    ]:
        assert display(hidden) == []


@pytest.fixture
def transcript(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    home = tmp_path / "project"
    sid = str(uuid4())
    path = tmp_path / "projects" / re.sub("[^a-zA-Z0-9]", "-", str(home / "chief-code")) / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)
    with ExitStack() as stack:
        yield path, lambda: History.capture(stack, home, sid)


def pages(source):
    before = source.end
    while before:
        page = source.page(before, CHAT.tokens)
        assert len(wire.encode(page)) <= wire.FRAME_LIMIT
        assert page["before"] == before and 0 <= page["next_before"] < before
        before = page["next_before"]
        yield page["frames"]


def test_history_across_shell_launch_directories(tmp_path, transcript):
    path, capture = transcript
    workspace = tmp_path / "project/chief-code"
    path.write_bytes(user("first", cwd=str(workspace)) + user("second", cwd=str(workspace / ".shell")))
    page, = pages(capture())
    assert [row["text"] for row in page] == ["first", "second"]


def test_pages_preserve_order_and_identical_messages(transcript):
    path, capture = transcript
    tool = wire.encode(row("assistant", [{"type": "tool_use", "name": "Grep"}]))
    path.write_bytes(user("same") * 2 + b"bad json\n" + user("wrong", sessionId=str(uuid4()))
                     + user("wrong", cwd="/elsewhere") + user("old") + tool
                     + b"".join(user(f"question {i}") + tool + wire.encode(row("assistant", "answer"))
                                for i in range(3)) + b'{"type":"user"')
    history = capture()
    first, last = pages(history)
    assert first == [frame for i in range(3) for frame in (
        {"type": "user", "text": f"question {i}"}, {"type": "tool", "tool": "Grep"},
        {"type": "text", "text": "answer"})]
    assert last == [{"type": "user", "text": t} for t in ("same", "same", "old")] + [{"type": "tool", "tool": "Grep"}]


@pytest.mark.parametrize("chunks, expected", [
    (["role-", "secret and sk-test_0123456789abcdef", "more"], "[redacted] and [redacted]"),
    (["prefix", "sk-test_0123456789abcdef"], "prefix[redacted]"),
])
def test_adjacent_assistant_records_redact_like_live_deltas(transcript, chunks, expected):
    path, capture = transcript
    path.write_bytes(b"".join(wire.encode(row("assistant", text)) for text in chunks))
    live = []
    chat = chief_host.Conversation(CHAT.tokens, lambda _, text: live.append(text))
    for chunk in chunks:
        chat.text(chunk)
    chat.text("", flush=True)
    assert "".join(live) == expected
    assert list(pages(capture())) == [[{"type": "text", "text": "".join(live)}]]


def test_page_budget_defers_a_whole_message(transcript, monkeypatch):
    path, capture = transcript
    path.write_bytes(user("early" * 5) + user("late" * 5))
    monkeypatch.setattr(chief_history, "PAGE_BYTES", 60)
    assert list(pages(capture())) == [[{"type": "user", "text": text}] for text in ("late" * 5, "early" * 5)]


def test_byte_windows_and_incomplete_or_oversize_lines(transcript, monkeypatch):
    path, capture = transcript
    monkeypatch.setattr(chief_history, "READ_BYTES", 240)
    values = ["☃" * i for i in range(1, 22)]
    path.write_bytes(b"".join(user(t) for t in values) + user("X" * 1200) + user("tail") + b"partial")
    pread = os.pread

    def bounded(fd, size, offset):
        assert 0 < size <= 240
        return pread(fd, size, offset)

    monkeypatch.setattr(os, "pread", bounded)
    assert [f["text"] for page in reversed(list(pages(capture()))) for f in page] == [*values, "tail"]


def test_tool_limit_snapshot_replacement_and_missing_history(transcript):
    path, capture = transcript
    assert capture() is None
    path.write_bytes(wire.encode(row("assistant", [{"type": "tool_use", "name": "Read"}]))
                     * (chief_history.MAX_FRAMES + 1))
    history = capture()
    old = path.rename(path.with_suffix(".old"))
    path.symlink_to(old)
    assert capture() is None
    assert [len(page) for page in pages(history)] == [chief_history.MAX_FRAMES, 1]
    old.write_bytes(b"")
    assert list(pages(history)) == [[]]


def test_only_bounded_history_requests_on_resumed_host():
    request = {"type": "history", "before": 10}
    assert wire.valid_request(request, history_end=10)
    assert not wire.valid_request(request)
    assert not wire.valid_request(dict(request, session=str(uuid4())), history_end=10)
    for value in (None, False, True, -1, 0, 11, 10.0, "1"):
        assert not wire.valid_request(dict(request, before=value), history_end=10)


def test_attachment_names_survive_large_inline_image_without_showing_paths(transcript):
    path, capture = transcript
    ref = "sm-" + "0" * 32 + "-notes.md"
    display = "question\n\n📎 `Pasted image.png`\n\n📎 `notes.md`"
    prompt = display + "\n\nLocal attachment paths for Read:\n/Users/test/.claude/uploads/session/" + ref
    content = [{"type": "image", "source": {"data": "X" * (wire.FRAME_LIMIT * 2)}},
               {"type": "text", "text": prompt}]
    path.write_bytes(user("earlier") + user(content, isSidechain=True) + user(content) + user("later"))
    history = list(pages(capture()))
    assert [frame for page in reversed(history) for frame in page] == [
        {"type": "user", "text": t} for t in ("earlier", display, "later")]
