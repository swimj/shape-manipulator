"""The instance-specific guidance delivered at chief startup and reload."""

from __future__ import annotations

import hashlib
import shlex
from dataclasses import dataclass
from typing import Any

from . import agents
from .config import Config
from .core import HANDLES
from .store import dumps


def _digest(value: Any) -> str:
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def _tools_version() -> str:
    from .mcp_server import registered_tools

    return _digest({tool.name: [tool.description, tool.parameters, tool.output_schema]
                    for tool in registered_tools() if "chief" in HANDLES[tool.name].roles})


@dataclass(frozen=True)
class Guidance:
    prompt: str
    instructions: str
    version: str
    tools_version: str

    def restart_notice(self, instance: str, launch_tools: str) -> str:
        if launch_tools == self.tools_version:
            return ""
        command = shlex.join(["sm", "-i", instance, "chief", "--continue"])
        resume = f"ask Justin to exit the chief and run `{command}`."
        if not launch_tools:
            return ("Pass the tools_version in your tool description. If it has no stamp, use the version "
                    f"from MCP initialization. If neither supplied one, {resume}")
        return f"The chief's MCP tool definitions have changed. To load them, {resume}"


def build(project: dict[str, Any]) -> Guidance:
    from .mcp_server import INSTRUCTIONS

    cfg = Config(project=project)
    if project.get("transition"):
        mode = agents.prompt("chief-transition.md")
    else:
        mode = agents.prompt("chief-wiki-only.md")
        if not project.get("repo_path"):
            mode += "\nNo codeline is configured. Use the wiki, sm state and public sources.\n"
    body = agents.prompt("chief.md").replace("{project}", cfg.name).replace("{mode_section}", mode)
    # Hash the two instruction bodies before attaching their version stamps.
    version = _digest([body, INSTRUCTIONS])
    server_text_stamp = f"sm server text version: {_digest(INSTRUCTIONS)}"
    tools = _tools_version()
    return Guidance(prompt=f"{body}\n{server_text_stamp}\nsm chief guidance version: {version}\n",
                    instructions=f"{INSTRUCTIONS}\n\n{server_text_stamp}\nsm chief tools version: {tools}",
                    version=version, tools_version=tools)
