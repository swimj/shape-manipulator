import CryptoKit
import Foundation
import SwiftUI

struct SavedRead<Value: Codable>: Codable {
    let value: Value
    let fetchedAt: Date

    init(_ value: Value, at date: Date = Date()) {
        self.value = value
        fetchedAt = date
    }
}

// One replacement per view and connection. Serialize writes off the main thread.
// A cold read or deletion waits for prior writes, including a closing chat's last save.
final class ReadStore: Sendable {
    enum Kind: String { case updates, projects, snapshot, merges, wiki, settings, chief, handin }
    static let shared = ReadStore(directory: URL.applicationSupportDirectory
        .appending(path: "Shape Manipulator/ReadCache", directoryHint: .isDirectory))

    private let directory: URL
    private let queue = DispatchQueue(label: "sm.read-cache", qos: .utility)

    init(directory: URL) { self.directory = directory }

    func path(_ kind: Kind, for connection: Connection) -> URL {
        let key = Data("\(connection.host)/\(connection.instance)".utf8)
        let name = SHA256.hash(data: key).map { String(format: "%02x", $0) }.joined()
        return directory.appending(path: kind.rawValue + "-" + name + ".json")
    }

    func load<Value>(_ kind: Kind, for connection: Connection,
                     valid: (Value) -> Bool = { _ in true }) -> SavedRead<Value>? {
        queue.sync {
            let url = path(kind, for: connection)
            guard let data = try? Data(contentsOf: url),
                  let read = try? JSONDecoder().decode(SavedRead<Value>.self, from: data),
                  valid(read.value) else {
                unlink(url.path)
                return nil
            }
            return read
        }
    }

    func remove(_ kind: Kind, for connection: Connection) {
        queue.sync { _ = unlink(path(kind, for: connection).path) }
    }

    func flush() { queue.sync {} }

    func save<Value>(_ read: SavedRead<Value>, as kind: Kind, for connection: Connection) {
        queue.async { [self] in
            do {
                try writePrivate(JSONEncoder().encode(read), to: path(kind, for: connection))
            } catch {
                // Disk failure must not invalidate a successful live read.
                NSLog("Could not update the %@ cache.", kind.rawValue)
            }
        }
    }
}

// Recovery records must reach disk before their requests can leave this Mac.
func writePrivate(_ data: Data, to url: URL, durable: Bool = false) throws {
    let directory = url.deletingLastPathComponent()
    let files = FileManager.default
    let attributes: [FileAttributeKey: Any] = [.posixPermissions: 0o700]
    try files.createDirectory(at: directory, withIntermediateDirectories: true, attributes: attributes)
    try files.setAttributes(attributes, ofItemAtPath: directory.path)
    // mkstemp creates the file with mode 0600 before any private data is written.
    var temporary = Array(directory.appending(path: ".private.XXXXXX").path.utf8CString)
    let fd = mkstemp(&temporary)
    guard fd >= 0 else { throw CocoaError(.fileWriteUnknown) }
    defer { unlink(temporary) }
    let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    try file.write(contentsOf: data)
    if durable { try file.synchronize() }
    try file.close()
    guard rename(temporary, url.path) == 0 else {
        throw CocoaError(.fileWriteUnknown)
    }
}

struct ReadFailure {
    let detail: String
    let transport: Bool
    private let service: Bool

    init(_ error: Error, operation: String? = nil) {
        transport = error is TransportFailure
        service = (error as? TransportFailure)?.serviceRead == true
        let prefix = operation.map { "\($0) failed at \(Date().formatted(date: .omitted, time: .standard)). " }
        detail = (prefix ?? "") + error.localizedDescription
    }

    func message(saved: Bool) -> String? {
        if !transport { return detail }
        if service { return saved ? nil : detail }
        return saved ? nil : "Couldn’t load data from the mini. Check the SSH connection and try again."
    }
}

struct ReadStatus: View {
    let updated: Date
    var unreachable = false
    var failure: ReadFailure?

    static func label(_ updated: Date, unreachable: Bool) -> String {
        let date = updated.formatted(date: Calendar.current.isDateInToday(updated) ? .omitted : .abbreviated,
                                     time: .shortened)
        return (unreachable ? "Can’t reach the mini · " : "") + "Updated " + date
    }

    var body: some View {
        Text(verbatim: Self.label(updated, unreachable: unreachable))
            .font(.caption).foregroundStyle(.secondary)
            .help(failure?.detail ?? "Last successful read.")
    }
}

struct ReadProblem: View {
    let failure: ReadFailure
    var saved = false

    var body: some View {
        if let message = failure.message(saved: saved) {
            Text(verbatim: message).font(.callout).foregroundStyle(.secondary)
                .textSelection(.enabled).help(failure.detail)
        }
    }
}

// Only describe the read that gates this action. A routine refresh of live
// data, or a read for another project, shouldn't show any activity here.
enum ActionRead: Equatable {
    case ready, syncing, failed, idle

    init(current: Bool, running: Bool, failed: Bool) {
        if current { self = .ready }
        else if running { self = .syncing }
        else { self = failed ? .failed : .idle }
    }

    static let grace = Duration.milliseconds(300)
    static let timeout = Duration.seconds(8)

    enum Display { case quiet, syncing, delayed, failed, idle }

    func display(after elapsed: Duration) -> Display {
        switch self {
        case .ready: return .quiet
        case .failed: return .failed
        case .syncing, .idle:
            guard elapsed >= Self.grace else { return .quiet }
            if self == .idle { return .idle }
            return elapsed < Self.timeout ? .syncing : .delayed
        }
    }
}
