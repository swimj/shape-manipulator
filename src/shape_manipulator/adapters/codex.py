"""Codex model selection and bounded headless runs."""

from __future__ import annotations

from functools import partial
from pathlib import Path

from .. import agents, headless_codex
from ..config import Config, RoleSettings
from ..core import HandleError
from ..inspection import public_identifier
from . import Flow, Grant, Model, ModelError, ToolNames, default_model, resolve

FLOWS = {"headless"}
CAPABILITIES = {"web search", "offline", "published code", "packet files", "named sm tools"}
MODEL_ID = r"[a-zA-Z0-9][\w./+~-]*"


def _choices(cfg: Config, entries: list[dict]) -> dict[str, Model]:
    choices = {}
    for entry in entries:
        name = entry["model"]
        if not name or public_identifier(cfg, name, MODEL_ID) != name:
            continue
        efforts = tuple(dict.fromkeys(e["reasoningEffort"] for e in entry["supportedReasoningEfforts"]))
        visible = tuple(e for e in efforts if e and public_identifier(cfg, e) == e)
        if efforts and not visible:
            continue
        default = entry.get("defaultReasoningEffort")
        choices[name] = Model(visible, default if default in visible else None, entry.get("isDefault") is True)
    if not choices:
        raise HandleError("Codex returned no public model choices")
    return choices


def _validate(cfg: Config, entries: list[dict], selection: RoleSettings) -> None:
    resolve(_choices(cfg, entries), selection)


def policy(cfg: Config, flow: Flow) -> headless_codex.Policy:
    return headless_codex.Policy(web_search="web search" in flow.capabilities, max_responses=flow.max_responses,
                                 servers=("sm_research", "packet_files"), check_models=partial(_validate, cfg))


def models(cfg: Config, flow: Flow | None = None) -> dict[str, Model]:
    try:
        discovery = policy(cfg, flow) if flow else headless_codex.Policy()
        return _choices(cfg, headless_codex.read_catalog(discovery))
    except (KeyError, TypeError, AttributeError):
        raise HandleError("could not read the Codex model and effort catalog") from None


def thread_settings(cfg: Config, edits: dict[str, str] | None = None) -> RoleSettings:
    """Resolve missing defaults at open. On save, validate the entire proposed pair."""
    pins = cfg.research_thread_pins()
    fields = edits or {}
    model = fields.get("model", pins.get("model"))
    effort = fields.get("effort", pins.get("effort"))
    if (any(not value for value in fields.values())
            or (model and public_identifier(cfg, model, MODEL_ID) != model)
            or (effort and public_identifier(cfg, effort) != effort)):
        raise ModelError("Supply a public Codex model or effort identifier.")
    if not fields and model and "effort" in pins:
        return RoleSettings("codex", model, effort or None)
    choices = models(cfg)
    if not model:
        model = default_model(choices)
        if not model:
            raise ModelError("Codex reports no public default model. Choose a research thread model.")
    changed = "model" in fields and model != pins.get("model")
    use_default = "effort" not in fields and ("effort" not in pins or changed)
    return resolve(choices, RoleSettings("codex", model, effort or None), use_default=use_default)


def preflight(cfg: Config, flow: Flow, settings: RoleSettings) -> None:
    headless_codex.probe(policy(cfg, flow), settings)


def tool_names(code: Path | None) -> ToolNames:
    return ToolNames(
        "Use live web search for public facts and sm_research for sm tools. No shell or direct file access.",
        f"For the published base use `packet_files` read and search under the absolute path {code}."
        if code else "This instance has no code copy.",
        "`packet_files` read", "`packet_files` search",
    )


def configure(cfg: Config, plan: agents.RunPlan, flow: Flow, grant: Grant, guidance: str) -> None:
    files = grant.packet_files
    args = list(files["args"])
    if grant.published:
        args.extend(["--published", str(grant.published)])
    common = {"required": True, "default_tools_approval_mode": "approve"}
    plan.mcp_servers = {
        "sm_research": {**common, "url": cfg.mcp_url, "http_headers": {"Authorization": f"Bearer {grant.bearer}"},
                        "enabled_tools": list(grant.handles)},
        "packet_files": {**common, "command": files["command"], "args": args, "enabled_tools": ["read", "search"]},
    }
    headless_codex.configure(plan, policy(cfg, flow), guidance)


def execute(cfg: Config, plan: agents.RunPlan, *, timeout: int, pass_fds: tuple[int, ...]) -> agents.RunResult:
    return headless_codex.execute(cfg, plan, timeout=timeout, pass_fds=pass_fds)
