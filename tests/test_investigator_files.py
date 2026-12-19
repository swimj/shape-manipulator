"""Call the private packet-file tools through the investigator's actual stdio config."""

import asyncio
import json
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from shape_manipulator import cli, config
from shape_manipulator.store import Store


def test_merged_checkout_only_allows_relative_source_reads(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "main.py").write_text("source")
    (checkout / ".git").mkdir()
    (checkout / ".git/config").write_text("private")
    outside = tmp_path / "outside"
    outside.write_text("private")
    (checkout / "link").symlink_to(outside)
    os.link(outside, checkout / "hardlink")

    async def exercise():
        params = StdioServerParameters(command=sys.executable, args=[
            "-I", "-m", "shape_manipulator.investigator_files", "--checkout", str(checkout)])
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            assert {t.name for t in (await client.list_tools()).tools} == {"read", "search"}
            result = await client.call_tool("search", {"path": "."})
            assert result.structured_content == {"result": ["main.py"]}
            for path in (str(outside), "../outside", ".git/config", "link", "hardlink"):
                assert (await client.call_tool("read", {"file_path": path})).is_error
            for path in ("..", ".git", str(tmp_path)):
                assert (await client.call_tool("search", {"path": path})).is_error

    asyncio.run(exercise())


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


def test_paged_service_log_is_the_only_service_file_for_both_investigators(tmp_path):
    from shape_manipulator import research

    home = tmp_path / "instance"
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    with config.edit_config(home / "config.toml") as doc:
        doc["service"] = {"runbook": "ops/service.toml"}
        doc["server"]["db_path"] = str(tmp_path / "other" / "custom.db")
    cfg = config.load(home / "config.toml")
    Store(cfg.db_path).close()
    launch = cli.chief_launch_config(cfg, home)
    investigator = json.loads(launch.flags["agents"])["investigator"]
    interactive = investigator["mcpServers"][0]["packet_files"]
    background = research.plan_run(cfg, home, {"id": "q-1"}, "dummy", "run_test")
    assert interactive == background.mcp_servers["packet_files"]

    root = home / "service"
    log = root / "logs/service.log"
    log.parent.mkdir(parents=True)
    log.write_text("older\n" + "漢" * 16000 + "\nrecent")
    data = root / "data/private"
    release = root / "releases/current/service.log"
    for path in (data, release, root / "logs/other", root / "launch"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("private")

    async def exercise():
        async with stdio_client(StdioServerParameters(**interactive)) as (r, w), ClientSession(r, w) as client:
            await client.initialize()

            async def read(path, offset=0):
                return await client.call_tool("read", {"file_path": str(path), "offset": offset})

            page = (await read("service/logs/service.log")).structured_content
            last = (await read(log, page["next_offset"])).structured_content
            assert page["content"] + last["content"] == log.read_text() and last["next_offset"] is None
            for path in (data, release, root / "logs/other", root / "launch", root / "logs/../data/private"):
                assert (await read(path)).is_error
            for path in (root, root / "logs", release.parent, data.parent):
                assert (await client.call_tool("search", {"path": str(path)})).is_error
            log.unlink()
            log.symlink_to(data)
            assert (await read(log)).is_error
            log.unlink()
            os.link(release, log)
            assert (await read(log)).is_error
            log.unlink()
            log.write_text("retained after removal")
            with config.edit_config(home / "config.toml") as doc:
                del doc["service"]
            assert (await read(log)).is_error

    asyncio.run(exercise())


def test_codex_research_published_reads_are_scoped(tmp_path):
    from shape_manipulator import chief_copy, research

    home = tmp_path / "instance"
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    cfg.project["repo_path"] = str(tmp_path / "repo")
    Store(cfg.db_path).close()
    code = chief_copy.current(home)
    slot = code.parent / chief_copy.CHECKOUT_SLOTS[0]
    slot.mkdir(parents=True)
    code.symlink_to(slot.name)
    (slot / "notes.md").write_text("published fact")
    (slot / "outside").symlink_to(home)
    (slot / ".git").mkdir()
    (slot / ".git" / "config").write_text("private remote")
    os.link(home / "config.toml", slot / "private.md")
    plan = research.plan_run(cfg, home, {"id": "q-1", "agent": "codex"}, "dummy", "run_test")
    files = plan.mcp_servers["packet_files"]

    async def exercise():
        params = StdioServerParameters(command=files["command"], args=files["args"])
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            result = await client.call_tool("read", {"file_path": str(code / "notes.md")})
            assert result.structured_content["content"] == "published fact"
            results = await client.call_tool("search", {"path": str(code)})
            assert results.structured_content == {"result": ["notes.md"]}
            for path in [code / "outside/config.toml", code / "private.md", code / ".git/config",
                         code / "../../config.toml", home / "config.toml"]:
                assert (await client.call_tool("read", {"file_path": str(path)})).is_error
            code.unlink()
            code.symlink_to(home)
            assert (await client.call_tool("read", {"file_path": str(code / "config.toml")})).is_error

    asyncio.run(exercise())
