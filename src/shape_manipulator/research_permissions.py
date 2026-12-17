"""Common Codex settings and effective permission checks for research."""

from .core import HandleError

PROFILE = "sm-research"


def settings(profile: dict) -> dict:
    return {"default_permissions": PROFILE, "permissions": {PROFILE: profile}, "approval_policy": "never",
            "web_search": "live", "project_doc_max_bytes": 0, "allow_login_shell": False,
            "features": {"network_proxy": True, "apps": False, "plugins": False, "hooks": False,
                         "multi_agent": False, "multi_agent_v2": False, "in_app_browser": False, "shell_snapshot": False}}


def _explicit(value):
    # config/read serializes unset optional TOML fields as null.
    if isinstance(value, dict):
        return {k: _explicit(v) for k, v in value.items() if v is not None}
    return value


def check_config(effective: dict, required: dict) -> None:
    # A codeline can supply a deeper project layer. Fail closed if it changes the
    # research profile, inherits additional shell variables or enables an MCP.
    effective = _explicit(effective)
    for key in ("default_permissions", "approval_policy", "web_search", "allow_login_shell",
                "project_doc_max_bytes", "shell_environment_policy"):
        if effective.get(key) != required[key]:
            raise HandleError(f"Codex research configuration did not apply {key}")
    if effective.get("permissions", {}).get(PROFILE) != required["permissions"][PROFILE]:
        raise HandleError("Codex did not load the research filesystem and network permissions")
    if any(effective.get("features", {}).get(k) != v for k, v in required["features"].items()):
        raise HandleError("Codex did not disable external research-session integrations")
    if any(entry.get("enabled", True) for entry in (effective.get("mcp_servers") or {}).values()):
        raise HandleError("Codex research sessions require MCP servers to be disabled")
