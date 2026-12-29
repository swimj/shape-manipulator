"""Optional native request diagnostics. Never retain request or response data."""

from __future__ import annotations

import time
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime
from typing import Literal

from starlette.concurrency import run_in_threadpool

# The worker pool copies context. Each request awaits one worker at a time.
_current: ContextVar[Timing | None] = ContextVar("client_timing", default=None)


class Timing:
    def __init__(self):
        self.start = time.monotonic_ns()
        self.sm = self.git = self.upload = 0
        self.changed: float | None = None

    def header(self) -> str:
        total = max(0, (time.monotonic_ns() - self.start - self.upload) // 1_000_000)
        sm = min(total, self.sm // 1_000_000)
        git = min(total - sm, self.git // 1_000_000)
        result = (f"mini;dur={total}, sm;dur={sm}, git;dur={git}, "
                  f"processing;dur={total - sm - git}")
        if self.changed is not None:
            result += f", age;dur={max(0, int((time.time() - self.changed) * 1000))}"
        return result


@contextmanager
def request():
    timing = Timing()
    token = _current.set(timing)
    try:
        yield timing
    finally:
        _current.reset(token)


def snapshot(events: list[dict]) -> None:
    # Use exactly the snapshot's recent events, never a second read of a
    # potentially newer store. App decisions share an actor across devices.
    if timing := _current.get():
        with suppress(Exception):
            event = next(row for row in events if row["actor"] != "human:app")
            timing.changed = datetime.fromisoformat(event["ts"]).timestamp()


@contextmanager
def measure(part: Literal["sm", "git", "upload"]):
    timing = _current.get()
    if timing is None:
        yield
        return
    start = time.monotonic_ns()
    try:
        yield
    finally:
        elapsed = time.monotonic_ns() - start
        setattr(timing, part, getattr(timing, part) + elapsed)


# Charge only acquisition, including a failed attempt, never time holding a lock.
@contextmanager
def acquire(lock):
    with ExitStack() as stack:
        with measure("sm"):
            value = stack.enter_context(lock)
        yield value


@asynccontextmanager
async def queue(lock):
    async with AsyncExitStack() as stack:
        with measure("sm"):
            await stack.enter_async_context(lock)
        yield


async def worker(call, *args, **kwargs):
    """Count pool saturation up to the instant a worker starts."""
    start = time.monotonic_ns()

    def run():
        if timing := _current.get():
            timing.sm += time.monotonic_ns() - start
        return call(*args, **kwargs)

    return await run_in_threadpool(run)
