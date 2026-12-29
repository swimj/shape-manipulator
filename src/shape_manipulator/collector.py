"""Pull approved lists into the local Inbox. The app owns the unconfirmed queue."""

from __future__ import annotations

import json
import mimetypes
import re
import sqlite3
import time
from datetime import datetime

from . import agents, config, diagnostics, handin_files, handins
from .core import HANDIN_BODY_BYTES, HANDIN_SUMMARY_CHARS, receive_handin
from .diagnostics import DiagnosticError, RequestError
from .handin_files import Attachment
from .store import Store

MAX_PAGES = 5
MAX_SECONDS = 180
PAGE_BYTES = 1024 * 1024
ENTRY_BYTES = 256 * 1024
FILE_ATTEMPTS = 3
NOTICE_AFTER = 3
ACTOR = "system:collector"
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:\d\d)", re.ASCII)


def _entry_id(entry) -> str | None:
    value = entry.get("id") if isinstance(entry, dict) else None
    if isinstance(value, str) and value.strip() and value.isprintable() and len(value) <= 128:
        return value
    return None


def _problem(entry: dict) -> str | None:
    at = entry.get("at")
    try:
        if not isinstance(at, str) or not TIMESTAMP.fullmatch(at):
            raise ValueError
        datetime.fromisoformat(at)
    except ValueError:
        return "Expected an ISO 8601 timestamp with a time zone in at."
    summary = entry.get("summary")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > HANDIN_SUMMARY_CHARS:
        return f"Expected a one-line summary of up to {HANDIN_SUMMARY_CHARS} characters."
    body = entry.get("body")
    if not isinstance(body, str) or not body.strip():
        return "Expected a nonempty text body."
    if "\0" in body:
        return "Body contains a NUL character."
    try:
        if len(body.encode()) > ENTRY_BYTES:
            return "Body exceeds the 256 KiB limit."
    except UnicodeError:
        return "Expected a UTF-8 body."
    if not isinstance(entry.get("attachments", []), list):
        return "Expected an array of attachments."
    return None


def _file_spec(origin: str, spec) -> tuple[str, str]:
    if not isinstance(spec, dict):
        raise RequestError("Invalid attachment description")
    url, mime = spec.get("url"), spec.get("type")
    if not isinstance(mime, str) or not re.fullmatch(r"[a-zA-Z0-9.+_-]{1,64}/[a-zA-Z0-9.+_-]{1,64}", mime):
        raise RequestError("Invalid media type")
    if isinstance(url, str) and url.startswith("/"):
        url = origin + url
    try:
        if diagnostics.origin_of(url) == origin:
            return url, mime
    except DiagnosticError:
        pass
    raise RequestError("Expected a direct URL on the collection origin")


def _brief(body: bytes, files: list[Attachment], notes: list[str]) -> tuple[bytes, list[Attachment]]:
    """Keep the complete text if the body and any missing-file notes won't fit."""
    suffix = ("\n\n" + "\n".join(notes)).encode() if notes else b""
    if len(body) + len(suffix) <= HANDIN_BODY_BYTES:
        return body + suffix, files
    total = len(body) + sum(len(file.data) for file in files)
    while len(files) >= handin_files.MAX_FILES or total > handin_files.MAX_TOTAL_BYTES:
        skipped = files.pop()
        total -= len(skipped.data)
        notes.append(f"Missing {skipped.name}. Hand-in limit reached.")
    files.insert(0, Attachment("full-text.txt", body))
    suffix = ("\n\nFull text attached as full-text.txt." + "".join("\n" + note for note in notes)).encode()
    prefix = body[:HANDIN_BODY_BYTES - len(suffix)].decode(errors="ignore")
    return prefix.encode() + suffix, files


def _malformed_brief(entry: dict, problem: str) -> tuple[bytes, list[Attachment]]:
    if entry.get("attachments"):
        problem += " App attachments were not collected."
    sections = [problem]
    for field in ("summary", "body"):
        value = entry.get(field)
        if isinstance(value, str) and value:
            # Preserve multiline text and unfamiliar Unicode. JSON escapes can
            # also supply NUL and unpaired surrogates that aren't safe to store.
            text = re.sub(r"[\x00\ud800-\udfff]", "\ufffd", value)
            sections.append(f"Untrusted app {field}:\n{text}")
    return _brief("\n\n".join(sections).encode(), [], [])


class _Collection:
    def __init__(self, cfg: config.Config, store: Store, name: str):
        self.home = cfg.instance_dir
        self.db_path = cfg.db_path
        self.store = store
        self.name = name
        self.spec = diagnostics.collection(cfg, name)
        self.origin = self.spec["origin"]
        self.token = self._token(cfg)

    def _token(self, cfg: config.Config) -> str | None:
        return diagnostics.token_for(cfg, self.spec["credential"]) if "credential" in self.spec else None

    def _request(self, label: str, url: str, limit: int, *, confirm: list[str] | None = None) -> bytes:
        # Never confirm a page at a new destination, or continue after revocation.
        cfg = config.load_for_server(self.home)
        if (cfg is None or cfg.db_path != self.db_path or diagnostics.collection(cfg, self.name) != self.spec
                or self._token(cfg) != self.token):
            raise DiagnosticError("Collection settings changed during this check")
        _, data = diagnostics.request(url, self.token, limit=limit, confirm=confirm, label=label)
        if self.token and self.token.encode() in data:
            raise RequestError("Response withheld because it contains a credential")
        return data

    def _page(self) -> list:
        data = self._request("Collection read", self.spec["read"], PAGE_BYTES)
        try:
            page = json.loads(data.decode())
            # JSON escapes can hide a credential echo from a byte comparison.
            echo = self.token and self.token in json.dumps(page, ensure_ascii=False)
        except (ValueError, RecursionError, OverflowError):
            raise DiagnosticError("Expected a UTF-8 JSON page") from None
        if echo:
            raise RequestError("Response withheld because it contains a credential")
        entries = page.get("entries") if isinstance(page, dict) else None
        if not isinstance(entries, list) or len(entries) > 20:
            raise DiagnosticError("Expected an entries array with at most 20 entries")
        return entries

    def _download(self, entry_id: str, attachments: list, body: bytes) -> tuple[bytes, list[Attachment]] | None:
        if not attachments:
            return _brief(body, [], [])
        # File order is fixed when published. Count failures separately so
        # waiting for one file cannot exhaust or restart another's retries.
        failures = dict(self.store.query("""
            SELECT json_extract(payload, '$.position'), count(*) FROM events
            WHERE kind='collection_file_failed' AND subject=? AND json_extract(payload, '$.entry_id')=?
            GROUP BY 1
        """, (self.name, entry_id)))
        remaining = handin_files.MAX_TOTAL_BYTES
        slots = handin_files.MAX_FILES
        if len(body) > HANDIN_BODY_BYTES:
            remaining -= len(body)
            slots -= 1
        files, notes = [], []
        retry = False
        for i, spec in enumerate(attachments[:slots], 1):
            if failures.get(i, 0) >= FILE_ATTEMPTS:
                notes.append(f"Missing attachment {i}. Repeated download failures.")
                continue
            try:
                url, mime = _file_spec(self.origin, spec)
                data = self._request("File", url, min(remaining, handin_files.MAX_FILE_BYTES))
                if not data:
                    raise RequestError("Empty response")
            except RequestError as exc:
                if exc.retryable:
                    self.store.append("collection_file_failed", subject=self.name, actor=ACTOR,
                                      payload={"entry_id": entry_id, "position": i})
                    if failures.get(i, 0) + 1 < FILE_ATTEMPTS:
                        retry = True
                        continue
                notes.append(f"Missing attachment {i}. {exc}.")
                continue
            extension = mimetypes.guess_extension(mime.lower()) or ".bin"
            files.append(Attachment(f"attachment-{i}{extension}", data, mime))
            remaining -= len(data)
        if retry:
            return None
        if len(attachments) > slots:
            notes.append(f"Missing {len(attachments) - slots} more attachments. Hand-in limit reached.")
        return _brief(body, files, notes)

    def _save(self, entry_id: str, entry: dict) -> bool:
        if handins.collected(self.store.conn, self.name, entry_id):
            return True  # Includes reviewed receipts and expired attachments.
        if problem := _problem(entry):
            summary = f"Malformed collection entry {entry_id}"
            body, files = _malformed_brief(entry, problem)
            at = None
        else:
            summary = "".join(c if c.isprintable() else "\ufffd" for c in entry["summary"])
            at = entry["at"]
            result = self._download(entry_id, entry.get("attachments", []), entry["body"].encode())
            if result is None:
                return False
            body, files = result

        source = f"{self.name} · {self.origin}"
        refs = [f"{source} · {entry_id}" + (f" · {at}" if at else "")]
        receive_handin(self.store, summary, source[:160], body, refs, [], attachments=files,
                       instance_dir=self.home, collection=self.name, entry_id=entry_id, entry_at=at)
        return True

    def drain(self) -> str | None:
        deadline = time.monotonic() + MAX_SECONDS
        deferred, confirmed = set(), set()
        problem = None
        for _ in range(MAX_PAGES):
            if time.monotonic() >= deadline:
                break
            ids = []
            for entry in self._page():
                if time.monotonic() >= deadline:
                    break
                entry_id = _entry_id(entry)
                if entry_id is None:
                    problem = "Entry without a usable id. Fix it in the app."
                elif entry_id in confirmed or entry_id in ids:
                    problem = "App repeated an entry id after confirmation or within a page."
                elif entry_id not in deferred:
                    if self._save(entry_id, entry):
                        ids.append(entry_id)
                    else:
                        deferred.add(entry_id)
            if not ids:
                break  # Empty, or only entries the app must keep for another pass.
            self._request("Confirmation", self.spec["confirm"], diagnostics.MAX_FILE, confirm=ids)
            confirmed.update(ids)
        return problem or ("Retrying an attachment on the next check" if deferred else None)


def _check(cfg: config.Config, store: Store, name: str) -> None:
    state = store.query_one("SELECT failures FROM collection_state WHERE name=?", (name,))
    failures = state[0] if state else 0
    payload = {}
    if name not in (cfg.diagnostics or {}).get("collections", []):
        if not failures:
            return
        payload["disabled"] = True  # Clear an outstanding problem without an HTTP request.
    else:
        try:
            problem = _Collection(cfg, store, name).drain()
        except DiagnosticError as exc:
            problem = str(exc)
        except (OSError, sqlite3.Error):
            problem = "Could not save a hand-in. Check local storage."
        if problem:
            payload["problem"] = problem
            if failures + 1 == NOTICE_AFTER:
                payload["notify"] = True
    store.append("collection_checked", actor=ACTOR, subject=name, payload=payload)


def run_once(cfg: config.Config, store: Store) -> None:
    names = set((cfg.diagnostics or {}).get("collections", []))
    names.update(row[0] for row in store.query("SELECT name FROM collection_state WHERE problem IS NOT NULL"))
    for name in sorted(names):
        try:
            with agents.locked(cfg.instance_dir, "collect-" + name):
                current = config.load_for_server(cfg.instance_dir)
                if current and current.db_path == cfg.db_path:
                    _check(current, store, name)
        except config.LockBusy:
            continue
