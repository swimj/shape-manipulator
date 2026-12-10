import Combine
import Foundation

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
