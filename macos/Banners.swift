import Foundation

enum BannerKind: String, CaseIterable {
    case onReturn
    case question, checkIn, proposal, plan, runFailure, serviceFailure, blockedMerge, mergeCheck, feedback
    case research, firstTurn, sync, workProblem, merge, opened, revision, feedbackUpdate

    var label: String {
        switch self {
        case .onReturn: "Still needs you on return"
        case .question: "Blocked questions"
        case .proposal: "Proposal decisions"
        case .plan: "Attached plans"
        case .checkIn: "Codex check-ins"
        case .runFailure: "Run failures"
        case .serviceFailure: "Service failures"
        case .blockedMerge: "Blocked merges"
        case .mergeCheck: "Failed checks after merge"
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
            if notice.checkInLink != nil { return .checkIn }
            // The original feed distinguishes plans only by their fixed label.
            return notice.execution == "attached" || notice.line == "Attached plan ready for you" ? .plan : .question
        case "packet_proposed", "packet_flagged", "packet_reproposed_after_go": return .proposal
        case "run_failed": return .runFailure
        case "service_deploy_failed", "service_restart_failed", "service_rollback_failed": return .serviceFailure
        case "pr_merge_blocked": return .blockedMerge
        case "merge_check_failed": return .mergeCheck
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
    var merge: Bool?

    var mergeID: MergeItem.ID? {
        guard merge == true, let sequence else { return nil }
        return MergeItem.ID(connection: connection, seq: sequence)
    }

    var item: InboxItem.ID? { sequence.map { InboxItem.ID(connection: connection, seq: $0) } }

    func open(in workspace: inout Workspace) {
        if mergeID != nil { workspace[connection].show(.merges) }
        else if let packet { workspace[connection].openPacket(packet) }
        else { workspace[connection].show(.inbox) }
    }
}

enum BannerID: Codable, Hashable {
    case notice(Int)
    case problem(packet: String, kind: String, key: String)
}

struct Banner {
    let kind: BannerKind
    let target: BannerTarget
    let reason, body: String
    var request: Int? = nil
    var covers: Set<BannerID> = []
    var returnSession: UUID? = nil
    var title: String { "\(target.connection.instance) · \(reason)" }

    static func arrivals(_ notices: [InboxNotice], waiting: Set<Int>, for connection: Connection) -> [Banner] {
        // A proposal can come back from discussion during this very poll.
        var revisions: [Int: Int] = [:]
        for row in notices {
            if let decision = row.decision_seq { revisions[decision] = row.seq }
        }
        return notices.compactMap { row in
            guard let kind = BannerKind.forNotice(row), row.actionable != false else { return nil }
            if row.class == .needsReply && (!waiting.contains(row.seq) || revisions[row.seq] != nil) { return nil }
            if let seq = row.decision_seq, !waiting.contains(seq) || revisions[seq] != row.seq { return nil }
            let target = BannerTarget(connection: connection, packet: row.packet_id, sequence: row.seq,
                                      merge: kind == .merge ? true : nil)
            let detail = kind == .checkIn
                ? ["sm: " + (row.title ?? ""), row.detail, row.reference].compactMap { $0 }.joined(separator: " · ")
                : [row.handle, row.title].compactMap { $0 }.joined(separator: " · ")
            let request = row.class == .needsReply ? row.seq : row.decision_seq
            var covers = Set<BannerID>()
            if let request {
                covers = [.notice(request), .notice(row.seq)]
            } else if [.runFailure, .blockedMerge, .sync].contains(kind) {
                covers = [.notice(row.seq)]
            }
            return Banner(kind: kind, target: target,
                          reason: row.decision_seq == nil ? row.line : "Revised · awaiting decision",
                          body: detail.isEmpty ? "Open in Inbox" : detail,
                          request: request, covers: covers)
        }
    }

    static func problem(_ problem: WorkProblem, for connection: Connection) -> Banner {
        Banner(kind: .workProblem,
               target: BannerTarget(connection: connection, packet: problem.packet_id, sequence: nil),
               reason: problem.reason,
               body: [problem.handle, problem.title].compactMap { $0 }.joined(separator: " · "),
               covers: [.problem(packet: problem.packet_id, kind: problem.kind, key: problem.key)])
    }

    // Only the final page can say what is still active across the entire archive.
    static func current(_ archive: NoticeArchive, attention: [WorkProblem]?, for connection: Connection) -> [Banner] {
        let requests = archive.notices.filter { $0.class == .needsReply || $0.decision_seq != nil }
        return arrivals(requests + (archive.actionable ?? []), waiting: archive.waiting ?? [], for: connection)
            + (attention ?? []).map { problem($0, for: connection) }
    }

    // When an unhandled answer and its original question arrive together, show
    // one request and remember both identities. Later trouble can alert on its own.
    static func coalesced(_ banners: [Banner]) -> [Banner] {
        var result = banners.filter { $0.kind != .workProblem }
        for issue in banners where issue.kind == .workProblem {
            if let index = result.firstIndex(where: { $0.request != nil && $0.target.packet == issue.target.packet }) {
                result[index].covers.formUnion(issue.covers)
            } else {
                result.append(issue)
            }
        }
        return result
    }

    static func merged(_ group: [Banner]) -> Banner {
        let last = group.last!
        if group.count == 1 { return last }
        return Banner(kind: .merge, target: BannerTarget(connection: last.target.connection, packet: nil,
                                                        sequence: last.target.sequence, merge: true),
                      reason: "\(group.count) packets merged",
                      body: group.suffix(3).map(\.body).joined(separator: ", "))
    }
}

// Use live comparisons only. A cleared problem can recur, even at the same stop.
struct ProblemBaseline {
    private var previous: [String: WorkProblem]?

    mutating func arrivals(_ problems: [WorkProblem], for connection: Connection) -> [Banner] {
        let old = previous
        previous = Dictionary(problems.map { ($0.packet_id, $0) }, uniquingKeysWith: { _, last in last })
        guard let old else { return [] }
        return problems.compactMap { problem in
            let prior = old[problem.packet_id]
            guard prior?.kind != problem.kind || prior?.key != problem.key else { return nil }
            return Banner.problem(problem, for: connection)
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

    private let id = UUID()
    private var current: [Banner] = []

    // Authorization can outlast a refresh or even a failed read. Narrow the
    // original group without taking new live arrivals or another session's work.
    func summary(for connection: Connection, covered: Set<BannerID>, defaults: UserDefaults,
                 original: Banner? = nil, excluding: (Banner) -> Bool = { _ in false }) -> Banner? {
        guard BannerKind.onReturn.enabled(in: defaults) else { return nil }
        if let original, original.returnSession != id { return nil }
        let members = Banner.coalesced(current.filter { candidate in
            if excluding(candidate) { return false }
            if let original, !candidate.covers.isSubset(of: original.covers) { return false }
            return !candidate.covers.isSubset(of: covered) && candidate.kind.enabled(in: defaults)
        })
        guard let first = members.first else { return nil }
        let target = BannerTarget(connection: connection, packet: nil, sequence: nil)
        let single = members.count == 1
        let detail = first.target.packet == nil ? first.reason : "\(first.reason) · \(first.body)"
        return Banner(kind: .onReturn, target: single && first.target.packet != nil ? first.target : target,
                      reason: single ? "1 thing needs you" : "\(members.count) things need you",
                      body: single ? detail : "Open this project’s Inbox",
                      covers: Set(members.flatMap(\.covers)), returnSession: id)
    }

    mutating func committed(_ archive: NoticeArchive, after cursor: Int, attention: [WorkProblem]?,
                            for connection: Connection, defaults: UserDefaults = .standard,
                            arrivals: [InboxNotice]? = nil) -> [Banner] {
        defer { live = true }
        legacy = attention == nil
        current = Banner.current(archive, attention: attention, for: connection)
        let problems = attention.map { baseline.arrivals($0, for: connection) } ?? []
        guard live else {
            let banner = summary(for: connection, covered: archive.covered ?? [], defaults: defaults)
            return banner.map { [$0] } ?? []
        }
        let fresh = arrivals ?? archive.notices.filter { $0.seq > cursor }
        let banners = Banner.arrivals(fresh, waiting: archive.waiting ?? [], for: connection)
        return Banner.coalesced(banners + problems)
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
        let arrivals = baseline.arrivals(problems, for: connection).filter { !covered.contains($0.target.packet ?? "") }
        return live ? arrivals : []
    }
}
