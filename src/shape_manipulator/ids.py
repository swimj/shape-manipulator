"""Typed ids: a prefix and 26 Crockford base32 characters."""

from __future__ import annotations

import os
import time

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
PREFIXES = ("itm", "pkt", "ten", "run", "hin", "cand", "arc")


def ulid(ts_ms: int | None = None) -> str:
    """A 26-char ULID: 48-bit millisecond timestamp then 80 random bits."""
    if ts_ms is None:
        ts_ms = time.time_ns() // 1_000_000
    value = (ts_ms & ((1 << 48) - 1)) << 80 | int.from_bytes(os.urandom(10), "big")
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def new_id(prefix: str) -> str:
    if prefix not in PREFIXES:
        raise ValueError(f"unknown id prefix {prefix!r}")
    return f"{prefix}_{ulid()}"


def prefix_of(id_: str) -> str:
    return id_.split("_", 1)[0]


def short_handle(id_: str, taken: set[str] | frozenset[str]) -> str:
    """The shortest tail of an id's random part, at least two characters, not in `taken`.

    Handles are lowercase and never reused, so a handle seen anywhere names one thing
    for good. A collision lengthens the new handle; existing handles never change.
    """
    body = id_.split("_", 1)[-1].lower()
    candidates = [body[-length:] for length in range(2, len(body) + 1)] or [body]
    for handle in candidates + [id_.lower()]:
        if handle not in taken:
            return handle
    n = 2  # only ids not made by new_id (tests, hand-written events) can get here
    while f"{id_.lower()}-{n}" in taken:
        n += 1
    return f"{id_.lower()}-{n}"


def is_handle(value: str) -> bool:
    """A string shaped like a handle: 2-26 lowercase Crockford base32 characters."""
    return 2 <= len(value) <= 26 and all(c in _CROCKFORD.lower() for c in value)
