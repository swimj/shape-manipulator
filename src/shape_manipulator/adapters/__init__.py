"""Headless runs with a bounded response count and an explicit tool grant."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from shutil import which
from typing import TYPE_CHECKING, Protocol

from ..config import ROLE_DEFAULTS, Config, RoleSettings
from ..core import HandleError

if TYPE_CHECKING:
    from ..agents import RunPlan, RunResult


class UnsupportedFlow(HandleError):
    """The adapter cannot meet the role's requirements."""


class ModelError(HandleError):
    """The model or effort is not among the adapter's choices."""


class UnknownModel(ModelError):
    """The selected model is absent from the live catalog."""


class MissingExecutable(HandleError):
    """The selected agent is absent from PATH."""


class Unavailable(HandleError):
    """The adapter supports this request but cannot run it now."""

    def __init__(self, message: str, *, reason: str | ValueError = ""):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Model:
    efforts: tuple[str, ...]
    default: str | None
    is_default: bool = False

    def resolve(self, model: str, effort: str | None, *, use_default: bool = False) -> str | None:
        if use_default:
            effort = self.default
        if not self.efforts:
            if effort is None:
                return None
            raise ModelError(f"{model} has no effort setting. Choose {model} without an effort.")
        if effort not in self.efforts:
            reason = (f"{model} does not support effort {effort!r}" if effort is not None
                      else f"{model} requires an explicit effort")
            raise ModelError(f"{reason}. Valid efforts: {', '.join(self.efforts)}.")
        return effort


def default_model(models: dict[str, Model]) -> str | None:
    return next((name for name, choice in models.items() if choice.is_default), None)


def resolve(models: dict[str, Model], selection: RoleSettings, *, use_default: bool = False) -> RoleSettings:
    name = selection.model
    if name not in models:
        raise UnknownModel(f"Unknown {selection.agent} model {name!r}. Valid models: {', '.join(models) or 'none'}.")
    return RoleSettings(selection.agent, name, models[name].resolve(name, selection.effort, use_default=use_default))


@dataclass(frozen=True)
class Grant:
    """Only the assignment credential can authorize the named handles."""

    handles: tuple[str, ...]
    bearer: str = field(repr=False)
    packet_files: dict
    published: Path | None


@dataclass(frozen=True)
class ToolNames:
    web: str
    base: str
    read: str
    search: str


class Adapter(Protocol):
    FLOWS: set[str]
    CAPABILITIES: set[str]
    MODEL_ID: str

    def models(self, cfg: Config, flow: Flow) -> dict[str, Model]: ...
    def preflight(self, cfg: Config, flow: Flow, settings: RoleSettings) -> None: ...
    def tool_names(self, code: Path | None) -> ToolNames: ...
    def configure(self, cfg: Config, plan: RunPlan, flow: Flow, grant: Grant, guidance: str) -> None: ...
    def execute(self, cfg: Config, plan: RunPlan, *, timeout: int, pass_fds: tuple[int, ...]) -> RunResult: ...


@dataclass(frozen=True)
class Flow:
    role: str
    kind: str
    capabilities: frozenset[str]
    max_responses: int

    def _constraint(self, agent: str) -> str:
        if not isinstance(agent, str) or agent not in ADAPTERS:
            return "unknown agent"
        adapter = ADAPTERS[agent]
        if self.kind not in adapter.FLOWS or agent not in ROLE_DEFAULTS.get(self.role, {}):
            return f"unsupported {self.kind} flow"
        missing = self.capabilities - adapter.CAPABILITIES
        return "missing " + ", ".join(sorted(missing)) if missing else ""

    @property
    def defaults(self) -> dict[str, RoleSettings]:
        return {a: s for a, s in ROLE_DEFAULTS.get(self.role, {}).items() if not self._constraint(a)}

    def adapter(self, agent: str) -> Adapter:
        if reason := self._constraint(agent):
            name = agent if isinstance(agent, str) and agent in ADAPTERS else "requested agent"
            raise UnsupportedFlow(f"{name} cannot run {self.kind} {self.role} ({reason}). "
                                  f"Available agents: {', '.join(self.defaults) or 'none'}.")
        return ADAPTERS[agent]

    def unavailable(self, agent: str, reason: str | ValueError, *,
                    probe: Config | None = None) -> Unavailable:
        others = []
        for name in self.defaults:
            if name == agent or not which(name):
                continue
            if probe is not None:
                try:
                    self.adapter(name).preflight(probe, self, probe.role_settings(self.role, name))
                except HandleError:
                    continue
            others.append(name)
        return Unavailable(f"{agent} is temporarily unavailable for {self.role} ({reason}). "
                           f"Retry when ready. Available agents: {', '.join(others) or 'none'}.", reason=reason)

    @contextmanager
    def _checked(self, agent: str, *, probe: Config | None = None) -> Iterator[Adapter]:
        adapter = self.adapter(agent)
        if not which(agent):
            raise self.unavailable(agent, MissingExecutable("missing from PATH"), probe=probe)
        try:
            yield adapter
        except ModelError:
            raise
        except (OSError, HandleError) as exc:
            reason = exc if isinstance(exc, HandleError) else f"Could not run the worker ({type(exc).__name__})"
            raise self.unavailable(agent, reason, probe=probe) from None

    def models(self, cfg: Config, agent: str) -> dict[str, Model]:
        with self._checked(agent) as adapter:
            return adapter.models(cfg, self)

    def preflight(self, cfg: Config, agent: str) -> None:
        """Check before queueing. Probe alternatives only on refusal, with no grant or model turn."""
        with self._checked(agent, probe=cfg) as adapter:
            adapter.preflight(cfg, self, cfg.role_settings(self.role, agent))

    def execute(self, cfg: Config, plan: RunPlan, *, timeout: int, pass_fds: tuple[int, ...]) -> RunResult:
        assert plan.settings
        agent = plan.settings.agent
        with self._checked(agent) as adapter:
            result = adapter.execute(cfg, plan, timeout=timeout, pass_fds=pass_fds)
            if result.launch_error and not isinstance(result.launch_error, ModelError):
                result.launch_error = self.unavailable(agent, result.launch_error)
            return result


# Modules implement the same small interface. Keep the launchers out of the role.
from . import claude, codex

ADAPTERS: dict[str, Adapter] = {"claude": claude, "codex": codex}
