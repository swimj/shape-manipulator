"""Per-thread MCP grants. Persist names and scope, never inherited definitions."""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

from . import browser_sites, codex_app, codex_permissions, config
from .core import Caller, HandleError
from .store import Store

# A personal notify hook could receive the full framing as an argument.
APP_SERVER = ["codex", "app-server", "--listen", "stdio://", "-c", "notify=[]"]
READ_SERVER = "sm_research"
CHANGED = "research_thread_mcp_changed"
EFFECT = ("Takes effect at the next terminal join. Exit any current session first. "
          "A running first turn keeps its original access. Join waits for it to finish if access differs. "
          "A fresh app resume uses the last applied settings.")
WARNING = ("Personal MCP servers run outside Codex's file block list and read-only rules. "
           "They may write files or reach private accounts. Codex prompts for model tool calls when joined. "
           "Startup and resource access can happen without a prompt.")


def notice(*, starting_unattended: bool = False) -> dict:
    if starting_unattended:
        return {"effect": "Available from the first turn and on subsequent joins.",
                "warning": WARNING + " Until you join, sm approves this server's tool calls automatically."}
    return {"effect": EFFECT, "warning": WARNING}


def inherited(server: codex_app.AppServer, outside: Path) -> dict:
    # Never let the checkout supply the definition behind a trusted name.
    config = server.request("config/read", {"cwd": str(outside)})["config"]
    servers = config.get("mcp_servers") or {}
    for name in (READ_SERVER, browser_sites.SERVER):
        if name in servers:
            raise HandleError(f"Rename the inherited MCP server {name!r} in Codex. That name is reserved by sm.")
    return servers


def available(home: Path) -> list[str]:
    # No thread, tool discovery or connection to the personal servers.
    try:
        with closing(codex_app.AppServer(APP_SERVER, env={}, cwd=home)) as server:
            server.initialize(experimental=True)
            return sorted(inherited(server, home))
    except (codex_app.AppServerError, OSError):
        raise HandleError("Could not read MCP server names. Check your Codex settings.") from None


def require_known(name: str, names: list[str]) -> None:
    if name in (READ_SERVER, browser_sites.SERVER):
        raise HandleError(f"{name} is reserved by sm and cannot be changed.")
    if name == "*" or name not in names:
        raise HandleError(f"Unknown MCP server. Available names: {', '.join(names) or '(none)'}.")


def grants(store: Store, thread_id: str, *, editing: bool = False) -> tuple[dict[str, bool], bool]:
    """The opening and each edit store the complete map of name to unattended consent."""
    row = store.query_one("""
        SELECT kind, json_extract(payload, '$.mcp_servers') AS servers, json_extract(payload, '$.browser') AS browser,
               json_extract(payload, '$.purpose') AS purpose
        FROM events
        WHERE subject=? AND kind IN ('research_thread_opened', ?, 'research_thread_closed')
        ORDER BY seq DESC LIMIT 1
    """, (thread_id, CHANGED))
    if not row:
        raise HandleError(f"no research thread {thread_id!r}")
    if row["kind"] == "research_thread_closed":
        raise HandleError(f"research thread {thread_id} is closed")
    if editing and row["purpose"] == "sync":
        raise HandleError("Sync threads have a fixed tool grant")
    return json.loads(row["servers"] or "{}"), bool(row["browser"])


def unattended_names(servers: dict[str, bool]) -> set[str]:
    return {name for name, include in servers.items() if include is True}


def grant_payload(servers: dict[str, bool], browser: bool) -> dict:
    return {"mcp_servers": servers, **({"browser": True} if browser else {})}


def summary(servers: dict[str, bool], browser: bool = False) -> dict:
    result = {"allowed_servers": sorted(servers), "unattended_servers": sorted(unattended_names(servers))}
    if browser:
        result["browser"] = True
    return result


def change(store: Store, home: Path, caller: Caller, thread_id: str, name: str, *, remove: bool,
           unattended: bool = False) -> dict:
    current, _ = grants(store, thread_id, editing=True)
    # Removal must work even if a server disappeared or Codex won't start.
    if not remove or name not in current:
        require_known(name, available(home))
    with store.transaction():
        servers, browser = grants(store, thread_id, editing=True)
        if remove:
            if name not in servers:
                raise HandleError(f"MCP server {name!r} is not allowed on this thread.")
            del servers[name]
        else:
            servers[name] = unattended
        event = store.append(CHANGED, actor=caller.actor, subject=thread_id, payload=grant_payload(servers, browser))
    return {"thread_id": thread_id, "seq": event.seq, **summary(servers, browser),
            **({"effect": EFFECT} if remove else notice())}


def require_browser(cfg: config.Config) -> None:
    try:
        browser_sites.sites(cfg)
    except browser_sites.BrowserError as exc:
        raise HandleError(str(exc)) from None


def enable_browser(store: Store, home: Path, caller: Caller, thread_id: str) -> dict:
    grants(store, thread_id, editing=True)
    require_browser(config.load(home / "config.toml"))
    with store.transaction():
        servers, _ = grants(store, thread_id, editing=True)
        event = store.append(CHANGED, actor=caller.actor, subject=thread_id, payload=grant_payload(servers, True))
    return {"thread_id": thread_id, "seq": event.seq, **summary(servers, True), "effect": EFFECT}


def prompt_rule(spec: dict) -> dict:
    # Per-tool settings take precedence over the server default.
    rule = {"enabled": True, "default_tools_approval_mode": "prompt"}
    tools = {key: {"approval_mode": "prompt"} for key, options in spec.get("tools", {}).items()
             if "approval_mode" in options}
    if tools:
        rule["tools"] = tools
    return rule


def overrides(servers: dict, active: set[str]) -> tuple[dict, dict]:
    """Return the safe project overlay and the full expected definitions for in-memory comparison."""
    overlay = {name: {"enabled": False} for name in servers}
    expected = {}
    for name in sorted(active):
        if name not in servers:
            raise HandleError(f"MCP server {name!r} is missing from Codex settings. "
                              "Ask the chief to remove it from this thread, then rejoin.")
        spec = codex_permissions.explicit(servers[name])
        # Keep tool filters and transport in memory only. Check every field
        # against the effective config before asking Codex to start anything.
        overlay[name] = prompt_rule(spec)
        spec.update(enabled=True, default_tools_approval_mode="prompt")
        for tool, options in overlay[name].get("tools", {}).items():
            spec["tools"][tool].update(options)
        expected[name] = spec
    return overlay, expected
