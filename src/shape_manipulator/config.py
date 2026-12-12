"""Instance settings.

One instance serves exactly one project (codeline). Each instance lives in its own
folder, `~/.shape-manipulator/<project>/` (config.toml, state.db, locks/, runs/), and
runs its own MCP server on its own port. The instance folder is chosen by:

1. SM_HOME: an explicit folder (tests and scratch use this), else
2. `sm -i <project>` (config.select) or SM_INSTANCE: `<root>/<project>`, else
3. the only instance under the root, if there is exactly one.

The root is `~/.shape-manipulator`, overridable with SM_ROOT.

The file holds the role bearer tokens, so `init` writes it with mode 0600 and it
must never be copied into the repo.
"""

from __future__ import annotations

import fcntl
import os
import re
import secrets
import shlex
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal

import tomlkit

ROLES = ("chief", "shaper", "compactor", "reviewer")
IMPLEMENTER_KEYS = ("model", "reasoning_effort", "service_tier")
PACKET_IMPLEMENTER_KEYS = ("model", "reasoning_effort")
ShaperRoute = Literal["default", "light"]

DEFAULT_MERGE_POLICY = "review"

DEFAULT_PORT = 8737

DEFAULT_POLICY: dict[str, Any] = {
    "build_bias_hours": 4,
    "max_pending_proposals": 5,
    "shaper_custodial_interval_hours": 24,
    "shaper_quiet_minutes": 60,
    "shaper_min_spacing_minutes": 15,
    "harvest_interval_seconds": 60,
    "handoff_lanes": 1,
    "light_implementers": [],
    "compactor_interval_hours": 24,
    "compactor_pending_threshold": 5,
    "lesson_issue_repo": "swimj/shape-manipulator",
    # Check for a shaper wake after MCP writes. The minute timer checks independently.
    "shape_on_request": True,
    # A command run when something needs Justin (a blocked run), e.g. a phone push:
    #   notify_command = ["curl", "-s", "-H", "Title: {title}", "-d", "{message}", "https://ntfy.sh/<topic>"]
    # Empty: no notification beyond the overview.
    "notify_command": [],
}

# Verified against claude 2.1.326 and codex-cli 0.167.2; see AGENTS.md.
# {placeholders} are filled in by the agent launcher (milestone 4+).
# The chief and the shaper carry the project's coherence, so they get the strongest model.
JUDGMENT_MODEL = ["--model", "opus", "--effort", "medium"]

DEFAULT_AGENTS: dict[str, list[str]] = {
    "shaper": [
        "claude", "-p", "--restricted", "--strict-mcp-config", "--mcp-config", "{mcp_config}",
        "--tools", "", "--allowedTools", "mcp__sm", "--output-format", "json", *JUDGMENT_MODEL,
        "--append-system-prompt", "{prompt_text}",
    ],
    "reviewer": [
        "claude", "-p", "--restricted", "--strict-mcp-config", "--mcp-config", "{mcp_config}",
        "--tools", "", "--allowedTools", "mcp__sm", "--output-format", "json",
        "--append-system-prompt", "{prompt_text}",
    ],
    "compactor": [
        "claude", "-p", "--restricted", "--strict-mcp-config", "--mcp-config", "{mcp_config}",
        "--tools", "", "--allowedTools", "mcp__sm", "--output-format", "json",
        "--append-system-prompt", "{prompt_text}",
    ],
    # Writes a merged packet's completion record from the brief and the merged PRs (no tools).
    "completion": [
        "claude", "-p", "--restricted", "--strict-mcp-config", "--mcp-config", "{mcp_config}",
        "--tools", "", "--output-format", "json", "--append-system-prompt", "{prompt_text}",
    ],
    # sm starts a resumable thread with the brief. Attached work opens with a planning turn.
    # The codeline's own guidance governs setup, verification, commits and PRs.
    # Alternatives (set under [agents] in config.toml); these harnesses make their own worktree:
    #   ["codex", "exec", "--worktree", "-s", "workspace-write",
    #    "-c", "sandbox_workspace_write.network_access=true", "--json", "-o", "{last_message}", "-"]
    #   ["claude", "-p", "-w", "sm-{packet_id}", "--strict-mcp-config", "--mcp-config", "{mcp_config}",
    #    "--permission-mode", "auto", "--output-format", "json"]
    "implementer": ["codex", "app-server", "--listen", "stdio://"],
}


class LockBusy(RuntimeError):
    pass


def validate_identifiers(values: dict[str, str]) -> None:
    for key, value in values.items():
        if not isinstance(value, str) or not value or not value.isprintable() or any(c.isspace() for c in value):
            raise ValueError(f"implementer.{key} requires a nonempty identifier without whitespace")


def light_implementer(policy: dict) -> dict[str, str] | None:
    entries = policy.get("light_implementers", [])
    return entries[0] if entries else None


def packet_route_name(packet: dict, light: dict[str, str] | None) -> str:
    if route := packet.get("route"):
        return route
    # Earlier shaper events recorded the suggested pair. Preserve unmatched pairs.
    choice = packet.get("implementer")
    if choice:
        return "light" if choice == light else "pinned"
    return "default"


def validate_packet_implementer(choice: dict[str, str]) -> None:
    if not isinstance(choice, dict) or choice.keys() - PACKET_IMPLEMENTER_KEYS:
        raise ValueError("packet implementer accepts only model and reasoning_effort")
    validate_identifiers(choice)


def validate_merge_policy(value: str) -> str:
    if value not in ("review", "auto"):
        raise ValueError('project.merge_policy must be "auto" or "review"')
    return value


def validate_handoff_lanes(value: Any, merge_policy: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("policy.handoff_lanes must be a positive integer")
    if value > 1 and merge_policy != "review":
        raise ValueError('policy.handoff_lanes above 1 requires project.merge_policy = "review"')
    return value


class InstanceError(RuntimeError):
    """No instance could be selected."""


_selected: str | None = None


def select(name: str | None) -> None:
    """Pick an instance for this process (what `sm -i <project>` does)."""
    global _selected
    _selected = name


def root() -> Path:
    return Path(os.environ.get("SM_ROOT", Path.home() / ".shape-manipulator")).expanduser()


def instances() -> list[str]:
    if not root().is_dir():
        return []
    return sorted(d.name for d in root().iterdir() if (d / "config.toml").is_file())


def home() -> Path:
    if os.environ.get("SM_HOME"):
        return Path(os.environ["SM_HOME"]).expanduser()
    name = _selected or os.environ.get("SM_INSTANCE")
    if name:
        return root() / name
    found = instances()
    if len(found) == 1:
        return root() / found[0]
    if not found:
        raise InstanceError(f"no instances under {root()}; create one with `sm init <project>`")
    raise InstanceError(f"several instances ({', '.join(found)}); pick one with `sm -i <project>`")


def used_ports() -> set[int]:
    ports = set()
    for name in instances():
        try:
            data = tomllib.loads((root() / name / "config.toml").read_text())
            ports.add(int(data.get("server", {}).get("port", DEFAULT_PORT)))
        except (OSError, ValueError, tomllib.TOMLDecodeError):
            continue
    return ports


def next_free_port() -> int:
    used, port = used_ports(), DEFAULT_PORT
    while port in used:
        port += 1
    return port


def implementer_now() -> datetime:
    return datetime.now(UTC)


def parse_until(value: str) -> datetime:
    now = implementer_now()
    if re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
        value = f"{now.astimezone().date()}T{value}"
    try:
        if not any(separator in value for separator in ("T", "t", " ")):
            raise ValueError
        local = datetime.fromisoformat(value)
        until = local.astimezone(UTC)
        if local.tzinfo is None and until.astimezone().replace(tzinfo=None) != local:
            raise ValueError  # A local time skipped by a daylight-saving transition.
    except (ValueError, OverflowError, OSError):
        raise ValueError("--until requires a local HH:MM or an ISO datetime") from None
    if until <= now:
        raise ValueError("--until must be in the future")
    return until


class ImplementerSettings:
    """The pins and effective settings at one instant, from the same TOML table."""

    def __init__(self, table: dict, now: datetime | None = None):
        self.now = now or implementer_now()
        self.pins = {key: table[key] for key in IMPLEMENTER_KEYS if key in table}
        self.values = self.pins.copy()
        self.expiries: dict[str, datetime] = {}
        overrides = table.get("overrides", {})
        if not isinstance(overrides, dict):
            raise ValueError("implementer.overrides must be a table")
        for key, entry in overrides.items():
            if key not in IMPLEMENTER_KEYS:
                continue
            if not isinstance(entry, dict) or not isinstance(entry.get("value"), str):
                raise ValueError(f"implementer.overrides.{key} requires a value and an expiry")
            until = entry.get("until")
            if not isinstance(until, datetime) or until.tzinfo is None:
                raise ValueError(f"implementer.overrides.{key}.until requires a datetime with a UTC offset")
            if self.now < until:
                self.values[key] = entry["value"]
                self.expiries[key] = until

    def label(self, key: str) -> str:
        pin = self.pins.get(key, "(unpinned)")
        if key not in self.expiries:
            return pin
        local = self.expiries[key].astimezone()
        precision = "auto" if local.second or local.microsecond else "minutes"
        when = local.time().isoformat(timespec=precision)
        if local.date() != self.now.astimezone().date():
            when = f"{local.date()} {when}"
        return f"{self.values[key]} (until {when}, then {pin})"


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    db_path: Path = Path("state.db")  # set from the instance folder by init/load
    tokens: dict[str, str] = field(default_factory=dict)
    # The one codeline this instance manages: name, repo_path, github, base_branch, transition.
    project: dict[str, Any] = field(default_factory=dict)
    policy: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_POLICY))
    agents: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_AGENTS.items()})
    instance_dir: Path | None = None
    implementer: dict[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str:
        """The project this instance manages; also its MCP server name suffix."""
        return str(self.project.get("name") or "default")

    @property
    def merge_policy(self) -> str:
        return validate_merge_policy(self.project.get("merge_policy", DEFAULT_MERGE_POLICY))

    @property
    def handoff_lanes(self) -> int:
        return validate_handoff_lanes(self.policy.get("handoff_lanes", 1), self.merge_policy)

    @property
    def base_branch(self) -> str:
        return str(self.project.get("base_branch") or "main")

    @property
    def mcp_url(self) -> str:
        return f"http://{self.host}:{self.port}/mcp"

    def attach_command(self, handle: str) -> str:
        return shlex.join(["sm", "-i", self.name, "attach", handle])

    def role_for_token(self, token: str) -> str | None:
        for role, expected in self.tokens.items():
            if expected and secrets.compare_digest(token, expected):
                return role
        return None


def config_path() -> Path:
    return home() / "config.toml"


@contextmanager
def lock_config_directory(path: Path, *, wait: bool = True) -> Iterator[None]:
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockBusy("instance settings are being updated") from exc
        yield
    finally:
        os.close(directory)


@contextmanager
def edit_locked_config(path: Path) -> Iterator[tomlkit.TOMLDocument]:
    """Stage an edit while its directory lock is held. Commit on successful exit."""
    source = path.read_bytes()
    doc = tomlkit.parse(source.decode())
    yield doc
    updated = doc.as_string().encode()
    if updated != source:
        with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            try:
                tmp.write(updated)
                tmp.flush()
                os.fsync(tmp.fileno())
                if path.read_bytes() != source:
                    raise ValueError(f"{path} changed while updating settings. Retry the command.")
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)


@contextmanager
def edit_config(path: Path, *, wait: bool = True) -> Iterator[tomlkit.TOMLDocument]:
    """Serialize config edits and atomically replace the private file, preserving comments."""
    path = path.resolve()
    with lock_config_directory(path.parent, wait=wait), edit_locked_config(path) as doc:
        yield doc


def ensure_reviewer_token(cfg: Config, home: Path, *, wait: bool) -> None:
    """Provision an existing instance without rotating any configured role token."""
    if cfg.tokens.get("reviewer"):
        return
    with edit_config(home / "config.toml", wait=wait) as doc:
        roles = doc.setdefault("roles", {})
        if not roles.get("reviewer"):
            roles["reviewer"] = secrets.token_urlsafe(32)
        token = roles["reviewer"]
    cfg.tokens["reviewer"] = token


def load(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        raise FileNotFoundError(f"{path} not found; run `sm init` first")
    data = tomllib.loads(path.read_text())
    if "front" in data.get("roles", {}):
        raise SystemExit(
            f"{path}: the front role is now called chief. Under [roles], rename `front =` to "
            "`chief =` and keep the same token, then run `sm -i <project> chief` again."
        )
    server = data.get("server", {})
    project = dict(data.get("project", {}))
    merge_policy = validate_merge_policy(project.get("merge_policy", DEFAULT_MERGE_POLICY))
    policy = dict(data.get("policy", {}))
    validate_handoff_lanes(policy.get("handoff_lanes", 1), merge_policy)
    choices = policy.get("light_implementers", [])
    if not isinstance(choices, list) or not all(choices):
        raise ValueError("policy.light_implementers must list tables with a model and/or reasoning_effort identifier")
    for choice in choices:
        validate_packet_implementer(choice)
    # init used to write the three-hour default into every instance's config.
    old_interval = policy.pop("shaper_interval_hours", 3)
    if old_interval != 3:
        policy.setdefault("shaper_custodial_interval_hours", old_interval)
    return Config(
        instance_dir=path.resolve().parent,
        host=server.get("host", "127.0.0.1"),
        port=int(server.get("port", DEFAULT_PORT)),
        db_path=Path(server.get("db_path", path.parent / "state.db")).expanduser(),
        tokens={k: v for k, v in dict(data.get("roles", {})).items() if k in ROLES},  # old configs list "implementer"
        project=project,
        policy={**DEFAULT_POLICY, **policy},
        agents={**DEFAULT_AGENTS, **data.get("agents", {})},
        implementer=dict(data.get("implementer", {})),
    )


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        inline = tomlkit.inline_table()
        inline.update(value)
        return inline.as_string()
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render(cfg: Config) -> str:
    lines = [
        "# shape-manipulator config. Holds role tokens: keep private, never commit.",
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
        "# [agents]: override the shaper / reviewer / compactor / completion / implementer command lines here.",
        *(
            ["[agents]", *(f"{k} = {_toml_value(v)}" for k, v in cfg.agents.items() if v != DEFAULT_AGENTS.get(k))]
            if any(v != DEFAULT_AGENTS.get(k) for k, v in cfg.agents.items())
            else []
        ),
        "",
    ]
    if cfg.implementer:
        lines += [tomlkit.dumps({"implementer": cfg.implementer}).rstrip(), ""]
    if cfg.project:
        lines.append("[project]")
        lines.extend(f"{k} = {_toml_value(v)}" for k, v in cfg.project.items())
        if "merge_policy" not in cfg.project:
            lines.append('# merge_policy = "review"  # auto lets the hand-off agent merge after checks pass')
        lines.append("")
    else:
        lines += [
            "# The one codeline this instance manages (repo fields are used from milestone 5):",
            "# [project]",
            '# name = "myapp"',
            '# repo_path = "~/dev/myapp"',
            '# github = "owner/myapp"',
            '# base_branch = "main"',
            '# merge_policy = "review"  # auto lets the hand-off agent merge after checks pass',
            "",
        ]
    return "\n".join(lines)


def init(
    path: Path | None = None,
    *,
    force: bool = False,
    project_name: str | None = None,
    port: int | None = None,
) -> tuple[Config, bool]:
    """Create the config with fresh role tokens. Returns (config, created)."""
    path = path or config_path()
    if path.exists() and not force:
        return load(path), False
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    for sub in ("locks", "runs"):
        (path.parent / sub).mkdir(exist_ok=True)
    cfg = Config(db_path=path.parent / "state.db", port=port or next_free_port())
    if project_name:
        cfg.project = {"name": project_name}
    cfg.tokens = {role: secrets.token_urlsafe(32) for role in ROLES}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(render(cfg))
    return load(path), True
