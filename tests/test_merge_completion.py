"""Merge publication and the independent completion queue."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Event

import pytest

from shape_manipulator import agents, chief_digest, chief_events, cli, config, dispatch, launchd, lessons, merge_completion
from shape_manipulator.core import Caller
from shape_manipulator.harvest import harvest_once
from shape_manipulator.overview import merge_page, snapshot
from shape_manipulator.store import Store
from test_dispatch_harvest import CHIEF, COMPLETION, FakeGh, app_world, approve, git, propose, work_on, world
from test_restack import StackGitHub

COMPACTOR = Caller.for_role("compactor")


def waiting_merge(core, gh, branch):
    pid = approve(core)
    pr = gh.open(branch, title=f"Deliver {branch}", body=f"Evidence for {branch}")
    core.store.append("pr_opened", actor="dispatcher", subject=pid,
                      payload={"pr_url": pr["url"], "branch": branch, "pr_state": "OPEN"})
    pr["state"] = "MERGED"
    return pid, pr


@pytest.mark.parametrize("detected_by", ["dispatch", "harvest"])
def test_hung_writer_leaves_dispatch_and_harvest_free(world, monkeypatch, detected_by):
    cfg, core, home, repo = app_world(world)
    cfg.project["merge_policy"] = "auto"
    (home / "config.toml").write_text(config.render(cfg))
    store, gh = core.store, StackGitHub(repo)
    parent = approve(core)
    child = propose(core, execution="attached", builds_on=parent)
    core.packet_decide(CHIEF, child, "go")
    queued = approve(core)
    wakes = []
    monkeypatch.setattr(launchd, "kick_worker", lambda path, role: wakes.append(role))

    def parent_turn(_, plan):
        work_on(plan.cwd, "feature")
        git("push", "origin", "feature", cwd=plan.cwd)
        pr = gh.open_on("feature", "main")
        pr["baseRefOid"] = gh.head("main")
        if detected_by == "dispatch":
            gh.squash(pr)
        return agents.RunResult(plan.run_id, 0, "Ready.", 1)

    with agents.locked(home, "harvester"):
        dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=parent_turn)
    if detected_by == "harvest":
        assert dispatch.next_packet(store) is None
        gh.squash(gh.prs[0])
        harvest_once(cfg, store, home, cmd=gh)
    else:
        assert "harvester" in wakes
        lists = [call for call in gh.calls if call[:3] == ["gh", "pr", "list"]]
        assert len(lists) == 1 and "mergeCommit" in lists[0][-1]
        assert not any(call[:3] == ["gh", "pr", "diff"] for call in gh.calls)
    assert "dispatcher" in wakes and merge_completion.WORKER in wakes
    merge, = store.events(kinds=["packet_merged"])
    assert merge.subject == parent and merge.payload["check_targets"][0]["base"] == gh.head("main")
    assert core._packet(parent)["state"] == "merged"
    if detected_by == "dispatch":
        notices = chief_events.notice_page(cfg, 0, 50)["notices"]
        assert [n["kind"] for n in notices if n["kind"] in ("pr_opened", "packet_merged")] == ["packet_merged"]
    assert not core.wiki_pending(COMPACTOR)["deltas"]
    writing, release = Event(), Event()
    started = {child: Event(), queued: Event()}

    def hang(packet, prs):
        writing.set()
        assert release.wait(20)
        return COMPLETION

    def start(_, plan):
        assert plan.base_commit == gh.head("main")
        started[plan.subject].set()
        return agents.RunResult(plan.run_id, 0, "Question", 1)

    with ThreadPoolExecutor() as workers, closing(Store(cfg.db_path)) as db:
        writer = workers.submit(merge_completion.run_once, cfg, db, home, write_completion=hang)
        try:
            assert writing.wait(5)
            assert cli.main(["complete-merges"]) == 0  # busy, no duplicate turn
            run = workers.submit(dispatch.dispatch_once, cfg, store, home, cmd=gh, run_agent=start, drain=True)
            assert all(signal.wait(5) for signal in started.values())
            run.result(timeout=5)
            harvest_once(cfg, store, home, cmd=gh)
            assert not store.events(kinds=["completion_recorded"])
            for event in store.events(after=merge.seq, kinds=["run_started"]):
                assert (datetime.fromisoformat(event.ts) - datetime.fromisoformat(merge.ts)).total_seconds() < 5
        finally:
            release.set()
            writer.result(timeout=5)
    assert len(store.events(kinds=["completion_recorded"])) == 1
    assert store.verify() == []


@pytest.mark.parametrize("last_state", ["MERGED", "OPEN"])
def test_turn_end_requires_the_whole_pr_set_to_close(world, last_state):
    cfg, core, home, _ = app_world(world)
    cfg.project["merge_policy"] = "auto"
    pid = approve(core)
    store, gh = core.store, FakeGh()

    def run(_, plan):
        for i, state in enumerate(["MERGED", "CLOSED", last_state]):
            branch = f"feature/part-{i}"
            work_on(plan.cwd, branch, f"file-{i}")
            gh.open(branch)["state"] = state
        return agents.RunResult(plan.run_id, 0, "Done", 1)

    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=run)
    first, closed, last = gh.prs
    if last_state == "OPEN":
        assert core._packet(pid)["state"] == "merge_blocked"
        assert not store.events(kinds=["packet_merged"])
        last["state"] = "MERGED"
        harvest_once(cfg, store, home, cmd=gh)
    merge, = store.events(kinds=["packet_merged"])
    assert [target["pr_url"] for target in merge.payload["check_targets"]] == [first["url"], last["url"]]
    assert snapshot(cfg)["packets"][0]["merged_prs"] == [first["url"], last["url"]]
    merge_completion.run_once(cfg, store, home, write_completion=lambda *_: COMPLETION)
    done, = store.events(kinds=["completion_recorded"])
    assert done.payload["completion"]["prs"] == [first["url"], last["url"]]
    assert done.payload["completion"]["closed_unmerged"] == [closed["url"]]
    assert store.verify() == []


def test_writer_exception_uses_frozen_titles_and_the_next_merge_still_runs(world):
    cfg, core, home, _ = world
    store, gh = core.store, FakeGh()
    first, pr = waiting_merge(core, gh, "first")
    second, _ = waiting_merge(core, gh, "second")
    harvest_once(cfg, store, home, cmd=gh)
    pr["title"] = "Edited later"

    def write(packet, prs):
        if packet["id"] == first:
            raise subprocess.TimeoutExpired("completion", 10)
        return COMPLETION

    merge_completion.run_once(cfg, store, home, write_completion=write)
    failed, ready = store.events(kinds=["completion_recorded"])
    assert failed.subject == first and core._packet(first)["state"] == "merged"
    assert failed.payload["completion"]["summary"] == "Deliver first (completion run failed)"
    assert "concerns" not in failed.payload["completion"] and not failed.payload["wiki_delta"]
    assert ready.subject == second and ready.payload["completion"]["summary"] == COMPLETION["summary"]
    assert len(store.events(kinds=["packet_merged"])) == 2 and store.verify() == []


def test_crash_replay_and_observers_across_a_pending_merge(world, monkeypatch):
    cfg, core, home, _ = world
    store, gh = core.store, FakeGh()
    pid, pr = waiting_merge(core, gh, "feature")
    before = store.max_seq()
    harvest_once(cfg, store, home, cmd=gh)
    merge, = store.events(kinds=["packet_merged"])
    # Kill an actual CLI process inside the writer, before any publication.
    program = """
from shape_manipulator import cli, dispatch, agents
import time
dispatch.run_cmd = lambda *args, **kw: '+original'
def wait(*args, **kwargs):
    print("writing", flush=True)
    time.sleep(30)
agents.execute = wait
cli.main(["complete-merges"])
"""
    with subprocess.Popen([sys.executable, "-c", program], stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert proc.stdout.readline().strip() == "writing"
        finally:
            proc.kill()
    assert proc.returncode < 0
    store.rebuild_index()
    assert store.verify() == []
    assert core._packet(pid)["state"] == "merged"
    assert not core.wiki_pending(COMPACTOR)["deltas"] and not core.followup_list(CHIEF)
    current = core.packet_get(CHIEF, pid, view="current")
    assert current["completion_pending"] and "completion" not in current
    page, = snapshot(cfg)["packets"]
    assert page["state"] == "merged" and page["completion_pending"] and "completion" not in page
    assert page["merged_prs"] == [pr["url"]]
    feed = merge_page(cfg, before, None, 1)
    entry, = feed["entries"]
    assert entry["completion_pending"] and entry["summary"] == "Summary pending"
    assert "Summary pending" in cli.board(cfg, store, home)
    pending, = core.status(CHIEF)["completions_since_last_look"]
    assert pending["completion_pending"] and pending["pr_url"] == pr["url"] and "summary" not in pending
    digest = chief_digest.digest(store.conn, before, store.max_seq(), "test")
    assert "summary pending" in digest and pr["body"] not in digest
    assert len(chief_events.notice_page(cfg, before, 10)["notices"]) == 1
    assert lessons.review_history(store, before, merge.seq)["events"][0]["payload"]["completion_pending"]
    assert not store.events(kinds=["handin_received"])
    pr["body"] = "Edited later"
    summary = "Delivered one export. " * 10
    concern = dict(summary="Missing filter", body="Only exports the full list.", missed_requirement=True, handin_id="")
    result = {**COMPLETION, "summary": summary.strip(), "concerns": [concern]}

    def execute(cfg, run, timeout):
        assert "Evidence for feature" in run.task and "Edited later" not in run.task
        assert "+original" in run.task
        return agents.RunResult(run.run_id, 0, json.dumps(result), 1)

    def diff(argv, **kwargs):
        assert argv == ["gh", "pr", "diff", pr["url"]]
        return "+original"

    monkeypatch.setattr(dispatch, "run_cmd", diff)
    monkeypatch.setattr(agents, "execute", execute)
    assert cli.main(["complete-merges"]) == 0
    store.rebuild_index()
    assert cli.main(["complete-merges"]) == 0
    completed, = store.events(kinds=["completion_recorded"])
    receipt, = store.events(kinds=["handin_received"])
    assert completed.payload["merge_seq"] == merge.seq
    assert completed.payload["completion"]["concerns"][0]["handin_id"] == receipt.subject
    assert len(store.events(kinds=["packet_merged"])) == 1
    delta, = core.wiki_pending(COMPACTOR)["deltas"]
    assert delta["seq"] == completed.seq and delta["wiki_delta"] == COMPLETION["wiki_delta"]
    assert core.followup_list(CHIEF)[0]["merged_at"] == merge.ts
    assert lessons.review_history(store, before, merge.seq)["events"][0]["payload"]["completion_pending"]
    assert lessons.review_history(store, before, completed.seq)["events"][0]["payload"]["summary"] == summary.strip()
    ready, = core.status(CHIEF)["completions_since_last_look"]
    assert core.status(CHIEF, notice_seq=ready["notice_seq"])["summary"] == summary.strip()
    assert not core.status(CHIEF)["completions_since_last_look"]
    assert len(core.status(CHIEF, since_seq=before)["completions_since_last_look"]) == 1
    combined = chief_digest.digest(store.conn, before, store.max_seq(), "test")
    assert combined.count("Merged") == 1 and "summary pending" not in combined
    later = chief_digest.digest(store.conn, feed["through_seq"], store.max_seq(), "test")
    assert "Merge summary" in later and "Merged " not in later
    assert not chief_events.notice_page(cfg, feed["through_seq"], 10)["notices"]
    assert cli.board(cfg, store, home).count(summary.strip()) == 1
    delta_feed = merge_page(cfg, feed["through_seq"], None, 1)
    assert not delta_feed["entries"]
    replacement, = delta_feed["completion_updates"]
    assert replacement == merge_page(cfg, 0, None, 1)["entries"][0]
    assert replacement["seq"] == merge.seq and replacement["summary"] == summary.strip()
    assert replacement["concerns"][0]["state"] == "pending"
    assert core.packet_get(CHIEF, pid, view="current")["completion"]["summary"] == summary.strip()
    assert snapshot(cfg)["packets"][0]["completion"]["wiki_pending"]
    store.append("deltas_ingested", actor="compactor", subject="", payload={"seqs": [completed.seq]})
    store.rebuild_index()
    assert not core.wiki_pending(COMPACTOR)["deltas"]
    assert not snapshot(cfg)["packets"][0]["completion"]["wiki_pending"]
    assert cli.main(["verify"]) == 0
