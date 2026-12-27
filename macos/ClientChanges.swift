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
    }

    let id: UUID
    let project: String
    let target: ChangeTarget
    var body: Data
    let waitsForWork: Bool
    var delivery: Delivery?
    var path: [String] { ["projects", project] + target.path }
    var label: String { "\(project) · \(target.label)" }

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
    var saved = false
}

// Never display server diagnostics, unrecognized fields or the request body.
enum ChangeReply {
    case success(String, HandinResult? = nil)
    case refused(String, HandinResult? = nil)
    case unknown(String)
    case forbidden, revoked, redirect, lost, missed, expired

    static func decode(_ data: Data, status: Int, target: ChangeTarget) -> Self {
        struct Result: Decodable {
            let error, state, restart, notification, warning: String?
            let saved, changed, applied: Bool?
        }
        guard let result = try? JSONDecoder().decode(Result.self, from: data) else { return .lost }
        let unknown = "The outcome is unknown. Check the current version on the mini before making another change."
        if status != 200 {
            switch (status, result.error) {
            case (409, "request_not_received"): return .missed
            case (409, "delivery_expired"): return .expired
            case (409, "history_changed"):
                return .refused("This project’s history was replaced. Review the new version and confirm again.")
            case (409, "stale_packet"):
                return .refused("The packet changed. Review the latest version before deciding again.")
            case (409, "handin_reviewed"):
                let outcome = try? JSONDecoder().decode(HandinResult.self, from: data)
                return .refused("This hand-in was already reviewed. Check the current outcome.", outcome)
            case (409, "stale_revision"):
                return .refused("Settings changed. Discard the draft and review the latest values before saving.")
            case (409, "save_interrupted"):
                return .refused("Settings weren’t saved. The server didn’t restart. Review the latest values before saving again.")
            case (409, "save_unknown"):
                return .unknown("The save outcome is unknown. The server didn’t restart. Check settings on the mini.")
            case (409, "receipt_missing"), (409, "request_conflict"), (410, "request_expired"):
                return .unknown(unknown)
            case (400, "invalid_request"):
                return .refused("The mini refused this change. Review the latest details and check the values.")
            case (413, "request_too_large"):
                return .refused("This change is too large. Shorten the text and confirm again.")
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
            if applied && state == "waiting" { return .success("Waiting to land. Follow progress in Work.") }
            if applied && state == "cancelled" { return .success("Landing cancelled.") }
            if !applied && state == "pending" { return .success("A rebase is already pending.") }
            guard applied else { return .lost }
            return .success(state == "requested" ? "Rebase requested. Check Work for progress." : "Packet decision recorded.")
        case .handin:
            guard let value = try? JSONDecoder().decode(HandinResult.self, from: data),
                  value.applied, value.state == .accepted || value.state == .dismissed else { return .lost }
            return .success(value.state == .accepted ? "Accepted into intake." : "Hand-in dismissed.", value)
        case .settings:
            guard result.saved == true, let changed = result.changed else { return .lost }
            var message = changed ? "Settings saved." : "Settings saved without changes."
            switch result.restart {
            case "not_requested": message += " No restart requested."
            case "succeeded": message += " Server restarted."
            case "failed": message += " Server restart failed."
            case "not_started": message += " Server restart didn’t start."
            default: message += " Server restart outcome unknown. It won’t be repeated."
            }
            if changed && result.notification != "succeeded" {
                message += " Couldn’t confirm the settings notification or context update."
            }
            if result.warning != nil { message += " Check the managed service runbook on the mini." }
            return .success(message)
        }
    }
}
