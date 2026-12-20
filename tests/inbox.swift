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
        return NoticePage(through_seq: 3, has_more: false, notices: [opened, opened], waiting_seqs: [])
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
precondition(inbox.errors[b] == nil && inbox.items(for: all).map(\.connection) == [b, a])
precondition(inbox.items(for: current).map(\.group) == [.needsReply])
precondition(chat.draft == "still typing" && chat.transcript.readingBlock == position)
precondition(chat.transcript.blocks.map(\.text) == ["Reading this"])
precondition(workspace[a].destination == .chief && chats.existing(b) == nil)

let proposal = inbox.items(for: current)[0]
let pr = inbox.items(for: all)[0]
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
    if connection == b { throw ConnectionError.message("Offline") }
    // An overlap must not resurrect a dismissal. Repeated reads are idempotent.
    return NoticePage(through_seq: 60, has_more: false, notices: first.notices + [sync], waiting_seqs: [2])
}
await restored.refresh(b).value
await restored.refresh(a).value
await restored.refresh(a).value
await restored.refresh(a).value
precondition(resumed == [3, 45, 46, 60])
let items = restored.items(for: all)
precondition(items.map(\.notice.seq) == [47, 2] && items.map(\.read) == [false, true])
precondition(restored.errors[b] != nil && restored.errors[a] == nil)

workspace[a].show(.inbox)
precondition(workspace[a].primary == .inbox && !Destination.inbox.usesSnapshot)
precondition(Workspace(defaults: defaults)[a].destination == .inbox)
items[0].open(in: &workspace)
precondition(workspace[a].destination == .inbox)
items[1].open(in: &workspace)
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
precondition(reconciled.filter { $0.group == .update }.map(\.notice.seq) == [5, 3, 2])
precondition(reconciled.filter { $0.read }.map(\.notice.seq) == [2, 1])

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
        InboxNotice(seq: seq, ts: sync.ts, kind: "packet_proposed", project: connection.instance,
                    line: "Waiting", packet_id: "pkt_\(seq)", handle: nil, title: nil, class: .needsReply)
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
await batch.mark(toDismiss) // Stale IDs must not reappear in the read set.
checkWrites(2)
precondition(Set(batch.items(for: all).map(\.id)) == Set(rows.map(\.id)).subtracting(toDismiss))
let afterDismiss = NoticeStore(directory: batchDir)
for connection in all {
    let archive = try await afterDismiss.load(connection)
    precondition(archive.read == (connection == a ? [3] : [2, 4]))
    precondition(archive.notices.map(\.seq) == (connection == a ? [3, 4, 5] : [2, 4, 5]))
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
precondition(partial.errors[a] == "Save failed")
precondition(partial.items(for: [a]).map(\.notice.seq) == [5, 4, 3])
precondition(partial.items(for: [b]).map(\.notice.seq) == [2])
let reopened = NoticeStore(directory: batchDir)
for store in [failingStore, reopened] {
    let unchanged = try await store.load(a)
    let saved = try await store.load(b)
    precondition(unchanged.notices.map(\.seq) == [3, 4, 5] && unchanged.read == [3])
    precondition(saved.notices.map(\.seq) == [2] && saved.read == [2])
}
