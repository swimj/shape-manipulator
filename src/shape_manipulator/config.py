"""Instance settings.

One instance serves exactly one project (codeline). Each instance lives in its own
folder, `~/.shape-manipulator/<project>/` (config.toml, state.db, locks/, runs/), and
runs its own MCP server on its own port. The instance folder is chosen by:

1. SM_HOME: an explicit folder (tests and scratch use this), else
2. `sm -i <project>` (config.select) or SM_INSTANCE: exact name or unique prefix, else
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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import tomlkit

from .browser_sites import validate_settings as validate_browser
from .diagnostics import validate_settings as validate_diagnostics

ROLES = ("chief", "shaper", "compactor", "reviewer")
IMPLEMENTER_KEYS = ("model", "reasoning_effort", "service_tier")
PACKET_IMPLEMENTER_KEYS = ("model", "reasoning_effort")
DEFAULT_ROUTE_ALIASES = {f"implementer.{key}" for key in PACKET_IMPLEMENTER_KEYS}
BUILTIN_ROUTES = {
    "default": {"model": "gpt-6.3-astra", "reasoning_effort": "high"},
    "light": {"model": "gpt-6.2-sol", "reasoning_effort": "high"},
    "complex": {"model": "gpt-6.3-astra", "reasoning_effort": "max"},
}
ROUTE_ERROR = f"route must be one of {', '.join(BUILTIN_ROUTES)}"

DEFAULT_MERGE_POLICY = "review"
CHIEF_PERMISSION_MODES = ("auto", "manual")


@dataclass(frozen=True)
class RoleSettings:
    agent: str
    model: str
    effort: str | None

    def flags(self) -> list[str]:
        return ["--model", self.model] + (["--effort", self.effort] if self.effort is not None else [])


# Built-in pairs also apply to queued overrides and configs without explicit pins.
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
ROLE_DEFAULTS = {
    role: {"claude": RoleSettings("claude", "opus" if role in ("chief", "shaper") else "claude-opus-5-5", "medium")}
    for role in ("chief", "shaper", "compactor", "completion", "reviewer")
}
ROLE_DEFAULTS["research"] = {
    "claude": RoleSettings("claude", "opus", "medium"),
    "codex": RoleSettings("codex", "gpt-6.3-astra", "medium"),
}
for _role in ("compactor", "completion"):
    ROLE_DEFAULTS[_role]["codex"] = RoleSettings("codex", "gpt-6.3-astra", "low")
RESEARCH_AGENTS = tuple(ROLE_DEFAULTS["research"])
ROLE_KEYS = {f"policy.{role}_{key}": (role, key) for role in ROLE_DEFAULTS for key in ("agent", "model", "effort")}
THREAD_KEYS = {f"policy.research_thread_{field}": field for field in ("model", "effort")}


DEFAULT_PORT = 8737

# Record outgoing values in policy_cleanup.EARLIER_DEFAULTS.
DEFAULT_POLICY: dict[str, Any] = {
    "research_agent": "codex",
    "auto_answer_questions": True,
    "research_thread_timeout_seconds": 1800,
    "chief_permission_mode": "auto",
    "chief_shell": True,
    "chief_live_notices": False,
    "chief_idle_seconds": "off",
    "build_bias_hours": 4,
    "max_pending_proposals": 5,
    "max_hands_on": 1,
    "shaper_custodial_interval_hours": 24,
    "shaper_quiet_minutes": 60,  # Minimum age of each ordinary intake item for automatic shaping.
    "shaper_min_spacing_minutes": 15,
    "worktree_limit": 15,
    "worktree_idle_days": 14,
    "hold_revisit_days": 10,
    "hold_safety_net_days": 30,
    "sync_interval_days": 7,
    "harvest_interval_seconds": 60,
    "handoff_lanes": 1,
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

DEFAULT_AGENTS: dict[str, list[str]] = {
    "shaper": [
        "claude", "-p", "--restricted", "--strict-mcp-config", "--mcp-config", "{mcp_config}",
        "--tools", "", "--allowedTools", "mcp__sm", "--output-format", "json",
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


def valid_route_name(name: str) -> bool:
    return isinstance(name, str) and name not in ("default", "pinned") and bool(re.fullmatch(r"[a-z][a-z0-9_-]*", name))


def packet_route_name(packet: dict, routes: dict[str, dict[str, str]]) -> str:
    if route := packet.get("route"):
        return route
    # Earlier shapers could only choose light. Preserve all other explicit settings.
    choice = packet.get("implementer")
    if choice:
        return "light" if {**routes["default"], **choice} == routes.get("light") else "pinned"
    return "default"


def validate_packet_implementer(choice: dict[str, str]) -> None:
    if not isinstance(choice, dict) or choice.keys() - PACKET_IMPLEMENTER_KEYS:
        raise ValueError("packet implementer accepts only model and reasoning_effort")
    validate_identifiers(choice)


def validate_merge_policy(value: str) -> str:
    if value not in ("review", "auto"):
        raise ValueError('project.merge_policy must be "auto" or "review"')
    return value


def parse_shaper_rule(key: str, value: str) -> int | bool | str:
    """Parse a public edit. Existing TOML can use fractional hours and minutes."""
    if key == "policy.shape_on_request":
        if value not in ("true", "false"):
            raise ValueError(f"{key} must be true or false")
        return value == "true"

    limit = key in ("policy.max_pending_proposals", "policy.max_hands_on")
    if limit and value == "none":
        return value
    unit = key.rsplit("_", 1)[-1]
    positive = limit or unit == "days"
    expected = "a positive whole number" if positive else "a whole number, 0 or more"
    if limit:
        expected += " or none for no limit"
    try:
        number = int(value) if value.isdecimal() else -1
    except ValueError:  # Python's integer digit limit
        raise ValueError(f"{key} must be {expected}") from None
    if number < (1 if positive else 0):
        raise ValueError(f"{key} must be {expected}")
    if not limit:
        # Holds schedule a deadline. Shaping looks back from the current time.
        now = datetime.now(UTC).replace(tzinfo=None)
        span = datetime.max - now if unit == "days" else now - datetime.min
        maximum = span // timedelta(**{unit: 1})
        if number > maximum:
            raise ValueError(f"{key} must be {expected} (at most {maximum} {unit} for date arithmetic)")
    return number


def validate_handoff_lanes(value: Any, merge_policy: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("policy.handoff_lanes must be a positive integer")
    if value > 1 and merge_policy != "review":
        raise ValueError('policy.handoff_lanes above 1 requires project.merge_policy = "review"')
    return value


def validate_chief_permission_mode(value: Any) -> str:
    if value not in CHIEF_PERMISSION_MODES:
        raise ValueError("policy.chief_permission_mode must be auto or manual")
    return value


def validate_chief_idle_seconds(value: Any) -> int | str:
    if value != "off" and (type(value) is not int or value <= 0):
        raise ValueError("policy.chief_idle_seconds must be a positive whole number or off")
    return value


class InstanceError(RuntimeError):
    """No instance could be selected."""


_selected: str | None = None


def select(name: str | None, *, creating: bool = False) -> None:
    """Pin the full name for this command. Only init takes a literal new name."""
    global _selected
    _selected = None
    if name is not None and not os.environ.get("SM_HOME"):
        _selected = name if creating else resolve_instance(name)


def root() -> Path:
    return Path(os.environ.get("SM_ROOT", Path.home() / ".shape-manipulator")).expanduser()


def instances(*, include_unreadable: bool = False) -> list[str]:
    if not root().is_dir():
        return []
    names = []
    for folder in root().iterdir():
        try:
            if (folder / "config.toml").is_file():
                names.append(folder.name)
        except OSError:
            if not include_unreadable:
                raise
            # A client can report an unavailable instance without losing its
            # cached state or hiding other projects during a permissions issue.
            names.append(folder.name)
    return sorted(names)


def _instance_matches(name: str, known: list[str]) -> list[str]:
    if name in known:
        return [name]
    return [candidate for candidate in known if candidate.startswith(name)] if name else []


def resolve_instance(name: str) -> str:
    matches = _instance_matches(name, instances())
    if not matches:
        raise InstanceError(f"unknown instance {name!r}. Run `sm instances` to list instances.")
    if len(matches) > 1:
        raise InstanceError(f"ambiguous instance prefix {name!r}: {', '.join(matches)}")
    return matches[0]


def chief_prefix_length(own: str) -> int:
    """The sandbox cannot discover instances. Give it only the minimum length for its own name."""
    known = instances()
    if own not in known:  # An explicit SM_HOME can be outside the instance root.
        known.append(own)
    for size in range(1, len(own)):
        if _instance_matches(own[:size], known) == [own]:
            return size
    return len(own)


def home() -> Path:
    if os.environ.get("SM_HOME"):
        return Path(os.environ["SM_HOME"]).expanduser()
    if _selected is not None:
        return root() / _selected
    if name := os.environ.get("SM_INSTANCE"):
        return root() / resolve_instance(name)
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
        self.fallback = {**BUILTIN_ROUTES["default"], **self.pins}
        self.values = self.fallback.copy()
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

    @property
    def explicit_values(self) -> dict[str, str]:
        """Legacy inheritance and joins use only the project's own fields."""
        return {k: v for k, v in self.values.items() if k in self.pins or k in self.expiries}

    def label(self, key: str, cfg: Config) -> str:
        from .inspection import public_identifier

        pin = public_identifier(cfg, self.fallback.get(key)) or "(unpinned)"
        if key not in self.expiries:
            return pin
        local = self.expiries[key].astimezone()
        precision = "auto" if local.second or local.microsecond else "minutes"
        when = local.time().isoformat(timespec=precision)
        if local.date() != self.now.astimezone().date():
            when = f"{local.date()} {when}"
        return f"{public_identifier(cfg, self.values[key])} (until {when}, then {pin})"


def set_implementer_pins(doc: tomlkit.TOMLDocument, pins: dict[str, str] | None) -> None:
    """Detach interactive research from the saved route before replacing either pin."""
    if pins is None and not any(k in doc.get("implementer", {}) for k in PACKET_IMPLEMENTER_KEYS):
        return
    table = doc.setdefault("implementer", tomlkit.table())
    if pins is None or any(key in pins and pins[key] != table.get(key) for key in PACKET_IMPLEMENTER_KEYS):
        policy = doc.setdefault("policy", {})
        if "research_thread_model" not in policy and "research_thread_effort" not in policy:
            # Empty model and absent effort keep catalog defaults even on offline edits.
            policy["research_thread_model"] = table.get("model", "")
            if "reasoning_effort" in table:
                policy["research_thread_effort"] = table["reasoning_effort"]
    if pins is None:
        for key in PACKET_IMPLEMENTER_KEYS:
            table.pop(key, None)
    else:
        table.update(pins)


def effective_routes(settings: ImplementerSettings, saved: dict) -> dict[str, dict[str, str]]:
    default = {key: settings.values[key] for key in PACKET_IMPLEMENTER_KEYS}
    return {**BUILTIN_ROUTES, "default": default, **saved}


def configured_routes(data: dict) -> dict[str, dict[str, str]]:
    routes = data.get("routes", {})
    if not isinstance(routes, dict):
        raise ValueError("routes must be a table of named model and reasoning_effort pairs")
    for name, settings in routes.items():
        if not valid_route_name(name):
            raise ValueError(f"invalid route name {name!r}")
        if not isinstance(settings, dict) or set(settings) != set(PACKET_IMPLEMENTER_KEYS):
            raise ValueError(f"routes.{name} requires exactly model and reasoning_effort")
        validate_identifiers(settings)
    legacy = data.get("policy", {}).get("light_implementers", [])
    if not isinstance(legacy, list) or len(legacy) > 1:
        raise ValueError("Choose one policy.light_implementers entry for routes.light and remove the list")
    if legacy and "light" not in routes:
        validate_packet_implementer(legacy[0])
        if not legacy[0]:
            raise ValueError("empty legacy light implementer")
        settings = ImplementerSettings(data.get("implementer", {}))
        inherited = {k: v for k, v in settings.explicit_values.items() if k in PACKET_IMPLEMENTER_KEYS}
        return {**routes, "light": {**inherited, **legacy[0]}}
    return dict(routes)


def migrate_routes(doc: tomlkit.TOMLDocument) -> None:
    policy = doc.get("policy", {})
    if "light_implementers" not in policy:
        return
    routes = configured_routes(doc)
    if light := routes.get("light"):
        if set(light) != set(PACKET_IMPLEMENTER_KEYS):
            # Resolve the missing legacy field from Codex before migrating.
            return
        doc.setdefault("routes", {}).setdefault("light", light)
    del policy["light_implementers"]


def _policy_defaults(policy: dict) -> dict:
    # Research pins saved without an agent belong to Claude. New Codex
    # edits save the agent alongside the first pin.
    defaults = dict(DEFAULT_POLICY)
    if "research_model" in policy or "research_effort" in policy:
        defaults["research_agent"] = "claude"
    return defaults


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    db_path: Path = Path("state.db")  # set from the instance folder by init/load
    tokens: dict[str, str] = field(default_factory=dict)
    # The one codeline this instance manages: name, repo_path, github, base_branch.
    project: dict[str, Any] = field(default_factory=dict)
    policy: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_POLICY))
    agents: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_AGENTS.items()})
    instance_dir: Path | None = None
    implementer: dict[str, Any] = field(default_factory=dict)
    routes: dict[str, dict[str, str]] = field(default_factory=dict)
    service_runbook: str | None = None
    diagnostics: dict[str, Any] | None = None
    browser: dict[str, Any] | None = None
    custom_commands: set[str] = field(default_factory=set)
    saved_policy: dict[str, Any] = field(default_factory=dict, repr=False)

    def policy_defaults(self) -> dict[str, Any]:
        """Built-in values for this instance’s selected role agents."""
        defaults = _policy_defaults(self.policy)
        for role, choices in ROLE_DEFAULTS.items():
            if self.custom(role):
                continue
            defaults.setdefault(f"{role}_agent", "claude")
            pair = choices[self.role_settings(role).agent]
            defaults[f"{role}_model"] = pair.model
            defaults[f"{role}_effort"] = pair.effort
        return defaults

    def policy_source(self, name: str) -> str:
        if name == "shaper_custodial_interval_hours" and self.saved_policy.get("shaper_interval_hours", 3) != 3:
            return "saved"
        return "saved" if name in self.saved_policy else "default"

    @property
    def route_settings(self) -> dict[str, dict[str, str]]:
        return effective_routes(ImplementerSettings(self.implementer), self.routes)

    def route_warnings(self) -> Iterator[str]:
        from .inspection import public_identifier

        instance = self.instance_dir.name if self.instance_dir else self.name
        for name in sorted(self.routes.keys() - BUILTIN_ROUTES.keys()):
            label = public_identifier(self, name)
            yield (f"{instance}: route {label} is no longer offered. Keep it until waiting packets start, "
                   f"then remove it with sm -i {instance} config routes.{label} --clear.")

    def research_thread_pins(self) -> dict[str, str]:
        """Read the independent pair, or the original saved route until the first edit."""
        pins = {field: self.policy[f"research_thread_{field}"] for field in THREAD_KEYS.values()
                if f"research_thread_{field}" in self.policy}
        if pins:
            return pins
        return {field: self.implementer[key] for field, key in (("model", "model"), ("effort", "reasoning_effort"))
                if key in self.implementer}

    def custom(self, role: str) -> bool:
        return role in DEFAULT_AGENTS and (role in self.custom_commands or self.agents[role] != DEFAULT_AGENTS[role])

    def role_settings(self, role: str, agent: str | None = None) -> RoleSettings:
        from .inspection import public_identifier

        if self.custom(role):
            return RoleSettings("custom", "custom", "custom")
        choices = ROLE_DEFAULTS[role]
        key = f"{role}_agent"
        selected = self.policy[key] if key in self.policy else _policy_defaults(self.policy).get(key, "claude")
        if not isinstance(selected, str) or selected not in choices:
            raise ValueError(f"Unsupported policy.{role}_agent. Available agents: {', '.join(choices)}")
        if agent is not None and agent != selected:
            if agent not in choices:
                raise ValueError(f"Unsupported {role} agent. Available agents: {', '.join(choices)}")
            return choices[agent]
        default = choices[selected]
        model = self.policy.get(f"{role}_model", default.model)
        effort = self.policy.get(f"{role}_effort", default.effort)
        if role == "research":
            from .adapters import ADAPTERS

            # Config reads are offline. An empty stored effort encodes a model
            # with no effort setting. An absent key keeps the built-in pair.
            pattern = ADAPTERS[selected].MODEL_ID
            if effort == "":
                effort = None
            elif not effort or public_identifier(self, effort) == "[redacted]":
                raise ValueError("Invalid policy.research_effort")
        elif selected == "claude":
            pattern = r"(?:opus|sonnet|haiku|claude-[a-zA-Z0-9][a-zA-Z0-9._-]*)(?:\[1m\])?"
            if effort not in CLAUDE_EFFORTS:
                raise ValueError(f"Unsupported policy.{role}_effort. Available efforts: {', '.join(CLAUDE_EFFORTS)}")
        else:
            pattern = r"[a-zA-Z0-9][\w./+~-]*"
            if not effort or public_identifier(self, effort) == "[redacted]":
                raise ValueError(f"Invalid policy.{role}_effort")
        if not model or public_identifier(self, model, pattern) == "[redacted]":
            raise ValueError(f"Invalid policy.{role}_model. Supply a public {selected} model identifier.")
        return RoleSettings(selected, model, effort)

    @property
    def name(self) -> str:
        """The project this instance manages; also its MCP server name suffix."""
        return str(self.project.get("name") or "default")

    @property
    def merge_policy(self) -> str:
        return validate_merge_policy(self.project.get("merge_policy", DEFAULT_MERGE_POLICY))

    def may_propose(self, awaiting: int) -> bool:
        limit = self.policy["max_pending_proposals"]
        return limit == "none" or awaiting < limit

    @property
    def handoff_lanes(self) -> int:
        return validate_handoff_lanes(self.policy.get("handoff_lanes", DEFAULT_POLICY["handoff_lanes"]), self.merge_policy)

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
def edit_locked_config(path: Path, *, migrate: bool = True,
                       before_save: Callable[[Path], None] | None = None) -> Iterator[tomlkit.TOMLDocument]:
    """Stage an edit while its directory lock is held. Commit on successful exit."""
    source = path.read_bytes()
    doc = tomlkit.parse(source.decode())
    if migrate:
        migrate_routes(doc)
    yield doc
    if migrate:
        migrate_routes(doc)
    updated = doc.as_string().encode()
    if updated != source:
        with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            try:
                tmp.write(updated)
                tmp.flush()
                os.fsync(tmp.fileno())
                if before_save:
                    before_save(Path(tmp.name))
                if path.read_bytes() != source:
                    raise ValueError(f"{path} changed while updating settings. Retry the command.")
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    elif before_save:
        before_save(path)  # An unchanged save can still request a restart.


@contextmanager
def edit_config(path: Path, *, wait: bool = True, migrate: bool = True) -> Iterator[tomlkit.TOMLDocument]:
    """Serialize config edits and atomically replace the private file, preserving comments."""
    path = path.resolve()
    with lock_config_directory(path.parent, wait=wait), edit_locked_config(path, migrate=migrate) as doc:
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


def validate_sync_interval(days: int) -> None:
    if type(days) is not int or days <= 0:
        raise ValueError("policy.sync_interval_days must be a positive whole number")


def context_folder(project: dict) -> Path | None:
    """Keep the final component stable across atomic publication switches."""
    if "context_path" in project:
        value = project["context_path"]
        if not isinstance(value, str) or not value.isprintable() or ".." in Path(value).parts:
            raise ValueError("project.context_path must be an absolute directory path without '..'")
        try:
            path = Path(value).expanduser()
        except RuntimeError as exc:
            raise ValueError("Could not expand project.context_path") from exc
        if not path.is_absolute() or not path.name:
            raise ValueError("project.context_path must be an absolute directory path")
        return path
    if repo := project.get("repo_path"):
        return Path(str(Path(repo).expanduser().absolute()) + "-context")
    return None


def validate_context_folder(project: dict, home: Path) -> Path:
    path = context_folder(project)
    if path is None:
        raise ValueError("Set project.repo_path or project.context_path to publish project context")
    target = path.parent.resolve() / path.name
    if target.is_relative_to(home.resolve()):
        raise ValueError("project.context_path must be outside the instance directory")
    if repo := project.get("repo_path"):
        if target.is_relative_to(Path(repo).expanduser().resolve()):
            raise ValueError("project.context_path must be outside the repository")
    return path


def set_context_path(doc: tomlkit.TOMLDocument, value: str | None) -> None:
    if value is None:
        doc.get("project", {}).pop("context_path", None)
    else:
        doc.setdefault("project", {})["context_path"] = value


def validate_service_runbook(value: Any) -> str:
    if (not isinstance(value, str) or not value.strip() or "\0" in value
            or Path(value).is_absolute() or not Path(value).parts or ".." in Path(value).parts):
        raise ValueError("service.runbook must be a relative file path inside the repository")
    return value


def set_service_runbook(doc: tomlkit.TOMLDocument, value: str | None) -> None:
    if value is None:
        doc.pop("service", None)
    elif validate_service_runbook(value) != doc.get("service", {}).get("runbook"):
        doc.setdefault("service", {})["runbook"] = value


def load(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        raise FileNotFoundError(f"{path} not found; run `sm init` first")
    return from_document(path, tomllib.loads(path.read_text()))


def from_document(path: Path, data: dict) -> Config:
    """Apply the same defaults and validation to saved and staged TOML."""
    if "front" in data.get("roles", {}):
        raise SystemExit(
            f"{path}: the front role is now called chief. Under [roles], rename `front =` to "
            "`chief =` and keep the same token, then run `sm -i <project> chief` again."
        )
    server = data.get("server", {})
    project = dict(data.get("project", {}))
    project.pop("transition", None)
    if "context_path" in project:
        validate_context_folder(project, path.parent)
    runbook = None
    if "service" in data:
        service = data["service"]
        if not isinstance(service, dict) or set(service) != {"runbook"}:
            raise ValueError("[service] requires exactly one key, runbook")
        runbook = validate_service_runbook(service["runbook"])
    merge_policy = validate_merge_policy(project.get("merge_policy", DEFAULT_MERGE_POLICY))
    policy = dict(data.get("policy", {}))
    validate_chief_permission_mode(policy.get("chief_permission_mode", DEFAULT_POLICY["chief_permission_mode"]))
    for key in ("chief_shell", "chief_live_notices", "auto_answer_questions"):
        if not isinstance(policy.get(key, DEFAULT_POLICY[key]), bool):
            raise ValueError(f"policy.{key} must be true or false")
    validate_chief_idle_seconds(policy.get("chief_idle_seconds", DEFAULT_POLICY["chief_idle_seconds"]))
    for key in ("hold_revisit_days", "hold_safety_net_days", "research_thread_timeout_seconds"):
        value = policy.get(key, DEFAULT_POLICY[key])
        if type(value) is not int or value <= 0:
            raise ValueError(f"policy.{key} must be a positive whole number")
    limit = policy.get("max_hands_on", DEFAULT_POLICY["max_hands_on"])
    if limit != "none" and (type(limit) is not int or limit < 1):
        raise ValueError("policy.max_hands_on must be a positive whole number or none")
    limit = policy.get("worktree_limit", DEFAULT_POLICY["worktree_limit"])
    if limit != "off" and (type(limit) is not int or limit < 0):
        raise ValueError("policy.worktree_limit must be a nonnegative integer or off")
    days = policy.get("worktree_idle_days", DEFAULT_POLICY["worktree_idle_days"])
    if days != "off" and (type(days) is not int or days <= 0):
        raise ValueError("policy.worktree_idle_days must be a positive whole number or off")
    validate_sync_interval(policy.get("sync_interval_days", DEFAULT_POLICY["sync_interval_days"]))
    validate_handoff_lanes(policy.get("handoff_lanes", DEFAULT_POLICY["handoff_lanes"]), merge_policy)
    routes = configured_routes(data)
    policy.pop("light_implementers", None)
    # init used to write the three-hour default into every instance's config.
    old_interval = policy.pop("shaper_interval_hours", 3)
    if old_interval != 3:
        policy.setdefault("shaper_custodial_interval_hours", old_interval)
    cfg = Config(
        instance_dir=path.resolve().parent,
        host=server.get("host", "127.0.0.1"),
        port=int(server.get("port", DEFAULT_PORT)),
        db_path=Path(server.get("db_path", path.parent / "state.db")).expanduser(),
        tokens={k: v for k, v in dict(data.get("roles", {})).items() if k in ROLES},  # old configs list "implementer"
        project=project, service_runbook=runbook,
        browser=validate_browser(data["browser"]) if "browser" in data else None,
        diagnostics=validate_diagnostics(data["diagnostics"]) if "diagnostics" in data else None,
        policy=_policy_defaults(policy) | policy, saved_policy=dict(data.get("policy", {})),
        agents={**{k: list(v) for k, v in DEFAULT_AGENTS.items()}, **data.get("agents", {})},
        custom_commands=set(data.get("agents", {})),
        implementer=dict(data.get("implementer", {})), routes=routes,
    )
    for role in ROLE_DEFAULTS:
        cfg.role_settings(role)
    return cfg


def load_for_server(instance_dir: Path) -> Config | None:
    """Read live settings without replacing the running server's startup configuration."""
    try:
        return load(instance_dir / "config.toml")
    except (OSError, TypeError, ValueError, SystemExit):
        # A missing or partially written file must not break policy checks.
        # load() also raises SystemExit for an obsolete role name.
        return None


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
    defaults = _policy_defaults(cfg.policy)
    commands = {k: v for k, v in cfg.agents.items() if k in cfg.custom_commands or v != DEFAULT_AGENTS.get(k)}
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
        *(f"{k} = {_toml_value(v)}" for k, v in cfg.policy.items()
          if k in cfg.saved_policy or k not in defaults or v != defaults[k]),
        "",
        "# [agents]: override the shaper / reviewer / compactor / completion / implementer command lines here.",
        *(["[agents]", *(f"{k} = {_toml_value(v)}" for k, v in commands.items())] if commands else []),
        "",
    ]
    if cfg.routes:
        lines += [tomlkit.dumps({"routes": cfg.routes}).rstrip(), ""]
    if cfg.implementer:
        lines += [tomlkit.dumps({"implementer": cfg.implementer}).rstrip(), ""]
    if cfg.service_runbook is not None:
        lines += [tomlkit.dumps({"service": {"runbook": cfg.service_runbook}}).rstrip(), ""]
    if cfg.browser is not None:
        lines += [tomlkit.dumps({"browser": cfg.browser}).rstrip(), ""]
    if cfg.diagnostics is not None:
        lines += [tomlkit.dumps({"diagnostics": cfg.diagnostics}).rstrip(), ""]
    if cfg.project:
        lines.append("[project]")
        lines.extend(f"{k} = {_toml_value(v)}" for k, v in cfg.project.items() if k != "transition")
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
