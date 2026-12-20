let directory = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
let suite = "banner-tests.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer {
    try? FileManager.default.removeItem(at: directory)
    defaults.removePersistentDomain(forName: suite)
}
let a = Connection(host: "mini", instance: "a")
let b = Connection(host: "mini", instance: "b")

func notice(_ seq: Int, _ kind: String, reply: Bool = false, packet: String? = nil) -> InboxNotice {
    InboxNotice(seq: seq, ts: "", kind: kind, project: "b", line: kind,
                packet_id: packet, handle: packet, title: packet, class: reply ? .needsReply : .update)
}

let questions: [(String, BannerKind)] = [
    ("run_blocked", .question), ("packet_proposed", .proposal), ("packet_flagged", .proposal),
    ("packet_reproposed_after_go", .proposal), ("pr_feedback_finished", .feedback)
]
let updates: [(String, BannerKind)] = [
    ("packet_merged", .merge), ("pr_merge_blocked", .blockedMerge), ("run_failed", .runFailure),
    ("research_finished", .research), ("research_thread_finished", .firstTurn), ("sync_due", .sync),
    ("service_deploy_failed", .serviceFailure), ("service_restart_failed", .serviceFailure),
    ("service_rollback_failed", .serviceFailure), ("packet_revised", .revision),
    ("packet_revised_after_go", .revision), ("pr_opened", .opened), ("pr_feedback_finished", .feedbackUpdate)
]
for (kind, expected) in updates + questions {
    let reply = questions.contains { $0.1 == expected }
    let row = notice(1, kind, reply: reply)
    precondition(Banner.arrivals([row], waiting: [1], for: b).map(\.kind) == [expected])
    precondition(Banner.arrivals([row], waiting: [], for: b).isEmpty == reply)
}
for kind in BannerKind.allCases {
    let enabled = ![BannerKind.opened, .revision, .feedbackUpdate].contains(kind)
    precondition(kind.enabled(in: defaults) == enabled)
    defaults.set(!enabled, forKey: kind.preferenceKey)
    precondition(kind.enabled(in: defaults) != enabled)
}
var plan = notice(1, "run_blocked", reply: true)
plan.execution = "attached"
precondition(BannerKind.forNotice(plan) == .plan)
var sync = notice(2, "sync_due")
sync.actionable = false
precondition(Banner.arrivals([sync], waiting: [], for: b).isEmpty)
var revised = notice(5, "packet_revised")
revised.decision_seq = 3
let proposal = notice(3, "packet_proposed", reply: true)
precondition(Banner.arrivals([proposal, revised], waiting: [3], for: b).map(\.kind) == [.proposal])
precondition(Banner.arrivals([revised], waiting: [], for: b).isEmpty)
let merges = Banner.arrivals([notice(1, "packet_merged", packet: "x"), notice(2, "packet_merged", packet: "y")],
                              waiting: [], for: b)
precondition(Banner.merged([merges[0]]).target.packet == "x")
let grouped = Banner.merged(merges)
precondition(grouped.kind == .merge && grouped.target.packet == nil && grouped.target.item?.seq == 2)
precondition(grouped.title == "b · 2 packets merged")

// Start from a durable Inbox installed before banners. The first multi-page
// catch-up, failed reads and a connection reset all leave a silent baseline.
let store = NoticeStore(directory: directory)
func page(_ through: Int, _ rows: [InboxNotice] = [], waiting: Set<Int> = [], more: Bool = false,
          problems: [WorkProblem] = []) -> NoticePage {
    NoticePage(through_seq: through, has_more: more, notices: rows, waiting_seqs: waiting, attention: problems)
}
_ = try await store.append(page(2), for: b)
let blocked = notice(7, "run_blocked", reply: true, packet: "q")
let decision = notice(8, "packet_proposed", reply: true, packet: "p")
let answered = notice(9, "run_blocked", reply: true, packet: "gone")
let research = notice(10, "research_finished")
let issue = WorkProblem(packet_id: "q", handle: "qq", title: "Test", kind: "reply", key: "7")
let child = WorkProblem(packet_id: "child", handle: "cc", title: "Test", kind: "parent", key: "parent")
var pages = [
    page(4, [proposal], waiting: [3], more: true), page(6, [notice(6, "sync_due")], waiting: [3]),
    page(9, [blocked, blocked, decision, answered], waiting: [7, 8, 9], more: true),
    page(10, [research], waiting: [7, 8], problems: [issue]),
    page(10, [blocked, research], waiting: [7, 8], problems: [issue]),
    page(11, waiting: [8]), page(12, waiting: [7, 8], problems: [issue, child]),
    page(13, waiting: [7, 8], problems: [issue, child])
]
var received: [Banner] = []
var resumeA: CheckedContinuation<Void, Never>?
let inbox = InboxModel(store: store) { connection, _, _ in
    if connection == a { await withCheckedContinuation { resumeA = $0 } }
    if connection == a || pages.isEmpty { throw ConnectionError.message("Offline") }
    return pages.removeFirst()
}
inbox.deliver = { received += $0 }
let slow = inbox.refresh(a)
await inbox.refresh(b).value
precondition(received.isEmpty)
await inbox.refresh(b).value
precondition(inbox.stillWaiting(received[0]))
precondition(received.map(\.kind) == [.question, .proposal, .research])
precondition(received.allSatisfy { $0.title.hasPrefix("b · ") })
precondition(inbox.items(for: [b]).count == 6)
resumeA?.resume()
await slow.value
precondition(inbox.errors[a] != nil)
for _ in 0..<4 { await inbox.refresh(b).value }
precondition(received.compactMap(\.target.packet) == ["q", "p", "q", "child"])
await inbox.refresh(b).value
precondition(inbox.errors[b] != nil)
pages = [page(14, [notice(14, "sync_due")]), page(15, [notice(15, "run_failed")])]
await inbox.refresh(b).value
inbox.stop()
await inbox.refresh(b).value
precondition(received.count == 5 && !inbox.stillWaiting(received[0]))
let saved = try await NoticeStore(directory: directory).load(b)
precondition(saved.through == 15 && saved.notices.last?.seq == 15)

var workspace = Workspace(defaults: defaults)
workspace[a].show(.chief)
let target = try JSONDecoder().decode(BannerTarget.self, from: JSONEncoder().encode(received[0].target))
target.open(in: &workspace)
precondition(workspace[b].destination == .work && workspace[b].packetID == "q")
received[2].target.open(in: &workspace)
precondition(workspace[b].destination == .inbox && received[2].target.item == InboxItem.ID(connection: b, seq: 10))
precondition(workspace[a].destination == .chief)

// A snapshot can finish before discovery's first notice page. New minis
// supply attention directly. Older minis use only the extra Work problems.
func legacyView(_ seq: Int, issue: Bool = false) throws -> Snapshot {
    var packet: [String: Any] = ["id": "q", "title": "Test", "state": "blocked", "question": "Continue?",
                                 "blocked_seq": 7, "execution": "handoff", "body_md": "", "go_on_clear": 0]
    if issue { packet["reply_issue"] = "Unhandled" }
    let json: [String: Any] = ["version": 1, "through_seq": seq, "project": "b",
                               "packets": [packet], "events": [], "tensions": [], "runs": [], "wiki_seq": 0]
    return try Snapshot.decode(JSONSerialization.data(withJSONObject: json))
}
var session = BannerSession()
let question = try legacyView(7)
let unhandled = try legacyView(9, issue: true)
precondition(session.snapshot(question, for: b).isEmpty)
precondition(session.committed(saved, after: 0, attention: nil, for: b).isEmpty)
precondition(session.snapshot(unhandled, for: b).map(\.kind) == [.workProblem])
precondition(session.snapshot(unhandled, for: b).isEmpty)
var modern = BannerSession()
precondition(modern.snapshot(question, for: b).isEmpty)
precondition(modern.committed(saved, after: 0, attention: [issue], for: b).isEmpty)
precondition(modern.snapshot(unhandled, for: b).isEmpty)
