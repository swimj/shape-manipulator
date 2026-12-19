"""Permission checks shared by interactive research and headless Codex roles."""

from .core import HandleError

PROFILE = "sm-research"


def settings(profile: dict, *, name: str = PROFILE, web_search: bool = True) -> dict:
    return {"default_permissions": name, "permissions": {name: profile}, "approval_policy": "never",
            "web_search": "live" if web_search else "disabled", "project_doc_max_bytes": 0, "allow_login_shell": False,
            "features": {"network_proxy": True, "apps": False, "plugins": False, "hooks": False,
                         "multi_agent": False, "multi_agent_v2": False, "in_app_browser": False, "shell_snapshot": False}}


def _explicit(value):
    # config/read serializes unset optional TOML fields as null.
    if isinstance(value, dict):
        return {k: _explicit(v) for k, v in value.items() if v is not None}
    return value


def _cannot_disable(name: str) -> HandleError:
    return HandleError(f"Codex left unexpected MCP server {name!r} enabled. "
                       "Disable or remove it in the conflicting Codex configuration and retry.")


def check_config(effective: dict, required: dict, *, allowed: dict | None = None) -> None:
    # A codeline can supply a deeper project layer. Fail closed if it changes the
    # profile, inherits additional shell variables or enables an MCP.
    effective = _explicit(effective)
    for key in ("default_permissions", "approval_policy", "web_search", "allow_login_shell",
                "project_doc_max_bytes", "shell_environment_policy"):
        if effective.get(key) != required[key]:
            raise HandleError(f"Codex configuration did not apply {key}")
    for key in ("notify", "approvals_reviewer"):
        if key in required and effective.get(key) != required[key]:
            raise HandleError(f"Codex configuration did not apply {key}")
    profile = required["default_permissions"]
    if effective.get("permissions", {}).get(profile) != required["permissions"][profile]:
        raise HandleError("Codex did not load the required filesystem and network permissions")
    if any(effective.get("features", {}).get(k) != v for k, v in required["features"].items()):
        raise HandleError("Codex did not disable external integrations")
    enabled = {name: spec for name, spec in (effective.get("mcp_servers") or {}).items()
               if spec.get("enabled", True)}
    allowed = allowed or {}
    for name in enabled:
        if name not in allowed:
            raise _cannot_disable(name)
    if enabled != allowed:
        raise HandleError("Codex did not apply the required MCP servers and tools")


def check_tools(status: dict, allowed: dict, disabled: dict) -> None:
    """Check the thread's connected inventory independently of the configuration."""
    expected = {name: set(spec["enabled_tools"]) for name, spec in allowed.items()}
    if status.get("nextCursor") or not isinstance(status.get("data"), list):
        raise HandleError("Codex did not confirm the complete tool list")
    for entry in status["data"]:
        name = entry.get("name")
        tools = entry.get("tools")
        if name in disabled:
            if entry.get("runtimeStatus") == "disabled" and not tools:
                continue
            raise _cannot_disable(name)
        if (entry.get("runtimeStatus") != "connected" or entry.get("toolsError")
                or entry.get("resources") or entry.get("resourceTemplates")
                or not isinstance(tools, (dict, list)) or expected.pop(name, None) != set(tools)):
            raise HandleError("Codex exposed unexpected or unavailable tools")
    if expected:
        raise HandleError("Codex did not confirm the complete tool list")
