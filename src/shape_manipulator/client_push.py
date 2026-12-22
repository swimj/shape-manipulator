"""Observe the Inbox and the hosted Chief independently of any open phone or stream."""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from dataclasses import dataclass

from . import chief_attach, chief_events, config, web_push
from .client_store import ClientStore, WriteRefused
from .store import dumps, open_reader

POLL = 2
GROUP = {"work": 12, "chat": 2}
LIFETIME = {"work": 120, "chat": 60}
BACKOFF = (5, 20)


@dataclass(frozen=True)
class Target:
    title: str
    screen: str = "inbox"
    item: str | None = None


def _work(name: str, position: dict, after: int) -> tuple[int, dict[str, Target], set[str]]:
    """Only the live Inbox decides membership. No titles, reasons or previews leave this read."""
    cfg = config.load(config.root() / name / "config.toml")
    info = cfg.db_path.stat()
    if position["database"] != [info.st_dev, info.st_ino]:
        raise ValueError  # Wait for the observer to assign the new history.
    with closing(open_reader(cfg.db_path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=100")
        db.execute("BEGIN")
        through = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
        if through < max(after, position["through_seq"]):
            raise ValueError
        inbox = chief_events.current_inbox(db, name, through)
        returned = chief_events.returned_decisions(db, after, through) if after else set()

    current, renewed = {}, set()
    for row in inbox["needs_you"]:
        kind, packet, key = row["kind"], row["packet_id"], str(row["seq"])
        if kind == "sync_due":
            continue
        if kind in chief_events.DECISION_EVENTS:
            if packet in returned:
                renewed.add(key)
            current[key] = Target("Proposal to decide", "packet", packet)
        elif kind == "handin_received":
            current[key] = Target("Hand-in to review", "handin", row["reference"])
        elif kind == "tension_opened":
            current[key] = Target("Shaper question")
        elif kind in chief_events.SERVICE_FAILURES:
            current[key] = Target("Service failed")
        elif packet:
            label = {"run_failed": "Run failed", "pr_merge_blocked": "Merge blocked",
                     "pr_feedback_finished": "PR feedback needs you"}.get(kind, "Run blocked")
            current[key] = Target(label, "packet", packet)
    for issue in inbox["attention"]:
        key = dumps([issue["packet_id"], issue["kind"], issue["key"]])
        current[key] = Target("Work needs you", "packet", issue["packet_id"])
    return through, current, renewed


def _chat(name: str, grant: str, since: float) -> tuple[dict[str, Target], set[str]]:
    home = config.root() / name
    if not (home / chief_attach.SOCKET).exists():
        return {}, set()
    status = chief_attach.query(home, "client_alerts", timeout=0.5)
    if status is None:
        return {}, set()
    if status.get("type") != "client_alerts" or not chief_attach.is_uuid(status["stream"]):
        raise ValueError  # Incompatible or unavailable host, never fall back to attaching.
    current, quiet = {}, set()
    for alert in status["items"]:
        key = status["stream"] + "/" + alert["id"]
        title = {"reply": "Chief replied", "permission": "Chief needs permission"}[alert["kind"]]
        current[key] = Target(title, "chief")
        if (alert["at"] < since or alert["active"] or status["active"]
                or grant in (alert["viewer"], status["viewer"])):
            quiet.add(key)
    return current, quiet


def _payload(name: str, channel: str, batch: dict, current: dict[str, Target]) -> dict:
    # A stop and a Work problem on one packet count once, just as in the phone list.
    targets = {current[k].item or k: current[k] for k in batch["keys"]}
    count = len(targets)
    if count == 1:
        target = next(iter(targets.values()))
    elif channel == "chat":
        target = Target(f"{count} Chief notifications", "chief")
    else:
        target = Target(f"{count} things need you")
    return {"title": f"{name}: {target.title}", "tag": batch["tag"],
            "open": {"project": name, "screen": target.screen, "id": target.item}}


def _advance(state: dict, channel: str, current: dict, quiet: set, renewed: set, now: float, seed: bool) -> None:
    """Keep coverage exactly while outstanding. Reconcile every member before each attempt."""
    live = current.keys() - quiet - renewed
    fresh = (set(current).difference(state["seen"]) | renewed) - quiet
    state["seen"] = sorted(current)
    pending = state["pending"]
    for batch in pending:
        batch["keys"] = [key for key in batch["keys"] if key in live]
    pending[:] = [b for b in pending if b["keys"] and now < b["expires"]]
    if fresh and not seed:
        if not pending or pending[-1]["attempts"]:
            pending.append({"keys": [], "due": now + GROUP[channel], "attempts": 0,
                            "expires": now + LIFETIME[channel], "tag": secrets.token_hex(16)})
        pending[-1]["keys"].extend(sorted(fresh))


def _baseline(seen=()) -> dict:
    return {"seen": sorted(seen), "pending": [], "through": 0}


@dataclass
class Watch:
    """One phone, project history and source. Only the background loop advances it."""

    subscription: str
    name: str
    position: dict
    channel: str
    grant: str | None
    state: dict
    seed: bool
    first_seq: int | None = None
    chat_since: float = 0

    @property
    def key(self):
        return self.subscription, self.position["history_id"], self.channel

    def refresh(self) -> dict[str, Target]:
        now = time.time()
        quiet, renewed = set(), set()
        if self.channel == "work":
            after = self.first_seq if self.first_seq is not None else self.state["through"]
            through, current, renewed = _work(self.name, self.position, after)
            if self.first_seq is not None:
                # The observer may have collected more commits since first
                # discovery. Seed older notices and unsequenced Work problems.
                self.state["seen"] = [k for k in current if not k.isdecimal() or int(k) <= self.first_seq]
                self.first_seq = None
            self.state["through"] = through
        else:
            current, quiet = _chat(self.name, self.grant, max(self.chat_since, now - LIFETIME["chat"]))
        _advance(self.state, self.channel, current, quiet, renewed, now, self.seed)
        return current

    def due(self) -> dict | None:
        return next((b for b in self.state["pending"] if b["due"] <= time.time()), None)


class Push:
    def __init__(self, store: ClientStore, host: str):
        self.store = store
        self.origin = "https://" + host
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="web-push")

    def status(self, device: str) -> dict:
        with self.store._connect() as db:
            enabled = db.execute("SELECT 1 FROM push_subscriptions WHERE device=? AND origin=?",
                                 (device, self.origin)).fetchone()
        return {"enabled": bool(enabled), "public_key": web_push.public_key(self.store)}

    @staticmethod
    def _positions(db):
        row = db.execute("SELECT positions FROM updates ORDER BY seq DESC LIMIT 1").fetchone()
        return json.loads(row[0]) if row else {}

    def subscribe(self, device: str, data: dict) -> None:
        endpoint, dh, auth = web_push.subscription(data)
        web_push.public_key(self.store)
        with self.store._connect() as db:
            positions = self._positions(db)
        # Establish the initial complete reads before acknowledging enablement.
        # An unreadable project will seed silently on its first healthy scan.
        seeds = []
        for name, position in positions.items():
            if position["status"] == "ready":
                with suppress(Exception, SystemExit):
                    through, current, _ = _work(name, position, 0)
                    seeds.append((position["history_id"], {**_baseline(current), "through": through}))
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM devices WHERE id=? AND revoked IS NULL", (device,)).fetchone():
                raise WriteRefused(401, "unauthorized")
            old = db.execute("SELECT * FROM push_subscriptions WHERE device=?", (device,)).fetchone()
            if old and (old["origin"], old["endpoint"], old["dh"], old["auth"]) == (self.origin, endpoint, dh, auth):
                return
            sub = secrets.token_hex(16)
            db.execute("DELETE FROM push_subscriptions WHERE device=? OR endpoint=?", (device, endpoint))
            now = time.time()
            db.execute("INSERT INTO push_subscriptions VALUES (?,?,?,?,?,?,?,?)",
                       (sub, device, self.origin, endpoint, dh, auth, now, now))
            db.executemany("INSERT INTO push_delivery VALUES (?,?,'work',?)",
                           [(sub, h, dumps(state)) for h, state in seeds])

    def unsubscribe(self, device: str) -> None:
        with self.store._connect() as db:
            db.execute("DELETE FROM push_subscriptions WHERE device=?", (device,))

    def _expired(self, sub: str) -> None:
        with self.store._connect() as db:
            db.execute("DELETE FROM push_subscriptions WHERE id=?", (sub,))

    def _registration(self, sub: str, grant: str | None):
        with self.store._connect() as db:
            row = db.execute("SELECT s.*, grant_id FROM push_subscriptions s JOIN devices d ON d.id=s.device"
                             " LEFT JOIN chat_grants g ON g.device=s.device"
                             " WHERE s.id=? AND s.origin=? AND d.revoked IS NULL", (sub, self.origin)).fetchone()
            if row and (grant is None or grant == row["grant_id"]):
                return row
        return None

    def test(self, device: str) -> None:
        with self.store._connect() as db:
            row = db.execute("SELECT id FROM push_subscriptions WHERE device=? AND origin=?",
                             (device, self.origin)).fetchone()
        if not row:
            raise WriteRefused(409, "notifications_off")
        with closing(web_push.connect()) as connection:
            registration = self._registration(row[0], None)
            if not registration:
                raise WriteRefused(409, "notifications_off")
            status = web_push.send(connection, self.store, registration,
                                   {"title": "sm: Test notification", "tag": "sm-test", "open": {}}, 60)
        if status in (404, 410):
            self._expired(row[0])
            raise WriteRefused(409, "notifications_off")
        if not 200 <= status < 300:
            raise WriteRefused(503, "push_unavailable")

    def watches(self, *, startup=False) -> list[Watch]:
        with self.store._connect() as db:
            db.execute("BEGIN")
            phones = db.execute("SELECT s.id, grant_id, enabled_at, chat_since FROM push_subscriptions s "
                                "LEFT JOIN chat_grants USING(device) WHERE origin=?", (self.origin,)).fetchall()
            if not phones:
                return []
            positions = self._positions(db)
            saved = {(s, h, c): json.loads(state) for s, h, c, state in db.execute("SELECT * FROM push_delivery")}
        watches = []
        for sub, grant, enabled, since in phones:
            for name, pos in positions.items():
                history = pos["history_id"]
                discovered = pos.get("discovered_at", 0)
                work = saved.get((sub, history, "work"))
                if pos["status"] == "ready" and (not work or work["through"] < pos["through_seq"] or work["pending"]):
                    first = pos.get("initial_seq") if not work and discovered >= enabled else None
                    seed = startup or (not work and first is None)
                    watches.append(Watch(sub, name, pos, "work", None, work or _baseline(), seed, first))
                if grant:
                    chat = saved.get((sub, history, "chat")) or _baseline()
                    watches.append(Watch(sub, name, pos, "chat", grant, chat, startup,
                                         chat_since=max(since, discovered)))
        return watches

    def _save(self, watch: Watch) -> bool:
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            pos = self._positions(db).get(watch.name)
            if (not pos or pos["history_id"] != watch.key[1] or (watch.channel == "work" and pos["status"] != "ready")
                    or not db.execute("SELECT 1 FROM push_subscriptions WHERE id=?", (watch.subscription,)).fetchone()):
                return False
            db.execute("INSERT OR REPLACE INTO push_delivery VALUES (?,?,?,?)", (*watch.key, dumps(watch.state)))
            return True

    def poll(self, watch: Watch):
        prior = dumps(watch.state)
        watch.refresh()
        if watch.seed:
            # An unexpired batch already queued before a crash stays queued.
            # Silently cover everything else found on startup or discovery.
            self._save(watch)
            return
        if prior != dumps(watch.state) and not self._save(watch):
            return
        batch = watch.due()
        if not batch:
            return
        # No database transaction across DNS, TLS or the POST. Refresh again
        # after connecting, including the live grant and individual requests.
        try:
            with closing(web_push.connect()) as connection:
                current = watch.refresh()
                if not self._save(watch) or batch not in watch.state["pending"]:
                    return
                registration = self._registration(watch.subscription, watch.grant)
                ttl = int(batch["expires"] - time.time())
                if not registration or ttl <= 0:
                    return
                payload = _payload(watch.name, watch.channel, batch, current)
                status = web_push.send(connection, self.store, registration, payload, ttl)
        except Exception:
            status = 503  # Never log URLs, keys, provider errors or host diagnostics.
        if status in (404, 410):
            self._expired(watch.subscription)
            return
        attempts = batch["attempts"]
        if (status in (408, 429) or status >= 500) and attempts < len(BACKOFF):
            batch.update(attempts=attempts + 1, due=time.time() + BACKOFF[attempts])
        else:
            watch.state["pending"].remove(batch)
        self._save(watch)  # A crash after acceptance can repeat the same tag.

    async def scan(self, *, startup=False):
        loop = asyncio.get_running_loop()

        async def check(watch):
            with suppress(Exception, SystemExit):
                await loop.run_in_executor(self.pool, self.poll, watch)

        with suppress(Exception):
            watches = await asyncio.to_thread(self.watches, startup=startup)
            await asyncio.gather(*(check(w) for w in watches))

    async def run(self):
        try:
            while True:
                await self.scan()
                await asyncio.sleep(POLL)
        finally:
            self.pool.shutdown(wait=False, cancel_futures=True)
