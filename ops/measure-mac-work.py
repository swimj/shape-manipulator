"""Time the Mac Work view against an isolated client service. See docs/mac-work-latency.md."""

import asyncio
import gzip
import json
import os
import platform
import socket
import subprocess
import tempfile
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from time import CLOCK_UPTIME_RAW, clock_gettime
from unittest.mock import patch

import uvicorn

ROOT = Path(__file__).resolve().parents[1]


def now():
    # Same monotonic clock in both processes, independent of wall-clock adjustments.
    return clock_gettime(CLOCK_UPTIME_RAW)


def build(directory):
    # Enable loopback and disable real SSH with SM_CLIENT_TESTS, but restore
    # the production POST timeout and include the actual views in this build.
    def edit(source, before, after):
        if source.count(before) != 1:
            raise RuntimeError(f"Recheck Work instrumentation at {before!r}")
        return source.replace(before, after)

    mac = ROOT / "macos"
    service = edit((mac / "ClientService.swift").read_text(),
                   "#if SM_CLIENT_TESTS\n            request.timeoutInterval = 1",
                   "#if false\n            request.timeoutInterval = 1")
    (directory / "ClientService.swift").write_text(service)
    app = edit((mac / "ShapeMonitor.swift").read_text(), "#if !SM_CLIENT_TESTS", "#if true")
    app = edit(app, "@main\nstruct ShapeMonitor", "struct ShapeMonitor")
    app = edit(app, "inbox.snapshot(next, for: selected)",
               'mark("model", next.through_seq)\n            inbox.snapshot(next, for: selected)')
    work = "                    chiefs.chat(for: connection).discuss(packet)\n                }"
    app = edit(app, work, work + ".background(WorkMarker(snapshot: snapshot))")
    timer = "refresh(discoverProjects: !service, views: !service)"
    app = edit(app, timer, 'mark("timer")\n        ' + timer)
    fixture = (ROOT / "tests/client_fixture.swift").read_text()
    driver = Path(__file__).with_name("mac-work.swift").read_text()
    (directory / "ShapeMonitor.swift").write_text("\n".join([app, fixture, driver]))
    sources = [directory / path.name if (directory / path.name).exists() else path for path in sorted(mac.glob("*.swift"))
               if path.name != "Tangram.swift"]
    binary = directory / "WorkProbe"
    subprocess.run(["xcrun", "swiftc", "-parse-as-library", "-O", "-D", "SM_CLIENT_TESTS",
                    "-target", platform.machine() + "-apple-macosx14.0", "-module-cache-path", directory / "modules",
                    "-j", "4", *sources, "-o", binary], check=True)
    return binary


@dataclass
class Request:
    kind: str
    start: float
    port: int
    reused: bool
    enter: float = 0
    ready: float = 0
    end: float = 0
    up: int = 0
    down: int = 0
    seq: int = 0
    lost: bool = False
    queue: float = 0


@dataclass
class Frame:
    kind: str
    start: float
    size: int
    seq: int
    end: float = 0


class Link:
    """Shape HTTP bodies outside the real router, including a shared reply queue."""

    def __init__(self, app, mode):
        self.app = app
        self.delay = 0 if mode == "fast" else .150
        self.loss = mode == "loss"
        self.flow = asyncio.Event()
        if mode != "held":
            self.flow.set()
        self.free = 0
        self.requests = []
        self.frames = []

    async def outbound(self, size, stall=False):
        # FIFO at 2 Mbit/s on distant links, then propagation. Only the affected
        # flow pays the extra wait for a simulated retransmission.
        if not self.delay:
            return 0
        at = now()
        queued = max(0, self.free - at)
        self.free = at + queued + size / 250_000
        await asyncio.sleep(self.free - at + self.delay + (.600 if stall else 0))
        return queued

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        port = scope["client"][1]
        kind = scope["path"].split("/")[-1]
        headers = dict(scope["headers"])
        if headers.get(b"x-sm-replay") == b"1":
            kind = "receipt"
        req = Request(kind, now(), port, any(r.port == port for r in self.requests))
        req.lost = self.loss and kind == "decision"
        self.requests.append(req)
        req.up = int(headers.get(b"content-length", 0))
        await asyncio.sleep(self.delay)
        req.enter = now()
        if kind == "updates":
            return await self.stream(req, scope, receive, send)

        compressed = False

        async def response(message):
            nonlocal compressed
            if message["type"] == "http.response.start":
                assert message["status"] == 200, (kind, message["status"])
                compressed = dict(message["headers"]).get(b"content-encoding") == b"gzip"
                req.ready = now()
                req.down = int(dict(message["headers"])[b"content-length"])
                req.queue = await self.outbound(req.down, self.loss and kind == "snapshot")
                if req.lost:  # Lose a committed POST reply. Only the gateway error reaches the client.
                    message = dict(message, status=502, headers=[(b"content-length", b"0")])
            else:
                body = message["body"]
                assert len(body) == req.down
                data = json.loads(gzip.decompress(body) if compressed else body)
                req.seq = data.get("through_seq", data.get("seq", 0))
                if req.lost:
                    message = dict(message, body=b"")
            await send(message)
            req.end = now()

        await self.app(scope, receive, response)

    async def stream(self, req, scope, receive, send):
        # Drain independently so the link cannot change the mini's poll period.
        frames = asyncio.Queue()

        async def buffer(message):
            if message["type"] == "http.response.start":
                assert message["status"] == 200
                req.ready = now()
                frames.put_nowait((message, None))
                return
            body = message["body"]
            fields = dict(line.split(b": ", 1) for line in body.splitlines() if b": " in line)
            kind = fields.get(b"event", b"ping").decode()
            seq = json.loads(fields[b"data"])[0]["through_seq"] if kind == "changes" else 0
            frame = Frame(kind, now(), len(body), seq)
            self.frames.append(frame)
            frames.put_nowait((message, frame))

        async def forward():
            message, _ = await frames.get()
            await asyncio.sleep(self.delay)
            await send(message)
            if not self.flow.is_set():
                # Flush headers and a blank line, then hold every frame, even pings.
                await send({"type": "http.response.body", "body": b"\n", "more_body": True})
                req.down = 1
            req.end = now()
            await self.flow.wait()
            while True:
                message, frame = await frames.get()
                stall = self.loss and frame.kind == "changes"
                # Frames generated during opening/replay can travel together.
                await asyncio.sleep(max(0, frame.start + self.delay + (.600 if stall else 0) - now()))
                await send(message)
                frame.end = now()

        async with asyncio.TaskGroup() as group:
            wire = group.create_task(forward())
            try:
                await self.app(scope, receive, buffer)
            finally:
                wire.cancel()


def propose(store, name, brief="x" * 1024):
    return store.append("packet_proposed", actor="shaper", subject="pkt_" + name,
                        payload={"handle": name, "title": "Work " + name, "body_md": brief}).seq


async def run_trial(binary, directory, mode, i):
    # Isolate both halves before importing sm. No launchd, agent or real account.
    os.environ.update(HOME=str(directory), CFFIXED_USER_HOME=str(directory),
                      CODEX_HOME=str(directory / "codex"), SM_ROOT=str(directory / "instances"))
    from shape_manipulator import agents, client_service, client_store, config
    from shape_manipulator.store import Store

    cfg, _ = config.init(config.root() / "demo/config.toml", project_name="demo", port=8855)
    registry = client_store.ClientStore()
    device = registry.exchange(registry.pair("Fixture"))
    if not registry.set_write(device["device_id"], True):
        raise RuntimeError("Could not grant fixture write access")
    scans = []
    observe = client_store.ClientStore.observe

    def record(store, positions):
        changed = observe(store, positions)
        scans.append((now(), positions["demo"]["through_seq"]))
        return changed

    with (closing(Store(cfg.db_path)) as db, socket.socket() as sock,
          patch.object(client_store.ClientStore, "observe", record), patch.object(agents, "wake_after", lambda *_: None)):
        # Different prose in each brief so gzip sees realistic redundancy.
        prose = (ROOT / "docs/spec.md").read_text()
        for j in range(8):
            propose(db, f"batch{j}", prose[j * 14500:(j + 1) * 14500])
        sock.bind(("127.0.0.1", 0))
        bind = client_service.Settings(port=sock.getsockname()[1])
        link = Link(client_service.application(bind), mode)
        server = uvicorn.Server(uvicorn.Config(link, http="h11", ws="none", proxy_headers=False,
                                              access_log=False, log_level="error", timeout_graceful_shutdown=1))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("service failed to start")
                await asyncio.sleep(.01)
            await asyncio.sleep(i * .2)
            with (directory / "client.log").open("w") as log:
                client = await asyncio.create_subprocess_exec(binary, cwd=directory, stderr=log,
                                                              stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
            try:
                for value in (f"http://127.0.0.1:{bind.port}", device["device_id"], device["token"], registry.mini_id):
                    client.stdin.write((value + "\n").encode())
                async with asyncio.timeout(70):
                    return await measure(client, link, db, scans, mode, i)
            finally:
                if client.returncode is None:
                    client.kill()
                await client.wait()
        finally:
            server.should_exit = True
            await task


async def measure(client, link, db, scans, mode, i):
    events = defaultdict(list)

    async def read():
        while line := await client.stdout.readline():
            at, event, *args = line.split()
            events[event.decode()].append((float(at), tuple(map(int, args))))

    def work(seq, queued, count):
        return next((at for at, values in events["work"] if values[0] >= seq and values[1:] == (queued, count)), None)

    async def until(condition):
        while not (result := condition()):
            if reader.done():
                await reader
                raise RuntimeError("Work client stopped")
            await asyncio.sleep(.005)
        return result

    async def settle(seq, held=False):
        # Include the reads triggered later by the stream, even if an ack
        # already refreshed Work. Don't use this quiet period in the timings.
        if not held:
            await until(lambda: any(f.end and now() - f.end > .15 and f.seq >= seq for f in link.frames))
        await until(lambda: all(r.end and now() - r.end > .15 for r in link.requests))

    def send(targets):
        client.stdin.write((" ".join(targets) + "\n").encode())

    reader = asyncio.create_task(read())
    try:
        initial = db.max_seq()
        await until(lambda: work(initial, 0, 8))
        held = mode == "held"
        if held:
            await asyncio.sleep(.05 + 3.5 * i)  # Keep commit offsets fixed across fallback intervals.
        else:
            await until(lambda: events["live"])
            # Vary commit phase within the observer interval independently
            # of launch so the same trials also exercise polling servers.
            delay = (.25, .85, .45, .05, .65)[i]
            await asyncio.sleep((delay - (now() - scans[-1][0])) % 1)

        seq = propose(db, "single")
        commit = now()
        await until(lambda: work(seq, 0, 9))
        await settle(seq, held)
        send(["single"])
        await until(lambda: events["ack"])
        (_, (ack_seq,)), = events["ack"]
        await until(lambda: work(ack_seq, 1, 9))
        await settle(ack_seq, held)
        pause = now()

        if held:
            # Restore during the second stall's backoff, with a burst in flight.
            await until(lambda: len(events["drop"]) >= 2)
            await asyncio.sleep(.1)
        send([f"batch{j}" for j in range(8)])
        await until(lambda: sum(r.kind == "decision" for r in link.requests) == 9)
        restore = now()
        link.loss = False
        link.flow.set()
        await until(lambda: len(events["ack"]) == 9)
        last = max(seq for _, (seq,) in events["ack"])
        await until(lambda: work(last, 9, 9))
        await until(lambda: len(events["live"]) > 0)
        await settle(last)

        after_seq = propose(db, "normal")
        probe = now()
        await until(lambda: work(after_seq, 9, 10))
        await settle(after_seq)
        print(f"\n{mode} run {i+1} (ms)")
        return report(link, scans, events, commit, pause, restore, probe)
    finally:
        reader.cancel()


def peak(calls):
    # Count the stream handshake, not the idle long-lived subscription.
    return max((sum(r.start <= c.start < r.end for r in calls) for c in calls), default=0)


def traffic(link, step, start, stop):
    calls = [r for r in link.requests if start <= r.start < stop]
    frames = [f for f in link.frames if start <= f.start < stop]
    if not calls and not frames:
        return
    parts = []
    for kind in sorted({r.kind for r in calls}):
        rows = [r for r in calls if r.kind == kind]
        up = sum(r.up for r in rows)
        down = sum(r.down for r in rows if not r.lost)
        parts.append(f"{kind} {len(rows)}({sum(r.reused for r in rows)}) {up}/{down}")
    for kind in sorted({f.kind for f in frames}):
        rows = [f for f in frames if f.kind == kind]
        parts.append(f"SSE-{kind} {sum(bool(f.end) for f in rows)}/{len(rows)} "
                     f"{sum(f.size for f in rows if f.end)}/{sum(f.size for f in rows)}")
    print(f"  {step:8} peak {peak(calls)}  " + "  ".join(parts))


def ms(seconds):
    return round(1000 * seconds, 1)


def report(link, scans, events, commit, pause, restore, probe):
    def times(name):
        return [at for at, _ in events[name]]

    def view(seq):
        return next(t for t, values in events["work"] if values[0] == seq)

    def snapshot(target):
        req = next(r for r in link.requests if r.kind == "snapshot" and r.seq == target)
        model = next(t for t, args in events["model"] if args == (target,))
        return req.start, (f"GET net {ms(req.enter-req.start+req.end-req.ready)} mini {ms(req.ready-req.enter)} "
                           f"decode+apply {ms(model-req.end)} layout {ms(view(target)-model)}")

    submit, batch = times("submit")
    ack, (ack_seq,) = events["ack"][0]
    first = next(t for t, values in events["work"] if values[1] == 1)
    seq = next(values[0] for t, values in events["work"] if commit <= t < submit)
    outside = view(seq)
    action = view(ack_seq)
    burst = view(max(s for _, (s,) in events["ack"]))
    normal = next(t for t, values in events["work"] if t > probe and values[2] == 10)
    scan = next(t for t, through in scans if through >= seq)
    start, parts = snapshot(seq)
    # A fallback already in flight can see a commit during propagation.
    # Match the last timer before this GET, even if it preceded the commit.
    timer = next((t for t in reversed(times("timer")) if t <= start), None)
    if timer is not None:
        assert not any(f.end and f.seq and f.end < start for f in link.frames)
        trigger = f"fallback {ms(timer-commit)} (scan by {ms(scan-commit)}) dispatch {ms(start-timer)}"
    else:
        frame = next(f for f in link.frames if f.seq == seq)
        trigger = (f"scan {ms(scan-commit)} publish to frame {ms(frame.start-scan)} SSE net {ms(frame.end-frame.start)} "
                   f"dispatch {ms(start-frame.end)}")
        print(f"  Stream   change applied {ms(times('changes')[0]-commit)} after commit")
    print(f"  External {ms(outside-commit)} = {trigger} {parts}")
    start, parts = snapshot(ack_seq)
    posts = [r for r in link.requests if r.kind in ("decision", "receipt") and r.start < ack]
    service = sum(r.ready - r.enter for r in posts)
    elapsed = sum(r.end - r.start for r in posts)
    print(f"  Go       {ms(action-submit)} = ack {ms(ack-submit)} (net {ms(elapsed-service)} mini {ms(service)} "
          f"client {ms(ack-submit-elapsed)}) to GET {ms(start-ack)} {parts}")
    print(f"  Local    saved {ms(times('saved')[0]-submit)} Queued {ms(first-submit)}")
    traffic(link, "warm", 0, commit)
    traffic(link, "external", commit, submit)
    traffic(link, "Go", submit, pause)
    traffic(link, "idle", pause, batch)
    traffic(link, "burst", batch, probe)
    traffic(link, "probe", probe, float("inf"))

    calls = [r for r in link.requests if batch <= r.start < probe]
    end = max(r.end for r in calls)
    live = max(0, times("live")[-1] - restore)
    pending = sum(r.start <= restore < r.end for r in calls)
    following = [r for r in calls if r.start >= restore]
    snapshots = [ms(r.end - r.start) for r in following if r.kind == "snapshot"]
    check = next(r for r in link.requests if r.start >= probe and r.kind == "snapshot")
    retries = sum(r.kind == "receipt" for r in calls)
    assert retries == sum(r.lost for r in calls)
    print(f"  Burst    last ack {ms(times('ack')[-1]-batch)} Work {ms(burst-batch)} "
          f"restore at {ms(restore-batch)} ({pending} active)")
    print(f"  After    {len(following)} more calls incl {sum(r.kind == 'receipt' for r in following)} receipts, "
          f"snapshot ms {snapshots}, probe GET {ms(check.end-check.start)}")
    print(f"  Restore  peak {peak(calls)} max FIFO wait {ms(max(r.queue for r in calls))} "
          f"drops {len(times('drop'))} live +{ms(live)} last HTTP +{ms(end-restore)} "
          f"then external {ms(normal-probe)}", flush=True)
    return [outside-commit, first-submit, ack-submit, action-submit, times("ack")[-1]-batch,
            burst-batch, live, end-restore, normal-probe]


def main():
    for key in list(os.environ):
        if key.startswith(("SM_", "_SM_", "CODEX_")):
            del os.environ[key]
    print("HTTP calls(reused) body bytes up/down. SSE frames delivered/generated and bytes delivered/generated.", flush=True)
    with tempfile.TemporaryDirectory(prefix="sm-work-") as tmp:
        root = Path(tmp).resolve()
        binary = build(root)
        results = {}
        for mode in ("fast", "distant", "loss", "held"):
            results[mode] = []
            for i in range(5):
                home = root / f"{mode}-{i}"
                home.mkdir()
                results[mode].append(asyncio.run(run_trial(binary, home, mode, i)))
    print("\nMedian/maximum ms, n=5 per row")
    print("path       external     Queued        ack         Work    burstAck  burstWork    liveAgain   lastHTTP    probe")
    for mode, rows in results.items():
        print(f"{mode:8}" + "".join(f"{round(ms(median(col))):5}/{round(ms(max(col))):<5}" for col in zip(*rows)))


if __name__ == "__main__":
    main()
