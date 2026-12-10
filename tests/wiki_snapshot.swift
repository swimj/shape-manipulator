// Executed by macos/check.sh with the app's snapshot reader and cache.
let liveFields: [String: Any] = ["version": 1, "project": "demo", "through_seq": 8,
                                 "packets": [], "events": [], "runs": [], "tensions": []]
let page = ["path": "index.md", "content": "Welcome"]
let patch: [String: Any] = ["seq": 4, "ts": "today", "changes": ["index.md": "+Welcome"]]
let wikiFields: [String: Any] = ["wiki": [page], "diffs": [patch], "rebuild": patch]
let legacy = try Snapshot.decode(JSONSerialization.data(withJSONObject: liveFields.merging(wikiFields) { _, v in v }))
precondition(legacy.wiki_seq == nil && legacy.includedWiki?.wiki.first?.content == "Welcome")
precondition(legacy.includedWiki?.diffs.count == 1 && legacy.includedWiki?.rebuild?.seq == 4)
let slim = try Snapshot.decode(JSONSerialization.data(withJSONObject: liveFields.merging(["wiki_seq": 4]) { _, v in v }))
precondition(slim.wiki_seq == 4 && slim.includedWiki == nil)

let cache = WikiCache()
let selected = Connection(host: "mini", instance: "demo")
func reply(_ seq: Int) throws -> WikiSnapshot {
    let data = try JSONSerialization.data(withJSONObject: wikiFields.merging(["wiki_seq": seq]) { _, v in v })
    return try JSONDecoder().decode(WikiSnapshot.self, from: data)
}
// A comparison lands between the slim and wiki reads. Both observations can reuse the response.
try await cache.load(for: selected, at: 4) { try reply(5) }
for seq in [4, 5] {
    try await cache.load(for: selected, at: seq) { fatalError("reopening Wiki fetched it twice") }
    precondition(cache.snapshot(for: selected, at: seq)?.wiki_seq == 5)
}
precondition(cache.snapshot(for: Connection(host: "other", instance: "demo"), at: 5) == nil)
precondition(cache.snapshot(for: Connection(host: "mini", instance: "other"), at: 5) == nil)
precondition(cache.snapshot(for: selected, at: 6) == nil)

// A slow Wiki read leaves the live refresh slot free. Discard it if the view disappears.
var finishWiki: CheckedContinuation<WikiSnapshot, Never>?
let slowRead = Task {
    try await cache.load(for: selected, at: 6) { await withCheckedContinuation { finishWiki = $0 } }
}
let deadline = ContinuousClock.now + .seconds(3)
while finishWiki == nil {
    precondition(ContinuousClock.now < deadline, "wiki read never started")
    await Task.yield()
}
let liveRefresh = SnapshotRefresh()
await withCheckedContinuation { finished in liveRefresh.run { finished.resume() } }
slowRead.cancel()
finishWiki!.resume(returning: try reply(6))
do {
    try await slowRead.value
    fatalError("abandoned wiki read published")
} catch is CancellationError {}
precondition(cache.snapshot(for: selected, at: 6) == nil)
try await cache.load(for: selected, at: 6) { try reply(6) }
precondition(cache.snapshot(for: selected, at: 6)?.diffs.count == 1)

// A restored database starts a different sequence. Its later edits must trigger reads.
do {
    try await cache.load(for: selected, at: 7) { try reply(1) }
    fatalError("accepted a wiki older than the requested sequence")
} catch is ConnectionError {}
precondition(cache.snapshot(for: selected, at: 6) == nil)
try await cache.load(for: selected, at: 2) { try reply(2) }
precondition(cache.snapshot(for: selected, at: 2)?.wiki_seq == 2)
