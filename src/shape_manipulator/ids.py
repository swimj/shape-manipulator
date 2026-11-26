"""Prefixed ULIDs: `itm_`, `pkt_`, `ten_`, `run_` + 26 Crockford base32 chars."""

from __future__ import annotations

import os
import time

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
PREFIXES = ("itm", "pkt", "ten", "run")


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
