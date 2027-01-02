"""The Home Screen app, its same-origin boundary and narrow project views."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode
from starlette.requests import Request
from starlette.responses import Response

from . import chief_events, config, handins, inspection, replies
from .client_store import phone_hash
from .core import DECISIONS, _rows
from .dependencies import PACKETS_WITH_PARENT, ordered_packets, queue_front_field, replacement_notes
from .projector import OPEN_PACKET
from .store import open_reader

PREFIX = "/v1/phone/"
COOKIE = "__Host-sm"
PACKET_ACTIONS = ("go", "no-go", "defer", "undefer")
FILES = Path(__file__).with_name("phone")


def allowed(request: Request, serve_host: str, *, asset: bool) -> bool:
    """Host was already checked. Only the exact configured HTTPS authority serves browsers."""
    headers = request.headers
    if (not serve_host or headers["host"].lower() not in (serve_host, serve_host + ":443")
            or "authorization" in headers or request.scope["query_string"]):
        return False
    origins = headers.getlist("origin")
    if origins != ["https://" + serve_host] and (origins or request.method != "GET"):
        return False
    sites = headers.getlist("sec-fetch-site")
    if asset:
        return request.method == "GET" and sites in ([], ["none"], ["same-origin"])
    # Browsers omit Origin on same-origin GET. Require Fetch Metadata and a
    # non-safelisted app header even there. No CORS or preflight support.
    return sites == ["same-origin"] and len(headers.getlist("x-sm-phone")) == 1


def credential(request: Request) -> bytes | None:
    values = [part.strip().partition("=")[2] for header in request.headers.getlist("cookie")
              for part in header.split(";") if part.strip().partition("=")[0] == COOKIE]
    return phone_hash(values[0]) if len(values) == 1 else None


def set_cookie(response: Response, token: str = "") -> None:
    response.set_cookie(COOKIE, token, max_age=365 * 86400 if token else 0,
                        secure=True, httponly=True, samesite="strict", path="/")


def _hash(source: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(source.encode()).digest()).decode() + "'"


class App:
    """Load the shell and its notification worker once per service start."""

    def __init__(self):
        style = (FILES / "style.css").read_text()
        modules = ("transport.js", "views.js", "transcript.js", "delivery.js", "chat.js", "notifications.js", "app.js")
        worker = (FILES / "push.js").read_bytes()
        script = "\n".join((FILES / name).read_text() for name in modules)
        page = (FILES / "index.html").read_text().replace("/* STYLE */", style).replace("/* SCRIPT */", script)
        self.build = hashlib.sha256(page.encode() + worker).hexdigest()[:24]
        policy = (f"default-src 'none'; script-src {_hash(script)}; style-src {_hash(style)}; "
                  "img-src 'self'; manifest-src 'self'; connect-src 'self'; worker-src 'self'; "
                  "base-uri 'none'; frame-ancestors 'none'; form-action 'none'; object-src 'none'")
        headers = {"Content-Security-Policy": policy, "X-Frame-Options": "DENY",
                   "Referrer-Policy": "same-origin", "X-DNS-Prefetch-Control": "off",
                   "Cross-Origin-Resource-Policy": "same-origin", "Cross-Origin-Opener-Policy": "same-origin",
                   "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store", "X-Sm-Build": self.build}
        self.assets = {
            "/": Response(page.replace("@BUILD@", self.build), media_type="text/html", headers=headers),
            "/push.js": Response(worker, media_type="text/javascript", headers=headers),
            "/icon.png": Response((FILES / "icon.png").read_bytes(), media_type="image/png", headers=headers),
            "/app.webmanifest": Response((FILES / "app.webmanifest").read_bytes(),
                                         media_type="application/manifest+json", headers=headers),
        }


def _markdown(source: str) -> list:
    """Send text and structural tokens, never HTML, attributes or image URLs."""
    def node(n: SyntaxTreeNode):
        if n.type in ("text", "image"):
            return n.content
        if n.type == "softbreak":
            return "\n"
        if n.type in ("code_block", "fence"):
            return ["pre", ["code", n.content]]
        if n.type == "code_inline":
            return ["code", n.content]
        children = [node(c) for c in n.children]
        if n.type == "link":
            return ["a", n.attrs["href"], *children]
        if n.type == "ordered_list":
            return ["ol", n.attrs.get("start", 1), *children]
        return [n.tag or "span", *children]

    parser = MarkdownIt("commonmark", {"html": False}).enable(["strikethrough", "table"])
    return [node(n) for n in SyntaxTreeNode(parser.parse(source)).children]


def _packet(db: sqlite3.Connection, packet: str) -> dict | None:
    shelf = ",shelved_at,shelve_reason" if db.execute("PRAGMA user_version").fetchone()[0] >= 51 else ""
    row = db.execute(f"""
        SELECT id,handle,title,state,size,execution,implementer,model,reasoning_effort,updated_seq,body_md,rationale,decision_note,review_note,
               waiting_on,parent_state,dependency_issue,stop_reason{shelf},
               question,feedback_question,feedback_reply,failure,reply_deferred,restack_note,check_fix,
               {replies.stage_sql(db)} AS reply_stage
        FROM {PACKETS_WITH_PARENT} p WHERE id=?""", (packet,)).fetchone()
    if not row:
        return None
    data = dict(row)
    replacement_notes(db, [data])
    if not data.get("shelved_at"):
        data.pop("shelved_at", None)
        data.pop("shelve_reason", None)
    if data.get("parent_state") != "shelved":
        data.pop("parent_state", None)
    data["actions"] = [action for action in PACKET_ACTIONS
                       if data["state"] in DECISIONS[action.replace("-", "_")][1]]
    data["reply_issue"] = replies.issue(data)
    del data["reply_stage"], data["reply_deferred"]
    check = json.loads(data.pop("check_fix") or "{}")
    data["check_issue"] = check.get("attention")
    if data["check_issue"]:
        data["check_reply"] = check.get("diagnosis")
    return data


def read(cfg: config.Config, view: str) -> dict | None:
    """Keep the current rows together. Fetch only the open brief on demand."""
    if match := re.fullmatch(r"handins/(hin_[A-Za-z0-9_-]{1,128})", view):
        data = handins.app_detail(cfg, match[1])
        if not data:
            return None
        if source := data.get("source_packet"):
            source.pop("body_md", None)
    else:
        with closing(open_reader(cfg.db_path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            through = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
            if view == "work":
                version = db.execute("PRAGMA user_version").fetchone()[0]
                fields = "id,handle,title,state,size,execution,urgent,builds_on,waiting_on," + queue_front_field(version)
                packets = ordered_packets(db.execute, fields, OPEN_PACKET)
                data = {**chief_events.current_inbox(db, cfg.name, through), "packets": _rows(packets)}
            elif match := re.fullmatch(r"packets/(pkt_[A-Za-z0-9_-]{1,128})", view):
                data = _packet(db, match[1])
                if not data:
                    return None
                choice = json.loads(data.pop("implementer"))
                if data["state"] in ("proposed", "discuss", "deferred", "approved", "queued"):
                    data.update(cfg.packet_choice({"implementer": choice}))
            else:
                return None
            data["through_seq"] = through

    # Redact before splitting tokens, including secrets inside links or markup.
    public = inspection.client_public(data, cfg)
    for field in ("body_md", "rationale", "body"):
        if field in public:
            public[field] = _markdown(public[field])
    return public
