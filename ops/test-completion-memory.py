"""Measure a real saved completion thread with synthetic PRs and the current Codex login."""

import argparse
import json
import tempfile
import time
from contextlib import closing
from pathlib import Path

from shape_manipulator import codex_app, completion, completion_memory, config, merge_completion
from shape_manipulator.store import Store


def measure(home: Path, store: Store, gap: int) -> None:
    cfg = config.Config(instance_dir=home, project={"name": "Sample Library"})
    cfg.policy["completion_agent"] = "codex"
    # A small importer fixture alongside each feature gives the cache a shared prefix.
    fixture = "".join(f"+book-{i},Shelf {i % 7},{i % 5},2026-11-{i % 28 + 1:02d}\n" for i in range(120))
    diffs = {}
    write = completion.writer(cfg, store, home, lambda pr: diffs[pr["url"]])
    thread = None
    for number, (label, title, code) in enumerate((
        ("seed", "Show book ratings", "row.add(Stars(book.rating))"),
        ("typical", "Filter by rating", "books = [b for b in books if b.rating >= minimum]"),
        ("after gap", "Sort by title", "books.sort(key=lambda b: b.title)"),
        ("compact", "Show the filtered book count", "footer.set_count(len(books))"),
    ), 1):
        if number == 3:
            print(f"Waiting {gap}s before resuming", flush=True)
            time.sleep(gap)
        if number == 4:
            # Trigger pre-turn compaction without spending 48k tokens on setup.
            completion_memory.COMPACT_LIMIT = 4_000
        packet = {"id": f"pkt_p{number}", "title": title, "body_md": title + " in the library."}
        store.append("packet_proposed", actor="test", subject=packet["id"], payload=packet)
        url = f"https://example.org/pull/{number}"
        pr = {"title": title, "url": url, "body": "Library tests passed.", "state": "MERGED", "number": number}
        diffs[url] = f"+++ library.py\n+{code}\n+++ tests/sample-{number}.csv\n{fixture}"
        with store.transaction():
            payload = merge_completion.capture(cfg, store, packet["id"], [pr])
            merge_completion.record(store, packet["id"], "test", payload)
        merge_completion.run_once(cfg, store, home, write_completion=write)
        record = store.events(kinds=["completion_recorded"])[-1].payload
        runs = store.events(kinds=["run_recorded"])
        run = runs[-1].payload
        counts = {k: run.get(k, 0) for k in ("input_tokens", "cache_read_tokens", "output_tokens", "compactions")}
        print(label, run["model"], run["effort"], counts, flush=True)
        if len(runs) != number or "completion_thread" not in record or run["exit_code"]:
            raise SystemExit("Completion failed or used a fallback. No valid measurement.")
        checkpoint = record["completion_thread"]
        if thread and checkpoint["id"] != thread:
            raise SystemExit("Thread changed during the check.")
        thread = checkpoint["id"]
        if number == 4 and not counts["compactions"]:
            raise SystemExit("No compaction observed.")
        if number == 3 and counts["cache_read_tokens"]:
            print("The gap still had cache hits. Retry with a larger --gap-seconds for a cold sample.")
        print(json.dumps({"blurb": record["completion"].get("blurb"), "idea": record.get("idea")}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gap-seconds", type=int, default=1200)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder, closing(Store(":memory:")) as store:
        home = Path(folder)
        try:
            measure(home, store, args.gap_seconds)
        finally:
            for thread in {e.payload.get("thread_id") for e in store.events(kinds=["run_recorded"])} - {None}:
                codex_app.set_thread_archived(["codex", "app-server", "--listen", "stdio://"], home,
                                              thread, archived=True)
