"""Settings in `~/.shape-manipulator/config.toml` (override the directory with SM_HOME).

The file holds the role bearer tokens, so `init` writes it with mode 0600 and it
must never be copied into the repo.
"""

from __future__ import annotations

import os
import secrets
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROLES = ("front", "shaper", "compactor", "implementer")

DEFAULT_PORT = 8737

DEFAULT_POLICY: dict[str, Any] = {
    "build_bias_hours": 4,
    "max_pending_proposals": 5,
    "shaper_interval_hours": 3,
    "shape_request_check_minutes": 10,
    "compactor_interval_hours": 24,
    "compactor_pending_threshold": 5,
}

# Verified against claude 2.1.326 and codex-cli 0.167.2; see AGENTS.md.
# {placeholders} are filled in by the agent launcher (milestone 4+).
DEFAULT_AGENTS: dict[str, list[str]] = {
    "shaper": [
        "claude", "-p", "--restricted", "--strict-mcp-config", "--mcp-config", "{mcp_config}",
        "--tools", "", "--allowedTools", "mcp__sm__*", "--append-system-prompt", "{prompt_text}",
    ],
    "compactor": [
        "claude", "-p", "--restricted", "--strict-mcp-config", "--mcp-config", "{mcp_config}",
        "--tools", "", "--allowedTools", "mcp__sm__*", "--append-system-prompt", "{prompt_text}",
    ],
    "implementer": [
        "codex", "exec", "-s", "workspace-write", "-C", "{worktree}",
        "-c", 'mcp_servers.sm.url="{mcp_url}"',
        "-c", 'mcp_servers.sm.bearer_token_env_var="SM_TOKEN"',
    ],
}


def home() -> Path:
    return Path(os.environ.get("SM_HOME", Path.home() / ".shape-manipulator")).expanduser()


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    db_path: Path = field(default_factory=lambda: home() / "state.db")
    tokens: dict[str, str] = field(default_factory=dict)
    default_project: str = "default"
    projects: dict[str, dict[str, Any]] = field(default_factory=dict)
    policy: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_POLICY))
    agents: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_AGENTS.items()})

    @property
    def mcp_url(self) -> str:
        return f"http://{self.host}:{self.port}/mcp"

    def role_for_token(self, token: str) -> str | None:
        for role, expected in self.tokens.items():
            if expected and secrets.compare_digest(token, expected):
                return role
        return None


def config_path() -> Path:
    return home() / "config.toml"


def load(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        raise FileNotFoundError(f"{path} not found; run `sm init` first")
    data = tomllib.loads(path.read_text())
    server = data.get("server", {})
    return Config(
        host=server.get("host", "127.0.0.1"),
        port=int(server.get("port", DEFAULT_PORT)),
        db_path=Path(server.get("db_path", home() / "state.db")).expanduser(),
        tokens=dict(data.get("roles", {})),
        default_project=data.get("default_project", "default"),
        projects=dict(data.get("projects", {})),
        policy={**DEFAULT_POLICY, **data.get("policy", {})},
        agents={**DEFAULT_AGENTS, **data.get("agents", {})},
    )


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render(cfg: Config) -> str:
    lines = [
        "# shape-manipulator config. Holds role tokens: keep private, never commit.",
        f"default_project = {_toml_value(cfg.default_project)}",
        "",
        "[server]",
        f"host = {_toml_value(cfg.host)}",
        f"port = {cfg.port}",
        f"db_path = {_toml_value(str(cfg.db_path))}",
        "",
        "[roles]",
        *(f"{role} = {_toml_value(cfg.tokens.get(role, ''))}" for role in ROLES),
        "",
        "[policy]",
        *(f"{k} = {_toml_value(v)}" for k, v in cfg.policy.items()),
        "",
        "[agents]",
        *(f"{k} = {_toml_value(v)}" for k, v in cfg.agents.items()),
        "",
    ]
    for name, proj in cfg.projects.items():
        lines.append(f"[projects.{name}]")
        lines.extend(f"{k} = {_toml_value(v)}" for k, v in proj.items())
        lines.append("")
    if not cfg.projects:
        lines += [
            "# One table per codeline (milestone 5):",
            "# [projects.myapp]",
            '# repo_path = "~/dev/myapp"',
            '# github = "owner/myapp"',
            '# base_branch = "main"',
            '# worktree_root = "~/.shape-manipulator/worktrees/myapp"',
            "",
        ]
    return "\n".join(lines)


def init(path: Path | None = None, *, force: bool = False) -> tuple[Config, bool]:
    """Create the config with fresh role tokens. Returns (config, created)."""
    path = path or config_path()
    if path.exists() and not force:
        return load(path), False
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    for sub in ("locks", "runs"):
        (path.parent / sub).mkdir(exist_ok=True)
    cfg = Config(db_path=path.parent / "state.db")
    cfg.tokens = {role: secrets.token_urlsafe(32) for role in ROLES}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(render(cfg))
    return load(path), True
