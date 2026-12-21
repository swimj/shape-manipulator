"""Private stdio MCP for one Codex thread or turn. Codex never receives the bearer."""

import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import thread_handoff
from .mcp_server import handin_arguments, registered_tools
from .research_threads import READ_SERVER, read_connection


def server(url: str, token: str, tools: list[str], *, name: str = READ_SERVER, timeout: int = 60,
           descriptions: dict[str, str] | None = None,
           failure: str = "Live sm lookup failed. Check that the thread is open and sm serve is running.") -> MCPServer:
    # Use local definitions for discovery even if sm serve is unavailable.
    async def call(ctx, name, **kwargs):
        # A fresh transport per lookup survives sm serve restarts. Never send
        # credentials through an inherited proxy or expose transport errors.
        try:
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"},
                                          trust_env=False, timeout=timeout) as http:
                async with Client(streamable_http_client(url, http_client=http)) as client:
                    return await client.call_tool(name, kwargs)
        except Exception:
            raise ToolError(failure) from None

    @asynccontextmanager
    async def lifespan(mcp):
        yield call

    exposed = [t for t in registered_tools() if t.name in tools]
    if descriptions:
        exposed = [t.model_copy(update={"description": descriptions[t.name]}) for t in exposed]
    return MCPServer(name, tools=exposed, lifespan=lifespan,
                     middleware=[handin_arguments] if "handin_submit" in tools else [])


if __name__ == "__main__":
    path = Path(sys.argv[1])
    connection = read_connection(path)
    thread_handoff.start(path.parent)
    server(**connection).run()
