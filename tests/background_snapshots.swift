let directory = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
let store = ReadStore(directory: directory)
defer { store.flush(); try? FileManager.default.removeItem(at: directory) }
// Executed by macos/check.sh with the app's snapshot cache and refresh coordinator.
let a = Connection(host: "mini", instance: "a")
let b = Connection(host: "mini", instance: "b")
let c = Connection(host: "mini", instance: "c")
let other = Connection(host: "other", instance: "a")
let projects = ["a", "b", "c"]
let interval = Duration.seconds(300)
let start = ContinuousClock.now
let data = Data(#"{"version":1,"project":"demo","through_seq":9,"packets":[],"events":[],"runs":[],"tensions":[],"wiki_seq":0}"#.utf8)
let snapshot = try Snapshot.decode(data)
var cache = LiveSnapshotCache(store: store)
func next(_ selected: Connection = a) -> BackgroundSnapshot? {
    cache.nextBackground(for: selected, projects: projects, interval: interval)
}

// Warm projects before their first visit, including after an earlier project failed.
cache.record(snapshot, for: a, at: start)
let selectedTime = cache[a]!.fetchedAt
precondition(next() == BackgroundSnapshot(connection: b, deadline: nil))
cache.record(nil, for: b, at: start + .seconds(1))
precondition(next() == BackgroundSnapshot(connection: c, deadline: nil))
cache.record(snapshot, for: c, at: start + .seconds(2))
precondition(next() == BackgroundSnapshot(connection: b, deadline: start + .seconds(301)))
cache.record(snapshot, for: b, at: start + .seconds(301))
precondition(cache[a]!.fetchedAt == selectedTime)
precondition(cache[b]!.value.through_seq == 9)
precondition(next() == BackgroundSnapshot(connection: c, deadline: start + .seconds(302)))

// A failure preserves the displayed data and fetch time, including on selection.
let fetchedAt = cache[b]!.fetchedAt
cache.record(nil, for: b, at: start + .seconds(602))
precondition(cache[b]!.fetchedAt == fetchedAt && cache[b]!.value.through_seq == 9)
precondition(next(b)?.connection == a)
precondition(cache.nextBackground(for: a, projects: ["a", "b"], interval: .seconds(15))?.deadline == start + .seconds(617))

// Discovery is scoped to the configured host. A rediscovered project starts fresh.
cache.record(snapshot, for: other)
cache.keepProjects(["a", "c"], on: "mini")
precondition(cache[b] == nil && cache[c] != nil && cache[other] != nil)
precondition(cache.nextBackground(for: a, projects: ["a"], interval: interval) == nil)
precondition(next()?.connection == b && next()?.deadline == nil)
precondition(next(other)?.connection == Connection(host: "other", instance: "b"))

// A burst of stream updates must not keep cancelling a slow background read.
var updates = PendingSnapshots()
updates.enqueue(b, at: start)
let reading = updates.next
let revision = updates.revision(b)!
updates.enqueue(c, at: start + .seconds(1))
updates.enqueue(b, at: start + .seconds(2))
updates.enqueue(b, at: start + .seconds(3))
precondition(updates.next == reading)
updates.finish(b, revision: revision, saved: true, at: start + .seconds(4))
precondition(updates.next?.connection == c)
updates.finish(c, revision: updates.revision(c)!, saved: false, at: start + .seconds(5))
precondition(updates.next?.connection == b)
updates.finish(b, revision: updates.revision(b)!, saved: true)
precondition(updates.next == BackgroundSnapshot(connection: c, deadline: start + .seconds(20)))
updates.keep(["a", "b"])
precondition(updates.next == nil)

@MainActor
func waitFor(_ description: String, _ condition: () -> Bool) async throws {
    let deadline = ContinuousClock.now + .seconds(3)
    while !condition() {
        precondition(ContinuousClock.now < deadline, description)
        try await Task.sleep(for: .milliseconds(1))
    }
}

// Hold one SSH read open through cancellation. Foreground work on another
// project can finish, while promotion of the same project waits for exit.
var finishBackground: CheckedContinuation<Void, Never>?
var stopping = false
var started: [Connection] = []
let refreshes = SnapshotRefresh { connection, _ in
    started.append(connection)
    if connection == b && started.count == 1 {
        await withTaskCancellationHandler {
            await withCheckedContinuation { finishBackground = $0 }
        } onCancel: { Task { @MainActor in stopping = true } }
    }
    return snapshot
}
let background = Task { try await refreshes.snapshot(for: b, background: true) }
try await waitFor("background read never started") { finishBackground != nil }
precondition(!refreshes.loading && refreshes.heartbeatStarted == nil)
let queued = Task { try await refreshes.snapshot(for: c, background: true) }
_ = try await refreshes.snapshot(for: a)
precondition(started == [b, a])

let switched = Task { try await refreshes.snapshot(for: b) }
try await waitFor("selection did not supersede its background read") { stopping }
precondition(started == [b, a])
finishBackground!.resume()
do {
    _ = try await background.value
    fatalError("superseded background read returned a snapshot")
} catch is CancellationError {}
_ = try await switched.value
_ = try await queued.value
precondition(started.count == 4 && Set(started.suffix(2)) == [b, c])

// Only visible Work with a stalled stream uses the faster fallback. Changing
// delivery state cannot move the reference time of the last completed read.
let service = SnapshotRefresh()
let idle = service.idleSince!
let work = SavedRead(snapshot)
let runningData = Data(#"""
{"version":1,"project":"demo","through_seq":9,"events":[],"runs":[],"tensions":[],"wiki_seq":0,
 "packets":[{"id":"p","title":"Run","handle":"h","state":"running","execution":"handoff","body_md":"Brief","go_on_clear":0}]}
"""#.utf8)
let running = SavedRead(try Snapshot.decode(runningData))
precondition(service.serviceDeadline(delivering: true, needsRead: false, work: work) == nil)
precondition(service.serviceDeadline(delivering: false, needsRead: false, work: work) == idle + .seconds(5))
precondition(service.serviceDeadline(delivering: false, needsRead: false, work: nil) == idle + .seconds(15))
precondition(service.serviceDeadline(delivering: true, needsRead: false, work: running) == idle + .seconds(15))
precondition(service.serviceDeadline(delivering: false, needsRead: false, work: running) == idle + .seconds(5))
precondition(service.serviceDeadline(delivering: false, needsRead: true, work: work) == idle)
