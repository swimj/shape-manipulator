import CryptoKit
import Foundation

// Keep the path typed even when loading a private recovery file. Recovery can
// only address one of these three endpoints on the original paired service.
enum ChangeTarget: Codable, Equatable {
    case packet(String), handin(String), settings

    var path: [String] {
        switch self {
        case .packet(let id): ["packets", id, "decision"]
        case .handin(let id): ["handins", id, "review"]
        case .settings: ["settings"]
        }
    }

    var label: String {
        switch self {
        case .packet(let id), .handin(let id): id
        case .settings: "Project Settings"
        }
    }
}

struct ChangeBody: Codable {
    var request_id = UUID()
    var confirmed = true
    var mini_id: String?
    var device_id, history_id: String?
    var deliver_by: Int64?
    var action, note: String?
    var seen_through: Int?
    var summary, reason: String?
    var revision: String?
    var edits: [String: SettingEdit.Payload]?
    var restart: Bool?
}

struct PendingChange: Codable, Identifiable, Equatable {
    // The filename identifies the confirmation, not a network attempt.
    // Older files and Settings have no delivery window and are lookup-only.
    struct Delivery: Codable, Equatable {
        static let limit: TimeInterval = 5 * 60

        enum Phase: String, Codable { case waiting, checking }
        let title: String
        var deadline: Date
        var phase = Phase.waiting
        var unresolved: String?
    }

    let id: UUID
    let project: String
    let target: ChangeTarget
    var body: Data
    let waitsForWork: Bool
    var delivery: Delivery?
    // Local presentation only. The original body remains lookup-only.
    var settingsDraft: Data?
    var path: [String] { ["projects", project] + target.path }
    var label: String { "\(project) · \(target.label)" }
    var noticeLabel: String {
        guard let title = delivery?.title, !title.isEmpty else { return label }
        return "\(project) · \(title.prefix(160))"
    }

    // A missed receipt consumes the old ID. Replace the whole record in one
    // rename so a crash leaves either that lookup or the new unsent request.
    func nextAttempt(deadline: Date) throws -> Self {
        var next = self
        var request = try JSONDecoder().decode(ChangeBody.self, from: body)
        request.request_id = UUID()
        request.deliver_by = Int64(deadline.timeIntervalSince1970 * 1000)
        next.body = try JSONEncoder().encode(request)
        next.delivery?.deadline = deadline
        next.delivery?.phase = .waiting
        return next
    }
}

// A presentation-only result. Keep the original read untouched and never
// use this as a request, even when restoring a confirmed result on launch.
struct DecisionEffect: Codable {
    let project: String
    let target: ChangeTarget
    let history: String?
    let seen: Int?
    let packet: PacketAction?
    let review: HandinState?
    let note, title: String?
    var confirmed: Int?

    // SSH has no durable queue or history of its own. This effect lives
    // only for the selected host, until the one command and refresh finish.
    init(sshProject: String, packetID: String, action: PacketAction, seen: Int, history: String?) {
        project = sshProject
        target = .packet(packetID)
        self.history = history
        self.seen = seen
        packet = action
        review = nil
        note = nil
        title = nil
    }

    init?(_ change: PendingChange, confirmed: Int? = nil) {
        guard let delivery = change.delivery, delivery.unresolved == nil,
              let request = try? JSONDecoder().decode(ChangeBody.self, from: change.body),
              let history = request.history_id, let action = request.action else { return nil }
        switch change.target {
        case .packet:
            guard let decision = PacketAction(rawValue: action), request.seen_through != nil else { return nil }
            packet = decision
            review = nil
        case .handin:
            guard let choice = HandinAction(rawValue: action) else { return nil }
            packet = nil
            review = choice == .accept ? .accepted : .dismissed
        case .settings: return nil
        }
        project = change.project
        target = change.target
        self.history = history
        seen = request.seen_through
        note = request.note
        let prefix = PacketAction.undefer.label + " · "
        title = packet == .undefer ? String(delivery.title.dropFirst(prefix.count)) : nil
        self.confirmed = confirmed
    }

    func applies(through sequence: Int) -> Bool {
        confirmed.map { sequence < $0 } ?? true
    }

    func clearsRequest(_ id: String, seq: Int) -> Bool {
        guard target == .packet(id), let seen, seq <= seen else { return false }
        switch packet {
        case .go, .noGo, .defer, .dismiss: return true
        default: return false
        }
    }
}

// Separate from disposable read caches. A new device or a different endpoint
// must never pick up an older pairing's private bodies, even on the same Mac.
struct ChangeJournal {
    static let root = URL.applicationSupportDirectory
        .appending(path: "Shape Manipulator/PendingChanges", directoryHint: .isDirectory)
    let directory: URL

    init(root: URL, host: String, account: ServiceAccount) {
        let key = [host, account.address, account.miniID ?? "", account.deviceID ?? ""].joined(separator: "\n")
        let name = SHA256.hash(data: Data(key.utf8)).map { String(format: "%02x", $0) }.joined()
        directory = root.appending(path: name, directoryHint: .isDirectory)
    }

    // Only permits local queuing on a cold start. The service must still
    // confirm the live grant before a request can be sent.
    enum Grant: String { case writer = ".writer", chat = ".chat" }

    func lastGrant(_ grant: Grant = .writer) -> Bool? {
        try? JSONDecoder().decode(Bool.self, from: Data(contentsOf: directory.appending(path: grant.rawValue)))
    }

    func rememberGrant(_ granted: Bool, for grant: Grant = .writer) throws {
        try writePrivate(JSONEncoder().encode(granted), to: directory.appending(path: grant.rawValue), durable: true)
    }

    // This small companion file bridges the interval between a successful
    // receipt and durable reads. It contains no request IDs or review text.
    func results() throws -> [DecisionEffect] {
        do {
            let data = try Data(contentsOf: directory.appending(path: ".confirmed"))
            return try JSONDecoder().decode([DecisionEffect].self, from: data)
        } catch let error as NSError where error.domain == NSCocoaErrorDomain && error.code == NSFileReadNoSuchFileError {
            return []
        }
    }

    func saveResults(_ results: [DecisionEffect]) throws {
        try writePrivate(JSONEncoder().encode(results), to: directory.appending(path: ".confirmed"), durable: true)
    }

    func save(_ change: PendingChange) throws {
        try writePrivate(JSONEncoder().encode(change), to: directory.appending(path: change.id.uuidString), durable: true)
    }

    func load() throws -> [PendingChange] {
        let files = FileManager.default
        try files.createDirectory(at: directory, withIntermediateDirectories: true,
                                  attributes: [.posixPermissions: 0o700])
        let urls = try files.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil,
                                                 options: .skipsHiddenFiles)
        return try urls.map { url in
            let change = try JSONDecoder().decode(PendingChange.self, from: Data(contentsOf: url))
            guard change.id.uuidString == url.lastPathComponent else { throw CocoaError(.fileReadCorruptFile) }
            return change
        }
    }

    func remove(_ id: UUID) throws {
        try FileManager.default.removeItem(at: directory.appending(path: id.uuidString))
    }
}

struct ChangeNotice: Identifiable {
    let id: UUID
    let text: String
    var needsReview = false
    var routine = false
}

// Never display server diagnostics, unrecognized fields or the request body.
enum ChangeReply {
    case success(String, HandinResult? = nil, seq: Int? = nil)
    case refused(String, HandinResult? = nil)
    case unknown(String)
    case forbidden, revoked, redirect, update, lost, missed, expired

    static func decode(_ data: Data, status: Int, target: ChangeTarget) -> Self {
        struct Result: Decodable {
            let error, state, restart, notification, warning: String?
            let saved, changed, applied: Bool?
            let seq: Int?
        }
        guard let result = try? JSONDecoder().decode(Result.self, from: data) else { return .lost }
        let unknown = "The outcome is unknown. Check the current version on the mini before making another change."
        if status != 200 {
            switch (status, result.error) {
            case (409, "request_not_received"): return .missed
            case (409, "delivery_expired"): return .expired
            case (409, "history_changed"):
                return .refused("This project’s history was replaced. Your change wasn’t applied. Review the new version and confirm again.")
            case (409, "stale_packet"):
                return .refused("The packet changed. Your decision wasn’t applied. Review the latest version before deciding again.")
            case (409, "stale_landing"):
                return .refused("The PRs or landing decisions changed. Your choice wasn’t applied. Review the latest PRs in Work.")
            case (409, "handin_reviewed"):
                let outcome = try? JSONDecoder().decode(HandinResult.self, from: data)
                return .refused("This hand-in was already reviewed. Check the current outcome.", outcome)
            case (409, "stale_revision"):
                return .refused("Settings changed on the mini. Review the latest values alongside your draft.")
            case (409, "save_interrupted"):
                return .refused("Settings weren’t saved. Review the latest values before saving again.")
            case (409, "save_unknown"):
                return .unknown("The save outcome is unknown. Check settings on the mini.")
            case (409, "receipt_missing"), (409, "request_conflict"), (410, "request_expired"):
                return .unknown(unknown)
            case (400, "invalid_request"):
                return .refused("The mini refused this change. Review the latest details and check the values.")
            case (413, "request_too_large"):
                return .refused("This change is too large. Shorten the text and confirm again.")
            case (404, "unsupported_version"): return .update
            case (404, "unknown_project"):
                return .unknown("This project is unavailable. " + unknown)
            default: return .lost
            }
        }
        guard result.error == nil else { return .lost }
        switch target {
        case .packet:
            guard let state = result.state, let applied = result.applied else { return .lost }
            if state == "already merged" { return .refused("This PR already merged.") }
            if state == "already submitted" {
                return .refused("GitHub already received a merge request. Check Work for the result.")
            }
            if applied && state == "waiting" { return .success("Waiting to land. Follow progress in Work.", seq: result.seq) }
            if applied && state == "cancelled" { return .success("Landing cancelled.", seq: result.seq) }
            if !applied && state == "pending" { return .success("This request is already pending.") }
            guard applied, let seq = result.seq, seq > 0 else { return .lost }
            return .success("Packet decision recorded.", seq: seq)
        case .handin:
            guard let value = try? JSONDecoder().decode(HandinResult.self, from: data),
                  let seq = result.seq, seq > 0,
                  value.applied, value.state == .accepted || value.state == .dismissed else { return .lost }
            return .success(value.state == .accepted ? "Accepted into intake." : "Hand-in dismissed.", value, seq: seq)
        case .settings:
            guard result.saved == true, let changed = result.changed else { return .lost }
            var message = ""
            switch result.restart {
            case "not_requested", nil: break
            case "succeeded": message += " Server restarted."
            case "failed": message += " Server restart failed."
            case "not_started": message += " Server restart didn’t start."
            default: message += " Server restart outcome unknown. It won’t be repeated."
            }
            if changed && result.notification != "succeeded" && result.notification != "pending" {
                message += " Couldn’t confirm the settings notification or context update."
            }
            if result.warning != nil { message += " Check the managed service runbook on the mini." }
            if message.isEmpty { return .success("") }
            return .success((changed ? "Settings saved." : "Settings saved without changes.") + message)
        }
    }
}
