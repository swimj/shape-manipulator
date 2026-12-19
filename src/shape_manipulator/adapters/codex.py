"""Translate a bounded headless run to the restricted Codex app-server launcher."""

from __future__ import annotations

from functools import partial
from pathlib import Path

from .. import agents, headless_codex
from ..config import Config, RoleSettings
from ..core import HandleError
from ..inspection import public_identifier
from . import Flow, Grant, Model, ToolNames, resolve

FLOWS = {"headless"}
CAPABILITIES = {"web search", "published code", "packet files", "named sm tools"}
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
        choices[name] = Model(visible, default if default in visible else None)
    if not choices:
        raise HandleError("Codex returned no public model choices")
    return choices


def _validate(cfg: Config, entries: list[dict], selection: RoleSettings) -> None:
    resolve(_choices(cfg, entries), selection)


def policy(cfg: Config, flow: Flow) -> headless_codex.Policy:
    return headless_codex.Policy(web_search=True, max_responses=flow.max_responses,
                                 servers=("sm_research", "packet_files"), check_models=partial(_validate, cfg))


def models(cfg: Config, flow: Flow) -> dict[str, Model]:
    try:
        return _choices(cfg, headless_codex.read_catalog(policy(cfg, flow)))
    except (KeyError, TypeError, AttributeError):
        raise HandleError("could not read the Codex model and effort catalog") from None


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
