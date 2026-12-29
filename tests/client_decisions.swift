// Real service and journal. Hold the Inbox at the pre-decision page while
// Work receives an unrelated event and the mini delays each POST by 300 ms.
let address = readLine()!
let device = readLine()!
let vault = TestCredentials()
let project = Connection(host: "fixture", instance: "alpha")
await vault.save(readLine()!, host: project.host, endpoint: try ServiceEndpoint(address))
let account = ServiceAccount(address: address, miniID: readLine()!, deviceID: device, enabled: true,
                             verifiedFor: project.host + " " + address)
let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
let defaults = UserDefaults(suiteName: "sm-decisions-test." + UUID().uuidString)!
let directory = root.appending(path: "journal")
let reads = ReadStore(directory: root.appending(path: "views"))
let transport = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: directory, readStore: reads)
ReadTransport.shared = transport
transport.select(project.host, account: account)
let service = try await transport.service(on: project.host)!
let baseline = try await service.get(["projects"])
let journal = ChangeJournal(root: directory, host: project.host, account: account)
var cache = LiveSnapshotCache(store: reads)
let original = try await project.read()
let oldPage = try await project.notices(after: 0, waitingOnly: true)
var frozen = true
let inbox = InboxModel(store: NoticeStore(directory: root.appending(path: "inbox")), defaults: defaults) {
    connection, cursor, waiting in
    if frozen { return oldPage }
    return try await connection.notices(after: cursor, waitingOnly: waiting)
}
cache.record(original, for: project)
await inbox.refresh(project).value
let row = inbox.items(for: [project]).first { $0.notice.reference == "hin_merge" }!
let review = inbox.review(for: row)!
await review.load()
let merges = MergesModel(store: reads)
await merges.refresh(project)
let concern = merges.saved[project]!.value.entries.first!.concerns!.first!

@MainActor
func decide(_ id: String, _ action: PacketAction = .go, note: String = "") async throws {
    try await project.decide(action, packetID: "pkt_" + id, note: note, through: original.through_seq,
                             history: original.history_id, title: id)
}

@MainActor
func work(_ selected: String? = nil) -> Snapshot {
    cache[project]!.value.displaying(transport.effects(for: project), selected: selected)
}

@MainActor
func group(_ id: String) -> String? {
    work().workUnits.first { $0.id == "pkt_" + id }?.group
}

@MainActor
func checkResults() {
    precondition(group("open") == "Queued" && group("park") == "Deferred")
    precondition(group("back") == "Needs you" && group("failed") == nil && group("reject") == nil)
    precondition(!work().hasActiveRun)
    precondition(work().packets.first { $0.id == "pkt_park" }?.decision_note == "Later")
    var page = ProjectViewState()
    for (id, state) in [("open", "approved"), ("reject", "rejected"), ("failed", "dismissed")] {
        page.openPacket("pkt_" + id)
        let packet = page.selectedPacket(in: work("pkt_" + id))
        precondition(packet?.state == state && packet?.actions.isEmpty == true)
    }
    let items = inbox.items(for: [project])
    precondition(!items.contains { $0.notice.reference == review.id })
    let ids = Set(items.compactMap(\.notice.packet_id))
    precondition(ids.contains("pkt_back") && ids.isDisjoint(with: ["pkt_open", "pkt_park", "pkt_failed", "pkt_reject"]))
    precondition(concern.displaying(transport.effects(for: project)).state == .accepted && concern.state == .pending)
}

// Old services may advertise receipts for settings but lack timed delivery.
var old = try JSONSerialization.jsonObject(with: baseline) as! [String: Any]
old.removeValue(forKey: "mac_delivery")
try transport.baseline(JSONSerialization.data(withJSONObject: old), from: service)
do { try await decide("open"); fatalError("Allowed a legacy service") }
catch { precondition(error.localizedDescription.contains("Update sm")) }
precondition(transport.pending.isEmpty && !FileManager.default.fileExists(atPath: "deliveries"))
try transport.baseline(baseline, from: service)
signal("read")
_ = readLine()
let late = try await project.read()
precondition(late.through_seq > original.through_seq)
try await decide("open")
precondition(group("open") == "Queued")
try await decide("park", .defer, note: "Later")
precondition(group("park") == "Deferred")
try await decide("reject", .noGo, note: "No")
try await decide("failed", .dismiss, note: "PR closed")
try await decide("back", .undefer)
try await decide("stale")
await review.submit(.accept, in: inbox)
precondition(review.expected == .accepted && review.outcome == nil && !review.canSubmit)
precondition(transport.pending.count == 7 && group("stale") == "Queued")
checkResults()
precondition(cache.record(late, for: project))
checkResults()
precondition(group("stale") == "Needs you")
precondition(!FileManager.default.fileExists(atPath: "answering"))
try await until { transport.pending.isEmpty && !inbox.refreshing(project) }
precondition(transport.notices.contains { $0.text.contains("packet changed") && $0.text.contains("wasn’t applied") })
precondition(review.outcome?.state == .accepted)
checkResults()
precondition(cache.record(late, for: project))
checkResults()
reads.flush()
let raw: SavedRead<Snapshot>? = reads.load(.snapshot, for: project)
precondition(raw?.value.packets.first { $0.id == "pkt_open" }?.state == "proposed")
precondition(raw?.value.packets.first { $0.id == "pkt_stale" }?.body_md == "New wording")
signal("recorded")
_ = readLine()

// Relaunch between receipt and refresh. Neither the stale disk copy nor
// a later Inbox refresh should temporarily restore the old proposal.
transport.select(project.host, account: account)
cache = LiveSnapshotCache(store: reads)
cache.restore(project)
checkResults()
let resumed = try await transport.service(on: project.host)!
try transport.baseline(try await resumed.get(["projects"]), from: resumed)
let current = try await project.read()
precondition(cache.record(current, for: project))
precondition(group("open") == "In progress" && group("park") == "Needs you")
precondition(!cache.record(late, for: project))
precondition(group("open") == "In progress")
precondition(!inbox.items(for: [project]).contains { $0.notice.packet_id == "pkt_open" })
frozen = false
await inbox.refresh(project).value
try await until { (try? journal.results().map(\.target)) == [.handin(review.id)] }
precondition(concern.displaying(transport.effects(for: project)).state == .accepted)
await merges.refresh(project)
try await until { (try? journal.results().isEmpty) == true }
precondition(merges.saved[project]!.value.entries.first!.concerns!.first!.state == .accepted)
precondition(inbox.items(for: [project]).contains { $0.notice.packet_id == "pkt_park" })
// A definitive unknown is different from a short outage. Roll back the
// prediction and preserve the manual check even after another launch.
try Data("unknown".utf8).write(to: root.appending(path: "fault"))
try await decide("unknown")
precondition(group("unknown") == "Queued")
try await until { transport.notices.contains { $0.needsReview } }
precondition(group("unknown") == "Needs you")
transport.select(project.host, account: account)
precondition(group("unknown") == "Needs you")
let last = try await transport.service(on: project.host)!
try transport.baseline(try await last.get(["projects"]), from: last)
let unresolved = transport.notices.first { $0.needsReview }!
precondition(unresolved.text.contains("Check the current version"))
transport.dismiss(unresolved)
precondition(transport.pending.isEmpty)
signal("caught-up")
_ = readLine()

// Two simultaneous decisions with no known position share a fresh check.
// An unavailable project must leave both safely waiting for the retry timer.
var missing = try JSONSerialization.jsonObject(with: baseline) as! [String: Any]
missing["projects"] = []
let empty = try JSONSerialization.data(withJSONObject: missing)
let unavailable = root.appending(path: "missing-project")
try empty.write(to: unavailable)
try transport.baseline(empty, from: last)
try await decide("unknown")
try await decide("denied")
try await until { transport.sending.count == 2 }
try await until { transport.sending.isEmpty }
try await Task.sleep(for: .milliseconds(250))
precondition(transport.pending.count == 2 && transport.pending.allSatisfy { $0.delivery?.phase == .waiting })
for change in transport.pending { transport.cancel(change.id) }
try FileManager.default.removeItem(at: unavailable)
try transport.baseline(baseline, from: last)
signal("paused")
_ = readLine()
try await decide("denied")
precondition(group("denied") == "Queued")
try await until { transport.access?.can_write == false }
precondition(group("denied") == "Needs you" && transport.deliveryProblem?.contains("grant-write") == true)
signal("denied")
