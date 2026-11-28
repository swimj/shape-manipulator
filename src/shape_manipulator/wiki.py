"""Schedule and run incremental compactions and independent weekly rebuilds."""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from . import agents
from .config import Config
from .core import Caller, Core, publish_wiki_batch
from .harvest import export_merged_source
from .ids import new_id
from .projector import wiki_changes
from .store import Store


def due(store: Store, cfg: Config, *, scheduled: bool) -> bool:
    cursor = store.get_cursor("compactor")
    if store.events(after=cursor, kinds=["compact_requested"], limit=1):
        return True
    deltas = store.query_one("SELECT count(*) FROM pending_deltas")[0]
    if deltas and deltas >= cfg.policy["compactor_pending_threshold"]:
        return True
    if not (deltas or store.query_one("SELECT 1 FROM wiki_gaps LIMIT 1") or
            store.events(after=cursor, kinds=["tension_opened", "tension_resolved"], limit=1)):
        return False
    last = store.query_one("SELECT ts FROM events WHERE kind='wiki_compacted' ORDER BY seq DESC LIMIT 1")
    return (not scheduled or not last or datetime.fromisoformat(last[0]) +
            timedelta(hours=cfg.policy["compactor_interval_hours"]) <= datetime.now(UTC))


def open_tensions(store: Store) -> list[dict]:
    return [dict(r) for r in store.query("SELECT id,title,body,updated_seq FROM tensions WHERE state='open'")]


def plan(cfg: Config, home: Path, *, rebuild: bool = False) -> agents.RunPlan:
    run_id = new_id("run")
    prompt = agents.prompt("wiki-rebuild.md" if rebuild else "compactor.md").replace("{project}", cfg.name)
    mcp_config = home / "runs" / f"{run_id}.mcp.json"
    argv = agents._fill(cfg, "compactor", {"mcp_config": str(mcp_config), "prompt_text": prompt, "mcp_url": cfg.mcp_url})
    if rebuild:
        if Path(argv[0]).name == "claude":
            argv.extend(["--json-schema", json.dumps({"type": "object", "properties": {"index.md": {"type": "string"}},
                                                      "additionalProperties": {"type": "string"}, "required": ["index.md"]})])
        if "--tools" in argv:
            argv[argv.index("--tools") + 1] = ",".join(agents.READ_TOOLS)
        if "--allowedTools" in argv:
            i = argv.index("--allowedTools") + 1
            argv[i:i+1] = agents.READ_TOOLS
    return agents.RunPlan("compactor", run_id, home, argv, "", home / "runs" / f"{run_id}.log",
                          mcp_config, subject="weekly rebuild" if rebuild else "", use_mcp=not rebuild)


def compact(cfg: Config, store: Store, home: Path, *, force: bool, scheduled: bool, dry_run: bool, timeout: int) -> int:
    if not force and not due(store, cfg, scheduled=scheduled):
        print("compactor: nothing due")
        return 0
    run = plan(cfg, home)
    if dry_run:
        print(f"cd {run.cwd}\n{' '.join(run.argv)}")
        return 0
    actor = f"compactor:{run.run_id}"
    with store.transaction():
        start = store.append("compaction_started", actor=actor, subject=run.run_id)
        context = {
            "open_tensions": open_tensions(store),
            "recent_note_pages": [r[0] for r in store.query(
                "SELECT path FROM wiki_pages WHERE content LIKE '%# Recently changed%' ORDER BY path"
            )],
        }
    run.task = f"Compact the wiki through starting sequence {start.seq}.\n" + json.dumps(context, ensure_ascii=False)
    result = agents.execute(cfg, run, timeout=timeout)
    published = store.query_one("SELECT seq,json_extract(payload,'$.summary') AS summary FROM events"
                                " WHERE kind='wiki_compacted' AND actor=?", (actor,))
    if not published and not result.exit_code:
        result.exit_code = 1
    agents.record(store, run, result)
    print(f"compactor {run.run_id}: " + (f"published #{published[0]}" if published else "did not publish") + f"; {run.log_path}")
    if published and published["summary"]:
        print(published["summary"])
    return result.exit_code


def _candidate_pages(text: str) -> dict[str, str]:
    raw = text.strip()
    fence = re.search(r"^```(?:json)?[ \t]*\n(.*?)^```[ \t]*$", raw, re.M | re.S)
    if fence:
        raw = fence.group(1)
    candidate = json.loads(raw)
    if not isinstance(candidate, dict) or not candidate.get("index.md") or not all(
        k.endswith(".md") and not Path(k).is_absolute() and ".." not in Path(k).parts and isinstance(v, str)
        for k, v in candidate.items()
    ):
        raise ValueError("expected a wiki page map including index.md")
    return candidate


def rebuild(cfg: Config, store: Store, home: Path, timeout: int, *, apply: bool = False, yes: bool = False) -> int:
    run = plan(cfg, home, rebuild=True)
    if apply:
        run.subject = "wiki rebuild --apply"
    caller = Caller.for_role("compactor", run.run_id)
    with store.transaction():
        through = store.max_seq()
        pages = dict(store.query("SELECT path,content FROM wiki_pages"))
        context = {
            "page_outline": sorted(pages),
            "decisions": [dict(r) for r in store.query(
                "SELECT seq,kind,subject,payload FROM events WHERE ledger='decision'"
            )],
            "open_tensions": open_tensions(store),
        }
        if apply:
            pending = Core(store).wiki_pending(caller, through)
            context["pending_sources"] = pending
            seqs = sorted(row["seq"] for rows in pending.values() for row in rows)
    with TemporaryDirectory(prefix="wiki-rebuild-") as tmp:
        run.cwd = Path(tmp)
        revision = export_merged_source(cfg, home, run.cwd)
        run.task = (f"Rebuild from the merged source in your working directory at {revision}.\n"
                    + json.dumps(context, ensure_ascii=False))
        result = agents.execute(cfg, run, timeout=timeout)
    if result.exit_code:
        agents.record(store, run, result)
        return result.exit_code
    try:
        candidate = _candidate_pages(result.text)
    except ValueError as exc:
        print(f"Invalid rebuild result: {exc}")
        result.exit_code = 1
        agents.record(store, run, result)
        return result.exit_code

    changes = wiki_changes(pages, candidate)
    audit = store.append("rebuild_diffed", actor=caller.actor, subject=revision,
                         payload={"through_seq": through, "revision": revision, "changes": changes})
    agents.record(store, run, result)
    print(f"Wiki rebuild at {revision}: {len(changes)} changed pages")
    if not apply:
        return 0
    print("".join(changes.values()), end="", flush=True)
    if not yes:
        if not sys.stdin.isatty():
            print("Wiki not applied. Use --apply --yes to confirm without a terminal.", file=sys.stderr)
            return 1
        try:
            answer = input(f"Replace the wiki for {cfg.name} with these {len(candidate)} pages? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Wiki not applied.")
            return 0
    replacements = [{"path": path, "content": content, "source_seqs": [audit.seq]}
                    for path, content in candidate.items()]
    removed = sorted(pages.keys() - candidate.keys())
    publish_wiki_batch(store, caller, through, replacements, removed, seqs,
                       f"Applied the independent wiki rebuild at {revision}.")
    print(f"Wiki applied to {cfg.name}. Wrote {len(candidate)} pages and removed {len(removed)}.")
    return 0
