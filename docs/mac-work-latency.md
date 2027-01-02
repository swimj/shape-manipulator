# How quickly outside changes reach Work

At a **simulated 300 ms round trip**, median time from an outside commit to
Work fell from **1.68 s to 1.11 s** with live updates and from **8.33 s
to 2.04 s** with a buffered stream. Healthy updates used the same two GETs.
Faster fallback cost 17 extra snapshot reads across five stalls.

These are loopback simulations. Earlier laptop measurements showed about
287 ms per round trip. Five small HTTPS requests took 0.83–3.21 s,
sometimes over a second connecting, versus about 1 ms on the mini. Those
predate the recovery changes. We have no current overseas timings.

## Live snapshot transfer size

A redacted read of a large working project through the installed service's
live reader, with a same-length stand-in history ID, gave these JSON body
sizes. Gzip level 5 measured each section independently, so the columns
do not sum to the whole response.

| Live content | Raw bytes | Gzip bytes |
| --- | ---: | ---: |
| 17 packets | 104,719 | 32,526 |
| 10 backlog items | 12,433 | 5,425 |
| 40 events | 7,376 | 1,634 |
| 25 runs | 4,693 | 934 |
| PR stacks, tensions, lessons, steers (each empty) | 2 each | 22 each |
| Whole snapshot including keys and metadata | 129,444 | 39,847 |

Running that sample through the compact response encoder gave **39,912
bytes on first read** and **501 bytes unchanged**. Adding one simulated
activity line to the first packet in memory, without advancing the event
sequence, gave **2,724 bytes** versus 129,519 raw. These exclude HTTP
headers and transport overhead. Actual sizes depend mostly on which
packet briefs changed. The mini still builds and redacts a fresh view.

One trial with the larger fixture below, a simulated 300 ms round trip and
2 Mbit/s, transferred 44,202 bytes for the initial snapshot and 874 for an
outside proposal. Work laid it out 1.24 s after commit. The two snapshot
reads after Go totaled 1,293 bytes. This checks the real Swift and HTTP
path on loopback. Overseas performance remains unmeasured.

## When a download delays update pings

In a separate loopback experiment, the Mac received no update bytes for
16 seconds while the service kept sending pings every three seconds.
HTTP/2 put those pings behind a compressed snapshot already queued on
the same TCP connection. The Mac dropped the stream twice and cancelled
both the snapshot and the pending Inbox page each time.

| One 65-second trial per build | Shared session (`df0192d`) | Separate update session |
| --- | ---: | ---: |
| Update stream drops | 2 | 0 |
| Cancelled snapshot / notice reads | 2 / 2 | 0 / 0 |
| Background snapshots started / saved | 3 / 0 | 1 / 1 |
| Background Inbox pages started / applied | 3 / 0 | 1 / 1 |

The ordinary runner below uses HTTP/1.1. For this experiment a temporary
variant ran the same Swift Work driver against the service on Hypercorn
with HTTP/2 and a disposable loopback TLS certificate pinned in the probe.
Keep the selected project small and put the eight large proposals in a
second project (about 44,290 compressed bytes). Delay requests by 300 ms
and that project's notice reply by another 600 ms so it queues behind the
snapshot. Forward encrypted replies in order per socket, sharing one
1,800 byte/s limit in turns of up to 400 bytes after connection setup.
Count requests and ping sends at the service, cancellations and stream
drops in the client, and successful snapshot saves and final Inbox pages
in the models.

The original requests all used one client port. With a 654-byte snapshot
instead, that build had no drops in 40 seconds. Changing only the update
session gave updates their own port and eliminated drops over 42 seconds
at the original payload and shared bandwidth. This explains the simulated
silence. The overseas connection's queueing and protocol are unverified.

With the full fix, suppressing pings on the first stream forced a drop
mid-transfer. Work and Inbox used the original reads after about 27 seconds
without reissuing either one. At 1,150 bytes/s the snapshot still saved
after 42 seconds. The notice request received no data for 30 seconds,
timed out and succeeded on retry. In a separate stall test at 3,200 bytes/s,
both responses stopped after 100 bytes. Both timed out after 30 seconds,
retried 15 seconds later and succeeded.

## Outside change to Work

The same benchmark ran on `b2fb0f0` and with the service and Mac changes
on that base. Times are **median / slowest of five runs** in milliseconds
from commit to layout. Launch and commit offsets match across builds.

| Simulated path | Before | After |
| --- | ---: | ---: |
| Loopback | 1,187 / 1,729 | 560 / 964 |
| 300 ms | 1,677 / 2,070 | 1,113 / 1,518 |
| 300 ms + simulated loss | 2,837 / 3,231 | 2,326 / 2,689 |
| 300 ms + buffered stream | 8,329 / 16,001 | 2,044 / 5,427 |

**Healthy stream.** At 300 ms, the [mini](../src/shape_manipulator/client_service.py)
took a median 553 ms before and 559 ms after to notice and publish the change.
From publication to the outgoing frame, the median fell from 581 ms to
2.1 ms and the maximum from 976 ms to 6.4 ms. Each stream now wakes on
publication. The one-second timeout still checks access and catches
missed signals. Median time to apply the event on the Mac fell from
1,285 ms to 713 ms. Work then fetched the snapshot in parallel with
Inbox. The snapshot alone held up Work.

**Buffered stream.** Only headers and a blank line got through.
[Visible Work](../macos/SnapshotRefresh.swift) scheduled a read five
seconds after each successful read finished. A failed read still waits
15 seconds. The runner commits 0.05, 3.55, 7.05, 10.55 and 14.05 seconds
after initial layout. Those offsets sample different parts of each timer
cycle. A read already in flight can pick up a commit in transit. In
that case the runner reports a negative timer offset from commit.
The first change, just after a read, took 16.00 s before and 5.43 s
after. The last offset favored the longer timer (1.52 s before and
2.04 s after). Five samples give a comparison at these offsets only.

## What the faster updates cost

Healthy figures cover the outside change alone, from commit until Go.
For buffered streams we count the entire stall from launch to the
burst after the second silent drop (about 30 seconds per trial). That
includes startup, one outside change, one Go and idle time, so it counts
extra reads even when nothing changed. Totals span all five trials.

| 300 ms path | Requests before → after | Response body bytes before → after |
| --- | ---: | ---: |
| Healthy, snapshot and Inbox | 10 → 10 | 98,490 → 98,490 |
| Buffered, snapshots during stall | 20 → 37 | 350,635 → 649,691 |
| Buffered, all requests during stall | 50 → 67 | 378,060 → 677,116 |

Each healthy change also delivered one 172-byte event on the open stream,
excluding keepalives. Each buffered change reached Work via a snapshot
GET alone. The two buffered stream opens per trial each delivered one
blank byte. Uploads stayed at 1,300 bytes across the five buffered trials.
During longer quiet stalls, the five-second timer can nearly triple the
read rate when requests finish quickly. Real HTTPS connection setup could add time.

## Go and recovery with both changes

Each Go column starts at submission. At 300 ms each single Go still used
five exchanges. One POST sent 260 bytes and returned 44. Acknowledgement
and stream delivery each triggered snapshot and Inbox GETs (18,076 +
1,739 bytes per pair). Simulated loss added a receipt-only POST.

| Median / slowest ms | Go → Queued | Go → acknowledgement | Go → fresh Work |
| --- | ---: | ---: | ---: |
| Loopback | 7 / 30 | 10 / 35 | 25 / 53 |
| 300 ms | 18 / 21 | 325 / 332 | 718 / 751 |
| 300 ms + simulated loss | 22 / 28 | 646 / 657 | 1,664 / 1,684 |
| 300 ms + buffered stream | 23 / 68 | 337 / 404 | 749 / 821 |

We then queued eight Go decisions together. On the buffered path we
waited for the second silent disconnect first. We stopped injecting
faults once all eight POSTs reached the wrapper. Controls use that same
point. Peak concurrency excludes the open subscription.

| Median / slowest ms | Burst → last ack | Burst → fresh Work | Peak requests | Restore → last response |
| --- | ---: | ---: | ---: | ---: |
| Loopback control | 76 / 103 | 112 / 128 | 5 | 794 / 817 |
| 300 ms control | 688 / 744 | 785 / 1,172 | 5 | 1,228 / 1,284 |
| Loss → 300 ms | 1,287 / 1,321 | 1,390 / 1,434 | 5 | 1,422 / 1,432 |
| Buffered → 300 ms | 722 / 828 | 813 / 1,247 | 6 | 5,624 / 5,679 |

There was no sustained congestion in this test. After loss, eight receipt
lookups doubled the POST count. The 10 follow-up snapshots took a median
390 ms versus 389 ms for 15 control snapshots. After buffering, live
updates resumed in 5.21 s median. A narrower link or more projects could
behave differently.

## Recent use on a paired Mac

Use the [connections diagnostic](diagnostics.md#paired-mac-timings) on the
mini first. Allow a three-minute upload cycle. A backlog comes in after
reconnection, so check raw `entry.time` (Mac Unix milliseconds) to see when
the activity occurred. Never use its difference from `received` (mini Unix
seconds) as a latency measurement.

For each device and version pair, `mean_network_ms` estimates elapsed
request time less mini time. It **includes** setup. For example, 800 ms
network with 300 ms setup and 200 ms mini means about 1,000 ms overall
when all three cover the same requests. Reused connections contribute
zero setup. Each mean omits its own unknowns and is null without samples.
Missing or excessive mini time makes network unknown. In raw results use
`entry.milliseconds` and `entry.timing.mini.total` for that subtraction.
Inspect `timing.link` and the mini breakdown below for individual delays.

Failures without a version header and older services have unknown service
version. Stream state and Work observations use the last version seen in
the current connection. Uploads capture stream opens before late metrics
may be available. For sign-in or those late metrics use the local copy.

## A few minutes on the distant laptop

1. In service mode, keep Work active on one quiet project. Note local
   times for a known outside change and its appearance. If still stale
   after 20 seconds press ⌘R and note the Updated time.
2. Try ⌘R after 10 seconds idle, then twice more as each read finishes.
   Choose **Preferences → Copy Connection Log**, then Cancel.
3. Match the times to `read snapshot`, `work change` and `updates` lines.
   An action such as `action go` and a follow-up `receipt go` are separate
   requests. A timeout leaves the outcome of the action open until the
   receipt comes back. Repeated `dropped silent` entries with `bytes, no events`
   alongside quick reads point to stream trouble.

Read one request at a time. The numbers below are illustrative milliseconds.

| What you see | Where to look |
| --- | --- |
| New connection, connect 2,400 of 3,000 | Connection setup, including TLS |
| Reused, first byte 2,800, mini 100 | A slow round trip or buffering on the path |
| Reused, transfer 3,000, mini 80 | Response transfer |
| Mini 4,000, sm wait 3,800 | A busy worker, project writer or other sm work |
| Mini 12,000, GitHub/Git 11,500 | Git operations or live PR checks |
| Mini 3,000, processing 2,900 | Work inside the service outside the measured waits |

**First byte** runs from the end of sending to the start of the reply.
It overlaps the mini’s work. Only the three parts inside **mini** add up
to that total. **Network** subtracts mini time from total request time,
so it can include scheduling on the Mac, uploads and proxy delays. Proxy
use alone doesn’t establish a cause. Missing metrics appear as unknown.
Stream opens can gain connection details when the stream closes.
A Chief message measures delivery through acknowledgement, excluding
the time Chief spends answering.

**Work change** estimates the age of the newest recent event outside app
actions when visible Work applies it. The mini measures age on its own
clock. The Mac adds response transfer and time to apply the snapshot.
This misses travel to the first byte and physical display time. A batch
can include older changes. A high age after being offline can accompany
a fast request and never triggers a slow-request hint.

The [local log](../macos/ConnectionLog.swift) holds 600 events. At the
buffered trial rate of 67 requests in about 150 seconds, 200 rows would
cover under eight minutes before stream events and change ages. The larger
limit allows about 22 minutes at that request rate, less during bursts or
with more projects. Copy it soon after a slowdown.

## Reproduce on a Mac

From the checkout with uv and Swift command line tools, allow about seven minutes.

```sh
UV_CACHE_DIR="$PWD/dist/uv-cache" uv run --frozen python ops/measure-mac-work.py
```

The [runner](../ops/measure-mac-work.py) uses a fresh project with eight
14,500-character proposals sampled from different parts of the spec, a disposable
device and the real Uvicorn service per trial.
The earlier timing tables used eight 1 KiB proposals. The runner now counts
compressed bytes before decoding responses for timing. Worker wakes are disabled.
The [driver](../ops/mac-work.swift) runs the
optimized Swift client with temporary storage, in-memory credentials
and production timeouts. A shared monotonic clock times the ninth proposal
from commit and Go from `decide` to hidden SwiftUI layout. Physical display
is unmeasured. Launch and commit offsets vary across runs.

All paths use loopback HTTP. For distant paths the wrapper adds 150 ms
each way and shares 2 Mbit/s among ordinary response bodies. Simulated
loss adds 600 ms to change frames and snapshots and substitutes an empty
502 for each committed Go reply.

Counts are HTTP exchanges and body bytes, excluding headers. A repeated
client port indicates reuse. This models delays and lost replies at the
application layer. Real packet loss, DNS, TCP/TLS setup, VPN routing,
proxy buffering, larger projects and concurrent Chief traffic remain unmeasured.
