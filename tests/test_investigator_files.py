"""Call the private packet-file tools through the investigator's actual stdio config."""

import asyncio
import json
import os

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from shape_manipulator import cli, config
from shape_manipulator.store import Store


@pytest.mark.parametrize("closed", ["packet_merged", "packet_abandoned", "run_failed", "packet_dismissed"])
def test_live_packet_files(tmp_path, closed):
    home = tmp_path / "instance"
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    cfg.db_path = home / "custom #1.db"
    db = Store(cfg.db_path)
    _, argv, _ = cli.chief_command(cfg, home)
    definitions = json.loads(argv[argv.index("--agents") + 1])
    params, = definitions["investigator"]["mcpServers"]

    # External harnesses can record checkouts outside the default worktree layout.
    checkout = tmp_path / "packet checkout"
    notes = checkout / "notes"
    notes.mkdir(parents=True)
    note = notes / "spike.md"
    note.write_text("Draft\nspike result\n")
    (notes / "shortcut").symlink_to(note)
    (notes / "outside").symlink_to(home, target_is_directory=True)
    (notes / "private.md").symlink_to(home / "config.toml")
    (checkout / ".git").mkdir()
    (checkout / ".git/metadata.md").write_text("spike git metadata")
    os.link(home / "config.toml", notes / "link.md")

    async def exercise():
        async with stdio_client(StdioServerParameters(**params["packet_files"])) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            assert {t.name for t in (await client.list_tools()).tools} == {"read", "search"}
            read = {"file_path": str(note)}
            search = {"path": str(checkout), "glob": "**/*.md"}
            assert (await client.call_tool("read", read)).is_error

            db.append("packet_proposed", actor="test", subject="pkt_test")
            db.append("run_started", actor="test", subject="pkt_test", payload={"worktree": str(checkout)})
            db.append("pr_opened", actor="test", subject="pkt_test")
            result = await client.call_tool("read", read)
            assert result.structured_content == {"content": note.read_text(), "next_offset": None}
            via_link = await client.call_tool("read", {"file_path": str(notes / "shortcut"), "offset": 6})
            assert via_link.structured_content == {"content": "spike result\n", "next_offset": None}
            long_note = checkout / "large.txt"
            long_note.write_text("漢" * 16001)
            page = (await client.call_tool("read", {"file_path": str(long_note)})).structured_content
            last = (await client.call_tool("read", {"file_path": str(long_note), "offset": page["next_offset"]})).structured_content
            assert page["content"] + last["content"] == long_note.read_text() and last["next_offset"] is None
            files = await client.call_tool("search", search)
            assert files.structured_content == {"result": ["notes/spike.md"]}
            hits = await client.call_tool("search", {**search, "text": "result"})
            assert hits.structured_content == {"result": ["notes/spike.md:2:spike result"]}

            for path in [notes / "outside/config.toml", notes / "private.md", notes / "link.md",
                         notes / "../notes/spike.md", checkout / ".git/metadata.md", home / "config.toml"]:
                assert (await client.call_tool("read", {"file_path": str(path)})).is_error, path
            for glob in ["../*", str(home / "*")]:
                assert (await client.call_tool("search", {**search, "glob": glob})).is_error
            checkout.rename(tmp_path / "original")
            checkout.symlink_to(home, target_is_directory=True)
            assert (await client.call_tool("read", {"file_path": str(checkout / "config.toml")})).is_error
            checkout.unlink()
            (tmp_path / "original").rename(checkout)

            db.append(closed, actor="test", subject="pkt_test")
            assert (await client.call_tool("read", read)).is_error
            assert (await client.call_tool("search", search)).is_error

    try:
        asyncio.run(exercise())
    finally:
        db.close()
