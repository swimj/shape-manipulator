"""Compact, history-bound live reads. Keep fingerprints only on the mini."""

import gzip
import hashlib
import re
import threading

from starlette.responses import JSONResponse, Response

from .store import dumps


def response(data: dict, headers: dict, encodings: str) -> Response:
    plain = JSONResponse(data, headers={**headers, "Vary": "Accept-Encoding"})
    if len(plain.body) < 1024:
        return plain
    for entry in encodings.lower().split(","):
        match = re.fullmatch(r"gzip(?:\s*;\s*q=(0(?:\.\d{0,3})?|1(?:\.0{0,3})?))?", entry.strip())
        if match and float(match[1] or 1):
            compressed = gzip.compress(plain.body, compresslevel=5, mtime=0)
            if len(compressed) < len(plain.body):
                return Response(compressed, media_type="application/json",
                                headers={**headers, "Vary": "Accept-Encoding", "Content-Encoding": "gzip"})
            break
    return plain


def _digest(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


class Snapshots:
    def __init__(self):
        self._lock = threading.Lock()
        self._bases = {}

    def refresh(self, name: str, data: dict, base: str) -> dict:
        # Always send scalars (including history and expiry). Omitted optional
        # keys disappear because the client builds from this response.
        packets = data["packets"]
        fingerprints = [_digest(packet) for packet in packets]
        sections = {key: _digest(value) for key, value in data.items()
                    if isinstance(value, (list, dict)) and key not in ("packets", "backlog")}
        backlog = data["backlog"]
        sections["backlog"] = _digest([dict(item, age_hours=None) for item in backlog])
        identity = (name, data["history_id"])
        token = _digest([identity, sections, fingerprints])
        with self._lock:
            previous = self._bases.get(base)
            self._bases[token] = (identity, sections, fingerprints)
            if len(self._bases) > 128:
                del self._bases[next(iter(self._bases))]

        info = {"token": token}
        result = {**data, "_refresh": info}
        if previous and previous[0] == identity:
            _, old_sections, old_packets = previous
            old_indexes = {digest: i for i, digest in enumerate(old_packets)}
            info["base"] = base
            info["reuse"] = [key for key, digest in sections.items() if old_sections.get(key) == digest]
            for key in info["reuse"]:
                del result[key]
            if "backlog" in info["reuse"]:
                info["ages"] = [item["age_hours"] for item in backlog]
            result["packets"] = [old_indexes.get(digest, packets[i]) for i, digest in enumerate(fingerprints)]
        return result
