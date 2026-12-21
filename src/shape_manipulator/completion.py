"""Completion records, written by sm when a packet's PRs merge.

The implementer is never asked for a completion packet. Once a packet's PRs have merged,
the harvester runs a short headless pass over the brief and the merged PRs (titles,
descriptions, diffs) that returns the summary, blurb, attention reason, changes, decisions, follow-ups and wiki
delta as structured output. If that pass fails, the merge is still recorded, with the PR
titles as its summary and no follow-ups or delta.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from . import agents, headless_codex
from .config import Config
from .ids import new_id
from .store import Store

DIFF_LIMIT = 60_000  # characters of diff per PR in the task

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "blurb": {"type": "string"},
        "attention_reason": {"type": "string"},
        "changes": {"type": "array", "items": {"type": "string"}},
        "decisions": {"type": "array", "items": {"type": "string"}},
        "follow_ups": {"type": "array", "items": {"type": "string"}},
        "wiki_delta": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"page": {"type": "string"}, "change": {"type": "string"}},
                "required": ["page", "change"],
            },
        },
    },
    "required": ["summary", "blurb", "attention_reason", "changes", "decisions", "follow_ups", "wiki_delta"],
}

CODEX = headless_codex.Policy(output_schema=SCHEMA, output_defaults={"blurb": ""})

Write = Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]]


def fallback(prs: list[dict[str, Any]], why: str) -> dict[str, Any]:
    return {"summary": "; ".join(str(pr.get("title") or pr.get("url")) for pr in prs) + f" ({why})",
            "changes": [], "decisions": [], "follow_ups": [], "wiki_delta": []}


def clean(data: Any) -> dict[str, Any]:
    """Keep only well-formed fields; raise ValueError when the shape is wrong."""
    if not isinstance(data, dict) or not isinstance(data.get("summary"), str):
        raise ValueError("expected an object with a summary")

    def strings(key: str) -> list[str]:
        v = data.get(key) or []
        if not isinstance(v, list):
            raise ValueError(f"{key} must be a list")
        return [s.strip() for s in v if isinstance(s, str) and s.strip()]

    delta = [{"page": str(d["page"]).strip(), "change": str(d["change"]).strip()}
             for d in data.get("wiki_delta") or [] if isinstance(d, dict) and d.get("page") and d.get("change")]
    record = {"summary": data["summary"].strip(), "changes": strings("changes"), "decisions": strings("decisions"),
              "follow_ups": strings("follow_ups"), "wiki_delta": delta}
    if isinstance(data.get("blurb"), str) and data["blurb"].strip():
        record["blurb"] = data["blurb"].strip()
    if "attention_reason" in data:
        if not isinstance(data["attention_reason"], str):
            raise ValueError("attention_reason must be a string")
        record["attention_reason"] = " ".join(data["attention_reason"].split())
    return record


def plan(cfg: Config, instance_dir: Path, packet: dict[str, Any], task: str) -> agents.RunPlan:
    run_id = new_id("run")
    prompt = agents.prompt("completion.md").replace("{project}", cfg.name)
    mcp_path = instance_dir / "runs" / f"{run_id}.mcp.json"  # written empty: no servers
    settings = cfg.role_settings("completion")
    argv = [] if settings.agent == "codex" else agents._fill(
        cfg, "completion", {"mcp_config": str(mcp_path), "prompt_text": prompt})
    if argv and Path(argv[0]).name == "claude":
        argv += ["--json-schema", json.dumps(SCHEMA)]
    run = agents.RunPlan("completion", run_id, instance_dir, argv, task, instance_dir / "runs" / f"{run_id}.log",
                         mcp_path, subject=packet["id"], use_mcp=False, settings=settings)
    if settings.agent == "codex":
        headless_codex.configure(run, CODEX, prompt)
    return run


def task_text(packet: dict[str, Any], prs: list[dict[str, Any]], diffs: dict[str, str], wiki_pages: list[str]) -> str:
    kickoff = tuple(g["message"] for g in packet.get("guidance", []) if g["status"] == "kickoff")
    parts = ["## The brief the coding agent was given", "", agents.packet_task(packet, kickoff)]
    delivered = [s for s in packet.get("steers", []) if s["actor"] == "human:chief" and s["status"] == "delivered"]
    # Harvest supplies delivered messages. A full packet also includes the
    # implementer's replies, undelivered requests and no-change answers.
    feedback = [
        {"seq": entry.get("request_seq", entry.get("seq", 0)), "message": entry["message"], "pr_feedback": True}
        for entry in packet.get("pr_feedback", [])
        if entry.get("delivered_seq", True) and entry.get("outcome") != "answered"
    ]
    guidance = [*packet.get("amendments", []), *delivered, *feedback]
    for entry in sorted(guidance, key=lambda g: g.get("seq", 0)):
        if "reply" in entry:
            parts += ["## Brief amendment", "", "### Justin's recorded answer", "", entry["answer"],
                      "", "### Full reply", "", entry["reply"], ""]
        elif entry.get("pr_feedback"):
            parts += ["## Justin's feedback delivered on the open PR", "", entry["message"], ""]
        else:
            parts += ["## Justin's guidance delivered during the hand-off", "", entry["message"], ""]
    parts.append("## Merged pull requests")
    for pr in prs:
        diff = diffs.get(pr["url"], "")
        if len(diff) > DIFF_LIMIT:
            diff = diff[:DIFF_LIMIT] + f"\n… (diff truncated; {len(diff) - DIFF_LIMIT} more characters)"
        parts += ["", f"### {pr.get('title')} ({pr['url']})", "", (pr.get("body") or "(no description)").strip(),
                  "", "```diff", diff or "(diff unavailable)", "```"]
    parts += ["", "## Existing wiki pages", "", *(f"- {p}" for p in wiki_pages)]
    return "\n".join(parts) + "\n"


def writer(cfg: Config, store: Store, instance_dir: Path, diff_of: Callable[[dict[str, Any]], str],
           *, timeout: int = 900) -> Write:
    """The default completion writer: one recorded headless run per merged packet."""

    def write(packet: dict[str, Any], prs: list[dict[str, Any]]) -> dict[str, Any]:
        diffs = {}
        for pr in prs:
            try:
                diffs[pr["url"]] = diff_of(pr)
            except Exception:
                diffs[pr["url"]] = ""
        pages = [r[0] for r in store.query("SELECT path FROM wiki_pages ORDER BY path")]
        run = plan(cfg, instance_dir, packet, task_text(packet, prs, diffs, pages))
        result = agents.execute(cfg, run, timeout=timeout)
        if result.exit_code:
            record = fallback(prs, f"completion run {run.run_id} failed")
        else:
            try:
                record = clean(json.loads(result.text))
            except (TypeError, ValueError, RecursionError):
                result.exit_code = 1
                record = fallback(prs, f"completion run {run.run_id} returned an invalid record")
        agents.record(store, run, result)
        return record

    return write
