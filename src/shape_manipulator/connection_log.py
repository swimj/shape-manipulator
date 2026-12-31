"""Disposable paired Mac timings, separate from grants and project state."""

import json
import os
import re
import sqlite3
import time
from contextlib import closing

from .client_store import WriteRefused, directory
from .store import dumps, open_reader

KEEP = 21 * 86400
LIMIT = 100_000
PAGE = 50
STREAMS = "updates chief read action receipt chat stream work".split()
EVENTS = """connected dropped failed closed projects snapshot chat other
health pair notices handins settings catalog merges wiki landing heartbeat
packet go land rebase dismiss accept dismissHandin undefer defer save
no-go cancel-landing urgent not-urgent attach updates message history renew
permission interrupt stop change""".split()
REASONS = """refused missed expired unknown ok open recovered silent timeout offline dns unreachable
lost network serverError gateway rateLimited badResponse redirect revoked differentMini keychain
reload upgrade restarting hostUnavailable streamChanged leaseLost occupied takenOver stopped
accessRemoved protocolError sleep cancelled""".split()
VERSION = re.compile(r"unknown|[0-9]{1,6}(?:\.[0-9]{1,6}){1,2}")
ID = re.compile(r"[0-9A-F]{8}-(?:[0-9A-F]{4}-){3}[0-9A-F]{12}")


def _numbers(obj, required, optional=()):
    return (isinstance(obj, dict) and set(required) <= obj.keys() <= set(required) | set(optional)
            and all(type(n) is int and 0 <= n <= 100_000_000_000_000 for n in obj.values()))


def _valid(row):
    if not isinstance(row, dict) or row.keys() != {"id", "app", "service", "dropped", "entry"}:
        return False
    for key, pattern in (("id", ID), ("app", VERSION), ("service", VERSION)):
        if not isinstance(row[key], str) or not pattern.fullmatch(row[key]):
            return False
    if type(row["dropped"]) is not int or not 0 <= row["dropped"] <= 2**31 - 1:
        return False
    entry = row["entry"]
    if not isinstance(entry, dict):
        return False
    fields = entry.copy()
    if (fields.pop("stream", None) not in STREAMS or fields.pop("event", None) not in EVENTS
            or fields.pop("reason", None) not in REASONS
            or fields.pop("progress", "events") not in ("events", "noBytes", "bytesOnly")):
        return False
    timing = fields.pop("timing", {})
    if not _numbers(fields, ["time"], ["milliseconds", "seconds"]):
        return False
    if not isinstance(timing, dict) or timing.keys() - {"link", "mini"}:
        return False
    if "link" in timing:
        link = timing["link"]
        if not isinstance(link, dict) or any(type(link.get(k)) is not bool for k in ("reused", "proxy")):
            return False
        if not _numbers({k: v for k, v in link.items() if k not in ("reused", "proxy")},
                        [], ["connect", "firstByte", "transfer"]):
            return False
    if "mini" in timing:
        mini = timing["mini"]
        if not _numbers(mini, ["total", "sm", "git", "processing"], ["age"]):
            return False
        if mini["total"] != mini["sm"] + mini["git"] + mini["processing"]:
            return False
    if entry["stream"] in ("read", "action", "receipt", "chat", "stream"):
        return "timing" in entry and "milliseconds" in entry
    return "timing" not in entry


def save(device, body):
    rows = body.get("rows")
    if (body.keys() != {"rows"} or not isinstance(rows, list) or not 1 <= len(rows) <= 64
            or not all(map(_valid, rows))):
        raise WriteRefused(400, "invalid_request")
    path = directory() / "connections.db"
    os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
    now = int(time.time())
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS logs (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, received INTEGER, device TEXT, id TEXT,
            app TEXT, service TEXT, dropped INTEGER, entry TEXT, UNIQUE(device,id))""")
        db.execute("CREATE INDEX IF NOT EXISTS arrival ON logs(received)")
        db.executemany("""INSERT OR IGNORE INTO logs(received,device,id,app,service,dropped,entry)
                          VALUES (?,?,?,?,?,?,?)""",
                       [(now, device, r["id"], r["app"], r["service"], r["dropped"], dumps(r["entry"]))
                        for r in rows])
        db.execute("DELETE FROM logs WHERE received < ?", (now - KEEP,))
        excess = db.execute("SELECT count(*) FROM logs").fetchone()[0] - LIMIT
        if excess > 0:
            db.execute("DELETE FROM logs WHERE seq IN (SELECT seq FROM logs ORDER BY seq LIMIT ?)", (excess,))


def report(params):
    """Unix seconds on the mini. Page over a fixed half-open window."""
    def number(key, default):
        value = params.get(key, str(default))
        if not re.fullmatch("[0-9]{1,12}", value):
            raise ValueError
        return int(value)

    now = int(time.time())
    end = number("end", now + 1)
    start = number("start", end - 3600)
    offset = number("offset", 0)
    mode = params.get("mode", "summary")
    if (params.keys() - {"start", "end", "offset", "mode"} or mode not in ("raw", "summary")
            or start >= end or end - start > KEEP):
        raise ValueError
    result = dict(clock="mini_received_seconds", start=start, end=end, rows=[], next_offset=None)
    path = directory() / "connections.db"
    if not path.exists():
        return result
    where = "FROM logs WHERE received >= ? AND received < ?"
    if mode == "raw":
        sql = f"SELECT seq,received,device,app,service,dropped,entry {where} ORDER BY seq"
    else:
        # Reuse means no setup. Missing metrics on a new connection stay unknown.
        sql = f"""
            WITH timings AS (
              SELECT device,app,service,dropped,
                CASE WHEN json_type(entry,'$.timing') IS NOT NULL
                     THEN json_extract(entry,'$.milliseconds') END AS elapsed,
                json_extract(entry,'$.timing.mini.total') AS mini,
                CASE WHEN json_extract(entry,'$.timing.link.reused') THEN 0
                     ELSE json_extract(entry,'$.timing.link.connect') END AS setup
              {where}
            )
            SELECT device,app,service,count(*) AS events,sum(dropped) AS dropped,
                   count(elapsed) AS requests,count(elapsed)-count(setup) AS unknown_setup,
                   count(elapsed)-count(mini) AS unknown_mini,
                   count(elapsed)-count(CASE WHEN elapsed >= mini THEN 1 END) AS unknown_network,
                   round(avg(setup),1) AS mean_setup_ms,round(avg(mini),1) AS mean_mini_ms,
                   round(avg(CASE WHEN elapsed >= mini THEN elapsed-mini END),1) AS mean_network_ms
            FROM timings GROUP BY device,app,service ORDER BY device,app,service"""
    with closing(open_reader(path)) as db:
        db.row_factory = sqlite3.Row
        page = db.execute(sql + " LIMIT ? OFFSET ?", (max(start, now - KEEP), end, PAGE + 1, offset)).fetchall()
    for row in page[:PAGE]:
        item = dict(row)
        if mode == "raw":
            item["entry"] = json.loads(item["entry"])
        result["rows"].append(item)
    if len(page) > PAGE:
        result["next_offset"] = offset + PAGE
    return result
