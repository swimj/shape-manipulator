import Foundation

struct Packet: Decodable, Identifiable {
    let id, title, state, execution, body_md: String
    let handle, size: String?
    let go_on_clear: Int
    let urgent: Int?
    let revised_seq, revision_kept_go: Int?
    let decision_note: String?
    var discussion_owner: String?
    let question, pr_url, pr_state, failure: String?
    let builds_on, waiting_on, dependency_issue: String?
    let stop_reason, attach_command, restack_note: String?
    let feedback_stage, feedback_question: String?
    let restack_attention: Int?
    let reply_queued: Int?
    let run_id, run_started_at: String?
    let model, reasoning_effort, service_tier: String?
    let activity: [ActivityEntry]?
    let completion: Completion?
    let app_actions: [String]?
    var actions: [PacketAction] { (app_actions ?? []).compactMap(PacketAction.init(rawValue:)) }
    var waitingOnShaper: Bool { state == "discuss" && discussion_owner == "shaper" }

    var handoffSettings: String? {
        guard state == "running", execution == "handoff", let model else { return nil }
        let tier = service_tier == "default" ? nil : service_tier
        return [model, reasoning_effort, tier].compactMap { $0 }.joined(separator: " · ")
    }

    var group: String {
        if feedback_stage != nil { return "In progress" }
        if feedback_question != nil && ["pr_open", "merge_blocked"].contains(state) { return "Needs you" }
        if dependency_issue != nil || (state == "pr_open" && restack_attention == 1) { return "Needs you" }
        switch state {
        case "proposed": return go_on_clear == 0 ? "Needs you" : "Queued"
        case "discuss": return waitingOnShaper ? "Queued" : "Needs you"
        case "deferred": return "Deferred"
        case "blocked" where reply_queued == 1: return "Queued"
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
        guard let waiting_on else { return nil }
        return "Waiting on " + waiting_on + (dependency_issue.map { " · parent " + $0 } ?? "")
    }

    var attentionReason: String {
        if let feedback_question, ["pr_open", "merge_blocked"].contains(state) { return feedback_question }
        if restack_attention == 1, let restack_note { return restack_note }
        if let dependencyNote { return dependencyNote }
        switch state {
        case "proposed": return "awaiting your go"
        case "discuss": return "needs discussion"
        case "merge_blocked": return failure ?? "hand-off PR still open"
        case "blocked" where stop_reason == "plan_ready": return "attached plan ready"
        default: return state
        }
    }
}

enum PacketAction: String {
    case go, noGo = "no-go", `defer`, undefer, dismiss, rebase, urgent, notUrgent = "not-urgent"

    var label: String {
        switch self {
        case .go: return "Go"
        case .noGo: return "No-go"
        case .defer: return "Defer"
        case .undefer: return "Undefer"
        case .dismiss: return "Dismiss"
        case .rebase: return "Rebase PR"
        case .urgent: return "Run next"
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
        case .rebase: return "Request a rebase of the open hand-off PR onto its current target branch."
        case .urgent: return "Mark this packet urgent. When eligible, it runs ahead of approved packets with normal priority."
        case .notUrgent: return "Return this packet to normal priority in the dispatch queue."
        }
    }

    var takesNote: Bool { self == .dismiss || self == .noGo || self == .defer }
}

struct PRStack: Decodable {
    let label: String
    let packet_ids: [String]
}

struct WorkUnit: Identifiable {
    let id: String
    let group: String
    let stackLabel: String?
    let packets: [Packet]
}

struct ActivityEntry: Decodable {
    let ts, kind, text: String
}

private func steerAuthor(_ actor: String?) -> String {
    actor == "human:chief" ? "Justin via chief" : "Shaper"
}

struct Steer: Decodable, Identifiable {
    let seq: Int
    let handle, status, message: String
    let actor, reason: String?
    var author: String { steerAuthor(actor) }
    var id: Int { seq }
}

func snapshotDate(_ timestamp: String) -> Date? {
    (try? Date.ISO8601FormatStyle(includingFractionalSeconds: true).parse(timestamp))
        ?? (try? Date.ISO8601FormatStyle().parse(timestamp))
}

struct Completion: Decodable {
    let summary, harvested_at: String
    let changes, decisions, follow_ups, prs: [String]
    let wiki_delta: [WikiDelta]
    let wiki_pending: Bool
}
struct WikiDelta: Decodable {
    let page, change: String
}
struct Tension: Decodable, Identifiable { let id, title, body: String }
struct BacklogItem: Decodable, Identifiable {
    let id, text, state: String
    let age_hours: Double
    let hold_reason: String?
    let tensions: [Tension]
}
struct Event: Decodable, Identifiable {
    let seq: Int
    let ts, kind, subject: String
    let handle, title, detail, actor: String?
    var id: Int { seq }
    var action: String {
        let label = detail ?? kind.replacingOccurrences(of: "_", with: " ")
        return kind.hasPrefix("run_steer_") ? steerAuthor(actor) + " · " + label : label
    }

    var revisionReason: String? {
        switch kind {
        case "packet_revised": return "Revised before go"
        case "packet_revised_after_go": return "Revised after go"
        case "packet_reproposed_after_go": return "Revised after go · needs a fresh decision"
        default: return nil
        }
    }
}
struct PacketNotice {
    var reason: String
    let body: String
    var revisionSeq: Int? = nil
}
struct Run: Decodable, Identifiable {
    let run_id, role: String
    let exit_code, code_reads: Int?
    let cost_usd, duration_s: Double?
    var id: String { run_id }
}
struct Page: Decodable, Identifiable {
    let path, content: String
    var id: String { path }
}
struct WikiDiff: Decodable, Identifiable {
    let seq: Int
    let ts: String
    let summary: String?
    let changes: [String: String]
    var id: Int { seq }
}
struct Snapshot: Decodable {
    let version, through_seq: Int
    let project: String
    private(set) var packets: [Packet]
    let pr_stacks: [PRStack]?
    let backlog: [BacklogItem]?
    let tensions: [Tension]
    let events: [Event]
    let packet_revisions: [Event]?
    let recent_steers: [Steer]?
    let runs: [Run]
    let wiki: [Page]
    let diffs: [WikiDiff]
    let rebuild: WikiDiff?

    static func decode(_ data: Data) throws -> Snapshot {
        var snapshot = try JSONDecoder().decode(Snapshot.self, from: data)
        guard snapshot.version == 1 else { throw ConnectionError.message("This snapshot requires a newer app.") }
        // Older minis omit the owner. Their recent events are newest first.
        for i in snapshot.packets.indices {
            let packet = snapshot.packets[i]
            guard packet.state == "discuss", packet.discussion_owner == nil else { continue }
            let event = snapshot.events.first {
                $0.subject == packet.id && ($0.kind == "packet_discuss" || $0.kind == "packet_flagged")
            }
            if event?.kind == "packet_discuss" { snapshot.packets[i].discussion_owner = "shaper" }
        }
        return snapshot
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

    func packetNotices(since previous: Snapshot?, revisionsAfter cursor: Int) -> [PacketNotice] {
        let current = Dictionary(uniqueKeysWithValues: packets.map { ($0.id, $0) })
        let prior = Dictionary(uniqueKeysWithValues: (previous?.packets ?? []).map { ($0.id, $0) })
        var revisions: [Int: PacketNotice] = [:]
        for event in packet_revisions ?? events where event.seq > cursor {
            guard let reason = event.revisionReason else { continue }
            let packet = current[event.subject] ?? prior[event.subject]
            guard let title = event.title ?? packet?.title else { continue }
            let handle = event.handle ?? packet?.handle ?? event.subject
            revisions[event.seq] = PacketNotice(reason: reason, body: "\(handle)  \(title)", revisionSeq: event.seq)
        }
        if packet_revisions == nil {
            // Older minis expose only the latest revision once it leaves Recent activity.
            for packet in packets {
                guard let seq = packet.revised_seq, seq > cursor, revisions[seq] == nil else { continue }
                let reason: String
                if packet.revision_kept_go == 1 { reason = "Revised after go" }
                else if packet.state == "proposed" { reason = "Revised proposal · needs your decision" }
                else { reason = "Revised brief" }
                revisions[seq] = PacketNotice(reason: reason, body: "\(packet.handle ?? packet.id)  \(packet.title)",
                                              revisionSeq: seq)
            }
        }

        var arrivals: [PacketNotice] = []
        if let previous {
            for packet in packets where packet.group == "Needs you" && prior[packet.id]?.group != "Needs you" {
                // A revision can return a proposal for decision or select a stopped parent.
                // A later stop on the same packet still deserves its own arrival alert.
                let changedParent = packet.dependency_issue != nil && packet.builds_on != prior[packet.id]?.builds_on
                if packet.state == "proposed" || changedParent,
                   let seq = packet.revised_seq, seq > previous.through_seq, revisions[seq] != nil {
                    if let dependency = packet.dependencyNote { revisions[seq]?.reason += " · " + dependency }
                    continue
                }
                arrivals.append(PacketNotice(reason: packet.attentionReason, body: "\(packet.handle ?? packet.id)  \(packet.title)"))
            }
        }
        return arrivals + revisions.sorted { $0.key < $1.key }.map(\.value)
    }
}

enum ConnectionError: LocalizedError {
    case message(String)
    var errorDescription: String? {
        switch self { case .message(let text): return text }
    }
}

struct Connection: Hashable {
    let host: String
    let instance: String

    // SSH host names cannot contain a slash. Each instance has its own event sequence.
    var revisionCursorKey: String { "packetRevisions/\(host)/\(instance)" }

    private func instanceCommand(_ arguments: [String], sshConfig: URL?, revisionsAfter: Int? = nil,
                                 timeout: TimeInterval? = 30) throws -> Data {
        guard !instance.isEmpty, instance.rangeOfCharacter(from: .controlCharacters) == nil else {
            throw ConnectionError.message("Choose a project instance.")
        }
        let words = ["-i", instance] + arguments
        guard words.allSatisfy({ !$0.utf8.contains(0) }) else {
            throw ConnectionError.message("A command argument contains a null character.")
        }
        let quoted = words.map { "'" + $0.replacingOccurrences(of: "'", with: "'\\''") + "'" }
        return try run(quoted.joined(separator: " "), sshConfig: sshConfig, revisionsAfter: revisionsAfter, timeout: timeout)
    }

    func decide(_ action: PacketAction, packetID: String, note: String, through seq: Int, sshConfig: URL? = nil) throws {
        var arguments = ["decide", packetID, action.rawValue, "--seen-through=\(seq)"]
        if action.takesNote && !note.isEmpty { arguments.append("--note=" + note) }
        // Rebasing can wait for harvest, fetch and push before returning the result.
        _ = try instanceCommand(arguments, sshConfig: sshConfig, timeout: action == .rebase ? nil : 30)
    }

    func heartbeat(sshConfig: URL? = nil) throws -> Int {
        struct Heartbeat: Decodable { let seq: Int }
        let data = try instanceCommand(["heartbeat"], sshConfig: sshConfig)
        return try JSONDecoder().decode(Heartbeat.self, from: data).seq
    }

    func read(sshConfig: URL? = nil, revisionsAfter: Int? = nil) throws -> Snapshot {
        try Snapshot.decode(instanceCommand(["snapshot"], sshConfig: sshConfig, revisionsAfter: revisionsAfter))
    }

    func instances(sshConfig: URL? = nil) throws -> [String] {
        let data = try run("instances", sshConfig: sshConfig)
        let lines = String(decoding: data, as: UTF8.self).split(whereSeparator: \.isNewline)
        if lines.count == 1, lines[0].hasPrefix("No instances under "), lines[0].hasSuffix("sm init <project>`.") {
            return []
        }
        // Released versions print the instance directory name padded to 24 columns, then the MCP URL.
        return try lines.map { line in
            guard let urlColumn = line.range(of: " http://", options: .backwards) else {
                throw ConnectionError.message("Couldn't read the project list from the mini.")
            }
            return line[..<urlColumn.lowerBound].trimmingCharacters(in: .whitespaces)
        }
    }

    private func run(_ arguments: String, sshConfig: URL?, revisionsAfter: Int? = nil, timeout: TimeInterval? = 30) throws -> Data {
        guard host.range(of: #"^[A-Za-z0-9_][A-Za-z0-9._@:\[\]-]*$"#, options: .regularExpression) != nil,
              !host.contains(where: { $0.isWhitespace }) else {
            throw ConnectionError.message("Enter an SSH host.")
        }
        let ssh = Process()
        ssh.executableURL = URL(fileURLWithPath: "/usr/bin/ssh")
        let options = sshConfig.map { ["-F", $0.path] } ?? []
        // The environment lets a mini running an older sm accept the same snapshot command.
        let cursor = revisionsAfter.map { "SM_SNAPSHOT_REVISIONS_AFTER=\($0) " } ?? ""
        ssh.arguments = options + ["-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                         "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
                         "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
                         "--", host, cursor + "exec \"$HOME/.local/bin/sm\" " + arguments]
        ssh.standardInput = FileHandle.nullDevice
        let output = Pipe()
        ssh.standardOutput = output
        // Keep stderr separate from JSON and avoid filling a second pipe while reading stdout.
        let errorURL = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data().write(to: errorURL, options: .withoutOverwriting)
        defer { try? FileManager.default.removeItem(at: errorURL) }
        let errorFile = try FileHandle(forWritingTo: errorURL)
        defer { try? errorFile.close() }
        ssh.standardError = errorFile
        try ssh.run()
        let terminate = DispatchWorkItem { if ssh.isRunning { ssh.terminate() } }
        if let timeout { DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: terminate) }
        defer { terminate.cancel() }
        let data = output.fileHandleForReading.readDataToEndOfFile()
        ssh.waitUntilExit()
        guard ssh.terminationStatus == 0 else {
            let message = (try? String(contentsOf: errorURL, encoding: .utf8)) ?? ""
            throw ConnectionError.message(message.isEmpty ? "SSH disconnected or timed out." : message)
        }
        return data
    }
}
