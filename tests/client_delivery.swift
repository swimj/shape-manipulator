// Drive the same transport, cache, and private journal across real process
// exits. Only the clock and credentials are supplied by the fixture.
let phase = readLine()!
let address = readLine()!
let device = readLine()!
let vault = TestCredentials()
let endpoint = try ServiceEndpoint(address)
let a = Connection(host: "fixture", instance: "alpha")
let b = Connection(host: a.host, instance: "beta")
await vault.save(readLine()!, host: a.host, endpoint: endpoint)
let mini = readLine()!
let files = FileManager.default
let root = URL(fileURLWithPath: files.currentDirectoryPath)
let suite = "sm-delivery-test." + UUID().uuidString
let defaults = UserDefaults(suiteName: suite)!
let directory = root.appending(path: "journal")
let account = ServiceAccount(address: address, miniID: mini, deviceID: device, enabled: true,
                             verifiedFor: a.host + " " + address)
let journal = ChangeJournal(root: directory, host: a.host, account: account)
var clock = Date()
var expireAtSend = false
let route = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: directory, now: {
    // Simulate sleep between committing the attempt and starting URLSession.
    if expireAtSend, ReadTransport.shared.pending.contains(where: { $0.delivery?.phase == .checking }) {
        expireAtSend = false
        clock = clock.addingTimeInterval(300)
    }
    return clock
})
ReadTransport.shared = route
SharedSSH.app.select("never-ssh")
route.select(a.host, account: account)
let archive = NoticeStore(directory: root.appending(path: "inbox"))
let inbox = InboxModel(store: archive, defaults: defaults)
let store = ReadStore(directory: root.appending(path: "views"))
var cache = LiveSnapshotCache(store: store)
let service = try await route.service(on: a.host)!

@MainActor
func connect() async throws {
    try route.baseline(try await service.get(["projects"]), from: service)
}

@MainActor
func queued(_ id: String) -> PendingChange? { route.waiting("alpha", .packet("pkt_" + id)) }

@MainActor
func displayed(_ id: String, on connection: Connection = a) -> Packet? {
    cache[connection]!.value.displaying(route.effects(for: connection)).packets.first { $0.id == "pkt_" + id }
}

@MainActor
func go(_ id: String, on connection: Connection = a) async throws {
    let snapshot = cache[connection]!.value
    try await connection.decide(.go, packetID: "pkt_" + id, note: "", through: snapshot.through_seq,
                                history: snapshot.history_id, title: id)
}

func pause(_ phase: String) {
    signal(phase)
    _ = readLine()
}

if phase == "first" {
    try await connect()
    cache.record(try await a.read(), for: a)
    cache.record(try await b.read(), for: b, background: true)
    store.flush()
    await inbox.refresh(a).value
    let row = inbox.items(for: [a]).first { $0.notice.can_review == true }!
    let review = inbox.review(for: row)!
    await review.load()
    archive.briefs.flush()
    let seen = cache[a]!.value.through_seq
    expireAtSend = true
    try await go("lastinstant")
    try await until { !expireAtSend && queued("lastinstant")?.delivery?.phase == .waiting }
    precondition(route.expired(queued("lastinstant")!) && !files.fileExists(atPath: "deliveries"))
    route.cancel(queued("lastinstant")!.id)
    clock = Date()
    pause("ready")
    // An unrelated event arrived after the confirmation opened.
    cache.heartbeat(seen + 1, for: a)
    precondition(!cache.isLive(a, through: seen) && route.blocked("alpha", .packet("pkt_open")) == nil)
    try await go("open")
    let waiting = queued("open")!
    let saved = try journal.load()
    let request = try JSONDecoder().decode(ChangeBody.self, from: saved.first!.body)
    precondition(saved.count == 1 && saved.first?.id == waiting.id && request.seen_through == seen)
    precondition(waiting.delivery?.phase == .waiting && waiting.delivery?.deadline == clock.addingTimeInterval(300))
    do { try await go("open"); fatalError("Duplicate confirmation") } catch is ConnectionError {}
    // The first send failed before reaching the offline mini. Only a
    // lookup can settle it now. New sends wait for a new baseline.
    precondition(displayed("open")?.group == "Queued")
    precondition(!inbox.items(for: [a]).contains { $0.notice.packet_id == "pkt_open" })
    try await until { queued("open")?.delivery?.phase == .checking && !route.sending.contains(waiting.id) }
    let landing = LandingReview(recorded: displayed("land")!.landing_preview, live: nil)
    let revision = landing.revision(reviewedChanges: false)!
    try await a.decide(.land, packetID: "pkt_land", note: "", through: seen,
                       history: cache[a]!.value.history_id, revision: revision)
    let land = queued("land")!
    precondition(displayed("land")?.statusLabel == "Waiting to land")
    precondition(land.delivery?.deadline == clock.addingTimeInterval(300))
    clock = clock.addingTimeInterval(300)
    precondition(route.expired(land))
    route.cancel(land.id)
    precondition(displayed("land")?.landing == nil)
    clock = clock.addingTimeInterval(-300)
    try await go("cancel")
    try await Task.sleep(for: .milliseconds(200))
    route.cancel(queued("cancel")!.id)
    precondition(queued("cancel") == nil && queued("open")?.delivery?.phase == .checking)
    precondition(displayed("cancel")?.group == "Needs you" && displayed("open")?.group == "Queued")
    precondition(cache[a]!.value.packets.first { $0.id == "pkt_open" }?.state == "proposed")
    precondition(!files.fileExists(atPath: "deliveries"))
    signal("waiting")
    try await until { queued("open") == nil }
    precondition(displayed("open")?.group == "Queued")
    let current = try await a.read()
    precondition(current.packets.first { $0.id == "pkt_open" }?.state == "approved")
    pause("delivered")

    // A failed read leaves no live history for new sends.
    do { _ = try await a.read(); fatalError("Service still online") } catch is TransportFailure {}
    // Sleep after one confirmation and exit before another expires.
    clock = Date().addingTimeInterval(-301)
    try await go("sleep")
    clock = Date()
    precondition(route.expired(queued("sleep")!))
    try await go("discard")
    clock = clock.addingTimeInterval(301)
    try await go("restart")
    try await go("open", on: b)
    try await go("stale")
    await review.load()
    precondition(review.readFailure != nil && review.canSubmit)
    await review.submit(.accept, in: inbox)
    precondition(review.outcome == nil && !review.canSubmit && review.expected == .accepted)
    precondition(!inbox.items(for: [a]).contains { $0.notice.reference == review.id })
    try await Task.sleep(for: .milliseconds(200))
    let pending = try journal.load()
    precondition(pending.count == 6 && pending.allSatisfy { $0.delivery?.phase == .waiting })
    pause("quit")
} else if phase == "resume" {
    // No live baseline, stream, or reachable service. Restore the user's
    // original copy, write grant and pending controls before reconnecting.
    clock = Date().addingTimeInterval(301)
    cache.restore(a)
    cache.restore(b)
    await inbox.restore([a])
    precondition(displayed("open")?.group == "Queued" && displayed("restart")?.group == "Queued")
    precondition(cache[a]!.value.packets.first { $0.id == "pkt_restart" }?.state == "proposed")
    precondition(!inbox.items(for: [a]).contains { $0.notice.can_review == true })
    let row = try await archive.load(a).items(for: a, now: Date()).first { $0.notice.can_review == true }!
    let review = inbox.review(for: row)!
    precondition(review.detail?.body == "longer text" && !review.canSubmit && review.outcome == nil)
    precondition(review.expected == .accepted)
    precondition(route.access == nil && route.deliveryProblem == nil && route.writeProblem != nil)
    precondition(route.expired(queued("sleep")!) && route.expired(queued("discard")!))
    precondition(!route.expired(queued("restart")!))
    try await go("saved")
    precondition(queued("saved")?.delivery?.phase == .waiting)
    pause("restored")
    try await connect()
    try await until { route.pending.count == 2 && review.outcome != nil }
    precondition(review.outcome?.applied == false && review.outcome?.state == .dismissed)
    for reason in ["already reviewed", "history", "packet changed"] {
        precondition(route.notices.contains { $0.text.contains(reason) })
    }
    let current = try await a.read()
    precondition(current.packets.first { $0.id == "pkt_stale" }?.body_md == "Edited brief")
    precondition(displayed("stale")?.group == "Needs you" && displayed("open", on: b)?.group == "Needs you")
    let expired = queued("sleep")!
    route.cancel(queued("discard")!.id)
    pause("expired")
    route.confirmAgain(expired.id)
    try await until { route.pending.isEmpty }
    // A lookup has consumed the first request ID. Crash with its replacement
    // on disk before the delivery timer can run.
    try Data("gateway".utf8).write(to: root.appending(path: "fault"))
    try await go("handover")
    let first = queued("handover")!
    try await until { queued("handover")?.body != first.body }
    let entries = try journal.load()
    let next = entries.first!
    let body = try JSONDecoder().decode(ChangeBody.self, from: next.body)
    precondition(entries.count == 1 && next.id == first.id && next.delivery?.phase == .waiting)
    precondition(body.request_id != first.id && next.delivery?.deadline == first.delivery?.deadline)
    pause("handover")
} else if phase == "handover" {
    cache.restore(a)
    try await connect()
    try await until { route.pending.isEmpty }
    try Data("quit".utf8).write(to: root.appending(path: "fault"))
    try await go("uncertain")
    try await until { files.fileExists(atPath: "committed") }
    let change = queued("uncertain")!
    precondition(change.delivery?.phase == .checking && displayed("uncertain")?.group == "Queued")
    route.cancel(change.id)
    precondition(queued("uncertain") != nil)
    pause("committed")
} else {
    clock = Date().addingTimeInterval(7200)
    cache.restore(a)
    precondition(displayed("uncertain")?.group == "Queued")
    try await connect()
    let ambiguous = queued("uncertain")!
    precondition(route.expired(ambiguous) && ambiguous.delivery?.phase == .checking)
    route.confirmAgain(ambiguous.id)
    route.cancel(ambiguous.id)
    try await Task.sleep(for: .milliseconds(200))
    precondition(queued("uncertain")?.body == ambiguous.body)
    pause("paused")
    route.checkReceipt(ambiguous.id)
    try await until { route.pending.isEmpty }
    let entries = try journal.load()
    precondition(displayed("uncertain")?.group == "Queued")
    precondition(entries.isEmpty && route.notices.last?.text.contains("decision recorded") == true)
    defaults.removePersistentDomain(forName: suite)
    signal("recovered")
}
