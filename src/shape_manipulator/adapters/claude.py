"""Claude Code print mode with an isolated tool list and scoped file reads."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .. import agents, chief_copy, chief_reads
from ..config import Config, RoleSettings
from ..core import HandleError
from ..inspection import public_identifier
from . import Flow, Grant, Model, ToolNames, resolve

FLOWS = {"headless"}
CAPABILITIES = {"web search", "offline", "published code", "packet files", "named sm tools"}
WEB_TOOLS = ["WebSearch", "WebFetch"]
FILE_TOOLS = ["mcp__packet_files__read", "mcp__packet_files__search"]
MODEL_ID = r"(?:opus|sonnet|haiku|fable|claude-[a-zA-Z0-9][a-zA-Z0-9._-]*)(?:\[1m\])?"


def _control(requests: list[dict], timeout: float) -> list[dict]:
    """Local SDK control requests only. Never send a user message or expose the account response."""
    argv = ["claude", "-p", "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence",
            "--disable-slash-commands", "--tools", "", "--input-format", "stream-json",
            "--output-format", "stream-json", "--verbose"]
    data = "".join(json.dumps(dict(type="control_request", request_id=str(i), request=req)) + "\n"
                   for i, req in enumerate(requests))
    with tempfile.TemporaryDirectory(prefix="sm-models-") as cwd:
        result = subprocess.run(argv, cwd=cwd, input=data, text=True, capture_output=True, check=True,
                                env={k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_EFFORT_LEVEL"},
                                timeout=timeout)
    replies = {}
    for line in result.stdout.splitlines():
        item = json.loads(line)
        if item.get("type") == "control_response" and item["response"]["subtype"] == "success":
            reply = item["response"]
            replies[reply["request_id"]] = reply.get("response", {})
    return [replies[str(i)] for i in range(len(requests))]


def _models(cfg: Config, *, defaults: bool, timeout: float = 5) -> dict[str, Model]:
    # --model adds an arbitrary custom identifier to initialize.models. Only
    # trust the unmodified inventory. Ask for applied defaults in a fresh process.
    init = {"subtype": "initialize"}
    try:
        entries = _control([init], timeout)[0]["models"]
        levels = {}
        aliases = {}
        for entry in entries:
            model = entry.get("resolvedModel") or entry["value"]
            levels_for_model = entry.get("supportedEffortLevels", [])
            if not isinstance(levels_for_model, list) or (entry.get("supportsEffort") and not levels_for_model):
                raise ValueError
            efforts = tuple(levels_for_model)
            if (not model or public_identifier(cfg, model, MODEL_ID) != model
                    or any(not e or public_identifier(cfg, e) != e for e in efforts)):
                continue
            levels[model] = efforts
            alias = entry["value"]
            if alias and public_identifier(cfg, alias, MODEL_ID) == alias:
                levels[alias] = efforts
                aliases[alias] = model
        if not levels:
            raise ValueError
        choices = {name: Model(efforts, None) for name, efforts in levels.items()}
        if defaults:
            requests = [init]
            for name in levels:
                requests.extend([{"subtype": "apply_flag_settings", "settings": {"model": name}},
                                 {"subtype": "get_settings"}])
            replies = _control(requests, timeout)
            for (name, efforts), response in zip(levels.items(), replies[2::2], strict=True):
                applied = response["applied"]
                default = applied["effort"]
                if applied["model"] != aliases.get(name, name) or (default is not None and default not in efforts):
                    raise ValueError
                choices[name] = Model(efforts, default)
        return choices
    except FileNotFoundError:
        raise HandleError("Claude Code is missing from PATH") from None
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError, ValueError):
        raise HandleError("could not read Claude Code model and effort choices on the mini") from None


def models(cfg: Config, flow: Flow) -> dict[str, Model]:
    return _models(cfg, defaults=True)


def _check(cfg: Config, settings: RoleSettings, timeout: float = 5) -> None:
    resolve(_models(cfg, defaults=False, timeout=timeout), settings)


def preflight(cfg: Config, flow: Flow, settings: RoleSettings) -> None:
    _check(cfg, settings)


def tool_names(code: Path | None, *, attachments: bool = False) -> ToolNames:
    base = f"Use Read on the published base at {code}." if code else "This instance has no code copy."
    if code or attachments:
        base += " Give Grep and Glob an explicit directory and a relative glob."
    return ToolNames("Use WebSearch and WebFetch for public facts.", base, *(f"`{tool}`" for tool in FILE_TOOLS))


def configure(cfg: Config, plan: agents.RunPlan, flow: Flow, grant: Grant, guidance: str) -> None:
    code = grant.published
    files = grant.packet_files
    if code and "offline" in flow.capabilities:
        files = dict(files, args=[*files["args"], "--published", str(code)])
        code = None  # No built-in file or directory grant for outside questions.
    plan.mcp_servers = {
        "sm": {"type": "http", "url": cfg.mcp_url, "headers": {"Authorization": f"Bearer {grant.bearer}"}},
        "packet_files": files,
    }
    home = plan.cwd.parent
    read_guard = shlex.join([sys.executable, "-I", chief_reads.__file__, str(chief_copy.memory_dir(home)),
                             "memory", str(code) if code else ""])
    settings = {
        "autoMemoryEnabled": False,
        "permissions": {"blockReadsOutsideWorkingDirectories": True,
                        "additionalDirectories": [str(code.parent)] if code and code.parent.is_dir() else []},
        "hooks": {"PreToolUse": [{"matcher": "^(Read|Grep|Glob)$",
                                 "hooks": [{"type": "command", "command": read_guard}]}]},
    }
    # Outside questions use only the same scoped MCP reader as Codex.
    builtins = [*agents.READ_TOOLS, *WEB_TOOLS] if "web search" in flow.capabilities else []
    allowed = [*builtins, *FILE_TOOLS, *(f"mcp__sm__{name}" for name in grant.handles)]
    definition = {"description": "Submit the assigned background report.", "omitClaudeMd": True, "tools": allowed,
                  "prompt": guidance}
    assert plan.settings
    plan.argv = [
        "claude", "-p", *plan.settings.flags(), "--setting-sources", "", "--strict-mcp-config",
        "--mcp-config", str(plan.mcp_path), "--no-session-persistence", "--disable-slash-commands",
        "--permission-mode", "dontAsk", "--settings", json.dumps(settings),
        "--agents", json.dumps({"investigator": definition}), "--agent", "investigator",
        "--tools", ",".join(builtins), "--allowedTools", *allowed,
        "--max-turns", str(flow.max_responses), "--output-format", "json",
    ]
    plan.private_output = True
    plan.unset_env = ("CLAUDE_CODE_EFFORT_LEVEL",)


def execute(cfg: Config, plan: agents.RunPlan, *, timeout: int, pass_fds: tuple[int, ...]) -> agents.RunResult:
    assert plan.settings
    start = time.monotonic()
    try:
        if timeout:
            _check(cfg, plan.settings, min(timeout, 5))
    except HandleError:
        if time.monotonic() - start < timeout:
            raise
    elapsed = time.monotonic() - start
    if elapsed >= timeout:
        return agents.RunResult(plan.run_id, 124, "", elapsed)
    try:
        return agents.execute(cfg, plan, timeout=timeout - elapsed, pass_fds=pass_fds)
    finally:
        # A filesystem error while writing the private config or opening the
        # log can occur before the subprocess runner takes over cleanup.
        plan.mcp_path.unlink(missing_ok=True)
