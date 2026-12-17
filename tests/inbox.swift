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
{"through_seq":45,"has_more":true,"notices":[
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
let inbox = InboxModel(store: store) { connection, cursor in
    if connection == b {
        return NoticePage(through_seq: 3, has_more: false, notices: [opened, opened])
    }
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
precondition(inbox.errors[b] == nil && inbox.items(for: all).map(\.connection) == [b, a])
precondition(inbox.items(for: current).map(\.notice.class) == [.needsReply])
precondition(chat.draft == "still typing" && chat.transcript.readingBlock == position)
precondition(chat.transcript.blocks.map(\.text) == ["Reading this"])
precondition(workspace[a].destination == .chief && chats.existing(b) == nil)

let proposal = inbox.items(for: current)[0]
let pr = inbox.items(for: all)[0]
await inbox.mark(proposal, dismiss: true)
await inbox.mark(pr)
precondition(workspace[b].packetID == nil && workspace[a].destination == .chief)
let disk = NoticeStore(directory: directory)
let anotherHost = try await disk.load(other)
precondition(anotherHost.through == 0 && anotherHost.notices.isEmpty)
var resumed: [Int] = []
let restored = InboxModel(store: disk) { connection, cursor in
    resumed.append(cursor)
    if connection == b { throw ConnectionError.message("Offline") }
    // An overlap must not resurrect a dismissal. Repeated reads are idempotent.
    return NoticePage(through_seq: 60, has_more: false, notices: first.notices + [sync])
}
await restored.refresh(b).value
await restored.refresh(a).value
await restored.refresh(a).value
precondition(resumed == [3, 45, 60])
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
