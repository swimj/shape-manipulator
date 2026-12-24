import os

// Use the real disk store with a paged, intermittently unavailable mini.
let directory = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
let suite = "inbox-tests.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer {
    try? FileManager.default.removeItem(at: directory)
    defaults.removePersistentDomain(forName: suite)
}
let a = Connection(host: "mini", instance: "a")
let b = Connection(host: "mini", instance: "b")
let other = Connection(host: "second", instance: "a")
let projects = ["a", "b"]
let all = InboxModel.connections(selected: a, projects: projects, currentOnly: false)
let current = InboxModel.connections(selected: a, projects: projects, currentOnly: true)
precondition(all == [a, b] && current == [a])
let first = try JSONDecoder().decode(NoticePage.self, from: Data(#"""
{"through_seq":45,"has_more":true,"waiting_seqs":[2,46],"notices":[
 {"seq":2,"ts":"2026-12-11T10:00:00.000000Z","kind":"packet_proposed","project":"a",
 "packet_id":"pkt_aa","handle":"aa","title":"Slice","line":"Awaiting decision","class":"needs_reply"}]}
"""#.utf8))
let opened = InboxNotice(seq: 2, ts: "2026-12-12T10:00:00.000000Z", kind: "pr_opened",
                         project: "b", line: "PR opened", packet_id: "pkt_bb", handle: "bb",
                         title: "New work", class: .update)
let feedback = InboxNotice(seq: 3, ts: opened.ts, kind: "pr_feedback_finished",
                           project: "b", line: "Answered", packet_id: "pkt_bb", handle: "bb",
                           title: "New work", class: .update)
let sync = InboxNotice(seq: 47, ts: "2026-12-13T10:00:00.000000Z", kind: "sync_due",
                       project: "a", line: "Sync due", packet_id: nil, handle: nil, title: nil, class: .update)
let store = NoticeStore(directory: directory)
var workspace = Workspace(defaults: defaults)
workspace[a].show(.chief)
let chats = ChiefChats(defaults: defaults) { _, _ in fatalError("Unexpected relay") }
let chat = chats.chat(for: a)
chat.draft = "still typing"
chat.transcript.append(.chief, "Reading this")
let position = chat.transcript.blocks[0].id
chat.transcript.readingBlock = position

// Force a failed atomic save after loading. A retry must still ask for seq 0.
_ = try await store.load(a)
try Data().write(to: directory)
var requested: [Int] = []
let inbox = InboxModel(store: store) { connection, cursor, waitingOnly in
    if connection == b {
        if cursor == 0 {
            precondition(waitingOnly)
            return NoticePage(through_seq: 1, has_more: false, notices: [], waiting_seqs: [])
        }
        precondition(!waitingOnly)
        return NoticePage(through_seq: 3, has_more: false, notices: [opened, opened, feedback], waiting_seqs: [])
    }
    precondition(waitingOnly)
    requested.append(cursor)
    if cursor == 0 { return first }
    throw ConnectionError.message("Offline during catch-up")
}
await inbox.refresh(a).value
precondition(inbox.errors[a] != nil && inbox.items(for: current).isEmpty)
try FileManager.default.removeItem(at: directory)
await inbox.refresh(a).value
precondition(requested == [0, 0, 45] && inbox.errors[a] != nil)
await inbox.refresh(b).value
precondition(inbox.items(for: [b]).isEmpty)
await inbox.refresh(b).value
precondition(inbox.errors[b] == nil && inbox.items(for: all).map(\.connection) == [a, b])
precondition(inbox.items(for: current).map(\.group) == [.needsReply])
precondition(chat.draft == "still typing" && chat.transcript.readingBlock == position)
precondition(chat.transcript.blocks.map(\.text) == ["Reading this"])
precondition(workspace[a].destination == .chief && chats.existing(b) == nil)

let proposal = inbox.items(for: current)[0]
let pr = inbox.items(for: [b])[0]
await inbox.mark([proposal.id], dismiss: true)
await inbox.mark([pr.id])
precondition(workspace[b].packetID == nil && workspace[a].destination == .chief)
let disk = NoticeStore(directory: directory)
let anotherHost = try await disk.load(other)
precondition(anotherHost.through == 0 && anotherHost.notices.isEmpty)
var resumed: [Int] = []
let restored = InboxModel(store: disk) { connection, cursor, waitingOnly in
    resumed.append(cursor)
    precondition(waitingOnly == (cursor == 45))
    if cursor == 45 {
        return NoticePage(through_seq: 46, has_more: false, notices: first.notices, waiting_seqs: [2])
    }
    if connection == b { throw TransportFailure(detail: "No route") }
    // An overlap must not duplicate a waiting decision.
    return NoticePage(through_seq: 60, has_more: false, notices: first.notices + [sync],
                      waiting_seqs: [2], actionable_seqs: [47])
}
await restored.refresh(b).value
await restored.refresh(a).value
await restored.refresh(a).value
await restored.refresh(a).value
precondition(resumed == [3, 45, 46, 60])
let items = restored.items(for: all)
precondition(items.map(\.notice.seq) == [47, 2, 3] && items.map(\.read) == [false, false, true])
precondition(restored.errors[b] != nil && restored.errors[a] == nil)
precondition(restored.hasSavedRead(b) && restored.fetchedAt(b) != nil)
precondition(restored.errors[b]?.message(saved: true) == nil && !restored.verified([b]))

workspace[a].show(.inbox)
precondition(workspace[a].primary == .inbox && !Destination.inbox.usesSnapshot)
precondition(Workspace(defaults: defaults)[a].destination == .inbox)
items[0].open(in: &workspace)
precondition(workspace[a].destination == .inbox)
items[2].open(in: &workspace)
precondition(workspace[b].destination == .work && workspace[b].packetID == "pkt_bb")
precondition(workspace[a].destination == .inbox)
func snapshotForB(_ packets: [[String: Any]]) throws -> Snapshot {
    let view: [String: Any] = ["version": 1, "project": "b", "through_seq": 4, "wiki_seq": 0,
                              "packets": packets, "events": [], "runs": [], "tensions": []]
    return try Snapshot.decode(JSONSerialization.data(withJSONObject: view))
}
let withPacket = try snapshotForB([["id": "pkt_bb", "title": "Latest", "state": "pr_open",
                                    "execution": "handoff", "body_md": "Brief", "go_on_clear": 0]])
precondition(workspace[b].selectedPacket(in: withPacket)?.title == "Latest")
let gone = try snapshotForB([])
precondition(workspace[b].selectedPacket(in: gone) == nil && workspace[b].packetID == "pkt_bb")

// Reopen a pre-reconciliation archive, already caught up. The current stop
// supersedes the first one, and only one of the two proposals is still open.
func request(_ seq: Int, _ kind: String = "packet_proposed", packet: String? = nil) -> InboxNotice {
    InboxNotice(seq: seq, ts: sync.ts, kind: kind, project: "a", line: "Waiting",
                packet_id: packet ?? "pkt_\(seq)", handle: nil, title: "Request", class: .needsReply)
}
let legacyDir = directory.appending(path: "legacy")
let original = NoticeStore(directory: legacyDir)
let requests = [request(1), request(2), request(3, "run_blocked", packet: "pkt_aa"),
                request(4, "run_blocked", packet: "pkt_aa"), request(5, "pr_feedback_finished")]
_ = try await original.append(NoticePage(through_seq: 10, has_more: false, notices: requests,
                                         waiting_seqs: [1, 2, 3, 4, 5]), for: a)
let file = try FileManager.default.contentsOfDirectory(at: legacyDir, includingPropertiesForKeys: nil)[0]
let legacy: [String: Any] = ["through": 10, "read": [1, 2],
                             "notices": try JSONSerialization.jsonObject(with: JSONEncoder().encode(requests))]
try JSONSerialization.data(withJSONObject: legacy).write(to: file)
let upgraded = InboxModel(store: NoticeStore(directory: legacyDir), defaults: defaults) { _, cursor, waitingOnly in
    precondition(cursor == 10 && !waitingOnly)
    return NoticePage(through_seq: 10, has_more: false, notices: [], waiting_seqs: [1, 4])
}
var upgradeBanners: [Banner] = []
upgraded.deliver = { upgradeBanners += $0 }
await upgraded.refresh(a).value
precondition(upgradeBanners.map(\.title) == ["a · 2 things need you"])
try await upgraded.posted(upgradeBanners[0])
upgraded.stop()
await upgraded.refresh(a).value
precondition(upgradeBanners.count == 1)
let reconciled = upgraded.items(for: current)
precondition(reconciled.filter { $0.group == .needsReply }.map(\.notice.seq) == [4, 1])
precondition(reconciled.filter { $0.group == .update }.map(\.notice.seq).isEmpty)
precondition(reconciled.filter { $0.read }.map(\.notice.seq) == [1])

let offline = InboxModel(store: NoticeStore(directory: legacyDir)) { _, _, _ in
    throw ConnectionError.message("Offline")
}
await offline.refresh(a).value
precondition(offline.items(for: current).map(\.group) == reconciled.map(\.group))

// Preserve an old pending decision while bounding all other rows and read IDs.
let flood = NoticeStore(directory: legacyDir)
for start in stride(from: 11, to: 1011, by: 100) {
    let page = NoticePage(through_seq: start + 99, has_more: false,
                          notices: (start..<(start + 100)).map { request($0) }, waiting_seqs: [1])
    _ = try await flood.append(page, for: a)
}
let bounded = try await NoticeStore(directory: legacyDir).load(a)
precondition(bounded.through == 1010 && bounded.read == [1])
precondition(bounded.notices.map(\.seq) == [1] + Array((1011 - NoticeArchive.historyLimit)...1010))

// Batch edits cross both groups and projects with overlapping event numbers.
// Count actual file replacements and reopen the archives after each action.
let batchDir = directory.appending(path: "batch")
let seed = NoticeStore(directory: batchDir)
for connection in all {
    let notices = (1...5).map { seq in
        let waiting = [1, 4].contains(seq)
        return InboxNotice(seq: seq, ts: sync.ts, kind: waiting ? "packet_proposed" : "research_finished",
                           project: connection.instance, line: "Test", packet_id: waiting ? "pkt_\(seq)" : nil,
                           handle: nil, title: nil, class: waiting ? .needsReply : .update)
    }
    _ = try await seed.append(NoticePage(through_seq: 20, has_more: false, notices: notices,
                                         waiting_seqs: [1, 4]), for: connection)
}
let filenames = try FileManager.default.contentsOfDirectory(atPath: batchDir.path)
precondition(filenames.count == 2)
let writes = OSAllocatedUnfairLock(initialState: [String: Int]())
func checkWrites(_ count: Int) {
    let expected = Dictionary(uniqueKeysWithValues: filenames.map { ($0, count) })
    precondition(writes.withLock { $0 == expected })
}
let batchStore = NoticeStore(directory: batchDir) { data, url in
    try data.write(to: url, options: .atomic)
    writes.withLock { $0[url.lastPathComponent, default: 0] += 1 }
}
let batch = InboxModel(store: batchStore) { _, _, _ in throw ConnectionError.message("Offline") }
for connection in all { await batch.refresh(connection).value }
let rows = batch.items(for: all)
precondition(rows.count == 10 && rows.contains { $0.group == .update } && rows.contains { $0.group == .needsReply })
func selection(_ connection: Connection, _ sequences: [Int]) -> Set<InboxItem.ID> {
    Set(sequences.map { InboxItem.ID(connection: connection, seq: $0) })
}
let toRead = selection(a, [1, 2, 3]).union(selection(b, [1, 2, 4]))
await batch.mark(toRead)
checkWrites(1)
precondition(Set(batch.items(for: all).filter(\.read).map(\.id)) == toRead)
let afterRead = NoticeStore(directory: batchDir)
for connection in all {
    let archive = try await afterRead.load(connection)
    precondition(archive.read == (connection == a ? [1, 2, 3] : [1, 2, 4]))
    precondition(archive.notices.map(\.seq) == [1, 2, 3, 4, 5])
    precondition(archive.through == 20 && archive.waiting == [1, 4] && archive.seeding == false)
}

await batch.mark(toRead)
checkWrites(1)

let toDismiss = selection(a, [1, 2]).union(selection(b, [1, 3]))
await batch.mark(toDismiss, dismiss: true)
checkWrites(2)
await batch.mark(toDismiss, dismiss: true)
checkWrites(2)
precondition(Set(batch.items(for: all).map(\.id)) == Set(rows.map(\.id)).subtracting(selection(a, [2]).union(selection(b, [3]))))
let afterDismiss = NoticeStore(directory: batchDir)
for connection in all {
    let archive = try await afterDismiss.load(connection)
    precondition(archive.cleared == (connection == a ? [2] : [3]))
    precondition(archive.notices.map(\.seq) == [1, 2, 3, 4, 5])
    precondition(archive.through == 20 && archive.waiting == [1, 4] && archive.seeding == false)
}

// A failed replacement keeps that project's rows in memory and on disk.
// The other project's edit must still commit.
let failingStore = NoticeStore(directory: batchDir) { data, url in
    let archive = try JSONDecoder().decode(NoticeArchive.self, from: data)
    if archive.notices.first?.project == a.instance { throw ConnectionError.message("Save failed") }
    try data.write(to: url, options: .atomic)
}
let partial = InboxModel(store: failingStore) { _, _, _ in throw ConnectionError.message("Offline") }
for connection in all { await partial.refresh(connection).value }
await partial.mark(selection(a, [4, 5]).union(selection(b, [4, 5])), dismiss: true)
precondition(partial.errors[a]?.detail == "Save failed")
precondition(partial.items(for: [a]).map(\.notice.seq) == [4, 1, 5, 3])
precondition(partial.items(for: [b]).map(\.notice.seq) == [4, 1, 2])
let reopened = NoticeStore(directory: batchDir)
for store in [failingStore, reopened] {
    let unchanged = try await store.load(a)
    let saved = try await store.load(b)
    precondition(unchanged.cleared == [2] && unchanged.read == [1, 2, 3])
    precondition(saved.cleared == [3, 5] && saved.read == [1, 2, 4])
}

// A complete snapshot can restore current rows that never arrived locally.
// Both projects have the same event IDs and distinct waiting work.
let focusDir = directory.appending(path: "focus")
let now = snapshotDate(sync.ts)!
let focusStore = NoticeStore(directory: focusDir)
let issue = WorkProblem(packet_id: "pkt_child", handle: "cc", title: "Child", kind: "parent", key: "p")
let recent = InboxNotice(seq: 9, ts: sync.ts, kind: "handin_received", project: "a", line: "Hand-in",
                         packet_id: nil, handle: nil, title: "**Outside**", class: .needsReply,
                         detail: "Source", reference: "hin_1")
let old = InboxNotice(seq: 8, ts: "2026-12-01T00:00:00Z", kind: "tension_opened", project: "a",
                      line: "Question", packet_id: nil, handle: nil, title: "Why?", class: .needsReply)
let waitingA = [request(1), request(2, "run_failed"), old, recent]
let waitingB = [request(1, "run_blocked"), request(2, "pr_merge_blocked"),
                request(3, "pr_feedback_finished"), sync]
var resolved = false
var catchup = false
var delivered: [Banner] = []
let focus = InboxModel(store: focusStore, defaults: defaults) { connection, cursor, _ in
    let current = connection == a ? waitingA : waitingB
    let history = (100...330).map { seq in
        InboxNotice(seq: seq, ts: sync.ts, kind: "packet_merged", project: connection.instance,
                    line: "Merged", packet_id: "pkt_\(seq)", handle: nil, title: nil, class: .update)
    }
    let turns = (331...333).map { seq in
        InboxNotice(seq: seq, ts: sync.ts, kind: "pr_feedback_finished", project: "a",
                    line: "Answer \(seq)", packet_id: "pkt_new", handle: "hi", title: "Review", class: .update)
    }
    return NoticePage(through_seq: catchup ? 333 : 99, has_more: false,
                      notices: catchup && cursor == 99 ? history + turns : [], waiting_seqs: [],
                      attention: resolved || connection == b ? [] : [issue], actionable_seqs: [],
                      needs_you: resolved ? [] : current)
}
focus.deliver = { delivered += $0 }
precondition(!focus.verified(all))
await focus.refresh(a).value
precondition(focus.verified([a]) && !focus.verified(all))
await focus.refresh(b).value
precondition(focus.verified(all) && delivered.isEmpty)
let needs = focus.items(for: all, now: now)
precondition(needs.count == 9 && Set(needs.map(\.id)).count == 9)
precondition(needs.prefix(5).allSatisfy { $0.rank == .stuck })
precondition(needs[5...7].allSatisfy { $0.rank == .decision } && needs.last?.rank == .olderQuestion)
catchup = true
for connection in all { await focus.refresh(connection).value }
let showing = focus.items(for: all, now: now)
precondition(showing.count == 11 && showing.suffix(2).allSatisfy { $0.notice.seq == 333 })
precondition(delivered.filter { $0.kind == .merge }.count == 462)
await focus.mark(Set(showing.map(\.id)), dismiss: true)
precondition(focus.items(for: all, now: now).map(\.id) == needs.map(\.id))
let relaunch = InboxModel(store: NoticeStore(directory: focusDir)) { _, _, _ in throw ConnectionError.message("Offline") }
await relaunch.restore(all)
await relaunch.refresh(b).value
precondition(!relaunch.verified(all) && relaunch.errors[b] != nil)
precondition(relaunch.items(for: all, now: now).map(\.id) == needs.map(\.id))
resolved = true
for connection in all { await focus.refresh(connection).value }
precondition(focus.verified(all) && focus.items(for: all).isEmpty)

// Older minis identify active failures and syncs even on --waiting.
// Seek them without moving the archive cursor or replaying other events.
var legacyReads: [Int] = []
let fallback = InboxModel(store: NoticeStore(directory: directory.appending(path: "fallback"))) { _, cursor, waiting in
    legacyReads.append(cursor)
    if cursor == 46 {
        precondition(!waiting)
        return NoticePage(through_seq: 100, has_more: false, notices: [sync], waiting_seqs: [])
    }
    return NoticePage(through_seq: 90, has_more: false, notices: [], waiting_seqs: [], actionable_seqs: [47])
}
fallback.deliver = { _ in fatalError("Replayed an old banner") }
await fallback.refresh(a).value
await fallback.refresh(a).value
precondition(legacyReads == [0, 46, 90] && fallback.items(for: [a]).map(\.notice.seq) == [47])

// The same PR can require feedback and a merge intervention. Preserve both
// reasons under a single selection even on a mini without the new snapshot.
var simultaneous = NoticeArchive()
simultaneous.notices = [request(1, "pr_feedback_finished", packet: "pkt_pr")]
simultaneous.waiting = [1]
simultaneous.actionable = [InboxNotice(seq: 2, ts: sync.ts, kind: "pr_merge_blocked", project: "a",
                                        line: "Blocked", packet_id: "pkt_pr", handle: nil, title: nil, class: .update)]
let combined = simultaneous.items(for: a, now: now)
precondition(combined.count == 1 && combined[0].line == "Blocked · Waiting")

// A routine trip through Work is invisible, even with an old archive.
let routine = ["packet_proposed", "packet_revised", "pr_opened", "packet_merged"].enumerated().map { index, kind in
    InboxNotice(seq: index + 1, ts: sync.ts, kind: kind, project: "b", line: kind, packet_id: "pkt_bb",
                handle: "bb", title: "Work", class: index == 0 ? .needsReply : .update)
}
let finished = NoticeArchive(through: 4, notices: routine, waiting: [])
precondition(finished.items(for: b, now: now).isEmpty)

// Keep separate, unread briefs from the same packet with or without a PR.
let submissions = try JSONDecoder().decode([InboxNotice].self, from: Data(#"""
[{"seq":80,"ts":"2026-12-11T10:00:00Z","kind":"handin_received","project":"a","line":"Hand-in",
  "title":"[plain](file:///tmp)","class":"needs_reply","reference":"hin_a",
  "source_packet":{"id":"pkt_a","handle":"abc","title":"Feed","pr_url":null}},
 {"seq":81,"ts":"2026-12-11T10:01:00Z","kind":"handin_received","project":"a","line":"Hand-in",
  "title":"<plain>","class":"needs_reply","reference":"hin_b",
  "source_packet":{"id":"pkt_a","handle":"abc","title":"Feed","pr_url":"https://github.com/demo/example/pull/1"}}]
"""#.utf8))
let handinDirectory = directory.appending(path: "handins")
let handinStore = NoticeStore(directory: handinDirectory)
let beforePR = try await handinStore.append(
    NoticePage(through_seq: 80, has_more: false, notices: [], waiting_seqs: [], needs_you: [submissions[0]]), for: a)
let initialRow = beforePR.items(for: a, now: Date())[0]
precondition(initialRow.notice.source_packet?.handle == "abc" && initialRow.notice.source_packet?.pr_url == nil)
var afterPR = submissions
afterPR[0].source_packet = submissions[1].source_packet
_ = try await handinStore.append(
    NoticePage(through_seq: 82, has_more: false, notices: [], waiting_seqs: [], needs_you: afterPR), for: a)
let savedHandins = try await NoticeStore(directory: handinDirectory).load(a)
let rowsFromPacket = savedHandins.items(for: a, now: Date())
precondition(rowsFromPacket.count == 2 && rowsFromPacket.allSatisfy { $0.notice.packet_id == nil && !$0.read })
precondition(rowsFromPacket.allSatisfy { $0.notice.source_packet?.pr_url == "https://github.com/demo/example/pull/1" })
precondition(rowsFromPacket.last?.id == initialRow.id)
precondition(rowsFromPacket.last?.notice.title == "[plain](file:///tmp)")

// Opening a single capable row fetches the full text. A lost reply never retries a write.
var pendingBrief = submissions[0]
pendingBrief.can_review = true
var reviewOffline = false
var reviewed = false
var reviewWrites = 0
var reviewReads = 0
let reviewModel = InboxModel(store: handinStore) { _, _, _ in
    if reviewOffline { throw ConnectionError.message("Disconnected") }
    return NoticePage(through_seq: reviewed ? 84 : 83, has_more: false, notices: [], waiting_seqs: [],
                      needs_you: reviewed ? [] : [pendingBrief])
}
precondition(reviewModel.review(for: initialRow) == nil)
await reviewModel.refresh(a).value
let pendingRow = reviewModel.items(for: current)[0]
await reviewModel.mark([pendingRow.id], dismiss: true)
precondition(reviewModel.items(for: current).count == 1)
let longBrief = String(repeating: "x", count: 32760) + "\n**end**"
let privateNote = "--don't \"run\"\n$(echo test)"
let review = reviewModel.review(for: pendingRow, read: { connection, id in
    precondition(connection == a && id == "hin_a")
    reviewReads += 1
    let data: [String: Any] = [
        "id": id, "state": reviewed ? "accepted" : "pending", "summary": "<plain>", "source": "Agent",
        "body": longBrief, "refs": ["[link](file:///tmp)"], "labels": ["mobile"],
        "source_packet": ["id": "pkt_a", "handle": "abc", "title": "Feed", "body_md": "Packet",
                          "state": "merged", "execution": "handoff", "go_on_clear": 0],
        "attachments": [["name": "a", "type": "text/plain", "size": 1], ["name": "b", "type": "image/png", "size": 2]]
    ]
    return try JSONDecoder().decode(HandinDetail.self, from: JSONSerialization.data(withJSONObject: data))
}, write: { connection, brief, action, value in
    precondition(connection == a && brief.id == "hin_a" && action == .accept && value == privateNote)
    reviewWrites += 1
    await Task.yield()
    reviewed = true
    reviewOffline = true
    throw ConnectionError.message("Lost reply")
})!
precondition(reviewReads == 0 && !review.canSubmit)
await review.load()
precondition(review.wording == "<plain>" && review.detail?.body == longBrief && review.detail?.attachments.count == 2)
workspace[a].openPacket("pkt_a", source: review.detail?.source_packet)
precondition(workspace[a].archivedSource?.body_md == "Packet")
review.wording = privateNote
await reviewModel.refresh(a).value
precondition(reviewReads == 1 && reviewModel.review(for: pendingRow) === review)
let sendReview = Task { await review.submit(.accept, in: reviewModel) }
await review.submit(.accept, in: reviewModel)
await sendReview.value
precondition(reviewWrites == 1 && review.uncertain && !review.canSubmit && review.detail?.body == longBrief)
precondition(!reviewModel.canReview(a, id: review.id))
reviewOffline = false
await reviewModel.refresh(a).value
for _ in 0..<100 where review.outcome == nil { await Task.yield() }
precondition(review.outcome?.state == .accepted && !review.uncertain && reviewWrites == 1)
precondition(reviewModel.items(for: current).isEmpty)

// The SSH process receives a complete JSON string on stdin, including shell syntax.
let echoInput = Process()
echoInput.executableURL = URL(fileURLWithPath: "/bin/cat")
let echoed = try await SSHRead(kind: "handin").run(echoInput, timeout: 5, input: JSONEncoder().encode(privateNote)) {
    try JSONDecoder().decode(String.self, from: $0)
}
precondition(echoed == privateNote)
