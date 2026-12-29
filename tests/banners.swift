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
    ("merge_check_failed", .mergeCheck),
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
var review = notice(1, "run_blocked", reply: true, packet: "layout")
review.reference = "codex://threads/01a2c228-b59a-7c11-8125-ad7623e7b316"
review.detail = "Compare layouts"
let reviewBanner = Banner.arrivals([review], waiting: [1], for: b).first!
precondition(reviewBanner.kind == .checkIn && reviewBanner.body.contains("Compare layouts"))
review.reference = "codex://threads/../other"
precondition(review.checkInLink == nil)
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

defaults.removePersistentDomain(forName: suite)

// Catch up from disk while another project is unreachable.
let store = NoticeStore(directory: directory)
func page(_ through: Int, _ rows: [InboxNotice] = [], waiting: Set<Int> = [], more: Bool = false,
          problems: [WorkProblem] = [], active: Set<Int>? = []) -> NoticePage {
    NoticePage(through_seq: through, has_more: more, notices: rows, waiting_seqs: waiting, attention: problems, actionable_seqs: active)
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
let inbox = InboxModel(store: store, defaults: defaults) { connection, _, _ in
    if connection == a { await withCheckedContinuation { resumeA = $0 } }
    if connection == a || pages.isEmpty { throw ConnectionError.message("Offline") }
    return pages.removeFirst()
}
inbox.deliver = { received += $0 }
let slow = inbox.refresh(a)
await inbox.refresh(b).value
precondition(received.map(\.title) == ["b · 1 thing needs you"])
try await inbox.posted(received.removeFirst())
await inbox.refresh(b).value
precondition(inbox.ready(received[0]) != nil)
precondition(received.map(\.kind) == [.question, .proposal, .research])
precondition(received.allSatisfy { $0.title.hasPrefix("b · ") })
precondition(inbox.items(for: [b]).count == 3)
for banner in received { try await inbox.posted(banner) }
resumeA?.resume()
await slow.value
precondition(inbox.errors[a] != nil)
for _ in 0..<4 { await inbox.refresh(b).value }
precondition(received.compactMap(\.target.packet) == ["q", "p", "q", "child"])
await inbox.refresh(b).value
precondition(inbox.errors[b] != nil)
pages = [page(14, [notice(14, "sync_due")], active: [14]),
         page(15, [notice(15, "run_failed", packet: "f")], active: [15])]
await inbox.refresh(b).value
inbox.stop()
await inbox.refresh(b).value
precondition(received.count == 7 && inbox.ready(received[0]) == nil)
precondition(received[5].kind == .onReturn && received[5].target.packet == nil && received[5].body == "sync_due")
precondition(inbox.ready(received[5]) == nil && received[6].target.packet == "f")
try await inbox.posted(received[6])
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
precondition(modern.committed(saved, after: 0, attention: [issue], for: b, defaults: defaults).first?.target.packet == "q")
precondition(modern.snapshot(unhandled, for: b).isEmpty)

// A new project stays quiet across interrupted seeding and relaunch, including
// Work problems that have no arrival notices. An established project resumes from
// a saved partial page, even after repeated failures.
let returnDir = directory.appending(path: "returns")
var feeds: [Connection: [NoticePage]] = [:]
var queued: [Banner] = []
@MainActor func launch() -> InboxModel {
    let model = InboxModel(store: NoticeStore(directory: returnDir), defaults: defaults) { project, _, _ in
        guard feeds[project]?.isEmpty == false else { throw ConnectionError.message("Offline") }
        return feeds[project]!.removeFirst()
    }
    model.deliver = { queued += $0 }
    return model
}
var model = launch()
feeds[a] = [page(3, [proposal], waiting: [3], more: true)]
feeds[b] = [page(0)]
await model.refresh(a).value
await model.refresh(b).value
precondition(model.errors[a] != nil && queued.isEmpty)
model = launch()
feeds[a] = [page(4, waiting: [3], problems: [child])]
await model.refresh(a).value
model.stop()
feeds[a] = [page(4, waiting: [3], problems: [child])]
await model.refresh(a).value
precondition(queued.isEmpty)
model.stop()
feeds[a] = [page(9, [blocked, decision, answered], waiting: [7, 8, 9], more: true)]
await model.refresh(a).value
await model.refresh(a).value
precondition(model.errors[a] != nil && queued.isEmpty)
model = launch()
feeds[a] = [page(10, [research], waiting: [7, 8], problems: [issue])]
feeds[b] = [page(7, [blocked], waiting: [7])]
await model.refresh(a).value
await model.refresh(b).value
precondition(queued.map(\.title) == ["a · 2 things need you", "b · 1 thing needs you"])
let many = queued.removeFirst()
let one = queued.removeFirst()
precondition(many.target.packet == nil && many.target.item == nil)
many.target.open(in: &workspace)
precondition(workspace[a].destination == .inbox)
precondition(one.target.packet == "q" && one.body.contains("q"))
try await model.posted(one)

// Re-read after authorization. A preference edit, then an answer, shrink
// the queued group. A new live request gets its own ordinary banner.
defaults.set(false, forKey: BannerKind.onReturn.preferenceKey)
precondition(model.ready(many) == nil)
defaults.set(true, forKey: BannerKind.onReturn.preferenceKey)
defaults.set(false, forKey: BannerKind.proposal.preferenceKey)
precondition(model.ready(many)?.target.packet == "q")
defaults.set(true, forKey: BannerKind.proposal.preferenceKey)
let feedback = notice(11, "pr_feedback_finished", reply: true, packet: "feedback")
feeds[a] = [page(11, [feedback], waiting: [8, 11])]
await model.refresh(a).value
precondition(queued.map(\.kind) == [.feedback])
let corrected = model.ready(many)!
precondition(corrected.title == "a · 1 thing needs you" && corrected.target.packet == "p")
try await model.posted(corrected)
try await model.posted(queued.removeFirst())
model = launch()
for _ in 0..<2 {
    feeds[a] = [page(11, waiting: [8, 11])]
    feeds[b] = [page(7, waiting: [7])]
    await model.refresh(a).value
    await model.refresh(b).value
    model.stop()
}
precondition(queued.isEmpty)

// News, resolved requests and past failures do not contribute. The last
// page supersedes early page actionability, even beyond the 200-row limit.
let failed = notice(12, "run_failed", packet: "failed")
let recovered = notice(13, "run_failed", packet: "recovered")
let mergeBlock = notice(14, "pr_merge_blocked", packet: "merge")
let due = notice(15, "sync_due")
let noise = (16...220).map { notice($0, "packet_merged") }
feeds[a] = [page(15, [failed, recovered, mergeBlock, due], more: true, active: [12, 13, 14, 15]),
            page(220, noise, problems: [child], active: [12, 14, 15])]
feeds[b] = [page(12, [answered, research, failed])]
await model.refresh(a).value
await model.refresh(b).value
precondition(queued.map(\.title) == ["a · 4 things need you"])
let updatesSummary = queued.removeFirst()
feeds[a] = [page(220, problems: [child], active: [12, 14, 15]), page(221)]
await model.refresh(a).value
precondition(model.ready(updatesSummary)?.title == "a · 4 things need you")
await model.refresh(a).value
precondition(model.ready(updatesSummary) == nil)
model.stop()
feeds[a] = [page(222, problems: [child])]
await model.refresh(a).value
precondition(queued.count == 1 && queued[0].target.packet == "child")
try await model.posted(queued.removeFirst())
model.stop()
feeds[a] = [page(222, problems: [child]), page(223)]
await model.refresh(a).value
await model.refresh(a).value
precondition(queued.isEmpty)
model.stop()
feeds[a] = [page(224, problems: [child])]
await model.refresh(a).value
precondition(queued.removeFirst().target.packet == "child")

// An older mini can still report requests without attention or current
// failure IDs. Denied delivery leaves the row and no receipt on disk.
model = launch()
plan = notice(13, "run_blocked", reply: true, packet: "plan")
plan.execution = "attached"
let oldPage = NoticePage(through_seq: 13, has_more: false, notices: [plan], waiting_seqs: [13])
defaults.set(false, forKey: BannerKind.plan.preferenceKey)
feeds[b] = [oldPage]
await model.refresh(b).value
precondition(queued.isEmpty)
defaults.set(true, forKey: BannerKind.plan.preferenceKey)
for _ in 0..<2 {
    model = launch()
    feeds[b] = [oldPage]
    await model.refresh(b).value
    precondition(queued.count == 1 && queued.removeFirst().target.packet == "plan")
    precondition(model.items(for: [b]).first?.notice.seq == 13)
}

// A failed read invalidates a summary still waiting for permission. Its
// replacement includes everything still outstanding in one group.
feeds[b] = [oldPage]
model.stop()
await model.refresh(b).value
let interrupted = queued.removeFirst()
await model.refresh(b).value
precondition(model.errors[b] != nil)
feeds[b] = [page(14, [mergeBlock], waiting: [13], active: [14])]
await model.refresh(b).value
precondition(model.ready(interrupted) == nil)
precondition(queued.map(\.title) == ["b · 2 things need you"])
try await model.posted(queued.removeFirst())
model.stop()
let nextQuestion = notice(15, "run_blocked", reply: true, packet: "new")
feeds[b] = [page(15, [nextQuestion], waiting: [13, 15], active: [14]), page(16, waiting: [13], active: [14])]
await model.refresh(b).value
precondition(queued.count == 1 && queued[0].target.packet == "new")
await model.refresh(b).value
precondition(model.ready(queued.removeFirst()) == nil && queued.isEmpty)

// Every packet banner goes to Work except merges, which reveal the exact
// merge in history. Notification payloads survive an app restart.
for (kind, _) in questions + updates {
    let row = notice(20, kind, reply: questions.contains { $0.0 == kind }, packet: "p")
    let target = Banner.arrivals([row], waiting: [20], for: b)[0].target
    target.open(in: &workspace)
    precondition(workspace[b].destination == (kind == "packet_merged" ? .merges : .work))
}
for banner in [merges[0], grouped] {
    let target = try JSONDecoder().decode(BannerTarget.self, from: JSONEncoder().encode(banner.target))
    target.open(in: &workspace)
    precondition(workspace[b].destination == .merges)
    precondition(target.mergeID == MergeItem.ID(connection: b, seq: banner.target.sequence!))
}
