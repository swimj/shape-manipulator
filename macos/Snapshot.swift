import Foundation
import OSLog
import Combine

enum NoticeClass: String, Codable {
    case needsReply = "needs_reply", update
}

struct InboxNotice: Codable, Equatable {
    struct SourcePacket: Codable, Equatable {
        let handle, title: String
        let pr_url: String?
    }

    let seq: Int
    let ts, kind, project, line: String
    let packet_id, handle, title: String?
    let `class`: NoticeClass
    var execution: String? = nil
    var actionable: Bool? = nil
    var decision_seq: Int? = nil
    var detail, reference: String?
    var source_packet: SourcePacket?
    var can_review: Bool?

    var checkInLink: URL? {
        guard kind == "run_blocked", let reference, reference.hasPrefix("codex://threads/") else { return nil }
        return codexThread(String(reference.dropFirst("codex://threads/".count)))
    }
}

private func codexThread(_ id: String?) -> URL? {
    guard let id, UUID(uuidString: id) != nil else { return nil }
    return URL(string: "codex://threads/\(id)")
}

enum HandinState: String, Codable {
    case pending, accepted, dismissed, reference
}

struct HandinDetail: Codable {
    struct Attachment: Codable {
        let name, type: String
        let size: Int
    }
    let id, summary, source, body: String
    let history_id: String?
    let state: HandinState
    let source_packet: Packet?
    let refs, labels: [String]
    let attachments: [Attachment]
}

enum HandinAction: String { case accept, dismiss }

struct HandinResult: Decodable {
    let state: HandinState
    let applied: Bool
}

struct NoticePage: Decodable {
    let through_seq: Int
    let has_more: Bool
    let notices: [InboxNotice]
    let waiting_seqs: Set<Int>
    var attention: [WorkProblem]? = nil
    var actionable_seqs: Set<Int>? = nil
    var needs_you: [InboxNotice]?
}

struct MergeIdea: Codable {
    struct Reference: Codable {
        let handle, pr_url: String
    }

    let text: String
    let related: [Reference]
}

struct MergeConcern: Codable {
    let summary, handin_id: String
    var state: HandinState

    func displaying(_ effects: [DecisionEffect]) -> Self {
        guard state == .pending, let review = effects.first(where: { $0.target == .handin(handin_id) })?.review
        else { return self }
        var result = self
        result.state = review
        return result
    }

    var outcome: String {
        switch state {
        case .pending: "Pending"
        case .accepted: "Accepted"
        case .dismissed: "Dismissed"
        case .reference: "Filed as a reference"
        }
    }
}

struct MergeEntry: Codable {
    let seq: Int
    let ts, kind, title, summary: String
    let packet_id, handle, blurb, attention_reason, pr_url: String?
    var concerns: [MergeConcern]?
    var idea: MergeIdea?
    var hand_checks: [String]?

    var text: String {
        if let blurb, !blurb.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { return blurb }
        return summary
    }
}

struct MergeArchive: Codable {
    let through: Int
    let entries: [MergeEntry]
    let hasMore: Bool

    var pendingReviews: Set<String> {
        Set(entries.flatMap { $0.concerns ?? [] }.compactMap { $0.state == .pending ? $0.handin_id : nil })
    }
}

struct MergePage: Decodable {
    let through_seq: Int
    let has_more: Bool
    let entries: [MergeEntry]
    var handin_reviews: [String: HandinState]?
    var completion_updates: [MergeEntry]?
}

struct CheckFix: Codable {
    let head: String
    let failed: [String]
    let pending: Bool
    let limited: Bool?
    let attention_seq: Int?
    let stage, attention, outcome, diagnosis, diagnosed_head: String?

    var outcomeLabel: String? {
        switch outcome {
        case "fixed": return "Check fix pushed"
        case "unrelated": return "Check failure unrelated to this PR"
        case "undetermined": return "Check failure undetermined"
        case "needs_decision": return "Check fix decision requested"
        default: return nil
        }
    }

    var label: String {
        switch stage {
        case "queued": return "Checks failed · fix queued"
        case "agent": return "Checks failed · fix running"
        case "verify": return "Checks failed · verifying reply"
        default: break
        }
        if limited == true { return "Checks failed · automatic fix limit reached" }
        if attention != nil {
            return outcome == "needs_decision" ? "Checks failed · decision needed" : "PR checks need you"
        }
        if !failed.isEmpty && pending { return "Checks failed · waiting for remaining checks" }
        if !failed.isEmpty && head != diagnosed_head { return "Checks failed" }
        return outcomeLabel ?? "PR checks"
    }
}

struct LandingPreview: Codable {
    struct Member: Codable, Identifiable {
        let id, handle, pr_url: String
        let branch, head: String?
        let decision_seq, existing: Int?
        let reason: String?
        let failed: [String]
    }
    let base: String
    let revision, review_revision: String?
    let prs: [Member]

    var complete: Bool {
        !prs.isEmpty && prs.allSatisfy {
            $0.head?.range(of: #"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\z"#, options: .regularExpression) != nil
        }
    }

    // Check results and wait reasons may change freely. Filling in an
    // unknown head is part of the initial lookup, never a change of lease.
    func matches(_ live: Self) -> Bool {
        base == live.base && prs.count == live.prs.count && zip(prs, live.prs).allSatisfy { saved, next in
            saved.id == next.id && saved.pr_url == next.pr_url && saved.branch == next.branch
                && (saved.head == nil || saved.head == next.head)
                && saved.existing == next.existing && saved.decision_seq == next.decision_seq
        }
    }
}

struct LandingReview {
    let recorded, live: LandingPreview?

    var details: LandingPreview? { live ?? recorded }
    var changed: Bool {
        guard let recorded, let live else { return false }
        return !recorded.matches(live)
    }

    func revision(reviewedChanges: Bool) -> String? {
        if changed && !reviewedChanges { return nil }
        if !changed, let recorded, recorded.complete, let revision = recorded.revision { return revision }
        guard let live, live.complete else { return nil }
        // A released mini has only the original synchronous revision.
        return live.review_revision ?? (recorded == nil ? live.revision : nil)
    }
}

struct Landing: Codable {
    let stage, reason: String
    let prs: [String]

    var label: String {
        switch stage {
        case "waiting": return "Waiting to land"
        case "resolving": return "Resolving a conflict"
        case "fixing": return "Fixing required checks"
        case "needs_you": return "Needs you"
        case "confirmed": return "Merged"
        default: return "Landing"
        }
    }

    var summary: String { reason.isEmpty ? label : label + " · " + reason }
}

struct Packet: Codable, Identifiable {
    let id, title, execution, body_md: String
    var state: String
    let shelved_at, shelve_reason: String?
    let handle, size: String?
    var go_on_clear: Int
    var urgent: Int?
    let updated_seq, revised_seq, revision_kept_go: Int?
    var decision_note: String?
    let guidance: [PacketGuidance]?
    var discussion_owner: String?
    let question, pr_url, pr_state, failure: String?
    let builds_on, parent_handle, waiting_on: String?
    var parent_state, dependency_issue: String?
    var thread_id: String?
    var checkInLink: URL? {
        state == "blocked" && stop_reason == "check_in" ? codexThread(thread_id) : nil
    }
    let stop_reason, attach_command, restack_note, rebase_stage, route_wait, dispatch_wait: String?
    let feedback_stage, feedback_question, feedback_outcome, feedback_reply: String?
    let check_fix: CheckFix?
    let pr_head: String?
    let landing_preview: LandingPreview?
    var landing: Landing?
    let restack_attention, pr_conflicting: Int?
    let blocked_seq, reply_queued: Int?
    let reply_label, reply_issue: String?
    let run_id, run_started_at: String?
    let model, reasoning_effort, service_tier, route: String?
    let activity: [ActivityEntry]?
    let completion: Completion?
    var completion_pending: Bool?
    var merged_prs: [String]?
    var app_actions: [String]?
    var actions: [PacketAction] { (app_actions ?? []).compactMap(PacketAction.init(rawValue:)) }
    var canDiscuss: Bool { ["proposed", "discuss", "deferred"].contains(state) }
    var waitingOnShaper: Bool { state == "discuss" && discussion_owner == "shaper" }

    var feedbackLabel: String? {
        switch feedback_outcome {
        case "answered": return "PR feedback answered"
        case "gap": return "PR feedback found a gap"
        case "fixed": return "PR feedback fixed and pushed"
        case "needs_decision": return state == "merged" ? "PR feedback question" : "PR feedback needs your decision"
        default:
            guard feedback_question != nil else { return nil }
            return state == "merged" ? "PR feedback" : "PR feedback needs you"
        }
    }

    var answered: Bool { state == "blocked" && reply_queued == 1 }

    var statusLabel: String {
        if answered { return reply_label ?? "Answered · waiting for lane" }
        if let landing { return landing.summary }
        if rebase_stage != nil { return "Rebase in progress" }
        if state == "approved" { return "Queued · \(execution)" }
        let status = state == "pr_open" ? "PR open" : state.replacingOccurrences(of: "_", with: " ")
        return status + " · " + execution
    }

    func parentLabel(in snapshot: Snapshot) -> String? {
        guard let builds_on else { return nil }
        // Older snapshots only identify parents that are still in Work or blocking dispatch.
        let parent = snapshot.packets.first { $0.id == builds_on }
        let name = parent_handle ?? parent?.handle ?? waiting_on ?? builds_on
        let status = parent_state ?? parent?.state ?? dependency_issue
        return name + (status.map { " · " + $0.replacingOccurrences(of: "_", with: " ") } ?? "")
    }

    private var awaitingKickoff: Bool {
        ["proposed", "discuss", "deferred", "approved", "queued"].contains(state)
    }

    private var recordedSettings: String? {
        let tier = service_tier == "default" ? nil : service_tier
        let parts = [model, reasoning_effort, tier].compactMap { $0 }
        guard !parts.isEmpty else { return nil }
        let prefix = execution == "attached" ? "Planning · " : ""
        return prefix + parts.joined(separator: " · ")
    }

    var routeSummary: String? {
        let label: String?
        switch route {
        case "pinned": label = "Pinned settings"
        case "default", nil: label = nil
        case let name?: label = name.capitalized + " route"
        }
        guard execution == "attached", !awaitingKickoff, let recordedSettings else { return label }
        return [label, recordedSettings].compactMap { $0 }.joined(separator: " · ")
    }

    func packetSettings(routes: [String: RouteSettings]?) -> String? {
        if !awaitingKickoff {
            let parts = [route.map { "Route: " + $0 }, recordedSettings].compactMap { $0 }
            return parts.isEmpty ? nil : parts.joined(separator: " · ")
        }
        // An older mini can supply a requested pair without its route.
        guard let route else { return RouteSettings(model: model, reasoning_effort: reasoning_effort).label }
        if route == "pinned" {
            return RouteSettings(model: model, reasoning_effort: reasoning_effort).label.map { "Pinned · " + $0 }
        }
        if route != "default", let routes, routes[route] == nil {
            return "Route: " + route + " · settings unavailable"
        }
        let settings = routes?[route]
        return "Route: " + route + (settings?.label.map { " → currently " + $0 } ?? "")
    }

    var group: String {
        if state == "shelved" { return "Shelved" }
        if answered || stop_reason == "handback" { return "Queued" }
        if let landing { return landing.stage == "needs_you" ? "Needs you" : "In progress" }
        if feedback_stage != nil || check_fix?.stage != nil || rebase_stage != nil { return "In progress" }
        if check_fix?.attention != nil && ["pr_open", "merge_blocked"].contains(state) { return "Needs you" }
        if feedback_question != nil && ["pr_open", "merge_blocked"].contains(state) { return "Needs you" }
        if dependency_issue != nil || (state == "pr_open" && restack_attention == 1) { return "Needs you" }
        switch state {
        case "proposed": return go_on_clear == 0 ? "Needs you" : "Queued"
        case "discuss": return waitingOnShaper ? "Queued" : "Needs you"
        case "deferred": return "Deferred"
        case "blocked", "merge_blocked", "failed": return "Needs you"
        case "approved", "queued": return "Queued"
        case "running", "pr_open": return "In progress"
        case "merged": return "Recently merged"
        default:
            // Surface unfamiliar states from a newer snapshot for inspection.
            return "Needs you"
        }
    }

    var dependencyNote: String? {
        if let dispatch_wait { return dispatch_wait }
        if let route_wait { return route_wait }
        guard let waiting_on else { return nil }
        if parent_state == "shelved" { return "Waiting on shelved parent " + waiting_on }
        return "Waiting on " + waiting_on + (dependency_issue.map { " · parent " + $0 } ?? "")
    }

    var shelvedLabel: String? {
        guard let shelved_at else { return nil }
        let date = snapshotDate(shelved_at)?.formatted(date: .abbreviated, time: .shortened)
        return "Shelved " + (date ?? shelved_at)
    }

    var attentionReason: String {
        if let landing { return landing.summary }
        if let reply_issue { return reply_issue }
        if let reason = check_fix?.attention { return reason }
        if feedback_question != nil, ["pr_open", "merge_blocked"].contains(state), let feedbackLabel {
            return feedbackLabel
        }
        if restack_attention == 1, let restack_note { return restack_note }
        if let dependencyNote { return dependencyNote }
        switch state {
        case "proposed": return "awaiting your go"
        case "discuss": return "needs discussion"
        case "merge_blocked": return failure ?? "hand-off PR still open"
        case "blocked" where stop_reason == "check_in": return "Check-in in Codex"
        case "blocked" where stop_reason == "handback": return "Review complete · waiting to resume"
        case "blocked" where stop_reason == "plan_ready": return "attached plan ready"
        case "blocked" where execution == "handoff" && question != nil: return "Hand-off question"
        default: return state
        }
    }
}

enum PacketAction: String, Codable {
    case land, cancelLanding = "cancel-landing"
    case go, noGo = "no-go", `defer`, undefer, dismiss
    // Snapshot v1 and offline decisions use "urgent" for the Run next button.
    case runNext = "urgent", notUrgent = "not-urgent"

    var label: String {
        switch self {
        case .go: return "Go"
        case .noGo: return "No-go"
        case .defer: return "Defer"
        case .undefer: return "Undefer"
        case .dismiss: return "Dismiss"
        case .land: return "Land PR"
        case .cancelLanding: return "Cancel landing"
        case .runNext: return "Run next"
        case .notUrgent: return "Clear urgent"
        }
    }

    func confirmation(for packet: Packet) -> String {
        switch self {
        case .go:
            let mode = packet.execution == "attached" ? "attached" : "hand-off"
            return "Go is final. It approves this brief and starts work in \(mode) mode when dispatch is ready."
        case .noGo: return "Reject this packet and return its items to intake."
        case .defer: return "Park this packet for later with its brief and items together."
        case .undefer: return "Return this packet to the proposals awaiting your decision."
        case .dismiss: return "Confirm the PR was closed deliberately. This permanently dismisses the failed packet and keeps its items with it."
        case .land: return "sm waits for current work, rebases conflicts and retries a stopped rebase once. It squashes when GitHub allows. Optional checks can fail. Verified rebases and agent pushes keep approval. Outside pushes stop it. New feedback cancels it."
        case .cancelLanding: return "Withdraw approval for all remaining PRs below. A merge already submitted to GitHub can still finish."
        case .runNext:
            return "Move to the front of the ordinary queue. Hand-offs still wait for a free lane. For a separate lane, ask the Chief to mark the hand-off urgent."
        case .notUrgent:
            return "Return to the ordinary queue. Hand-offs wait for a free lane."
        }
    }

    var takesNote: Bool { self == .dismiss || self == .noGo || self == .defer }
}

struct PRStack: Codable {
    let label: String
    let packet_ids: [String]
}

struct WorkUnit: Identifiable {
    let id: String
    let group: String
    let stackLabel: String?
    let packets: [Packet]
}

struct ActivityEntry: Codable {
    let ts, kind, text: String
}

private func steerAuthor(_ actor: String?) -> String {
    actor == "human:chief" ? "Justin via chief" : "Shaper"
}

struct Steer: Codable, Identifiable {
    let seq: Int
    let handle, status, message: String
    let actor, reason: String?
    var author: String { steerAuthor(actor) }
    var id: Int { seq }
}

struct PacketGuidance: Codable, Identifiable {
    let seq: Int
    let actor, status, delivery, message: String
    let reason: String?
    var id: Int { seq }
    var author: String { steerAuthor(actor) }
    var stateLabel: String {
        switch status {
        case "waiting": return delivery == "kickoff" ? "Waiting for kickoff" : "Waiting to steer"
        case "sending": return delivery == "kickoff" ? "Sending kickoff" : "Sending steer"
        case "kickoff": return "In the kickoff"
        default: return status.capitalized
        }
    }
}

func snapshotDate(_ timestamp: String) -> Date? {
    (try? Date.ISO8601FormatStyle(includingFractionalSeconds: true).parse(timestamp))
        ?? (try? Date.ISO8601FormatStyle().parse(timestamp))
}

struct Completion: Codable {
    let summary, harvested_at: String
    let changes, decisions, follow_ups, prs: [String]
    let wiki_delta: [WikiDelta]
    let wiki_pending: Bool
    var hand_checks: [String]?

    var followUpTitle: String { hand_checks == nil ? "Follow-ups" : "Missed requirements" }
}
struct WikiDelta: Codable {
    let page, change: String
}
struct Tension: Codable, Identifiable { let id, title, body: String }
struct BacklogItem: Codable, Identifiable {
    let id, text, state: String
    let age_hours: Double
    let hold_reason: String?
    let tensions: [Tension]
}
struct Event: Codable, Identifiable {
    let seq: Int
    let ts, kind, subject: String
    let handle, title, detail, actor: String?
    var id: Int { seq }
    var action: String {
        let label = detail ?? kind.replacingOccurrences(of: "_", with: " ")
        return kind.hasPrefix("run_steer_") ? steerAuthor(actor) + " · " + label : label
    }

}
struct Run: Codable, Identifiable {
    let run_id, role: String
    let exit_code, code_reads: Int?
    let cost_usd, duration_s: Double?
    var id: String { run_id }
}
struct Page: Codable, Identifiable {
    let path, content: String
    var id: String { path }
}
struct WikiDiff: Codable, Identifiable {
    let seq: Int
    let ts: String
    let summary: String?
    let changes: [String: String]
    var id: Int { seq }
}
struct WikiSnapshot: Codable {
    let wiki_seq: Int
    let wiki: [Page]
    let diffs: [WikiDiff]
    let rebuild: WikiDiff?
}
struct RouteSettings: Codable {
    let model, reasoning_effort: String?

    var label: String? {
        let keys = [model, reasoning_effort].compactMap { $0 }
        return keys.isEmpty ? nil : keys.joined(separator: " · ")
    }
}

struct Snapshot: Codable {
    let history_id: String?
    let implementer_routes: [String: RouteSettings]?
    let version, through_seq: Int
    let project: String
    private(set) var packets: [Packet]
    private(set) var selected_rejection: Packet?
    let pr_stacks: [PRStack]?
    let backlog: [BacklogItem]?
    let tensions: [Tension]
    let events: [Event]
    let recent_steers: [Steer]?
    let runs: [Run]
    let wiki_seq: Int?
    let override_expires_at: String?
    private let wiki: [Page]?
    private let diffs: [WikiDiff]?
    private let rebuild: WikiDiff?

    var hasActiveRun: Bool {
        packets.contains { $0.state == "running" || $0.feedback_stage == "agent" || $0.check_fix?.stage == "agent" }
    }

    var includedWiki: WikiSnapshot? {
        guard let wiki, let diffs else { return nil }
        return WikiSnapshot(wiki_seq: through_seq, wiki: wiki, diffs: diffs, rebuild: rebuild)
    }

    var complete: Bool {
        version == 1 && through_seq >= 0 && (wiki_seq != nil || includedWiki != nil)
            && (0...through_seq).contains(wiki_seq ?? 0)
            && Set(packets.map(\.id)).count == packets.count
    }

    static func decode(_ data: Data) throws -> Snapshot {
        var snapshot = try JSONDecoder().decode(Snapshot.self, from: data)
        guard snapshot.version == 1 else { throw ConnectionError.message("This snapshot requires a newer app.") }
        guard snapshot.complete else {
            throw ConnectionError.message("The snapshot is incomplete or invalid.")
        }
        // Older minis omit the owner. Their recent events are newest first.
        for i in snapshot.packets.indices {
            let packet = snapshot.packets[i]
            // v1 keeps shelved packets in Deferred for clients without a Shelved group.
            if packet.state == "deferred", packet.shelved_at != nil {
                snapshot.packets[i].state = "shelved"
            }
            guard packet.state == "discuss", packet.discussion_owner == nil else { continue }
            let event = snapshot.events.first {
                $0.subject == packet.id && ($0.kind == "packet_discuss" || $0.kind == "packet_flagged")
            }
            if event?.kind == "packet_discuss" { snapshot.packets[i].discussion_owner = "shaper" }
        }
        return snapshot
    }

    // Apply only to a copy for display. A project can move forward while
    // this packet stands still, or dispatch can beat the POST response.
    func displaying(_ effects: [DecisionEffect], selected: String? = nil) -> Snapshot {
        var view = self
        for effect in effects where effect.history == history_id && effect.applies(through: through_seq) {
            guard case .packet(let id) = effect.target, let action = effect.packet,
                  let index = view.packets.firstIndex(where: { $0.id == id }),
                  let seen = effect.seen else { continue }
            var packet = view.packets[index]
            guard (packet.updated_seq ?? packet.revised_seq ?? 0) <= seen else { continue }
            // Released minis without updated_seq still report recent decisions.
            if packet.updated_seq == nil, events.contains(where: {
                $0.seq > seen && $0.subject == id && $0.kind.hasPrefix("packet_")
            }) { continue }
            switch action {
            case .go, .noGo, .defer:
                guard ["proposed", "discuss", "deferred"].contains(packet.state) else { continue }
                packet.state = action == .go ? "approved" : action == .noGo ? "rejected" : "deferred"
            case .undefer:
                guard packet.state == "deferred" else { continue }
                packet.state = "proposed"
            case .dismiss:
                guard packet.state == "failed" else { continue }
                packet.state = "dismissed"
            case .notUrgent, .runNext:
                guard packet.state == "approved", packet.run_started_at == nil else { continue }
                if action == .notUrgent { packet.urgent = 0 }
                packet.app_actions = []
                view.packets[index] = packet
                if action == .runNext, let front = view.packets.firstIndex(where: {
                    $0.state == "approved" && $0.urgent != 1 && $0.run_started_at == nil
                }), front < index {
                    view.packets.remove(at: index)
                    view.packets.insert(packet, at: front)
                }
                continue
            case .land, .cancelLanding:
                guard packet.state == "pr_open", packet.actions.contains(action) else { continue }
                if action == .land {
                    let urls = packet.landing_preview?.prs.map(\.pr_url) ?? [packet.pr_url].compactMap { $0 }
                    packet.landing = Landing(stage: "waiting", reason: "", prs: urls)
                } else {
                    guard let active = packet.landing, !["submitted", "confirmed"].contains(active.stage) else { continue }
                    packet.landing = nil
                }
                packet.app_actions = []
                view.packets[index] = packet
                continue
            }
            packet.decision_note = effect.note
            packet.discussion_owner = nil
            packet.go_on_clear = 0
            packet.dependency_issue = nil
            packet.app_actions = []
            if action == .noGo || action == .dismiss {
                view.packets.remove(at: index)
                if id == selected { view.selected_rejection = packet }
            } else {
                view.packets[index] = packet
            }
            for child in view.packets.indices where view.packets[child].builds_on == id {
                view.packets[child].parent_state = packet.state
            }
        }
        return view
    }

    var workUnits: [WorkUnit] {
        let byID = Dictionary(uniqueKeysWithValues: packets.map { ($0.id, $0) })
        var units: [WorkUnit] = []
        var stacked = Set<String>()
        for stack in pr_stacks ?? [] {
            let members = stack.packet_ids.compactMap { byID[$0] }
            guard let root = members.first else { continue }
            stacked.formUnion(members.map(\.id))
            let group = members.contains { $0.group == "Needs you" } ? "Needs you" : "In progress"
            units.append(WorkUnit(id: root.id, group: group, stackLabel: stack.label, packets: members))
        }
        for packet in packets where !stacked.contains(packet.id) {
            units.append(WorkUnit(id: packet.id, group: packet.group, stackLabel: nil, packets: [packet]))
        }
        return units
    }

    // Minis without notice-page attention still expose these through Work.
    var workProblems: [WorkProblem] {
        packets.compactMap { packet in
            guard packet.group == "Needs you" else { return nil }
            let kind: String
            var key = ""
            if let checks = packet.check_fix, checks.attention != nil {
                kind = "checks"
                key = checks.attention_seq.map(String.init) ?? ""
            } else if packet.dependency_issue != nil {
                kind = "parent"
                key = packet.builds_on ?? ""
            } else if packet.state == "pr_open", packet.restack_attention == 1, packet.feedback_question == nil {
                kind = "restack"
            } else if packet.state == "blocked" {
                if packet.reply_issue != nil { kind = "reply" }
                else if packet.execution == "attached" && packet.stop_reason == "plan_ready"
                    || packet.execution == "handoff" && !(packet.question ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    return nil
                } else { kind = "stop" }
                key = packet.blocked_seq.map(String.init) ?? ""
            } else { return nil }
            return WorkProblem(packet_id: packet.id, handle: packet.handle, title: packet.title, kind: kind, key: key)
        }
    }
}

struct WorkProblem: Codable, Equatable {
    let packet_id: String
    let handle, title: String?
    let kind, key: String

    var reason: String {
        switch kind {
        case "reply": return "Couldn’t pass on your answer"
        case "parent": return "Parent packet closed"
        case "restack": return "PR restack needs you"
        case "checks": return "PR checks need you"
        default: return "Run blocked"
        }
    }
}

// Only completed contact attempts count. SuspendingClock advances while the Mac is awake.
// Require another failure at the threshold so one missed poll can never report an outage.
@MainActor
final class MiniContact: ObservableObject {
    static let shared = MiniContact()
    static let threshold = Duration.seconds(180)
    private static let separateSSH = MiniContact()
    static var ssh: MiniContact { ReadTransport.shared.enabled ? separateSSH : shared }
    private var firstFailure: [Connection: SuspendingClock.Instant] = [:]
    @Published private(set) var unreachable: Set<Connection> = []

    func record(_ connection: Connection, reached: Bool, at now: SuspendingClock.Instant = .now) {
        guard !Task.isCancelled else { return }
        if reached {
            firstFailure.removeValue(forKey: connection)
            if unreachable.contains(connection) { unreachable.remove(connection) }
        } else if let start = firstFailure[connection] {
            if now - start >= Self.threshold, !unreachable.contains(connection) {
                unreachable.insert(connection)
            }
        } else {
            firstFailure[connection] = now
        }
    }
}

struct TransportFailure: LocalizedError {
    let detail: String
    var serviceRead = false
    var serviceReason: ConnectionReason?
    var errorDescription: String? { detail }
}

enum ConnectionError: LocalizedError {
    case message(String)
    var errorDescription: String? {
        switch self { case .message(let text): return text }
    }
}

struct InstanceSettings: Codable {
    struct Group: Codable {
        let title: String
        let description: String?
        let rows: [Setting]

        var visibleRows: [Setting] {
            // Older minis edit the two aliases and send a redundant read-only route.
            let aliases = rows.contains { $0.key == "implementer.model" }
            return rows.filter { $0.key != "routes.NAME" && (!aliases || !$0.isDefaultRoute || $0.editable == true) }
        }
    }
    let revision: String
    let groups: [Group]

    func implementerValue(_ key: String) -> String? {
        let rows = groups.lazy.flatMap(\.rows)
        if let alias = rows.first(where: { $0.key == "implementer." + key }) { return alias.value }
        let route = rows.first { $0.isDefaultRoute }
        return key == "model" ? route?.value : key == "reasoning_effort" ? route?.effort : nil
    }
}

struct ModelCatalog: Decodable {
    struct Options: Decodable {
        let reasoning_effort, service_tier: [String]?
        let default_effort: String?
    }
    let models: [String: Options]?
    let defaults: [String: String]?
    let error: String?

    var names: [String] { models?.keys.sorted() ?? [] }
}

struct Setting: Codable, Identifiable {
    let key, title, note: String
    let value, effort, pinned, until: String?
    let choices: [String]?
    let defaults: [String: [String: String]]?
    let claudeEfforts: [String]?
    let role: String?
    let editable, restart: Bool?
    struct Override: Codable {
        let until: String
        let pinned: String?
    }
    let overrides: [String: Override]?
    let modelEfforts: Bool?
    var catalogDefault: Bool?
    var source, defaultValue: String?

    var routeSource: String?
    var builtIn: RouteSettings?

    var canReset: Bool {
        guard editable == true else { return false }
        if isRoute { return routeSource == "saved" && builtIn != nil }
        return source == "saved" && defaultValue != nil
    }

    var isDefaultRoute: Bool { key == "routes.default" }

    var overrideFields: [Setting] {
        guard isDefaultRoute && editable == true else { return [] }
        return ["model", "reasoning_effort"].map { field in
            let active = overrides?[field]
            return Setting(key: "implementer." + field,
                           title: field == "model" ? "Temporary model" : "Temporary effort",
                           note: "Applies to the default route until the specified time.",
                           value: field == "model" ? value : effort, effort: nil, pinned: active?.pinned, until: active?.until,
                           choices: nil, defaults: nil, claudeEfforts: nil, role: nil,
                           editable: true, restart: restart, overrides: nil, modelEfforts: nil)
        }
    }

    func saved(_ field: String) -> String? {
        if let active = overrides?[field] { return active.pinned }
        return field == "model" ? value : effort
    }

    func routeLabel(model: String?, effort: String?) -> String {
        func label(_ field: String, _ saved: String?, _ effective: String?) -> String {
            let fallback = saved ?? "(unpinned)"
            guard let active = overrides?[field] else { return fallback }
            return "\(effective ?? "(unpinned)") (until \(active.until), then \(fallback))"
        }
        return label("model", model, value) + " · " + label("reasoning_effort", effort, self.effort)
    }

    var id: String { key }
    var isRoute: Bool { key.hasPrefix("routes.") }
    var isRunbook: Bool { key == "service.runbook" }
    var implementer: Bool { key.hasPrefix("implementer.") }
    var displayed: String {
        if let source {
            return "\(value ?? "No effort setting") (\(source))"
        }
        if catalogDefault == true { return "Catalog default" }
        if modelEfforts == true && key.hasSuffix("_effort") && value == nil { return "No effort setting" }
        let current = value ?? (isRoute || implementer ? "(unpinned)" : "(unset)")
        if isRoute {
            return routeLabel(model: saved("model"), effort: saved("reasoning_effort")) + (routeSource.map { " (\($0))" } ?? "")
        }
        if let until { return "\(current) (until \(until), then \(pinned ?? "(unpinned)"))" }
        return current
    }
}

struct SettingEdit: Identifiable {
    var id: String { key }
    let setting: Setting
    var value: String
    var effort: String
    var until = ""
    var clear = false
    // Display dependent changes in the confirmation sheet without sending them as explicit pins.
    var automatic: String?

    init(_ setting: Setting) {
        self.setting = setting
        value = setting.saved("model") ?? ""
        effort = setting.saved("reasoning_effort") ?? ""
        until = setting.until ?? ""
    }

    var key: String { setting.key }
    var proposed: String {
        if let automatic { return automatic }
        if setting.source != nil { return "\(value) (\(clear ? "default" : "saved"))" }
        if clear && setting.isRunbook { return "(unset)" }
        if setting.isRoute {
            if clear, let pair = setting.builtIn {
                return setting.routeLabel(model: pair.model, effort: pair.reasoning_effort) + " (built-in)"
            }
            return setting.routeLabel(model: value, effort: effort.isEmpty ? "catalog default" : effort)
                + (setting.routeSource == nil ? "" : " (saved)")
        }
        if clear { return setting.pinned ?? "(unpinned)" }
        if !until.isEmpty {
            let saved = setting.until == nil ? setting.value : setting.pinned
            return "\(value) (until \(until), then \(saved ?? "(unpinned)"))"
        }
        return value
    }

    struct Payload: Codable {
        var value, effort, until: String?
        var clear: Bool?
    }

    var payload: Payload {
        if clear { return Payload(clear: true) }
        return Payload(value: value, effort: effort.isEmpty ? nil : effort, until: until.isEmpty ? nil : until)
    }
}

struct SettingsDraft {
    let base: InstanceSettings
    private(set) var edits: [SettingEdit] = []
    var saving = false
    var failure: String?
    var failureDetail: String?
    var pendingSave: UUID?

    init(_ base: InstanceSettings) { self.base = base }

    var restartKeys: [String] { edits.filter { $0.setting.restart == true }.map(\.key) }

    func isStale(comparedTo settings: InstanceSettings) -> Bool { base.revision != settings.revision }

    func edit(for key: String) -> SettingEdit? { edits.first { $0.key == key } }

    func value(_ key: String) -> String? {
        edit(for: key)?.value ?? base.groups.lazy.flatMap(\.rows).first { $0.key == key }?.value
    }

    func isRouteOverride(_ row: Setting) -> Bool {
        (row.key == "implementer.model" || row.key == "implementer.reasoning_effort")
            && !base.groups.contains { $0.rows.contains { $0.key == row.key } }
    }

    private func agent(for role: String) -> String? {
        role == "research_thread" ? "codex" : value("policy.\(role)_agent")
    }

    func usesCodex(_ row: Setting) -> Bool {
        guard let role = row.role else { return row.implementer || row.isRoute }
        return !row.key.hasSuffix("_agent") && agent(for: role) == "codex"
    }

    private func resetValue(_ row: Setting) -> String? {
        guard let role = row.role, !row.key.hasSuffix("_agent"),
              let agent = edit(for: "policy.\(role)_agent"),
              let field = row.key.split(separator: "_").last else { return row.defaultValue }
        return agent.setting.defaults?[agent.value]?[String(field)] ?? row.defaultValue
    }

    func switchedDefault(_ row: Setting) -> String? {
        guard let role = row.role, let agent = edit(for: "policy.\(role)_agent"),
              agent.value != agent.setting.value, !agent.clear || row.source == "default",
              let field = row.key.split(separator: "_").last else { return nil }
        return agent.setting.defaults?[agent.value]?[String(field)]
    }

    func modelCatalog(for row: Setting, codex: ModelCatalog?, research: [String: ModelCatalog]) -> ModelCatalog? {
        if row.modelEfforts == true {
            guard let role = row.role, !row.key.hasSuffix("_agent"),
                  let agent = agent(for: role) else { return nil }
            return research[agent]
        }
        return usesCodex(row) ? codex : nil
    }

    func hasNoEffort(_ row: Setting, research: [String: ModelCatalog]) -> Bool {
        guard row.modelEfforts == true, row.key.hasSuffix("_effort"), let role = row.role else { return false }
        let catalog = modelCatalog(for: row, codex: nil, research: research)
        let model = value("policy.\(role)_model") ?? catalog?.defaults?["model"]
        if let model, let choices = catalog?.models?[model]?.reasoning_effort { return choices.isEmpty }
        return row.catalogDefault != true && row.value == nil && edit(for: "policy.\(role)_model") == nil
    }

    mutating func remove(_ key: String, research: [String: ModelCatalog] = [:]) {
        pendingSave = nil
        failure = nil
        guard let row = edit(for: key)?.setting else { return }
        edits.removeAll { $0.key == key }
        if row.defaults != nil {
            edits.removeAll { $0.setting.role == row.role }
        } else if row.modelEfforts == true {
            previewDefaults(row, research: research)
        } else {
            restoreDefault(row)
        }
    }

    private mutating func previewDefaults(_ row: Setting, research: [String: ModelCatalog]) {
        guard let role = row.role else { return }
        edits.removeAll { $0.setting.role == role && $0.automatic != nil }
        let fields = base.groups.flatMap(\.rows).filter { $0.role == role }
        guard let model = fields.first(where: { $0.key.hasSuffix("_model") }),
              let effort = fields.first(where: { $0.key.hasSuffix("_effort") }) else { return }
        let chosen = edit(for: model.key)
        let chosenModelChanged = chosen != nil && chosen?.clear != true &&
            (chosen?.value != model.value || switchedDefault(model) != nil)
        func preview(_ field: Setting, _ value: String?, _ label: String) -> SettingEdit {
            var change = SettingEdit(field)
            change.value = value ?? ""
            change.automatic = value ?? label
            if field.source != nil {
                change.automatic = (value ?? label) + (chosenModelChanged ? " (saved)" : " (default)")
            }
            return change
        }
        if chosen == nil, let name = switchedDefault(model) {
            edits.append(preview(model, name, ""))
        }
        guard edit(for: effort.key) == nil else { return }
        if let chosen, chosenModelChanged {
            let catalog = modelCatalog(for: model, codex: nil, research: research)
            let options = catalog?.models?[chosen.value]
            let label = options?.reasoning_effort == [] ? "No effort setting" :
                (options == nil ? "Model default" : "Choose an effort")
            edits.append(preview(effort, options?.default_effort, label))
        } else if let level = switchedDefault(effort) {
            edits.append(preview(effort, level, ""))
        }
    }

    private mutating func restoreDefault(_ row: Setting) {
        guard self.edit(for: row.key) == nil, let value = switchedDefault(row),
              value != row.value || row.source == "saved" else { return }
        var edit = SettingEdit(row)
        edit.value = value
        if row.source != nil { edit.automatic = value + " (default)" }
        edits.append(edit)
    }

    mutating func stage(_ edit: SettingEdit, replacing key: String, research: [String: ModelCatalog] = [:]) {
        pendingSave = nil
        guard edit.setting.editable == true, key == edit.key || !contains(edit.key) else { return }
        var edit = edit
        if edit.clear && edit.key.hasPrefix("policy.") {
            guard edit.setting.canReset, let value = resetValue(edit.setting) else { return }
            edit.value = value
        }
        if edit.setting.isRoute {
            guard ["routes.default", "routes.light", "routes.complex"].contains(edit.key) else { return }
            if edit.clear && !edit.setting.canReset { return }
        }
        if isRouteOverride(edit.setting) && !edit.clear && edit.until.isEmpty { return }
        failure = nil
        edits.removeAll { $0.key == key }
        if edit.setting.defaults != nil {
            let switching = !edit.clear && edit.value != edit.setting.value
            edits.removeAll { $0.setting.role == edit.setting.role && (switching || $0.automatic != nil) }
            // Model and effort clears follow the final agent in either edit order.
            for index in edits.indices where edits[index].setting.role == edit.setting.role && edits[index].clear {
                let field = String(edits[index].key.split(separator: "_").last!)
                if let value = edit.setting.defaults?[edit.value]?[field] { edits[index].value = value }
            }
        }
        if edit.setting.modelEfforts == true {
            var explicit = edit
            explicit.automatic = nil
            let modelKey = "policy.\(edit.setting.role ?? "")_model"
            let modelChanged = edit.key.hasSuffix("_effort") && self.edit(for: modelKey) != nil
            if explicit.proposed != edit.setting.displayed || switchedDefault(edit.setting) != nil || modelChanged {
                edits.append(explicit)
            }
            previewDefaults(edit.setting, research: research)
            return
        }
        if edit.proposed != edit.setting.displayed || switchedDefault(edit.setting) != nil {
            edits.append(edit)
            if edit.setting.defaults != nil {
                for row in base.groups.flatMap(\.rows) where row.role == edit.setting.role {
                    restoreDefault(row)
                }
            }
        }
    }

    func contains(_ key: String) -> Bool {
        edit(for: key) != nil || base.groups.contains { $0.rows.contains { $0.key == key } }
    }

    func implementerValue(_ key: String) -> String? {
        if let edit = edit(for: "implementer." + key) {
            return edit.clear ? edit.setting.pinned : edit.value
        }
        if let route = edit(for: "routes.default"), route.setting.overrides?[key] == nil {
            if route.clear {
                return key == "model" ? route.setting.builtIn?.model : route.setting.builtIn?.reasoning_effort
            }
            if key == "model" { return route.value }
            if key == "reasoning_effort" { return route.effort }
        }
        return base.implementerValue(key)
    }

    var changes: [String: SettingEdit.Payload] {
        Dictionary(uniqueKeysWithValues: edits.filter { $0.automatic == nil }.map { ($0.key, $0.payload) })
    }

    func arguments(restart: Bool) throws -> [String] {
        let data = try JSONEncoder().encode(changes)
        var args = ["--if-current=" + base.revision, "--batch=" + String(decoding: data, as: UTF8.self)]
        if restart && !restartKeys.isEmpty { args.append("--restart") }
        return args
    }
}

// Route edits carry a model and effort together. A model pin inherits both other settings.
struct ModelSelection {
    let model: String
    let options: ModelCatalog.Options?
    let values: [String]?
    let conflict: String?

    init(edit: SettingEdit, draft: SettingsDraft, catalog: ModelCatalog) {
        if let role = edit.setting.role {
            let choosingModel = edit.key.hasSuffix("_model")
            model = choosingModel ? edit.value : draft.value("policy.\(role)_model") ?? catalog.defaults?["model"] ?? ""
            options = catalog.models?[model]
            values = choosingModel ? catalog.names : options?.reasoning_effort
            let effortKey = "policy.\(role)_effort"
            let effort: String?
            if choosingModel && edit.setting.modelEfforts == true {
                let staged = draft.edit(for: effortKey)
                effort = staged?.automatic == nil ? staged?.value : nil
            } else {
                effort = choosingModel ? draft.value(effortKey) : edit.value
            }
            if options == nil {
                conflict = "Choose an available model."
            } else if let effort, options?.reasoning_effort?.contains(effort) == false {
                conflict = options?.reasoning_effort == [] ? "Undo the effort edit. This model has no effort setting." :
                    "Update the effort for \(model)."
            } else if choosingModel && edit.setting.modelEfforts == true && effort == nil &&
                        options?.reasoning_effort?.isEmpty == false && options?.default_effort == nil {
                conflict = "Choose an effort in this draft. This model has no default."
            } else {
                conflict = nil
            }
            return
        }
        func current(_ key: String) -> String? {
            let value = draft.implementerValue(key) ?? catalog.defaults?[key]
            return value == "[redacted]" ? nil : value
        }
        let choosingModel = edit.setting.isRoute || edit.key == "implementer.model"
        model = choosingModel ? edit.value : current("model") ?? ""
        options = catalog.models?[model]
        switch edit.key {
        case "implementer.reasoning_effort": values = options?.reasoning_effort
        case "implementer.service_tier": values = options?.service_tier
        default: values = catalog.names
        }

        if edit.clear || edit.value.isEmpty {
            conflict = nil
        } else if let values, !values.contains(edit.value) {
            conflict = "The current value is unavailable. Choose another value."
        } else if choosingModel, let efforts = options?.reasoning_effort,
                  let effort = edit.setting.isRoute ? edit.effort : current("reasoning_effort"),
                  !efforts.contains(effort), !(effort.isEmpty && options?.default_effort != nil) {
            if effort.isEmpty {
                conflict = "Choose an effort for \(model)."
            } else {
                let action = edit.setting.isRoute ? "Choose another effort." : "Update Reasoning effort in this draft."
                conflict = "\(model) doesn’t support effort “\(effort)”. \(action)"
            }
        } else if choosingModel, let tiers = options?.service_tier,
                  let tier = current("service_tier"), !tiers.contains(tier) {
            conflict = "\(model) doesn’t support tier “\(tier)”. Update Service tier in this draft."
        } else {
            conflict = nil
        }
    }
}

struct Connection: Hashable, Codable {
    let host: String
    let instance: String

    // SSH host names cannot contain a slash. Each instance has its own event sequence.
    var chiefSessionKey: String { "chiefSession/\(host)/\(instance)" }

    static func validHost(_ host: String) -> Bool {
        host.range(of: #"\A[A-Za-z0-9_][A-Za-z0-9._@:\[\]-]*\z"#, options: .regularExpression) != nil
    }

    func ssh(_ remote: String, config: URL?, socket: String? = nil, master: Bool = false) throws -> Process {
        guard Self.validHost(host) else { throw ConnectionError.message("Enter an SSH host.") }
        let ssh = Process()
        #if SM_CLIENT_TESTS
        ssh.executableURL = URL(fileURLWithPath: FileManager.default.currentDirectoryPath).appending(path: "ssh")
        #else
        ssh.executableURL = URL(fileURLWithPath: "/usr/bin/ssh")
        #endif
        let options = config.map { ["-F", $0.path] } ?? []
        ssh.arguments = options + ["-T", "-x", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=\(master ? 3 : 15)", "-o", "ServerAliveCountMax=2",
            "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "UpdateHostKeys=no",
            "-o", "ForkAfterAuthentication=no", "-o", "StdinNull=no", "-o", "ControlPersist=no",
            "-o", "ControlMaster=\(master ? "yes" : "no")", "-S", socket ?? "none", "--", host, remote]
        return ssh
    }

    func sshProcess(_ kind: String, arguments: [String] = [], sshConfig: URL? = nil,
                    selectedPacket: String? = nil, socket: String? = nil, write: Bool = false) throws -> Process {
        var words = [kind] + arguments
        if kind != "instances" && kind != "client" {
            guard !instance.isEmpty, instance.rangeOfCharacter(from: .controlCharacters) == nil else {
                throw ConnectionError.message("Choose a project instance.")
            }
            words = ["-i", instance] + words
        }
        guard words.allSatisfy({ !$0.utf8.contains(0) }) else {
            throw ConnectionError.message("A command argument contains a null character.")
        }
        var quoted = words.map { "'" + $0.replacingOccurrences(of: "'", with: "'\\''") + "'" }
        // The environment lets a mini running an older sm accept the same snapshot command.
        var slim = kind == "snapshot" && arguments.isEmpty ? "SM_SNAPSHOT_SLIM=1 " : ""
        if !slim.isEmpty, let selectedPacket,
           selectedPacket.range(of: #"\Apkt_[A-Za-z0-9_-]{1,128}\z"#, options: .regularExpression) != nil {
            slim += "SM_SNAPSHOT_PACKET=\(selectedPacket) "
        }
        let caller = kind == "config" || kind == "handin" ? "_SM_CALLER=app " : ""
        // OpenSSH can reconnect even after passing the command to the master. Both
        // transports read the same file offset. Only one can get the verb on stdin.
        var once = ""
        if write {
            once = #"IFS= read -r sm_action && [ "$sm_action" = \#(quoted[2]) ] || exit 255; "#
            quoted[2] = #""$sm_action""#
        }
        let remote = once + "echo \(SSHRead.remoteMarker) >&2; " + slim + caller + "exec \"$HOME/.local/bin/sm\" " + quoted.joined(separator: " ")
        return try ssh(remote, config: sshConfig, socket: socket)
    }

    // Preferences may be pairing a host other than the active one. Use the
    // same pinned sm and host checks without switching the shared SSH master.
    static func miniID(_ host: String) async throws -> String {
        let connection = Connection(host: host, instance: "")
        let process = try connection.sshProcess("client", arguments: ["mini-id"])
        do {
            return try await SSHRead(kind: "client").run(process, timeout: 30) { data in
                let id = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
                guard id.range(of: #"\A[0-9a-f]{32}\z"#, options: .regularExpression) != nil else { throw ClientError.update }
                return id
            }
        } catch is TransportFailure {
            throw ClientError.unchecked
        } catch {
            try Task.checkCancellation()
            throw ClientError.update
        }
    }

    private func command<T>(_ kind: String, arguments: [String] = [], sshConfig: URL?,
                            selectedPacket: String? = nil, timeout: TimeInterval? = 30, write: Bool = false,
                            input: Data = Data(),
                            decode: (Data) throws -> T) async throws -> T {
        let logKind = kind == "snapshot" ? ([kind] + arguments + ["-i", instance]).joined(separator: " ") : kind
        let request = SSHRead(kind: logKind, connection: self)
        let socket = try await SharedSSH.app.socket(for: self, config: sshConfig)
        func send(_ path: String?) async throws -> T {
            let ssh = try sshProcess(kind, arguments: arguments, sshConfig: sshConfig,
                                     selectedPacket: selectedPacket, socket: path, write: write)
            return try await request.run(ssh, timeout: timeout, input: write ? Data("\(kind)\n".utf8) + input : nil,
                                         managed: true, canRetry: path != nil && !write, decode: decode)
        }
        do { return try await send(socket) }
        catch is SSHRead.RetryDirect { return try await send(nil) }
    }

    private func query<T>(_ path: [String], parameters: [String: String] = [:],
                          ssh kind: String, arguments: [String] = [], sshConfig: URL? = nil,
                          selectedPacket: String? = nil, decode: (Data) throws -> T) async throws -> T {
        let segments = kind == "instances" ? ["projects"] : ["projects", instance] + path
        return try await ReadTransport.shared.read(self, path: segments, query: parameters, decode: decode) {
            let data = try await command(kind, arguments: arguments, sshConfig: sshConfig, selectedPacket: selectedPacket) { $0 }
            try Task.checkCancellation()
            return try decode(data)
        }
    }

    func handin(_ id: String) async throws -> HandinDetail {
        try await query(["handins", id], ssh: "handin", arguments: [id, "show"]) {
            let detail = try JSONDecoder().decode(HandinDetail.self, from: $0)
            guard detail.id == id else { throw ConnectionError.message("Unexpected hand-in ID.") }
            return detail
        }
    }

    @MainActor
    func reviewHandin(_ id: String, action: HandinAction, value: String, history: String? = nil,
                      summary: String = "") async throws -> HandinResult? {
        let body = ChangeBody(history_id: history, action: action.rawValue, summary: action == .accept ? value : nil,
                              reason: action == .dismiss ? value : nil)
        let title = (action == .accept ? "Accept" : "Dismiss") + " · " + summary
        if try await ReadTransport.shared.change(self, target: .handin(id), body: body, title: title) {
            return nil // The service result arrives independently of the sheet.
        }
        return try await command("handin", arguments: [id, action.rawValue], sshConfig: nil,
                          write: true, input: JSONEncoder().encode(value)) {
            let result = try JSONDecoder().decode(HandinResult.self, from: $0)
            guard result.state != .pending else { throw ConnectionError.message("Missing review outcome.") }
            return result
        }
    }

    func landingPreview(_ id: String) async throws -> LandingPreview {
        try await query(["packets", id, "landing"], ssh: "land", arguments: [id, "--preview"]) {
            let preview = try JSONDecoder().decode(LandingPreview.self, from: $0)
            guard preview.prs.last?.id == id, preview.complete, preview.revision?.isEmpty == false else {
                throw ConnectionError.message("Couldn’t verify the selected PR.")
            }
            return preview
        }
    }

    @MainActor
    func decide(_ action: PacketAction, packetID: String, note: String, through seq: Int, history: String? = nil,
                title: String = "", revision: String? = nil, sshConfig: URL? = nil,
                refreshLanding: (() -> Void)? = nil) async throws {
        let body = ChangeBody(history_id: history, action: action.rawValue,
                              note: action.takesNote && !note.isEmpty ? note : nil, seen_through: seq, revision: revision)
        if try await ReadTransport.shared.change(self, target: .packet(packetID), body: body,
                                                 title: action.label + " · " + title) { return }
        var arguments = [packetID, action.rawValue, "--seen-through=\(seq)"]
        if let revision { arguments.append("--revision=" + revision) }
        if action.takesNote && !note.isEmpty { arguments.append("--note=" + note) }
        if let refreshLanding, action == .land || action == .cancelLanding {
            let effect = DecisionEffect(sshProject: instance, packetID: packetID, action: action, seen: seq, history: history)
            ReadTransport.shared.sendLanding(effect, title: title, refresh: refreshLanding) { [arguments] in
                struct Receipt: Decodable { let seq: Int }
                return try await command("decide", arguments: arguments, sshConfig: sshConfig,
                                         timeout: action == .land ? nil : 30, write: true) {
                    try JSONDecoder().decode(Receipt.self, from: $0).seq
                }
            }
            return
        }
        try await command("decide", arguments: arguments, sshConfig: sshConfig,
                          timeout: action == .land ? nil : 30, write: true) { _ in () }
    }

    func settings() async throws -> InstanceSettings {
        try await query(["settings"], ssh: "config", arguments: ["--json"]) {
            try JSONDecoder().decode(InstanceSettings.self, from: $0)
        }
    }

    func modelCatalog() async throws -> ModelCatalog {
        try await query(["settings", "catalog"], ssh: "config", arguments: ["--json", "--catalog"]) {
            try JSONDecoder().decode(ModelCatalog.self, from: $0)
        }
    }

    func researchCatalog() async throws -> [String: ModelCatalog] {
        try await query(["settings", "research-catalog"], ssh: "config", arguments: ["--json", "--catalog", "policy.research_model"]) {
            try JSONDecoder().decode([String: ModelCatalog].self, from: $0)
        }
    }

    @MainActor
    func save(_ draft: SettingsDraft, restart: Bool) async throws {
        let body = ChangeBody(revision: draft.base.revision, edits: draft.changes, restart: restart && !draft.restartKeys.isEmpty)
        if try await ReadTransport.shared.change(self, target: .settings, body: body) { return }
        try await command("config", arguments: draft.arguments(restart: restart), sshConfig: nil,
                          timeout: restart ? nil : 30, write: true) { _ in () }
    }

    func merges(after: Int, before: Int?) async throws -> MergePage {
        var arguments = ["--json", "--after", String(after)]
        if let before { arguments += ["--before", String(before)] }
        var parameters = ["after": String(after)]
        if let before { parameters["before"] = String(before) }
        return try await query(["merges"], parameters: parameters, ssh: "merges", arguments: arguments) {
            try JSONDecoder().decode(MergePage.self, from: $0)
        }
    }

    func notices(after cursor: Int, waitingOnly: Bool) async throws -> NoticePage {
        var arguments = ["--after", String(cursor), "--json"]
        if waitingOnly { arguments.append("--waiting") }
        return try await query(["notices"], parameters: ["after": String(cursor), "waiting": String(waitingOnly)],
                               ssh: "notices", arguments: arguments) {
            try JSONDecoder().decode(NoticePage.self, from: $0)
        }
    }

    func heartbeat(sshConfig: URL? = nil) async throws -> Int {
        struct Heartbeat: Decodable { let seq: Int }
        return try await query(["heartbeat"], ssh: "heartbeat", sshConfig: sshConfig) { try JSONDecoder().decode(Heartbeat.self, from: $0).seq }
    }

    func read(sshConfig: URL? = nil, selectedPacket: String? = nil) async throws -> Snapshot {
        let parameters = selectedPacket.map { ["selected_packet": $0] } ?? [:]
        return try await query(["snapshot"], parameters: parameters, ssh: "snapshot", sshConfig: sshConfig,
                               selectedPacket: selectedPacket, decode: Snapshot.decode)
    }

    func readWiki(sshConfig: URL? = nil) async throws -> WikiSnapshot {
        try await query(["wiki"], ssh: "snapshot", arguments: ["--wiki"], sshConfig: sshConfig) {
            try JSONDecoder().decode(WikiSnapshot.self, from: $0)
        }
    }

    func instances(sshConfig: URL? = nil) async throws -> [String] {
        try await query([], ssh: "instances", sshConfig: sshConfig) { data in
            if let list = try? JSONDecoder().decode(ProjectList.self, from: data) { return list.names }
            return try Self.parseInstances(data)
        }
    }

    private static func parseInstances(_ data: Data) throws -> [String] {
        let lines = String(decoding: data, as: UTF8.self).split(whereSeparator: \.isNewline)
        if lines.count == 1, lines[0].hasPrefix("No instances under "), lines[0].hasSuffix("sm init <project>`.") {
            return []
        }
        guard !lines.isEmpty else { throw ConnectionError.message("The project list was incomplete.") }
        // Released versions print the instance directory name padded to 24 columns, then the MCP URL.
        return try lines.map { line in
            guard let urlColumn = line.range(of: " http://", options: .backwards) else {
                throw ConnectionError.message("Couldn't read the project list from the mini.")
            }
            return line[..<urlColumn.lowerBound].trimmingCharacters(in: .whitespaces)
        }
    }
}

// The app has one selected host. Callers share startup, then run independently.
@MainActor
final class SharedSSH {
    static let app = SharedSSH()
    private let makeMaster: (Connection, URL?, String) throws -> Process
    private var host: String?
    private let clients = NSHashTable<Process>.weakObjects()
    private var master: (process: Process, path: String, config: URL?, openingUntil: Date?)?

    init(makeMaster: @escaping (Connection, URL?, String) throws -> Process = {
        // This session reads an empty pipe. EOF on app death ends the master
        // even without a quit callback. No sm command owns its lifetime.
        try $0.ssh("exec /bin/cat >/dev/null", config: $1, socket: $2, master: true)
    }) {
        self.makeMaster = makeMaster
    }

    func select(_ host: String) {
        guard self.host != host else { return }
        self.host = host
        // Stop the clients first, including any that fell back to a direct connection.
        let active = clients.allObjects.filter(\.isRunning)
        for process in active { kill(process.processIdentifier, SIGKILL) }
        for process in active { process.waitUntilExit() }
        clients.removeAllObjects()
        discard()
    }

    func launch(_ process: Process, on host: String) throws {
        guard self.host == host else { throw CancellationError() }
        try Task.checkCancellation()
        try process.run()
        clients.add(process)
    }

    private func discard() {
        guard let master else { return }
        self.master = nil
        if master.process.isRunning {
            kill(master.process.processIdentifier, SIGKILL)
            master.process.waitUntilExit()
        }
        try? FileManager.default.removeItem(at: URL(fileURLWithPath: master.path).deletingLastPathComponent())
    }

    func socket(for connection: Connection, config: URL?) async throws -> String? {
        try Task.checkCancellation()
        if host == nil { select(connection.host) }
        guard host == connection.host else { throw CancellationError() }
        if let master {
            if !master.process.isRunning {
                discard()
            } else if master.openingUntil == nil && !FileManager.default.fileExists(atPath: master.path) {
                // Losing the local pathname doesn't invalidate existing sessions.
                if clients.allObjects.contains(where: \.isRunning) { return nil }
                discard()
            }
        }
        if master == nil {
            // macOS has 104 bytes for sun_path and ssh appends a temporary suffix.
            // mkdtemp gives this launch its own 0700 directory even after a crash.
            var directory = Array("/private/tmp/sm-ssh.XXXXXX".utf8CString)
            guard mkdtemp(&directory) != nil else { return nil }
            let path = String(cString: directory) + "/c"
            do {
                let ssh = try makeMaster(connection, config, path)
                ssh.standardInput = Pipe()
                ssh.standardOutput = FileHandle.nullDevice
                ssh.standardError = FileHandle.nullDevice
                try ssh.run()
                master = (ssh, path, config, Date().addingTimeInterval(8))
            } catch {
                rmdir(directory)
                return nil
            }
        }
        guard let opening = master, opening.config == config else { return nil }
        while opening.process.isRunning, !FileManager.default.fileExists(atPath: opening.path),
              let deadline = opening.openingUntil, Date() < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        guard host == connection.host else { throw CancellationError() }
        guard master?.process === opening.process else { return nil }
        if opening.process.isRunning && FileManager.default.fileExists(atPath: opening.path) {
            master?.openingUntil = nil
            return opening.path
        }
        discard()
        return nil
    }
}

// A regular file lets ssh or its helpers keep a descriptor open without holding the
// reader at EOF. Unlink before launch and keep independent offsets for each side.
private struct SSHOutput {
    let writer: FileHandle
    private let reader: FileHandle

    init() throws {
        let template = FileManager.default.temporaryDirectory.appendingPathComponent("sm-ssh.XXXXXX")
        var path = Array(template.path.utf8CString)
        let fd = mkstemp(&path)
        guard fd != -1 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        writer = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { unlink(path) }
        reader = try FileHandle(forReadingFrom: URL(fileURLWithPath: String(cString: path)))
    }

    func contents(limit: Int = .max) throws -> Data {
        let size = try reader.seekToEnd()
        try reader.seek(toOffset: 0)
        return try reader.read(upToCount: min(Int(clamping: size), limit)) ?? Data()
    }
}

struct SSHRead {
    struct RetryDirect: Error {}
    private enum Stop { case exited, timeout }
    static let remoteMarker = "sm-monitor-remote-start"
    private static let logger = Logger(subsystem: "local.shape-manipulator.monitor", category: "ssh")
    let kind: String
    var connection: Connection?
    private let id = UUID().uuidString
    private let start = Date()

    private func log(_ message: String) {
        Self.logger.notice("\(kind, privacy: .public) \(id, privacy: .public) \(Date().timeIntervalSince(start), format: .fixed(precision: 3))s \(message, privacy: .public)")
    }

    private func terminate(_ process: Process) {
        guard process.isRunning else { return }
        kill(process.processIdentifier, SIGTERM)
        DispatchQueue.global().asyncAfter(wallDeadline: .now() + 1) {
            if process.isRunning, kill(process.processIdentifier, SIGKILL) == 0 {
                log("killed (SIGKILL)")
            }
        }
    }

    func run<T>(_ process: Process, timeout: TimeInterval?, input: Data? = nil,
                managed: Bool = false, canRetry: Bool = false, decode: (Data) throws -> T) async throws -> T {
        log("start")
        var phase = "awaiting remote shell"
        var stderr = ""
        do {
            try Task.checkCancellation()
            let output = try SSHOutput()
            let errors = try SSHOutput()
            if let input {
                // Keep one file offset for the write verb and any private JSON.
                let file = try SSHOutput()
                try file.writer.write(contentsOf: input)
                try file.writer.seek(toOffset: 0)
                process.standardInput = file.writer
            } else {
                process.standardInput = FileHandle.nullDevice
            }
            process.standardOutput = output.writer
            process.standardError = errors.writer
            let (events, signal) = AsyncStream<Stop>.makeStream()
            process.terminationHandler = { _ in signal.yield(.exited) }
            let deadline = timeout.map { start.addingTimeInterval($0) }
            if let deadline, Date() >= deadline {
                throw TransportFailure(detail: "SSH \(kind) timed out (\(phase)).")
            }
            let timer = deadline.map { end in
                let timer = DispatchSource.makeTimerSource()
                timer.schedule(wallDeadline: .now() + max(0, end.timeIntervalSinceNow))
                timer.setEventHandler { signal.yield(.timeout) }
                timer.activate()
                return timer
            }
            defer {
                timer?.cancel()
                signal.finish()
            }
            if managed, let connection {
                try await SharedSSH.app.launch(process, on: connection.host)
            } else {
                try process.run()
            }
            var iterator = events.makeAsyncIterator()
            let stop = await iterator.next() // Task cancellation also wakes the iterator.
            let timedOut = stop == .timeout || deadline.map { Date() >= $0 } == true
            if timedOut || Task.isCancelled {
                terminate(process)
                // A queued snapshot for this instance can start when this read returns.
                if process.isRunning {
                    await withCheckedContinuation { finished in
                        DispatchQueue.global().async {
                            process.waitUntilExit()
                            finished.resume()
                        }
                    }
                }
            }

            var lines = String(decoding: try errors.contents(limit: 8192), as: UTF8.self).components(separatedBy: .newlines)
            if let marker = lines.firstIndex(of: Self.remoteMarker) {
                phase = "remote shell reached"
                // A successful fallback can leave local mux warnings before the
                // marker. Keep those out of the mini's rejection message.
                lines.removeFirst(marker + 1)
            }
            stderr = lines.filter { $0 != Self.remoteMarker }.joined(separator: "\n")
                .trimmingCharacters(in: .whitespacesAndNewlines)
            try Task.checkCancellation()
            // A remote rejection or malformed payload still proves contact. A cancelled
            // request says nothing about the connection that replaced it.
            let reached = phase == "remote shell reached" ||
                (!timedOut && process.terminationReason == .exit && process.terminationStatus == 0)
            let retry = canRetry && !timedOut && process.terminationStatus == 255
            if let connection, reached || !retry {
                await MiniContact.ssh.record(connection, reached: reached)
            }
            if retry { throw RetryDirect() }
            if timedOut { throw TransportFailure(detail: "SSH \(kind) timed out (\(phase)).") }
            try Task.checkCancellation()
            if process.terminationReason == .uncaughtSignal {
                throw TransportFailure(detail: "SSH killed by signal \(process.terminationStatus).")
            }
            guard process.terminationStatus == 0 else {
                let detail = "SSH exited with status \(process.terminationStatus)." + (stderr.isEmpty ? "" : " " + stderr)
                if !reached || process.terminationStatus == 255 { throw TransportFailure(detail: detail) }
                if kind == "config" && !stderr.isEmpty {
                    throw ConnectionError.message(stderr)
                }
                throw ConnectionError.message(detail)
            }
            let value = try decode(output.contents())
            try Task.checkCancellation()
            log("ok · " + phase)
            return value
        } catch is RetryDirect {
            log("\(phase) · SSH exited with status 255, retrying read directly")
            throw RetryDirect()
        } catch {
            let outcome = error is CancellationError ? "abandoned" : error.localizedDescription
            if kind == "config" || kind == "client" {
                log("\(phase) · \(kind) request failed")
            } else {
                log("\(phase) · \(outcome)" + (stderr.isEmpty || outcome.contains(stderr) ? "" : " · " + stderr))
            }
            throw error
        }
    }
}
