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

struct ChangeBody: Encodable {
    let request_id = UUID()
    let confirmed = true
    var mini_id: String?
    var action, note: String?
    var seen_through: Int?
    var summary, reason: String?
    var revision: String?
    var edits: [String: SettingEdit.Payload]?
    var restart: Bool?
}

struct PendingChange: Codable, Identifiable {
    let id: UUID
    let project: String
    let target: ChangeTarget
    let body: Data
    let waitsForWork: Bool
    var path: [String] { ["projects", project] + target.path }
    var label: String { "\(project) · \(target.label)" }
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
    case refused(String)
    case unknown(String)
    case forbidden, revoked, redirect, lost

    static func decode(_ data: Data, status: Int, target: ChangeTarget) -> Self {
        struct Result: Decodable {
            let error, state, restart, notification, warning: String?
            let saved, changed, applied: Bool?
        }
        guard let result = try? JSONDecoder().decode(Result.self, from: data) else { return .lost }
        let unknown = "The outcome is unknown. Check the current version on the mini before making another change."
        if status != 200 {
            switch (status, result.error) {
            case (409, "request_not_received"):
                return .refused("The mini didn’t receive this change. Review the current version and confirm again.")
            case (409, "stale_packet"):
                return .refused("The packet changed. Review the latest version before deciding again.")
            case (409, "handin_reviewed"):
                return .refused("This hand-in was already reviewed. Check the current outcome.")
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
