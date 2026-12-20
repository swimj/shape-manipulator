import Foundation

enum BannerKind: String, CaseIterable {
    case question, proposal, plan, runFailure, serviceFailure, blockedMerge, feedback
    case research, firstTurn, sync, workProblem, merge, opened, revision, feedbackUpdate

    var label: String {
        switch self {
        case .question: "Blocked questions"
        case .proposal: "Proposal decisions"
        case .plan: "Attached plans"
        case .runFailure: "Run failures"
        case .serviceFailure: "Service failures"
        case .blockedMerge: "Blocked merges"
        case .feedback: "PR feedback needing you"
        case .research: "Research answers"
        case .firstTurn: "Research first turns"
        case .sync: "Due syncs"
        case .workProblem: "Other Work problems"
        case .merge: "Merges (quiet)"
        case .opened: "PR openings"
        case .revision: "Other brief revisions"
        case .feedbackUpdate: "Other PR feedback"
        }
    }

    var preferenceKey: String { "banner/\(rawValue)" }

    func enabled(in defaults: UserDefaults = .standard) -> Bool {
        defaults.object(forKey: preferenceKey) as? Bool ?? ![.opened, .revision, .feedbackUpdate].contains(self)
    }

    static func forNotice(_ notice: InboxNotice) -> BannerKind? {
        switch notice.kind {
        case "run_blocked":
            // The original feed distinguishes plans only by their fixed label.
            return notice.execution == "attached" || notice.line == "Attached plan ready for you" ? .plan : .question
        case "packet_proposed", "packet_flagged", "packet_reproposed_after_go": return .proposal
        case "run_failed": return .runFailure
        case "service_deploy_failed", "service_restart_failed", "service_rollback_failed": return .serviceFailure
        case "pr_merge_blocked": return .blockedMerge
        case "pr_feedback_finished": return notice.class == .needsReply ? .feedback : .feedbackUpdate
        case "research_finished": return .research
        case "research_thread_finished": return .firstTurn
        case "sync_due": return .sync
        case "packet_merged": return .merge
        case "pr_opened": return .opened
        case "packet_revised", "packet_revised_after_go": return notice.decision_seq == nil ? .revision : .proposal
        default: return nil
        }
    }
}

struct BannerTarget: Codable, Equatable {
    let connection: Connection
    let packet: String?
    let sequence: Int?

    var item: InboxItem.ID? { sequence.map { InboxItem.ID(connection: connection, seq: $0) } }

    func open(in workspace: inout Workspace) {
        if let packet { workspace[connection].openPacket(packet) }
        else { workspace[connection].show(.inbox) }
    }
}

struct Banner {
    let kind: BannerKind
    let target: BannerTarget
    let reason, body: String
    var request: Int? = nil
    var title: String { "\(target.connection.instance) · \(reason)" }

    static func arrivals(_ notices: [InboxNotice], waiting: Set<Int>, for connection: Connection) -> [Banner] {
        // A proposal can come back from discussion during this very poll.
        let returned = Set(notices.compactMap(\.decision_seq))
        var decisions = Set<Int>()
        return notices.compactMap { row in
            guard let kind = BannerKind.forNotice(row), row.actionable != false else { return nil }
            if row.class == .needsReply && (!waiting.contains(row.seq) || returned.contains(row.seq)) { return nil }
            if let seq = row.decision_seq, !waiting.contains(seq) || !decisions.insert(seq).inserted { return nil }
            let target = BannerTarget(connection: connection, packet: row.packet_id, sequence: row.seq)
            let detail = [row.handle, row.title].compactMap { $0 }.joined(separator: " · ")
            return Banner(kind: kind, target: target,
                          reason: row.decision_seq == nil ? row.line : "Revised · awaiting decision",
                          body: detail.isEmpty ? "Open in Inbox" : detail,
                          request: row.class == .needsReply ? row.seq : row.decision_seq)
        }
    }

    static func merged(_ group: [Banner]) -> Banner {
        let last = group.last!
        if group.count == 1 { return last }
        return Banner(kind: .merge, target: BannerTarget(connection: last.target.connection, packet: nil,
                                                        sequence: last.target.sequence),
                      reason: "\(group.count) packets merged",
                      body: group.suffix(3).map(\.body).joined(separator: ", "))
    }
}

// Use live comparisons only. A cleared problem can recur, even at the same stop.
struct ProblemBaseline {
    private var previous: [String: WorkProblem]?

    mutating func arrivals(_ problems: [WorkProblem], for connection: Connection,
                           covered: Set<String> = []) -> [Banner] {
        let old = previous
        previous = Dictionary(problems.map { ($0.packet_id, $0) }, uniquingKeysWith: { _, last in last })
        guard let old else { return [] }
        return problems.compactMap { problem in
            let prior = old[problem.packet_id]
            guard !covered.contains(problem.packet_id),
                  prior?.kind != problem.kind || prior?.key != problem.key else { return nil }
            return Banner(kind: .workProblem,
                          target: BannerTarget(connection: connection, packet: problem.packet_id, sequence: nil),
                          reason: problem.reason,
                          body: [problem.handle, problem.title].compactMap { $0 }.joined(separator: " · "))
        }
    }
}

// A session starts on the first complete read, regardless of the saved Inbox
// cursor. Throw it away after any gap. Switching projects leaves it intact.
struct BannerSession {
    private var live = false
    private var legacy = false
    private var baseline = ProblemBaseline()
    private var snapshotThrough: Int?

    mutating func committed(_ archive: NoticeArchive, after cursor: Int, attention: [WorkProblem]?,
                            for connection: Connection) -> [Banner] {
        defer { live = true }
        let fresh = live ? archive.notices.filter { $0.seq > cursor } : []
        var banners = Banner.arrivals(fresh, waiting: archive.waiting ?? [], for: connection)
        legacy = attention == nil
        if let attention {
            let covered = Set(banners.filter { $0.request != nil }.compactMap { $0.target.packet })
            banners += baseline.arrivals(attention, for: connection, covered: covered)
        }
        return live ? banners : []
    }

    mutating func snapshot(_ snapshot: Snapshot?, for connection: Connection) -> [Banner] {
        // The initial snapshot can beat the first feed page. Only seed in that case.
        guard !live || legacy else { return [] }
        defer { snapshotThrough = snapshot?.through_seq }
        guard let snapshot else {
            baseline = ProblemBaseline()
            return []
        }
        // A stop first seen with an unhandled reply already has its own feed
        // notice. Only alert on subsequent trouble at that same stop.
        let problems = snapshot.workProblems
        let covered = Set(problems.filter {
            $0.kind == "reply" && (Int($0.key) ?? 0) > (snapshotThrough ?? 0)
        }.map(\.packet_id))
        let arrivals = baseline.arrivals(problems, for: connection, covered: covered)
        return live ? arrivals : []
    }
}
