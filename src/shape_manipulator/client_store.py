"""Mini-wide device registry and bounded history of client update notifications.

Only hashes, device metadata and observed project positions live here. The project
event logs remain the authority for all reads, including notice and merge paging.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import config
from .store import utc_iso

PAIR_MINUTES = 5
HISTORY = 2048
BATCH = 16


def directory() -> Path:
    return config.root().resolve() / ".client"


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
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, digest BLOB UNIQUE,
                    created TEXT NOT NULL, last_used TEXT, revoked TEXT
                );
                CREATE TABLE IF NOT EXISTS updates (
                    seq INTEGER PRIMARY KEY, cursor TEXT UNIQUE NOT NULL,
                    positions TEXT NOT NULL, changes TEXT NOT NULL
                );
            """)

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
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

    def exchange(self, code: str) -> dict | None:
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
            token = "sm-device." + secrets.token_urlsafe(32)
            db.execute("INSERT INTO devices(id,name,digest,created) VALUES (?,?,?,?)",
                       (device, row["name"], _digest(token), now))
            return {"device_id": device, "token": token}

    def devices(self) -> list[dict]:
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,name,created,last_used,revoked FROM devices ORDER BY created")]

    def revoke(self, device: str) -> bool:
        with self._connect() as db:
            return bool(db.execute("UPDATE devices SET digest=NULL,revoked=? WHERE id=? AND revoked IS NULL",
                                   (utc_iso(datetime.now(UTC)), device)).rowcount)

    def authorize(self, digest: bytes, *, touch: bool = True) -> bool:
        with self._connect() as db:
            if touch:
                return bool(db.execute("UPDATE devices SET last_used=? WHERE digest=?",
                                       (utc_iso(datetime.now(UTC)), digest)).rowcount)
            return db.execute("SELECT 1 FROM devices WHERE digest=?", (digest,)).fetchone() is not None

    @staticmethod
    def _project(name: str, position: dict) -> dict:
        return {"project": name, "status": position["status"], "through_seq": position["through_seq"]}

    def observe(self, positions: dict[str, dict]) -> None:
        """Publish one atomic batch. Never open a project while holding this lock."""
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
                if old == current:
                    continue
                change = self._project(name, current)
                if old and old.get("database") and (old["database"] != current["database"]
                                                     or current["through_seq"] < old["through_seq"]):
                    change["reset"] = True
                changes.append(change)
            for name in previous.keys() - positions.keys():
                changes.append({"project": name, "status": "removed"})
            if changes or not last:
                seq = db.execute("INSERT INTO updates(cursor,positions,changes) VALUES(?,?,?)",
                                 (secrets.token_hex(16), json.dumps(positions), json.dumps(changes))).lastrowid
                db.execute("DELETE FROM updates WHERE seq<=?", (seq - HISTORY,))

    def projects(self) -> dict:
        with self._connect() as db:
            row = db.execute("SELECT cursor,positions FROM updates ORDER BY seq DESC LIMIT 1").fetchone()
            return {"cursor": row["cursor"], "projects": [
                self._project(name, p) for name, p in json.loads(row["positions"]).items()]}

    def after(self, cursor: str) -> list[tuple[str, str]] | None:
        """An unknown or retired cursor requires a fresh baseline. No lock across sends."""
        with self._connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT seq FROM updates WHERE cursor=?", (cursor,)).fetchone()
            if not row:
                return None
            return [(r["cursor"], r["changes"]) for r in db.execute(
                "SELECT cursor,changes FROM updates WHERE seq>? ORDER BY seq LIMIT ?", (row["seq"], BATCH))]
