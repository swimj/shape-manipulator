"""Storage, limits, image detection and expiry for hosted chat uploads."""

import io
import os
import time
from uuid import uuid4

import pytest
from PIL import Image

from shape_manipulator import chief_attach, chief_reads, chief_uploads, chief_usage
from shape_manipulator.store import Store


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    sid = str(uuid4())
    return sid, chief_reads.session_uploads(sid, prepare=True)


def save(sid, data=b"text", name="note.md"):
    ref, = chief_uploads.save(sid, [{"name": name, "size": len(data)}], data)
    return ref


def test_exclusive_sanitized_copies_and_rollback(session, monkeypatch):
    sid, root = session
    ref = save(sid, name="../odd\nname/🧩.md")
    assert "/" not in ref and "\n" not in ref and ref.endswith(".md")
    other = chief_uploads.filename("more")
    refs = iter([other, ref])
    monkeypatch.setattr(chief_uploads, "filename", lambda name: next(refs))
    with pytest.raises(FileExistsError):
        chief_uploads.save(sid, [{"name": "more", "size": 3}, {"name": "note.md", "size": 2}], b"other")
    assert list(root.iterdir()) == [root / ref] and (root / ref).read_bytes() == b"text"


def test_cannot_follow_replaced_session_directory_or_parent(session):
    sid, root = session
    ref = save(sid)
    original = root.parent.rename(root.parent.with_name("original"))
    root.parent.symlink_to(original)
    with pytest.raises(ValueError):
        save(sid)
    with pytest.raises(ValueError):
        chief_uploads.message(sid, [ref], "hello")
    assert list((original / sid).iterdir()) == [original / sid / ref]


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "GIF", "WEBP", "TIFF", "BMP", "damaged", "wide", "large"])
def test_image_content_from_bytes_or_fallback_path(session, kind):
    sid, root = session
    data = io.BytesIO()
    if kind == "damaged":
        data.write(b"\x89PNG\r\n\x1a\n")
    else:
        size = (8001, 1) if kind == "wide" else (10, 10)
        Image.new("RGB", size, "pink").save(data, "PNG" if kind in ("wide", "large") else kind)
        if kind == "large":
            data.write(b"\0" * 7_500_000)
    ref = save(sid, data.getvalue(), "image.png")
    display, blocks = chief_uploads.message(sid, [ref], "")
    assert "image.png" in display and sid not in display
    if kind in ("PNG", "JPEG", "GIF", "WEBP"):
        image, text = blocks
        assert image["type"] == "image" and image["source"]["media_type"] == "image/" + kind.lower()
        assert text["text"] == display
    else:
        text, = blocks
        assert str(root / ref) in text["text"] and chief_uploads.display_text(text["text"]) == display


def test_both_limits_and_reference_schema(session):
    sid, root = session
    limit = chief_uploads.MAX_FILE_BYTES
    file = {"name": "note", "size": limit}
    assert chief_uploads.upload_size([file, file]) == limit * 2
    for files in ([], [file] * 3, [dict(file, size=0)] * 11, [dict(file, path="x")],
                  [dict(file, size=limit + 1)], [dict(file, size=True)], [dict(file, size=-1)]):
        with pytest.raises(ValueError):
            chief_uploads.upload_size(files)
    names = [save(sid) for _ in range(3)]
    for name in names:
        with (root / name).open("wb") as stream:
            stream.truncate(limit)
    with pytest.raises(ValueError):
        chief_uploads.message(sid, names, "large")
    for refs in ([], None, names[0], [0], [{}], [names[0]] * 2, [names[0] + "\n"], ["\ud800"]):
        assert not chief_attach.valid_request({"type": "message", "text": "hello", "attachments": refs})


def test_hourly_cleanup_only_expires_sm_copies_in_instance_launches(session, tmp_path):
    sid, root = session
    now = time.time()
    old = now - 31 * 86400
    expired, current = root / save(sid), root / save(sid)
    terminal = root / "terminal.txt"
    terminal.touch()
    other = str(uuid4())
    other_root = chief_reads.session_uploads(other, prepare=True)
    unrelated = other_root / save(other)
    link = root / chief_uploads.filename("link")
    link.symlink_to(terminal)
    for path in (expired, terminal, unrelated, link):
        os.utime(path, (old, old), follow_symlinks=False)
    home = tmp_path / "instance"
    home.mkdir()
    store = Store(home / "test.db")
    try:
        store.conn.execute("INSERT INTO chief_launches(session_id,record) VALUES (?, '{}')", (sid,))
        chief_usage.record(store, home)
    finally:
        store.close()
    assert not expired.exists() and current.is_file()
    assert terminal.exists() and unrelated.exists() and link.is_symlink()
