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
    enum Kind: String { case projects, snapshot, merges, wiki, settings, chief }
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
                let files = FileManager.default
                let attributes: [FileAttributeKey: Any] = [.posixPermissions: 0o700]
                try files.createDirectory(at: directory, withIntermediateDirectories: true, attributes: attributes)
                try files.setAttributes(attributes, ofItemAtPath: directory.path)
                let data = try JSONEncoder().encode(read)
                // mkstemp creates the file with mode 0600 before any private data is written.
                var temporary = Array(directory.appending(path: ".read.XXXXXX").path.utf8CString)
                let fd = mkstemp(&temporary)
                guard fd >= 0 else { throw CocoaError(.fileWriteUnknown) }
                defer { unlink(temporary) }
                let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
                try file.write(contentsOf: data)
                try file.close()
                guard rename(temporary, path(kind, for: connection).path) == 0 else {
                    throw CocoaError(.fileWriteUnknown)
                }
            } catch {
                // Disk failure must not invalidate a successful live read.
                NSLog("Could not update the %@ cache.", kind.rawValue)
            }
        }
    }
}

struct OfflineStatus: View {
    let updated: Date
    var detail: String?

    var body: some View {
        let date = updated.formatted(date: .abbreviated, time: .shortened)
        Label("Offline · Last updated \(date)", systemImage: "wifi.slash")
            .font(.caption).foregroundStyle(.secondary)
            .help(detail ?? "Showing the last successful read.")
    }
}
