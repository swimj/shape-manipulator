"""Read-only follow-up on packet merges, independent of landing, harvest and dispatch."""

from __future__ import annotations

import json
import sqlite3
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Config
    from .pr_checks import CommitChecks, CommitReader
    from .store import Store

DISCOVERY = timedelta(minutes=5)
LIMIT = timedelta(hours=24)
MAX_PRS = 6
MAX_CALLS = 24
ACTOR = "system:merge-checks"


def label(failure: dict) -> str:
    number = failure["pr_url"].rsplit("/", 1)[-1]
    where = failure["branch"] if failure["side"] == "base" else "PR head"
    return f"{failure['name']} failed on {where} · PR #{number}"


def explanation(failure: dict) -> str:
    if before := failure.get("prior_failure"):
        return f"Already failing on {failure['branch']} at {before[:10]} before this PR."
    if failure["side"] == "base":
        return "An earlier change may have caused this base branch failure."
    return "This failed on the final PR head."


def active(db: sqlite3.Connection) -> list[dict]:
    """One current row per notice, even when several merged commits failed."""
    groups: dict[int, dict] = {}
    for row in db.execute("""
        SELECT f.notice_seq, e.ts, p.id, p.handle, p.title, e.payload
        FROM merge_failures f JOIN events e ON e.seq=f.seq JOIN packets p ON p.id=e.subject
        WHERE f.cleared_seq IS NULL ORDER BY f.seq
    """):
        seq, ts, pid, handle, title, payload = row
        failure = json.loads(payload)
        current = groups.get(seq)
        if current and current["side"] == "base" and failure["side"] == "head":
            current["occurrences"] += 1
            continue
        groups[seq] = {"seq": seq, "ts": ts, "packet_id": pid, "handle": handle, "title": title,
                       **{k: failure[k] for k in ("name", "link", "pr_url", "side", "branch", "sha", "prior_failure")},
                       "detail": explanation(failure), "occurrences": groups.get(seq, {}).get("occurrences", 0) + 1}
    return list(groups.values())


class _BudgetSpent(Exception):
    pass


class _Unavailable(Exception):
    pass


def _lookup(read, *args):
    """Only GitHub transport and response errors are inconclusive. Let local errors surface."""
    try:
        return read(*args)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, OSError):
        raise _Unavailable from None


class _Pass:
    """Share commit reads across a batch, including adjacent landings in a stack."""

    def __init__(self, cfg: Config, store: Store, now: datetime):
        self.cfg = cfg
        self.store = store
        self.now = now
        self.calls = 0
        self.github: CommitReader
        self.commits: dict[str, CommitChecks | None] = {}
        self.tips: dict[str, str] = {}
        self.comparisons: dict[tuple[str, str], bool] = {}

    def charge(self) -> None:
        if self.calls >= MAX_CALLS:
            raise _BudgetSpent
        self.calls += 1

    def read(self, sha: str) -> CommitChecks:
        if not isinstance(sha, str):
            raise _Unavailable
        if sha not in self.commits:
            self.commits[sha] = None  # Retry a denied commit next tick, once per batch.
            self.commits[sha] = _lookup(self.github.commit, sha)
        checks = self.commits[sha]
        if checks is None:
            raise _Unavailable
        return checks

    def tip(self, branch: str) -> str:
        if branch not in self.tips:
            self.tips[branch] = _lookup(self.github.tip, branch)
        return self.tips[branch]

    def later(self, base: str, tip: str) -> bool:
        if (base, tip) not in self.comparisons:
            self.comparisons[base, tip] = _lookup(self.github.later, base, tip)
        return self.comparisons[base, tip]

    def failed(self, watch: sqlite3.Row, targets: dict, side: str, key: str, check: dict) -> None:
        from .agents import notify

        sha = targets[side]
        if self.store.query_one("SELECT 1 FROM merge_failures WHERE sha=? AND check_key=?", (sha, key)):
            return  # Includes dismissed and recovered commits.
        before = targets["before"]
        if targets["target"] != targets["branch"] and not targets.get("parent_checked"):
            raise _Unavailable
        previous = self.read(before)
        prior = key in previous.failed
        if key in previous.passed:
            # An intervening green push separates two failures of the same job,
            # even if neither the tip poll nor harvest saw it at the time.
            self.base_pass(targets["branch"], before, {key})
        failure = {**check, "key": key, "side": side, "sha": sha, "branch": targets["branch"],
                   "pr_url": watch["pr_url"], "prior_failure": before if prior else None}
        with self.store.transaction():
            # Only this worker writes observations. Dismissal can race the reads.
            # PR-only failures on unrelated heads remain independent.
            existing = self.store.query_one("""
                SELECT f.notice_seq, json_extract(root.payload,'$.prior_failure') AS quiet
                FROM merge_failures f JOIN events e ON e.seq=f.seq JOIN events root ON root.seq=f.notice_seq
                WHERE f.cleared_seq IS NULL AND f.check_key=? AND json_extract(e.payload,'$.branch')=?
                  AND instr(lower(f.pr_url),lower(?))=1
                  AND (f.pr_url=? OR f.sha=? OR (? AND json_extract(e.payload,'$.side')='base'))
                ORDER BY f.seq LIMIT 1""",
                (key, targets["branch"], self.github.pr_prefix, watch["pr_url"], before, side == "base"))
            if existing:
                # A child can finish before the first failure is observed on
                # its parent. Give the first new failure the one audible notice.
                if existing["quiet"] and not prior:
                    failure["replaces"] = existing["notice_seq"]
                else:
                    failure["notice_seq"] = existing["notice_seq"]
            self.store.append("merge_check_failed", subject=watch["packet_id"], actor=ACTOR, payload=failure)
        if "notice_seq" not in failure and not prior:
            # The committed Inbox event is durable. Never replay the optional
            # external notification on a retry after an interrupted send.
            notify(self.cfg, f"sm: {self.cfg.name} needs you",
                   f"{watch['handle']} · {watch['title']} · {label(failure)} · {sha[:10]}\n"
                   f"{explanation(failure)}\n{check['link']}\n{watch['pr_url']}")

    def passed(self, row: sqlite3.Row, sha: str) -> None:
        with self.store.transaction():
            if self.store.query_one("SELECT 1 FROM merge_failures WHERE seq=? AND cleared_seq IS NULL", (row["seq"],)):
                self.store.append("merge_check_passed", subject=row["packet_id"], actor=ACTOR,
                                  payload={"failure_seq": row["seq"], "sha": sha})

    def base_pass(self, branch: str, sha: str, passed: set[str], before: str | None = None) -> None:
        rows = self.store.query("""
            SELECT f.*, w.packet_id, json_extract(w.targets,'$.base') AS landing
            FROM merge_failures f JOIN merge_watches w USING(pr_url)
            WHERE f.cleared_seq IS NULL AND json_extract(w.targets,'$.branch')=?
              AND instr(lower(f.pr_url),lower(?))=1""", (branch, self.github.pr_prefix))
        for row in rows:
            base = row["landing"]
            if row["check_key"] not in passed:
                continue
            if row["sha"] == sha or (base and base != sha and (base == before or self.later(base, sha))):
                self.passed(row, sha)

    def recover(self, watch: sqlite3.Row, targets: dict) -> None:
        # Success on a different PR head, an older commit or a diverged branch
        # proves nothing. Only look at non-packet pushes for an open failure.
        failures = self.store.query("""
            SELECT f.*, w.packet_id FROM merge_failures f JOIN merge_watches w USING(pr_url)
            WHERE f.cleared_seq IS NULL AND f.pr_url=?""", (watch["pr_url"],))
        remaining = []
        for row in failures:
            with suppress(_Unavailable):
                if row["check_key"] in self.read(row["sha"]).passed:
                    self.passed(row, row["sha"])
                    if row["sha"] == targets["base"]:
                        # A rerun here is also a later base pass for earlier
                        # landings, even if the branch has moved on.
                        self.base_pass(targets["branch"], row["sha"], {row["check_key"]}, targets["before"])
                    continue
            remaining.append(row)
        if not remaining or not targets.get("base"):
            return
        tip = self.tip(targets["branch"])
        if tip == targets["base"]:
            return
        passed = self.read(tip).passed
        fixed = [row for row in remaining if row["check_key"] in passed]
        if fixed and self.later(targets["base"], tip):
            for row in fixed:
                self.passed(row, tip)

    def observe(self, watch: sqlite3.Row, targets: dict, pending: dict, side: str, age: timedelta) -> None:
        sha = targets[side]
        if side == "base" and targets["target"] != targets["branch"]:
            if not targets.get("parent_checked"):
                raise _Unavailable
            tip = self.tip(targets["branch"])
            if tip != sha and not self.later(sha, tip):
                return  # A merge into another branch does not establish a base failure.
        checks = self.read(sha)
        for key, check in checks.failed.items():
            self.failed(watch, targets, side, key, check)
        if side == "base" and checks.passed:
            # Even a short-lived intermediate base may go green between tip reads.
            self.base_pass(targets["branch"], sha, checks.passed, targets["before"])
        # A transiently missing job isn't evidence that a pending job finished.
        finished = checks.passed | checks.other | checks.failed.keys()
        remaining = checks.pending | (set(pending[side]) - finished)
        if remaining or (not finished and age < DISCOVERY):
            pending[side] = sorted(remaining)
        else:
            del pending[side]

    def poll(self, watch: sqlite3.Row) -> None:
        from .pr_checks import CommitReader

        age = self.now - datetime.fromisoformat(watch["started"])
        targets, pending = json.loads(watch["targets"]), json.loads(watch["pending"])
        if pending and age >= LIMIT:
            pending.clear()
            self.update(watch, targets, pending, expired=True)
            if not watch["recover"]:
                return
        self.github = _lookup(CommitReader, self.cfg, watch["pr_url"], self.charge)
        if pending:
            try:
                with suppress(_Unavailable):
                    targets = _lookup(self.github.targets, targets)
                for side in ("base", "head"):
                    if side in pending and targets.get(side):
                        # A denied or missing base read must not hide a final
                        # head result (or vice versa).
                        with suppress(_Unavailable):
                            self.observe(watch, targets, pending, side, age)
            finally:
                self.update(watch, targets, pending)
        if watch["recover"]:
            self.recover(watch, targets)

    def update(self, watch: sqlite3.Row, targets: dict, pending: dict, *, expired: bool = False) -> None:
        if targets != json.loads(watch["targets"]) or pending != json.loads(watch["pending"]):
            self.store.append("merge_checks_updated", actor=ACTOR, subject=watch["packet_id"],
                              payload={"targets": targets, "pending": pending, "expired": expired})


def run_once(cfg: Config, store: Store, home: Path, *, now: datetime | None = None) -> None:
    from .agents import locked

    with locked(home, "check-merges"):
        batch = _Pass(cfg, store, now or datetime.now(UTC))
        watches = store.query("""
            SELECT w.*, p.handle, p.title, EXISTS(
                SELECT 1 FROM merge_failures f WHERE f.pr_url=w.pr_url AND f.cleared_seq IS NULL
            ) AS recover FROM merge_watches w JOIN packets p ON p.id=w.packet_id
            WHERE w.pending!='{}' OR recover ORDER BY w.id<=?,w.id LIMIT ?
        """, (store.get_cursor("check-merges"), MAX_PRS))
        for i, watch in enumerate(watches):
            try:
                batch.poll(watch)
            except _BudgetSpent:
                if i:
                    break  # Give this PR the full budget first next time.
            except _Unavailable:
                # Missing permission, unavailable evidence and malformed pages
                # have no check outcome. Leave them eligible for the next pass.
                pass
            store.set_cursor("check-merges", watch["id"])
