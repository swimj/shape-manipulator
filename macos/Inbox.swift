import Combine
import CryptoKit
import Foundation

struct InboxItem: Identifiable {
    struct ID: Hashable {
        let connection: Connection
        let seq: Int
    }

    let connection: Connection
    let notice: InboxNotice
    let read: Bool
    var id: ID { ID(connection: connection, seq: notice.seq) }

    func open(in workspace: inout Workspace) {
        if let packet = notice.packet_id { workspace[connection].openPacket(packet) }
    }
}

struct NoticeArchive: Codable {
    var through = 0
    var notices: [InboxNotice] = []
    var read: Set<Int> = []
}

// Serialize local edits with page commits, off the UI thread. One atomic file
// per connection makes a cursor without its corresponding rows impossible.
actor NoticeStore {
    private let directory: URL
    private var archives: [Connection: NoticeArchive] = [:]

    init(directory: URL = URL.applicationSupportDirectory
        .appending(path: "Shape Manipulator/Inbox", directoryHint: .isDirectory)) {
        self.directory = directory
    }

    private func path(_ connection: Connection) -> URL {
        let key = Data("\(connection.host)/\(connection.instance)".utf8)
        let name = SHA256.hash(data: key).map { String(format: "%02x", $0) }.joined()
        return directory.appending(path: name + ".json")
    }

    func load(_ connection: Connection) throws -> NoticeArchive {
        if let archive = archives[connection] { return archive }
        let archive: NoticeArchive
        do {
            archive = try JSONDecoder().decode(NoticeArchive.self, from: Data(contentsOf: path(connection)))
        } catch CocoaError.fileReadNoSuchFile {
            archive = NoticeArchive()
        }
        archives[connection] = archive
        return archive
    }

    private func save(_ archive: NoticeArchive, for connection: Connection) throws -> NoticeArchive {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try JSONEncoder().encode(archive).write(to: path(connection), options: .atomic)
        archives[connection] = archive
        return archive
    }

    func append(_ page: NoticePage, for connection: Connection) throws -> NoticeArchive {
        var archive = try load(connection)
        guard page.through_seq >= archive.through, !page.has_more || page.through_seq > archive.through,
              page.notices.allSatisfy({ $0.seq > 0 && $0.seq <= page.through_seq }) else {
            throw ConnectionError.message("Invalid Inbox sequence for \(connection.instance).")
        }
        guard page.through_seq > archive.through else { return archive }
        // Dismissed rows stay absent on a retried/overlapping page.
        var seen = Set<Int>()
        let cursor = archive.through
        archive.notices += page.notices.filter { $0.seq > cursor && seen.insert($0.seq).inserted }
        archive.through = page.through_seq
        return try save(archive, for: connection)
    }

    func mark(_ id: InboxItem.ID, dismiss: Bool) throws -> NoticeArchive {
        var archive = try load(id.connection)
        guard archive.notices.contains(where: { $0.seq == id.seq }) else { return archive }
        if dismiss {
            archive.notices.removeAll { $0.seq == id.seq }
            archive.read.remove(id.seq)
        } else if !archive.read.insert(id.seq).inserted {
            return archive
        }
        return try save(archive, for: id.connection)
    }
}

// Only the Inbox view observes this object. Snapshot alerts never insert rows,
// and catching up never delivers alerts or interacts with a Chief session.
@MainActor
final class InboxModel: ObservableObject {
    @Published private var archives: [Connection: NoticeArchive] = [:]
    @Published private(set) var errors: [Connection: String] = [:]
    private var fetching: [Connection: Task<Void, Never>] = [:]
    private let store: NoticeStore
    private let read: (Connection, Int) async throws -> NoticePage

    init(store: NoticeStore = NoticeStore(),
         read: @escaping (Connection, Int) async throws -> NoticePage = { try await $0.notices(after: $1) }) {
        self.store = store
        self.read = read
    }

    static func connections(selected: Connection, projects: [String], currentOnly: Bool) -> [Connection] {
        if currentOnly || projects.isEmpty { return [selected] }
        return projects.map { Connection(host: selected.host, instance: $0) }
    }

    func items(for connections: [Connection]) -> [InboxItem] {
        connections.flatMap { connection -> [InboxItem] in
            guard let archive = archives[connection] else { return [] }
            return archive.notices.map {
                InboxItem(connection: connection, notice: $0, read: archive.read.contains($0.seq))
            }
        }.sorted {
            if $0.notice.ts != $1.notice.ts { return $0.notice.ts > $1.notice.ts }
            if $0.notice.seq != $1.notice.seq { return $0.notice.seq > $1.notice.seq }
            return $0.connection.instance < $1.connection.instance
        }
    }

    func stop() {
        for task in fetching.values { task.cancel() }
        fetching.removeAll()
    }

    @discardableResult
    func refresh(_ connection: Connection) -> Task<Void, Never> {
        if let active = fetching[connection] { return active }
        let task = Task {
            defer { if !Task.isCancelled { fetching[connection] = nil } }
            do {
                let cached = try await store.load(connection)
                try Task.checkCancellation()
                if archives[connection] == nil { archives[connection] = cached }
                var cursor = cached.through
                while !Task.isCancelled {
                    let page = try await read(connection, cursor)
                    try Task.checkCancellation()
                    let saved = try await store.append(page, for: connection)
                    archives[connection] = saved
                    errors[connection] = nil
                    if !page.has_more { break }
                    cursor = saved.through
                }
            } catch {
                if !Task.isCancelled { errors[connection] = error.localizedDescription }
            }
        }
        fetching[connection] = task
        return task
    }

    func mark(_ item: InboxItem, dismiss: Bool = false) async {
        do {
            archives[item.connection] = try await store.mark(item.id, dismiss: dismiss)
        } catch {
            errors[item.connection] = error.localizedDescription
        }
    }
}
