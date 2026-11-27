"""A consistent, read-only snapshot for the Mac app and SSH clients."""

import json
import sqlite3

from .config import Config


def snapshot(cfg: Config) -> dict:
    db = sqlite3.connect(cfg.db_path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row

    def rows(sql: str) -> list[dict]:
        return [dict(row) for row in db.execute(sql)]

    try:
        db.execute("BEGIN")
        packets = rows("SELECT id,handle,title,size,execution,state,go_on_clear,body_md,question,pr_url,failure,thread_id FROM packets"
                       " WHERE state NOT IN ('merged','rejected','abandoned') ORDER BY urgent DESC,created_seq")
        completed = rows("SELECT id,handle,title,size,execution,state,go_on_clear,body_md,question,pr_url,failure,thread_id FROM packets"
                         " WHERE state='merged' ORDER BY updated_seq DESC LIMIT 10")
        diffs = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='wiki_diffs'").fetchone():
            diffs = rows("SELECT d.seq,e.ts,d.actor,d.before_seq,d.changes,json_extract(e.payload,'$.summary') AS summary"
                         " FROM wiki_diffs d JOIN events e ON e.seq=d.seq ORDER BY d.seq DESC")
            for diff in diffs:
                diff["changes"] = json.loads(diff["changes"])
        audit = db.execute("SELECT seq,ts,subject,payload FROM events WHERE kind='rebuild_diffed' "
                           "ORDER BY seq DESC LIMIT 1").fetchone()
        comparison = None
        if audit:
            payload = json.loads(audit["payload"])
            comparison = {"seq": audit["seq"], "ts": audit["ts"], "revision": audit["subject"],
                          "before_seq": payload.get("through_seq", 0), "changes": payload.get("changes", {})}
        return {
            "version": 1, "project": cfg.name, "through_seq": db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0],
            "packets": packets + completed,
            "tensions": rows("SELECT id,title,body FROM tensions WHERE state='open' ORDER BY created_seq"),
            "events": rows("SELECT e.seq,e.ts,e.kind,e.subject,e.actor,p.handle FROM events e"
                           " LEFT JOIN packets p ON p.id=e.subject ORDER BY e.seq DESC LIMIT 40"),
            "runs": rows("SELECT run_id,role,exit_code,cost_usd,duration_s FROM runs ORDER BY recorded_seq DESC LIMIT 25"),
            "wiki": rows("SELECT path,content FROM wiki_pages ORDER BY path != 'index.md',path"),
            "diffs": diffs, "rebuild": comparison,
        }
    finally:
        db.close()
