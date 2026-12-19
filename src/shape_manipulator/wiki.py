"""Schedule and run incremental compactions and independent weekly rebuilds."""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from . import agents, headless_codex
from .config import Config
from .core import (
    DIRECTION_INDEX_LINE, DIRECTION_PAGE, Caller, Core, HandleError, index_with_direction, publish_wiki_batch,
    validate_wiki_path,
)
from .harvest import export_merged_source
from .ids import new_id
from .projector import wiki_changes
from .store import Store

CODEX = headless_codex.Policy(tools=("wiki_pending", "wiki_read", "wiki_publish"), max_responses=96)


# Each directory component contains a non-dot character or consists of one or
# three-plus dots. Spell this out because Claude's schema regexes lack lookahead.
PAGE_PATH_PATTERN = r"^((\.*[^./:\\\r\n][^/:\\\r\n]*|\.|\.{3,})/)*[^/:\\\r\n]*\.md$"
REBUILD_SCHEMA = {
    "type": "object",
    "properties": {
        "pages": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "pattern": PAGE_PATH_PATTERN},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["pages"],
    "additionalProperties": False,
}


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
    settings = cfg.role_settings("compactor", "claude" if rebuild else None)
    if settings.agent == "codex":
        run = agents.RunPlan("compactor", run_id, home, [], "", home / "runs" / f"{run_id}.log",
                             mcp_config, settings=settings)
        headless_codex.configure(run, CODEX, prompt + "\nwiki_publish stages the batch. Finish after its receipt. "
                                 "sm commits it only after a successful turn.")
        return run
    argv = agents._fill(cfg, "compactor", {"mcp_config": str(mcp_config), "prompt_text": prompt, "mcp_url": cfg.mcp_url})
    if rebuild:
        if Path(argv[0]).name == "claude":
            argv.extend(["--json-schema", json.dumps(REBUILD_SCHEMA)])
        if "--tools" in argv:
            argv[argv.index("--tools") + 1] = ",".join(agents.READ_TOOLS)
        if "--allowedTools" in argv:
            i = argv.index("--allowedTools") + 1
            argv[i:i+1] = agents.READ_TOOLS
    return agents.RunPlan("compactor", run_id, home, argv, "", home / "runs" / f"{run_id}.log",
                          mcp_config, subject="weekly rebuild" if rebuild else "", use_mcp=not rebuild,
                          settings=settings)


def _compact_codex(cfg: Config, store: Store, run: agents.RunPlan, through: int, timeout: int,
                   pass_fds: tuple[int, ...]) -> agents.RunResult:
    # Bind the tools to the worker's caller. Codex never needs the long-lived role
    # token. Hold the proposed write in memory, without holding a DB transaction.
    core = Core(store, instance_dir=run.cwd, policy=cfg.policy, project=cfg.project)
    caller = Caller.for_role(run.role, run.run_id)
    batch = None

    def call_tool(name: str, args: dict) -> dict:
        nonlocal batch
        if name == "wiki_pending":
            if args["through_seq"] not in (None, through):
                raise HandleError("Use the starting sequence")
            return core.wiki_pending(caller, through)
        if name == "wiki_read":
            return core.wiki_read(caller, path=args.get("path"))
        if name != "wiki_publish" or args["through_seq"] != through or (batch and args != batch):
            raise HandleError("Submit one batch for this run")
        batch = args
        return {"staged": True}

    result = agents.execute(cfg, run, timeout=timeout, pass_fds=pass_fds, call_tool=call_tool)
    if not result.exit_code:
        try:
            if batch is None:
                raise HandleError("Codex finished without calling wiki_publish")
            # Apply the ordinary role, snapshot and source checks at commit.
            agents.call_and_wake(core, cfg, caller, "wiki_publish", batch)
        except HandleError as exc:
            result.exit_code = 1
            result.text = str(exc)
            with run.log_path.open("a") as log:
                log.write(f"# Publication failed: {exc}\n")
    return result


def compact(cfg: Config, store: Store, home: Path, *, force: bool, scheduled: bool, dry_run: bool,
            timeout: int, pass_fds: tuple[int, ...] = ()) -> int:
    if not force and not due(store, cfg, scheduled=scheduled):
        print("compactor: nothing due")
        return 0
    run = plan(cfg, home)
    if dry_run:
        if run.codex_policy:
            print(f"codex app-server in an empty directory ({run.settings.model}, {run.settings.effort})")
        else:
            print("compactor: custom command" if cfg.custom("compactor") else f"cd {run.cwd}\n{' '.join(run.argv)}")
        return 0
    actor = f"compactor:{run.run_id}"
    with store.transaction():
        start = store.append("compaction_started", actor=actor, subject=run.run_id)
        context = {
            "open_tensions": open_tensions(store),
            "recent_note_pages": [r[0] for r in store.query(
                "SELECT path FROM wiki_pages WHERE path != ? AND content LIKE '%# Recently changed%' ORDER BY path",
                (DIRECTION_PAGE,),
            )],
        }
    run.task = f"Compact the wiki through starting sequence {start.seq}.\n" + json.dumps(context, ensure_ascii=False)
    if run.codex_policy:
        result = _compact_codex(cfg, store, run, start.seq, timeout, pass_fds)
        if result.exit_code:
            print(result.text, file=sys.stderr)
    else:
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


def _validate_page_map(pages: object) -> dict[str, str]:
    if not isinstance(pages, dict) or not pages.get("index.md"):
        raise ValueError("expected a wiki page map including index.md")
    for path, content in pages.items():
        validate_wiki_path(path)
        if not isinstance(content, str):
            raise ValueError(f"expected Markdown text for {path}")
        if content.lstrip().startswith("{"):
            try:
                nested = json.loads(content)
            except json.JSONDecodeError:
                continue
            if isinstance(nested, dict) and nested and all(
                key.endswith(".md") and isinstance(value, str) for key, value in nested.items()
            ):
                raise ValueError(f"{path} contains a nested page map")
    return pages


def _candidate_pages(text: str) -> dict[str, str]:
    raw = text.strip()
    fence = re.search(r"^```(?:json)?[ \t]*\n(.*?)^```[ \t]*$", raw, re.M | re.S)
    if fence:
        raw = fence.group(1)
    candidate = json.loads(raw)
    if isinstance(candidate, dict) and "pages" in candidate:
        if candidate.keys() != {"pages"} or not isinstance(candidate["pages"], list):
            raise ValueError("expected an object with a pages array")
        pages = {}
        for page in candidate["pages"]:
            if not isinstance(page, dict) or page.keys() != {"path", "content"}:
                raise ValueError("each page must have a path and content")
            path = page["path"]
            if not isinstance(path, str) or not re.fullmatch(PAGE_PATH_PATTERN, path):
                raise ValueError(f"expected a relative .md path, got {path!r}")
            if path in pages:
                raise ValueError(f"duplicate page path: {path}")
            pages[path] = page["content"]
        return _validate_page_map(pages)
    return _validate_page_map(candidate)


def _confirm(prompt: str, flags: str) -> bool:
    if not sys.stdin.isatty():
        raise ValueError(f"Use {flags} to confirm without a terminal.")
    try:
        answer = input(f"{prompt} [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() in ("y", "yes"):
        return True
    print("Wiki not applied.")
    return False


def _sourced_pages(pages: dict[str, str], source_seq: int) -> list[dict]:
    return [{"path": path, "content": content, "source_seqs": [source_seq]} for path, content in pages.items()]


def _keep_stored_direction(candidate: dict[str, str], stored: dict[str, str]) -> None:
    candidate.pop(DIRECTION_PAGE, None)
    if DIRECTION_PAGE in stored:
        candidate["index.md"] = index_with_direction(candidate["index.md"])


def rebuild(cfg: Config, store: Store, home: Path, timeout: int, *, apply: bool = False, yes: bool = False,
            allow_removals: bool = False) -> int:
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

    _keep_stored_direction(candidate, pages)
    existing_count = len(pages)
    pages.pop(DIRECTION_PAGE, None)
    changes = wiki_changes(pages, candidate)
    audit = store.append("rebuild_diffed", actor=caller.actor, subject=revision,
                         payload={"through_seq": through, "revision": revision, "changes": changes})
    agents.record(store, run, result)
    print(f"Wiki rebuild at {revision}: {len(changes)} changed pages")
    if not apply:
        return 0
    print("".join(changes.values()), end="", flush=True)
    removed = sorted(pages.keys() - candidate.keys())
    if len(removed) * 2 > existing_count:
        print(f"Warning: this rebuild would remove {len(removed)} of {existing_count} existing wiki pages:")
        for path in removed:
            print(f"  {path}")
        if yes and not allow_removals:
            print("Wiki not applied. Removing more than half the pages with --yes requires --allow-removals.",
                  file=sys.stderr)
            return 1
    if not yes and not _confirm(f"Apply the wiki rebuild for {cfg.name} ({len(candidate)} pages to write, "
                                f"{len(removed)} to remove)?", "--apply --yes"):
        return 0
    publish_wiki_batch(store, caller, through, _sourced_pages(candidate, audit.seq), removed, seqs,
                       f"Applied the independent wiki rebuild at {revision}.")
    print(f"Wiki applied to {cfg.name}. Wrote {len(candidate)} pages and removed {len(removed)}.")
    return 0


def unwrap(cfg: Config, store: Store, *, yes: bool = False) -> int:
    caller = Caller.for_role("compactor", new_id("run"))
    with store.transaction():
        through = store.max_seq()
        index = Core(store).wiki_read(caller)
        pages = dict(store.query("SELECT path,content FROM wiki_pages"))
        content = index["content"] or ""
        if DIRECTION_PAGE in pages:
            # The chief may have linked direction while the index was still wrapped.
            content = content.removesuffix(DIRECTION_INDEX_LINE)
        try:
            unpacked = _validate_page_map(json.loads(content))
        except ValueError:
            print("Nothing to unwrap. index.md must contain a JSON page map including index.md.")
            return 0
    _keep_stored_direction(unpacked, pages)
    changes = wiki_changes(pages, pages | unpacked)
    print("".join(changes.values()), end="", flush=True)
    if not yes and not _confirm(f"Publish the wiki pages unpacked from index.md for {cfg.name}?", "--yes"):
        return 0
    publish_wiki_batch(store, caller, through, _sourced_pages(unpacked, index["updated_seq"]), [], [],
                       "Unpacked the wiki pages from index.md.", advance_cursor=False)
    print(f"Repaired the wiki for {cfg.name}. Pages unpacked: {len(unpacked)}.")
    return 0
