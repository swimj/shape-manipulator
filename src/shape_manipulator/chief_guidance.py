"""The instance-specific guidance delivered at chief startup and reload."""

from __future__ import annotations

import hashlib
import shlex
from dataclasses import dataclass
from typing import Any

from . import agents
from .chief_launch import HOST_RELOAD
from .config import Config
from .core import available_handles
from .store import dumps


def _digest(value: Any) -> str:
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def tools_version(service_runbook: str | None) -> str:
    from .mcp_server import registered_tools

    handles = available_handles(service_runbook)
    return _digest({tool.name: [tool.description, tool.parameters, tool.output_schema]
                    for tool in registered_tools() if tool.name in handles and "chief" in handles[tool.name].roles})


def server_version(service_runbook: str | None) -> str:
    """The two inputs cached in Python and therefore invisible to a running host."""
    from .mcp_server import INSTRUCTIONS

    return _digest([INSTRUCTIONS, tools_version(service_runbook)])


@dataclass(frozen=True)
class Guidance:
    prompt: str
    instructions: str
    version: str
    tools_version: str
    hosted: bool = False

    def restart_notice(self, instance: str, tools_version: str) -> str:
        if tools_version == self.tools_version:
            return ""
        issue = ("The chief's MCP tool definitions have changed." if tools_version
                 else "The chief supplied no tools version.")
        if self.hosted:
            return f"{issue} {HOST_RELOAD}"
        command = shlex.join(["sm", "-i", instance, "chief", "--continue"])
        return f"{issue} To load the current tool definitions, ask Justin to exit the chief and run `{command}`."


def build(project: dict[str, Any], service_runbook: str | None = None, *, hosted: bool = False) -> Guidance:
    from .mcp_server import INSTRUCTIONS

    cfg = Config(project=project)
    surface = agents.prompt("chief-hosted.md" if hosted else "chief-terminal.md").strip()
    body = agents.prompt("chief.md").replace("{surface}", surface).replace("{project}", cfg.name)
    if not project.get("repo_path"):
        body += "\nNo codeline is configured. Use the wiki, sm state and public sources.\n"
    # Hash the two instruction bodies before attaching their version stamps.
    version = _digest([body, INSTRUCTIONS])
    server_text_stamp = f"sm server text version: {_digest(INSTRUCTIONS)}"
    return Guidance(prompt=f"{body}\n{server_text_stamp}\nsm chief guidance version: {version}\n",
                    instructions=f"{INSTRUCTIONS}\n\n{server_text_stamp}",
                    version=version, tools_version=tools_version(service_runbook), hosted=hosted)
