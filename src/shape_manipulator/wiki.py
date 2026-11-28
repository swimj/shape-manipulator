"""Schedule and run incremental compactions and independent weekly rebuilds."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from . import agents
from .config import Config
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
            store.events(after=cursor, kinds=["tension_opened", "tension_resolved", "packet_go", "packet_cleared", "run_started", "run_blocked",
                                              "pr_opened", "pr_merge_blocked", "run_failed", "packet_queued", "packet_abandoned"], limit=1)):
        return False
    last = store.query_one("SELECT ts FROM events WHERE kind='wiki_compacted' ORDER BY seq DESC LIMIT 1")
    return (not scheduled or not last or datetime.fromisoformat(last[0]) +
            timedelta(hours=cfg.policy["compactor_interval_hours"]) <= datetime.now(UTC))


def work_context(store: Store) -> dict:
    return {
        "open_tensions": [dict(r) for r in store.query("SELECT id,title,body,updated_seq FROM tensions WHERE state='open'")],
        "in_flight": [dict(r) for r in store.query("SELECT id,title,state,updated_seq FROM packets WHERE state IN "
                                                   "('approved','queued','running','blocked','merge_blocked','pr_open')")],
    }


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
        context = work_context(store)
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


def rebuild(cfg: Config, store: Store, home: Path, timeout: int) -> int:
    run = plan(cfg, home, rebuild=True)
    with TemporaryDirectory(prefix="wiki-rebuild-") as tmp:
        run.cwd = Path(tmp)
        revision = export_merged_source(cfg, home, run.cwd)
        with store.transaction():
            through = store.max_seq()
            pages = dict(store.query("SELECT path,content FROM wiki_pages"))
            context = work_context(store)
            decisions = [dict(r) for r in store.query("SELECT seq,kind,subject,payload FROM events WHERE ledger='decision'")]
        run.task = (f"Rebuild from the merged source in your working directory at {revision}.\n" +
                    json.dumps({"page_outline": sorted(pages), "decisions": decisions, **context}, ensure_ascii=False))
        result = agents.execute(cfg, run, timeout=timeout)
    if not result.exit_code:
        try:
            raw = result.text.strip()
            fence = re.search(r"^```(?:json)?[ \t]*\n(.*?)^```[ \t]*$", raw, re.M | re.S)
            if fence:
                raw = fence.group(1)
            candidate = json.loads(raw)
            if not isinstance(candidate, dict) or not candidate.get("index.md") or not all(
                k.endswith(".md") and not Path(k).is_absolute() and ".." not in Path(k).parts and isinstance(v, str)
                for k, v in candidate.items()
            ):
                raise ValueError("expected a wiki page map including index.md")
            changes = wiki_changes(pages, candidate)
            store.append("rebuild_diffed", actor=f"compactor:{run.run_id}", subject=revision,
                         payload={"through_seq": through, "revision": revision, "changes": changes})
            print(f"Wiki rebuild at {revision}: {len(changes)} changed pages")
        except ValueError as exc:
            print(f"Invalid rebuild result: {exc}")
            result.exit_code = 1
    agents.record(store, run, result)
    return result.exit_code
