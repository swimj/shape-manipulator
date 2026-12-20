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
    let group: NoticeClass
    var id: ID { ID(connection: connection, seq: notice.seq) }

    var line: String {
        guard notice.class == .needsReply && group == .update else { return notice.line }
        switch notice.kind {
        case "run_blocked": return "Run stopped"
        case "pr_feedback_finished": return "PR feedback received a response"
        case "packet_flagged": return "Packet flagged"
        case "packet_reproposed_after_go": return "Revised after go"
        default: return "Packet proposed"
        }
    }

    func open(in workspace: inout Workspace) {
        if let packet = notice.packet_id { workspace[connection].openPacket(packet) }
    }
}

struct NoticeArchive: Codable {
    static let historyLimit = 200
    var through = 0
    var notices: [InboxNotice] = []
    var read: Set<Int> = []
    // Legacy files have neither field. Keep their cursor and last known
    // classes until the first successful read, even if it has no new rows.
    var waiting: Set<Int>?
    var seeding: Bool? = true
    var covered: Set<BannerID>?
    // Keep current failures, blocked merges and syncs even beyond the history limit.
    var actionable: [InboxNotice]?

    func group(for notice: InboxNotice) -> NoticeClass {
        guard let waiting, notice.class == .needsReply else { return notice.class }
        return waiting.contains(notice.seq) ? .needsReply : .update
    }

    mutating func prune() {
        // Pages arrive in sequence order. Never evict an outstanding request.
        let history = notices.filter { group(for: $0) == .update }
        let expired = Set(history.dropLast(Self.historyLimit).map(\.seq))
        notices.removeAll { expired.contains($0.seq) }
        read.subtract(expired)
    }
}

// Serialize local edits with page commits, off the UI thread. One atomic file
// per connection makes a cursor without its corresponding rows impossible.
actor NoticeStore {
    private let directory: URL
    private let write: @Sendable (Data, URL) throws -> Void
    private var archives: [Connection: NoticeArchive] = [:]

    init(directory: URL = URL.applicationSupportDirectory
        .appending(path: "Shape Manipulator/Inbox", directoryHint: .isDirectory),
         write: @escaping @Sendable (Data, URL) throws -> Void = { try $0.write(to: $1, options: .atomic) }) {
        self.directory = directory
        self.write = write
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
        try write(JSONEncoder().encode(archive), path(connection))
        archives[connection] = archive
        return archive
    }

    func append(_ page: NoticePage, for connection: Connection, readStart: Int? = nil) throws -> NoticeArchive {
        var archive = try load(connection)
        guard page.through_seq >= archive.through, !page.has_more || page.through_seq > archive.through,
              page.notices.allSatisfy({ $0.seq > 0 && $0.seq <= page.through_seq }) else {
            throw ConnectionError.message("Invalid Inbox sequence for \(connection.instance).")
        }
        let seeding = archive.seeding == true
        var changed = page.through_seq > archive.through || archive.waiting != page.waiting_seqs
            || (seeding && !page.has_more)
        // Dismissed rows stay absent on a retried/overlapping page.
        var seen = Set<Int>()
        let cursor = archive.through
        let fresh = page.notices.filter { $0.seq > cursor && seen.insert($0.seq).inserted }
        archive.notices += fresh
        archive.through = page.through_seq
        archive.waiting = page.waiting_seqs
        archive.seeding = seeding && page.has_more
        let updates: [InboxNotice]
        if var active = page.actionable_seqs {
            // Include pre-upgrade rows and anything now beyond Inbox history, once each.
            updates = ((archive.actionable ?? []) + archive.notices).filter { active.remove($0.seq) != nil }
        } else {
            // Older minis attest to merges and syncs only on their own page.
            let prior = archive.actionable ?? []
            let start = readStart ?? cursor
            updates = page.through_seq == start ? prior :
                prior.filter { $0.seq > start } + fresh.filter { $0.actionable == true }
        }
        if archive.actionable?.map(\.seq) != updates.map(\.seq) {
            archive.actionable = updates
            changed = true
        }
        if !page.has_more {
            let current = Banner.current(archive, attention: page.attention, for: connection)
            let active = Set(current.flatMap(\.covers))
            let covered = seeding ? active : active.intersection(archive.covered ?? [])
            if archive.covered != covered {
                archive.covered = covered
                changed = true
            }
        }
        guard changed else { return archive }
        archive.prune()
        return try save(archive, for: connection)
    }

    func record(_ banner: Banner) throws -> NoticeArchive {
        let connection = banner.target.connection
        var archive = try load(connection)
        archive.covered = (archive.covered ?? []).union(banner.covers)
        return try save(archive, for: connection)
    }

    func mark(_ sequences: Set<Int>, for connection: Connection, dismiss: Bool) throws -> NoticeArchive {
        var archive = try load(connection)
        // A refresh may have pruned some of the selection before this edit.
        let present = sequences.intersection(archive.notices.lazy.map(\.seq))
        guard !present.isEmpty else { return archive }
        if dismiss {
            archive.notices.removeAll { present.contains($0.seq) }
            archive.actionable?.removeAll { present.contains($0.seq) }
            archive.read.subtract(present)
        } else {
            guard !present.isSubset(of: archive.read) else { return archive }
            archive.read.formUnion(present)
        }
        return try save(archive, for: connection)
    }
}

// Only Inbox observes the archive. Navigation is a separate notification-click action.
@MainActor
final class InboxModel: ObservableObject {
    @Published private var archives: [Connection: NoticeArchive] = [:]
    @Published private(set) var errors: [Connection: String] = [:]
    private var fetching: [Connection: Task<Void, Never>] = [:]
    private var sessions: [Connection: BannerSession] = [:]
    var deliver: ([Banner]) -> Void = { _ in }
    private let store: NoticeStore
    private let defaults: UserDefaults
    private let read: (Connection, Int, Bool) async throws -> NoticePage

    init(store: NoticeStore = NoticeStore(), defaults: UserDefaults = .standard,
         read: @escaping (Connection, Int, Bool) async throws -> NoticePage = {
             try await $0.notices(after: $1, waitingOnly: $2)
         }) {
        self.store = store
        self.defaults = defaults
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
                InboxItem(connection: connection, notice: $0, read: archive.read.contains($0.seq),
                          group: archive.group(for: $0))
            }
        }.sorted {
            if $0.notice.ts != $1.notice.ts { return $0.notice.ts > $1.notice.ts }
            if $0.notice.seq != $1.notice.seq { return $0.notice.seq > $1.notice.seq }
            return $0.connection.instance < $1.connection.instance
        }
    }

    func keep(_ connections: Set<Connection>) {
        for (connection, task) in fetching where !connections.contains(connection) {
            task.cancel()
            fetching[connection] = nil
        }
        sessions = sessions.filter { connections.contains($0.key) }
    }

    func stop() { keep([]) }

    func ready(_ banner: Banner) -> Banner? {
        let connection = banner.target.connection
        guard banner.kind.enabled(in: defaults), let archive = archives[connection] else { return nil }
        if banner.kind == .onReturn {
            return sessions[connection]?.summary(for: connection, covered: archive.covered ?? [],
                                                  defaults: defaults, original: banner)
        }
        if let request = banner.request, archive.waiting?.contains(request) != true { return nil }
        return banner
    }

    func posted(_ banner: Banner) async throws {
        guard !banner.covers.isEmpty else { return }
        archives[banner.target.connection] = try await store.record(banner)
    }

    func snapshot(_ snapshot: Snapshot?, for connection: Connection) {
        let banners = sessions[connection, default: BannerSession()].snapshot(snapshot, for: connection)
        if !banners.isEmpty { deliver(banners) }
    }

    @discardableResult
    func refresh(_ connection: Connection) -> Task<Void, Never> {
        if let active = fetching[connection] { return active }
        let task = Task {
            defer { if !Task.isCancelled { fetching[connection] = nil } }
            do {
                let cached = try await store.load(connection)
                try Task.checkCancellation()
                archives[connection] = cached
                var archive = cached
                while !Task.isCancelled {
                    let page = try await read(connection, archive.through, archive.seeding == true)
                    try Task.checkCancellation()
                    archive = try await store.append(page, for: connection, readStart: cached.through)
                    try Task.checkCancellation()
                    archives[connection] = archive
                    errors[connection] = nil
                    guard !page.has_more else { continue }
                    // Use the final page’s waiting set, even for requests on an earlier page.
                    let banners = sessions[connection, default: BannerSession()]
                        .committed(archive, after: cached.through, attention: page.attention, for: connection, defaults: defaults)
                    if !banners.isEmpty { deliver(banners) }
                    break
                }
            } catch {
                if !Task.isCancelled {
                    sessions[connection] = nil
                    errors[connection] = error.localizedDescription
                }
            }
        }
        fetching[connection] = task
        return task
    }

    func mark(_ ids: Set<InboxItem.ID>, dismiss: Bool = false) async {
        for (connection, group) in Dictionary(grouping: ids, by: \.connection) {
            do {
                archives[connection] = try await store.mark(Set(group.map(\.seq)), for: connection, dismiss: dismiss)
            } catch {
                errors[connection] = error.localizedDescription
            }
        }
    }
}
