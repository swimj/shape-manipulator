import Combine
import Foundation

struct BackgroundSnapshot: Equatable {
    let connection: Connection
    let deadline: ContinuousClock.Instant?
}

struct LiveSnapshotCache {
    typealias Fetched = (snapshot: Snapshot, fetchedAt: Date)
    private struct Entry {
        var fetched: Fetched?
        var lastAttempt: ContinuousClock.Instant
    }
    private var entries: [Connection: Entry] = [:]

    subscript(connection: Connection) -> Fetched? { entries[connection]?.fetched }

    mutating func record(_ snapshot: Snapshot?, for connection: Connection, at now: ContinuousClock.Instant = .now) {
        entries[connection] = Entry(fetched: snapshot.map { ($0, Date()) } ?? self[connection], lastAttempt: now)
    }

    mutating func remove(_ connection: Connection) { entries.removeValue(forKey: connection) }

    mutating func keepProjects(_ projects: [String], on host: String) {
        entries = entries.filter { $0.key.host != host || projects.contains($0.key.instance) }
    }

    func nextBackground(for selected: Connection, projects: [String], interval: Duration) -> BackgroundSnapshot? {
        guard !selected.host.isEmpty else { return nil }
        var earliest: BackgroundSnapshot?
        for project in projects where project != selected.instance {
            let connection = Connection(host: selected.host, instance: project)
            guard let entry = entries[connection] else {
                return BackgroundSnapshot(connection: connection, deadline: nil)
            }
            let deadline = entry.lastAttempt + interval
            if let previous = earliest?.deadline, previous <= deadline { continue }
            earliest = BackgroundSnapshot(connection: connection, deadline: deadline)
        }
        return earliest
    }
}

@MainActor
final class WikiCache: ObservableObject {
    private struct Entry {
        let sequences: ClosedRange<Int>
        let snapshot: WikiSnapshot
    }
    @Published private var entries: [Connection: Entry] = [:]

    func snapshot(for connection: Connection, at sequence: Int) -> WikiSnapshot? {
        guard let entry = entries[connection], entry.sequences.contains(sequence) else { return nil }
        return entry.snapshot
    }

    func load(for connection: Connection, at sequence: Int, read: () async throws -> WikiSnapshot) async throws {
        guard snapshot(for: connection, at: sequence) == nil else { return }
        let wiki = try await read()
        try Task.checkCancellation()
        guard wiki.wiki_seq >= sequence else {
            entries.removeValue(forKey: connection)
            throw ConnectionError.message("The mini’s wiki sequence moved backwards. Refresh the project to load its current wiki.")
        }
        // A publish can land between the live read and the wiki read.
        entries[connection] = Entry(sequences: sequence...wiki.wiki_seq, snapshot: wiki)
    }
}

@MainActor
final class SnapshotRefresh: ObservableObject {
    @Published private(set) var idleSince: ContinuousClock.Instant? = .now
    @Published private(set) var snapshotStarted: Date?
    @Published private(set) var heartbeatStarted: Date?
    var loading: Bool { snapshotStarted != nil }
    private var current: Task<Void, Never>?
    private var heartbeat: Task<Void, Never>?
    private var snapshotReads: [Connection: Task<Snapshot, Error>] = [:]
    private var backgroundRead: Task<Snapshot, Error>?
    private let read: @MainActor (Connection, Int?) async throws -> Snapshot

    init(read: @escaping @MainActor (Connection, Int?) async throws -> Snapshot = { try await $0.read(revisionsAfter: $1) }) {
        self.read = read
    }

    func snapshot(for connection: Connection, revisionsAfter cursor: Int? = nil,
                  background: Bool = false) async throws -> Snapshot {
        try Task.checkCancellation()
        // A changed schedule can start a new view task while the old SSH read is stopping.
        while background, let draining = backgroundRead {
            _ = await draining.result
            try Task.checkCancellation()
            if backgroundRead == draining { backgroundRead = nil }
        }
        let previous = snapshotReads[connection]
        if !background { previous?.cancel() }
        let task = Task {
            // A replacement may launch as soon as this project's previous SSH process exits.
            _ = await previous?.result
            try Task.checkCancellation()
            return try await read(connection, cursor)
        }
        snapshotReads[connection] = task
        if background { backgroundRead = task }
        defer {
            if snapshotReads[connection] == task { snapshotReads.removeValue(forKey: connection) }
            if backgroundRead == task { backgroundRead = nil }
        }
        return try await withTaskCancellationHandler {
            let snapshot = try await task.value
            try Task.checkCancellation()
            if task.isCancelled { throw CancellationError() }
            return snapshot
        } onCancel: { task.cancel() }
    }

    func pollHeartbeats(_ poll: @escaping @MainActor () async -> Void) async {
        while !Task.isCancelled {
            do { try await Task.sleep(for: .seconds(15)) } catch { return }
            guard !Task.isCancelled else { return }
            guard heartbeat == nil else { continue }
            heartbeatStarted = Date()
            heartbeat = Task {
                guard !Task.isCancelled else { return }
                await poll()
                guard !Task.isCancelled else { return }
                heartbeat = nil
                heartbeatStarted = nil
            }
        }
    }

    func run(_ read: @escaping @MainActor () async -> Void) {
        current?.cancel()
        heartbeat?.cancel()
        heartbeat = nil
        heartbeatStarted = nil
        snapshotStarted = Date()
        idleSince = nil
        current = Task {
            guard !Task.isCancelled else { return }
            await read()
            guard !Task.isCancelled else { return }
            current = nil
            snapshotStarted = nil
            idleSince = .now
        }
    }
}
