# Why Work can lag behind the mini

**First, wake the stream when the mini publishes a change.** In the median
300 ms trial, two polls accounted for 1.15 of the 1.72 seconds Work took
to update. With the stream buffered, the fallback timer dominated.

**Earlier laptop measurements** showed about 287 ms per round trip. Five
small HTTPS requests took 0.83–3.21 s, sometimes over a second connecting,
versus about 1 ms on the mini. Those predate the recovery changes. We have
no current overseas timings.

## Simulated journeys

Measured on main at `04d64ff61e9a35fa086652ab0fed7fece7d32469`. Figures are
**median / slowest of five runs**, in milliseconds, from commit or submission.
Each Go column starts at the same instant.

| Path | Outside change → Work | Go → Queued | Go → acknowledgement | Go → fresh Work |
| --- | ---: | ---: | ---: | ---: |
| Loopback | 1,094 / 1,693 | 23 / 24 | 27 / 28 | 39 / 44 |
| 300 ms | 1,719 / 2,118 | 23 / 27 | 335 / 342 | 760 / 772 |
| 300 ms + simulated loss | 2,922 / 3,295 | 25 / 30 | 649 / 660 | 1,660 / 1,687 |
| 300 ms + buffered stream | 8,444 / 15,400 | 27 / 28 | 339 / 344 | 753 / 760 |

**Outside change.** In the median 300 ms trial, the
[observer](../src/shape_manipulator/client_service.py#L311) took 960 ms
to notice and publish the commit. The [stream](../src/shape_manipulator/client_service.py#L239)
checked 193 ms later. Both poll once a second. One-way delivery took
151 ms, so the Mac learned of the change after 1.30 s.

The 172-byte event carried the new sequence. Work and Inbox fetched
17,958 and 1,740 bytes in parallel on reused connections. Only the snapshot
held up Work. Scheduling took 12 ms, round trip and transfer 374 ms,
service work 17 ms and decoding through layout 13 ms. Simulated loss
raised median event age to 1.90 s and snapshot time from 393 to 996 ms.

**Buffered stream.** Only headers and a blank line got through. The
[fallback](../macos/SnapshotRefresh.swift#L237) fetched Work alone about
15 seconds after the previous read. Committing just after that read gave
15.40 s of lag, versus 1.46 s when committing 14 s later. All five
fallback GETs opened new connections. Real HTTPS setup could add time.

**Go.** At 300 ms the [local save](../macos/ClientService.swift#L951)
took a median 2 ms, allowing Work to predict Queued. Acknowledgement took
335 ms (about 302 on the link, 11 on the mini, 22 on the client).
A second round trip fetched Work through the confirmed sequence.

Each single Go at 300 ms used five exchanges on reused connections.
One POST sent 260 bytes and returned 44. Both [acknowledgement](../macos/ShapeMonitor.swift#L704)
and [stream delivery](../macos/ShapeMonitor.swift#L783) triggered parallel
snapshot and Inbox GETs (18,076 + 1,739 bytes per pair). A lost reply
added a receipt-only POST.

## Does recovery keep the link congested?

**No sustained congestion in this test. The overseas case remains open.**
We queued eight Go decisions together. On the buffered path we waited
for the second silent disconnect first. We stopped injecting faults once
all eight POSTs reached the wrapper. Controls use that same point.
Peak concurrency excludes the open subscription.

| Five runs per path, median / max ms | Burst → last ack | Burst → fresh Work | Peak requests | Restore → last response |
| --- | ---: | ---: | ---: | ---: |
| Loopback control | 107 / 156 | 113 / 170 | 5 | 783 / 1,787 |
| 300 ms control | 684 / 693 | 786 / 1,174 | 5 | 1,496 / 2,493 |
| Loss → 300 ms | 1,309 / 1,395 | 1,410 / 1,449 | 5 | 1,442 / 2,284 |
| Buffered → 300 ms | 697 / 704 | 808 / 1,157 | 6 | 5,494 / 5,674 |

After loss, eight receipt lookups doubled the POST count and delayed
acknowledgements. The 12 follow-up snapshots took a median 394 ms versus
395 ms for 17 control snapshots. Across bursts the longest wait in the
shared response queue was 76.2 ms.

After buffering, reads worked while the stream waited out its
[five-second retry delay](../macos/ConnectionLog.swift#L146). Live updates
resumed in 5.09 s median. The next outside change took 1.87 s versus
1.88 s in the 300 ms control. A narrower link or more projects could
behave differently.

## Recommendations in order, with estimated gains

1. **Wake stream readers on publication.** Save about half a second
   (second poll median 552 ms, max 992 ms at 300 ms). Retain timed access
   checks and replay to cover revocation and missed wakeups.
2. **Poll visible Work every five seconds while streams stall but reads
   succeed.** With evenly timed changes, save five seconds on average
   and ten at worst. Snapshot traffic could triple. Back off on read failures.
3. **Skip redundant reads after confirmation.** Save up to two GETs
   and 20 KB per Go here, with little gain on first display. Equal sequences
   can hide settings changes. Verify history, settings and both views'
   coverage first.

## A few minutes on the distant laptop

1. In service mode, keep Work active on one quiet project. Note local
   times for a known outside change and its appearance. If still stale
   after 20 seconds press ⌘R and note the Updated time.
2. Try ⌘R after 10 seconds idle, then twice more as each read finishes.
   Choose **Preferences → Copy Connection Log**, then Cancel.
3. Match times to `read snapshot ok in … ms` and `updates` lines.
   Repeated `dropped silent` entries with `bytes, no events` alongside fast
   reads point to stream trouble. Slow manual reads implicate the request path.
   A penalty only after idle warrants measuring connection setup. The
   [log](../macos/ConnectionLog.swift#L108) omits project IDs, individual
   stream event arrivals, POSTs and handshake timings.

## Reproduce on a Mac

From the checkout with uv and Swift command line tools, allow about seven minutes.

```sh
UV_CACHE_DIR="$PWD/dist/uv-cache" uv run --frozen python ops/measure-mac-work.py
```

The [runner](../ops/measure-mac-work.py) uses a fresh project with eight
1 KiB proposals, a disposable device and the real Uvicorn service per trial.
Worker wakes are disabled. The [driver](../ops/mac-work.swift) runs the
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
