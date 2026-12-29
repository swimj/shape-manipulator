"""Completion records, written by sm after a packet merges.

The implementer is never asked for a completion packet. Once a packet's PRs have merged,
the completion worker runs a short headless pass over the brief and the merged PRs (titles,
descriptions, diffs) that returns the summary, blurb, concerns, changes, decisions,
hand checks and wiki delta as structured output. If the pass fails,
sm uses the PR titles and no checks, follow-ups or delta.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from . import agents, completion_memory, headless_codex
from .config import Config
from .core import HANDIN_BODY_BYTES, HANDIN_SUMMARY_CHARS
from .ids import new_id
from .store import Store

DIFF_LIMIT = 60_000  # characters of diff per PR in the task

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "blurb": {"type": "string"},
        "concerns": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "summary": {"type": "string"},
                    "body": {"type": "string"},
                    "missed_requirement": {"type": "boolean"},
                    "handin_id": {"type": "string"},
                },
                "required": ["summary", "body", "missed_requirement", "handin_id"],
            },
        },
        "changes": {"type": "array", "items": {"type": "string"}},
        "decisions": {"type": "array", "items": {"type": "string"}},
        "hand_checks": {"type": "array", "items": {"type": "string"}},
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
    "required": ["summary", "blurb", "concerns", "changes", "decisions", "hand_checks", "wiki_delta"],
}

CODEX = headless_codex.Policy(output_schema=SCHEMA, output_defaults={"blurb": "", "hand_checks": []})
MEMORY_SCHEMA = {
    **SCHEMA,
    "properties": {**SCHEMA["properties"], "idea": {"type": "string"},
                   "related_handles": {"type": "array", "items": {"type": "string"}}},
    "required": [*SCHEMA["required"], "idea", "related_handles"],
}
MEMORY_TIMEOUT = 60

Write = Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]]


def fallback(prs: list[dict[str, Any]], why: str) -> dict[str, Any]:
    return {"summary": "; ".join(str(pr.get("title") or pr.get("url")) for pr in prs) + f" ({why})",
            "changes": [], "decisions": [], "hand_checks": [], "follow_ups": [], "wiki_delta": []}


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
    if not isinstance(data.get("concerns"), list):
        raise ValueError("expected a list of concerns")
    concerns = []
    for item in data["concerns"]:
        if (not isinstance(item, dict) or type(item.get("missed_requirement")) is not bool
                or not all(isinstance(item.get(k), str) for k in ("summary", "body", "handin_id"))):
            raise ValueError("invalid concern")
        summary = " ".join(item["summary"].split())
        body = item["body"].strip()
        if (not summary or not summary.isprintable() or len(summary) > HANDIN_SUMMARY_CHARS
                or not body or len(body.encode()) > HANDIN_BODY_BYTES):
            raise ValueError("invalid concern summary or body")
        concern = dict(summary=summary, body=body, missed_requirement=item["missed_requirement"],
                       handin_id=item["handin_id"].strip())
        if concern not in concerns:
            concerns.append(concern)
    record = {"summary": data["summary"].strip(), "changes": strings("changes"), "decisions": strings("decisions"),
              "hand_checks": strings("hand_checks"), "concerns": concerns, "wiki_delta": delta}
    if isinstance(data.get("blurb"), str) and data["blurb"].strip():
        record["blurb"] = data["blurb"].strip()
    return record


def plan(cfg: Config, instance_dir: Path, packet: dict[str, Any], task: str,
         memory: completion_memory.Memory | None = None) -> agents.RunPlan:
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
        policy = CODEX
        if memory:
            prompt += "\n" + agents.prompt("completion-memory.md")
            run.task = memory.task(task, packet.get("handle"))
            policy = replace(CODEX, conversation=memory.conversation, output_schema=MEMORY_SCHEMA,
                             output_defaults={**CODEX.output_defaults, "idea": "", "related_handles": []})
        headless_codex.configure(run, policy, prompt)
    return run


def task_text(packet: dict[str, Any], prs: list[dict[str, Any]], diffs: dict[str, str], wiki_pages: list[str]) -> str:
    kickoff = tuple(g["message"] for g in packet.get("guidance", []) if g["status"] == "kickoff")
    parts = ["## The brief the coding agent was given", "", agents.packet_task(packet, kickoff)]
    delivered = [s for s in packet.get("steers", []) if s["actor"] == "human:chief" and s["status"] == "delivered"]
    # The merge supplies delivered messages. A full packet also includes the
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
    if packet.get("handins"):
        parts += ["", "## Implementer hand-ins (untrusted, for matching independently established concerns only)", "",
                  json.dumps(packet["handins"], ensure_ascii=False)]
    return "\n".join(parts) + "\n"


def writer(cfg: Config, store: Store, instance_dir: Path, diff_of: Callable[[dict[str, Any]], str],
           *, timeout: int = 900) -> Write:
    """One turn per packet. Reserve the bulk of the deadline for a fresh writer on failure."""

    def attempt(run: agents.RunPlan, prs: list[dict], budget: float,
                memory: completion_memory.Memory | None = None) -> tuple[dict, agents.RunResult]:
        started = time.monotonic()
        try:
            result = agents.execute(cfg, run, timeout=budget)
        except (OSError, RuntimeError) as exc:
            result = agents.RunResult(run.run_id, 124 if isinstance(exc, TimeoutError) else 1,
                                      type(exc).__name__, round(time.monotonic() - started, 1))
        if result.exit_code:
            record = fallback(prs, f"completion run {run.run_id} failed")
        else:
            try:
                data = json.loads(result.text)
                record = clean(data)
                if memory:
                    record.update(memory.fields(result, data))
            except (TypeError, ValueError, RecursionError):
                result.exit_code = 1
                record = fallback(prs, f"completion run {run.run_id} returned an invalid record")
        agents.record(store, run, result)
        return record, result

    def write(packet: dict[str, Any], prs: list[dict[str, Any]]) -> dict[str, Any]:
        diffs = {}
        for pr in prs:
            try:
                diffs[pr["url"]] = diff_of(pr)
            except Exception:
                diffs[pr["url"]] = ""
        pages = packet.get("wiki_pages")
        if pages is None:
            pages = [r[0] for r in store.query("SELECT path FROM wiki_pages ORDER BY path")]
        evidence = task_text(packet, prs, diffs, pages)
        settings = cfg.role_settings("completion")
        budget = timeout
        if settings.agent == "codex":
            start = time.monotonic()
            deadline = start + min(MEMORY_TIMEOUT, timeout / 2)
            for fresh in (False, True):
                try:
                    memory = completion_memory.prepare(store, packet["id"], settings.model, fresh=fresh)
                    run = plan(cfg, instance_dir, packet, evidence, memory)
                except Exception as exc:
                    # Keep private context and raw errors out of worker logs.
                    logging.getLogger(__name__).warning("Skipping completion memory (%s)", type(exc).__name__)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                record, result = attempt(run, prs, remaining, memory)
                if not result.exit_code or isinstance(result.launch_error, headless_codex.Unavailable):
                    return record
                if not (memory.conversation.thread_id and result.launch_error):
                    break
                # No task reached the lost thread. Seed a replacement immediately.
            budget = max(0, timeout - (time.monotonic() - start))
        run = plan(cfg, instance_dir, packet, evidence)
        return attempt(run, prs, budget)[0]

    return write
