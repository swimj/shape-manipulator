"""Mini-wide device registry and bounded history of client update notifications.

Keep device grants and request identities outside project logs. Project changes
carry their own transactional receipts. File edits use the registry as a journal.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from . import config
from .store import dumps, now_iso, open_reader, utc_iso

PAIR_MINUTES = 5
HISTORY = 2048
BATCH = 16
REPLAY_DAYS = 30


class WriteRefused(Exception):
    def __init__(self, status: int, error: str):
        self.status = status
        self.error = error


@dataclass(frozen=True)
class WriteRequest:
    device: str
    key: bytes
    project: str
    operation: str
    fingerprint: bytes

    @classmethod
    def create(cls, device: str, project: str, operation: str, data: dict) -> WriteRequest:
        # Never persist client-supplied IDs or request bodies in the registry.
        payload = dumps(["v1", project, operation, data]).encode()
        return cls(device, _digest(data["request_id"]), project, operation, hashlib.sha256(payload).digest())

    def event_receipt(self, db: sqlite3.Connection) -> tuple[int, dict] | None:
        """Called with the project writer held. Keep receipts outside the replayable index."""
        db.execute("""CREATE TABLE IF NOT EXISTS client_receipts (
            key BLOB PRIMARY KEY, device TEXT NOT NULL, operation TEXT NOT NULL,
            fingerprint BLOB NOT NULL, created TEXT NOT NULL, status INTEGER NOT NULL, result TEXT NOT NULL
        )""")
        row = db.execute("SELECT * FROM client_receipts WHERE key=?", (self.key,)).fetchone()
        if not row:
            return None
        if row["device"] != self.device or row["fingerprint"] != self.fingerprint:
            raise WriteRefused(409, "request_conflict")
        return row["status"], json.loads(row["result"])

    def record_event(self, db: sqlite3.Connection, status: int, result: dict) -> None:
        """Use the caller's project transaction so the event and its outcome commit together."""
        db.execute("INSERT INTO client_receipts VALUES (?,?,?,?,?,?,?)",
                   (self.key, self.device, self.operation, self.fingerprint, now_iso(), status, dumps(result)))


def directory() -> Path:
    return config.root().resolve() / ".client"


def mini_id() -> str:
    """The SSH probe must not create or migrate a registry."""
    with closing(open_reader(directory() / "client.db")) as db:
        row = db.execute("SELECT mini_id FROM identity WHERE singleton=1").fetchone()
        if not row:
            raise ValueError("Start the client service on this mini first")
        return row[0]


def prepare() -> Path:
    home = directory()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    if home.is_symlink() or home.stat().st_uid != os.getuid():
        raise ValueError("Expected a private client service directory")
    home.chmod(0o700)
    return home


def _digest(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("ascii")).digest()


def bearer_hash(header: str) -> bytes | None:
    match = re.fullmatch(r"(?i:Bearer) (sm-device\.[A-Za-z0-9_-]{43})", header)
    return _digest(match[1]) if match else None


def phone_hash(cookie: str) -> bytes | None:
    # Disjoint from bearer syntax, but covered by the same credential redaction.
    return _digest(cookie) if re.fullmatch(r"sm-device\.web_[A-Za-z0-9_-]{43}", cookie) else None


class ClientStore:
    def __init__(self):
        self.path = prepare() / "client.db"
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise ValueError("Expected a private client database")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS codes (
                    digest BLOB PRIMARY KEY, name TEXT NOT NULL, expires TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS identity (
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1), mini_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, digest BLOB UNIQUE,
                    created TEXT NOT NULL, last_used TEXT, revoked TEXT
                );
                CREATE TABLE IF NOT EXISTS writers (device TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS chat_grants (device TEXT PRIMARY KEY, grant_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requests (
                    key BLOB PRIMARY KEY, device TEXT NOT NULL, project TEXT NOT NULL,
                    operation TEXT NOT NULL, fingerprint BLOB NOT NULL, created TEXT NOT NULL,
                    settings TEXT
                );
                CREATE TABLE IF NOT EXISTS updates (
                    seq INTEGER PRIMARY KEY, cursor TEXT UNIQUE NOT NULL,
                    positions TEXT NOT NULL, changes TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_results (key BLOB PRIMARY KEY, outcome TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS push_identity (
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1), signing_key BLOB NOT NULL,
                    subject TEXT, token TEXT, expires INTEGER
                );
                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    id TEXT PRIMARY KEY, device TEXT UNIQUE NOT NULL, origin TEXT NOT NULL,
                    endpoint TEXT UNIQUE NOT NULL, dh BLOB NOT NULL, auth BLOB NOT NULL,
                    enabled_at REAL NOT NULL, chat_since REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS push_delivery (
                    subscription TEXT REFERENCES push_subscriptions(id) ON DELETE CASCADE,
                    history TEXT NOT NULL, channel TEXT NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY (subscription, history, channel)
                );
            """)
            # A first pairing must be able to compare identities before sending the code.
            db.execute("INSERT OR IGNORE INTO identity VALUES(1,?)", (secrets.token_hex(16),))
            self.mini_id = db.execute("SELECT mini_id FROM identity WHERE singleton=1").fetchone()[0]

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    def pair(self, name: str) -> str:
        name = name.strip()
        if not name.isprintable() or not 1 <= len(name) <= 80:
            raise ValueError("Give the device a name of 1 to 80 printable characters")
        code = secrets.token_urlsafe(18)
        now = datetime.now(UTC)
        with self._connect() as db:
            db.execute("DELETE FROM codes WHERE expires<=?", (utc_iso(now),))
            db.execute("INSERT INTO codes VALUES (?,?,?)",
                       (_digest(code), name, utc_iso(now + timedelta(minutes=PAIR_MINUTES))))
        return code

    def exchange(self, code: str, *, phone: bool = False) -> dict | None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{24}", code):
            return None
        with self._connect() as db:
            # Acquire the writer before checking expiry. Consumption and issuance
            # commit together, even for two simultaneous requests with one code.
            db.execute("BEGIN IMMEDIATE")
            now = utc_iso(datetime.now(UTC))
            row = db.execute("DELETE FROM codes WHERE digest=? AND expires>? RETURNING name",
                             (_digest(code), now)).fetchone()
            if not row:
                return None
            device = secrets.token_hex(12)
            token = ("sm-device.web_" if phone else "sm-device.") + secrets.token_urlsafe(32)
            db.execute("INSERT INTO devices(id,name,digest,created) VALUES (?,?,?,?)",
                       (device, row["name"], _digest(token), now))
            return {"device_id": device, "token": token, "mini_id": self.mini_id}

    def devices(self) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,name,created,last_used,revoked,writers.device IS NOT NULL AS can_write,"
                " chat_grants.device IS NOT NULL AS can_chat FROM devices LEFT JOIN writers ON id=writers.device"
                " LEFT JOIN chat_grants ON id=chat_grants.device ORDER BY created")]

    def session(self, digest: bytes, *, touch: bool = True) -> dict | None:
        with self._connect() as db:
            if touch:
                db.execute("UPDATE devices SET last_used=? WHERE digest=?", (utc_iso(datetime.now(UTC)), digest))
            row = db.execute("SELECT id,writers.device AS writer,chat_grants.device AS chat FROM devices"
                             " LEFT JOIN writers ON id=writers.device LEFT JOIN chat_grants ON id=chat_grants.device"
                             " WHERE digest=? AND revoked IS NULL", (digest,)).fetchone()
            if row:
                return {"device_id": row["id"], "can_write": bool(row["writer"]), "can_chat": bool(row["chat"])}
            return None

    def set_write(self, device: str, enabled: bool) -> bool:
        return self._grant(device, enabled, chat=False)

    def set_chat(self, device: str, enabled: bool) -> bool:
        return self._grant(device, enabled, chat=True)

    def _grant(self, device: str, enabled: bool, *, chat: bool) -> bool:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM devices WHERE id=? AND revoked IS NULL", (device,)).fetchone():
                return False
            if chat and enabled:
                # A remove + re-grant between polls must still disconnect old attachments.
                if db.execute("INSERT OR IGNORE INTO chat_grants VALUES (?,?)", (device, str(uuid4()))).rowcount:
                    db.execute("UPDATE push_subscriptions SET chat_since=? WHERE device=?", (time.time(), device))
            elif chat:
                db.execute("DELETE FROM chat_grants WHERE device=?", (device,))
            elif enabled:
                db.execute("INSERT OR IGNORE INTO writers VALUES (?)", (device,))
            else:
                db.execute("DELETE FROM writers WHERE device=?", (device,))
            return True

    def revoke(self, device: str) -> bool:
        with self._connect() as db:
            db.execute("DELETE FROM push_subscriptions WHERE device=?", (device,))
            db.execute("DELETE FROM chat_grants WHERE device=?", (device,))
            db.execute("DELETE FROM writers WHERE device=?", (device,))
            return bool(db.execute("UPDATE devices SET digest=NULL,revoked=? WHERE id=? AND revoked IS NULL",
                                   (utc_iso(datetime.now(UTC)), device)).rowcount)

    @staticmethod
    def _writer(db: sqlite3.Connection, digest: bytes) -> str:
        row = db.execute("SELECT id,device FROM devices LEFT JOIN writers ON id=device"
                         " WHERE digest=? AND revoked IS NULL", (digest,)).fetchone()
        if not row:
            raise WriteRefused(401, "unauthorized")
        if not row["device"]:
            raise WriteRefused(403, "write_forbidden")
        return row["id"]

    def writer(self, digest: bytes) -> str:
        with self._connect() as db:
            return self._writer(db, digest)

    @staticmethod
    def _chat(db: sqlite3.Connection, digest: bytes, grant: str | None) -> tuple[str, str]:
        row = db.execute("SELECT id,grant_id FROM devices LEFT JOIN chat_grants ON id=device"
                         " WHERE digest=? AND revoked IS NULL", (digest,)).fetchone()
        if not row:
            raise WriteRefused(401, "unauthorized")
        if not row["grant_id"] or (grant is not None and grant != row["grant_id"]):
            raise WriteRefused(403, "chat_forbidden")
        return row["id"], row["grant_id"]

    def chat(self, digest: bytes, grant: str | None = None) -> tuple[str, str]:
        with self._connect() as db:
            return self._chat(db, digest, grant)

    def request(self, digest: bytes, req: WriteRequest, *, admit: bool = False,
                settings: dict | None = None, chat_grant: str | None = None) -> sqlite3.Row | None:
        """Recheck permission and bind an ID at admission under the project lock.

        Never wait for a project with a registry transaction open. A binding
        survives even if the project disappears or its store is replaced.
        """
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if req.operation.startswith("chat."):
                device, _ = self._chat(db, digest, chat_grant)
            else:
                device = self._writer(db, digest)
            if device != req.device:
                raise WriteRefused(401, "unauthorized")
            now = datetime.now(UTC)
            row = db.execute("SELECT requests.*, outcome FROM requests LEFT JOIN chat_results USING(key)"
                             " WHERE key=?", (req.key,)).fetchone()
            if row:
                if row["device"] != req.device or row["fingerprint"] != req.fingerprint:
                    raise WriteRefused(409, "request_conflict")
                if row["created"] <= utc_iso(now - timedelta(days=REPLAY_DAYS)):
                    raise WriteRefused(410, "request_expired")
            elif admit:
                db.execute("INSERT INTO requests VALUES (?,?,?,?,?,?,?)",
                           (req.key, req.device, req.project, req.operation, req.fingerprint,
                            utc_iso(now), dumps(settings) if settings is not None else None))
            return row

    def record_chat(self, req: WriteRequest, outcome: str) -> None:
        with self._connect() as db:
            db.execute("INSERT OR IGNORE INTO chat_results VALUES (?,?)", (req.key, outcome))

    def record_settings(self, req: WriteRequest, receipt: dict) -> None:
        """Finish already admitted work even if the device has since signed out."""
        with self._connect() as db:
            if not db.execute("UPDATE requests SET settings=? WHERE key=? AND device=? AND fingerprint=?",
                              (dumps(receipt), req.key, req.device, req.fingerprint)).rowcount:
                raise RuntimeError("Missing settings receipt")

    def authorize(self, digest: bytes, *, touch: bool = True) -> bool:
        with self._connect() as db:
            if touch:
                return bool(db.execute("UPDATE devices SET last_used=? WHERE digest=?",
                                       (utc_iso(datetime.now(UTC)), digest)).rowcount)
            return db.execute("SELECT 1 FROM devices WHERE digest=?", (digest,)).fetchone() is not None

    @staticmethod
    def _project(name: str, position: dict) -> dict:
        return {"project": name, "status": position["status"], "through_seq": position["through_seq"],
                "history_id": position.get("history_id")}

    def observe(self, positions: dict[str, dict]) -> bool:
        """Return whether a batch was published. Never open a project while holding this lock."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            last = db.execute("SELECT positions FROM updates ORDER BY seq DESC LIMIT 1").fetchone()
            previous = json.loads(last[0]) if last else {}
            changes = []
            for name, current in positions.items():
                old = previous.get(name)
                # Preserve identity and high water through a temporary read error.
                if old and current["status"] == "unavailable":
                    current = positions[name] = {**old, "status": "unavailable"}
                # A client can miss the reset batch after retention. Keep the log
                # identity in every baseline, even after the new log catches up.
                reset = old and old.get("database") and (old["database"] != current["database"]
                                                        or current["through_seq"] < old["through_seq"])
                current["history_id"] = (old and not reset and old.get("history_id")) or secrets.token_hex(16)
                # Discovery precedes the notification worker's first sample.
                # Preserve that boundary privately even across later batches.
                if not old or reset:
                    current["discovered_at"] = time.time()
                    current["initial_seq"] = current["through_seq"]
                elif "discovered_at" in old:
                    current["discovered_at"] = old["discovered_at"]
                    first = old["initial_seq"]
                    current["initial_seq"] = current["through_seq"] if first is None else first
                if old == current:
                    continue
                change = self._project(name, current)
                if reset:
                    change["reset"] = True
                changes.append(change)
            for name in previous.keys() - positions.keys():
                changes.append({"project": name, "status": "removed"})
            if changes or not last:
                db.execute("DELETE FROM push_delivery WHERE history NOT IN (SELECT value FROM json_each(?))",
                           (dumps([p["history_id"] for p in positions.values()]),))
                seq = db.execute("INSERT INTO updates(cursor,positions,changes) VALUES(?,?,?)",
                                 (secrets.token_hex(16), json.dumps(positions), json.dumps(changes))).lastrowid
                db.execute("DELETE FROM updates WHERE seq<=?", (seq - HISTORY,))
                return True
            return False

    def projects(self) -> dict:
        with self._connect() as db:
            row = db.execute("SELECT cursor,positions FROM updates ORDER BY seq DESC LIMIT 1").fetchone()
            return {"cursor": row["cursor"], "projects": [
                self._project(name, p) for name, p in json.loads(row["positions"]).items()]}

    def history(self, project: str, info: os.stat_result, seq: int | None = None) -> str | None:
        """Don't trust the last observation alone. The file can change between polls."""
        with self._connect() as db:
            row = db.execute("SELECT positions FROM updates ORDER BY seq DESC LIMIT 1").fetchone()
        position = json.loads(row[0]).get(project) if row else None
        if not position or position.get("database") != [info.st_dev, info.st_ino]:
            return None
        if seq is not None and seq < position["through_seq"]:
            return None
        return position["history_id"]

    def after(self, cursor: str) -> list[tuple[str, str]] | None:
        """An unknown or retired cursor requires a fresh baseline. No lock across sends."""
        with self._connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT seq FROM updates WHERE cursor=?", (cursor,)).fetchone()
            if not row:
                return None
            return [(r["cursor"], r["changes"]) for r in db.execute(
                "SELECT cursor,changes FROM updates WHERE seq>? ORDER BY seq LIMIT ?", (row["seq"], BATCH))]
