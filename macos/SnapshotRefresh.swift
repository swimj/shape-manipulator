import Combine
import Foundation

struct BackgroundSnapshot: Equatable {
    let connection: Connection
    let deadline: ContinuousClock.Instant?
}

// Keep a stable task ID while a background read runs. If another change
// arrives, give that project one more turn behind the others.
struct PendingSnapshots {
    private struct Entry {
        var due: ContinuousClock.Instant
        var revision = 0
    }
    private var pending: [Connection: Entry] = [:]

    mutating func keep(_ projects: [String]) {
        let names = Set(projects)
        pending = pending.filter { names.contains($0.key.instance) }
    }

    mutating func remove(_ connection: Connection) { pending[connection] = nil }

    mutating func enqueue(_ connection: Connection, at now: ContinuousClock.Instant = .now) {
        var entry = pending[connection] ?? Entry(due: now)
        entry.due = min(now, entry.due)
        entry.revision += 1
        pending[connection] = entry
    }

    var next: BackgroundSnapshot? {
        pending.min { $0.value.due < $1.value.due }.map {
            BackgroundSnapshot(connection: $0.key, deadline: $0.value.due)
        }
    }

    func revision(_ connection: Connection) -> Int? { pending[connection]?.revision }

    mutating func finish(_ connection: Connection, revision: Int, saved: Bool, at now: ContinuousClock.Instant = .now) {
        guard let entry = pending[connection] else { return }
        if entry.revision != revision { pending[connection]?.due = now }
        else if saved { remove(connection) }
        else { pending[connection]?.due = now + .seconds(15) }
    }
}

struct LiveSnapshotCache {
    private let store: ReadStore
    private var entries: [Connection: SavedRead<Snapshot>] = [:]
    private var attempts: [Connection: ContinuousClock.Instant] = [:]
    private var live: Connection?

    init(store: ReadStore) { self.store = store }

    subscript(connection: Connection) -> SavedRead<Snapshot>? { entries[connection] }

    // Freshness drives refresh scheduling only. Decisions use the displayed copy.
    mutating func restore(_ connection: Connection) {
        guard entries[connection] == nil, !connection.instance.isEmpty else { return }
        entries[connection] = store.load(.snapshot, for: connection, valid: { $0.complete })
    }

    mutating func invalidate() { live = nil }

    mutating func heartbeat(_ sequence: Int, for connection: Connection) {
        if sequence != entries[connection]?.value.through_seq { invalidate() }
    }

    // Navigation from another project's hand-in can select a cached
    // project without a stream change or a heartbeat. Don't wait for one.
    func needsSelectedRead(_ connection: Connection, discovered: [String]?) -> Bool {
        live != connection && discovered?.contains(connection.instance) == true
    }

    func isLive(_ connection: Connection, through sequence: Int) -> Bool {
        live == connection && entries[connection]?.value.through_seq == sequence
    }

    func isLive(_ connection: Connection) -> Bool { live == connection }

    @discardableResult
    mutating func record(_ snapshot: Snapshot?, for connection: Connection, background: Bool = false,
                         at now: ContinuousClock.Instant = .now) -> Bool {
        attempts[connection] = now
        if live == connection { invalidate() }
        restore(connection)
        let previous = entries[connection]?.value
        guard let snapshot, snapshot.complete, snapshot.through_seq >= (previous?.through_seq ?? 0),
              previous?.backlog == nil || snapshot.backlog != nil,
              (snapshot.wiki_seq ?? snapshot.through_seq) >= (previous?.wiki_seq ?? 0) else { return false }
        let read = SavedRead(snapshot)
        entries[connection] = read
        store.save(read, as: .snapshot, for: connection) {
            if let history = snapshot.history_id {
                ReadTransport.shared.savedSnapshot(connection, history: history, through: snapshot.through_seq)
            } else {
                ReadTransport.shared.receivedSSH(connection, through: snapshot.through_seq)
            }
        }
        if !background { live = connection }
        return true
    }

    mutating func remove(_ connection: Connection) {
        if live == connection { invalidate() }
        entries.removeValue(forKey: connection)
        attempts.removeValue(forKey: connection)
    }

    mutating func keepProjects(_ projects: [String], on host: String) {
        let retained = Set(projects)
        attempts = attempts.filter { $0.key.host != host || retained.contains($0.key.instance) }
        entries = entries.filter { $0.key.host != host || retained.contains($0.key.instance) }
    }

    func nextBackground(for selected: Connection, projects: [String], interval: Duration) -> BackgroundSnapshot? {
        guard !selected.host.isEmpty else { return nil }
        var earliest: BackgroundSnapshot?
        for project in projects where project != selected.instance {
            let connection = Connection(host: selected.host, instance: project)
            guard let attempt = attempts[connection] else {
                return BackgroundSnapshot(connection: connection, deadline: nil)
            }
            let deadline = attempt + interval
            if let previous = earliest?.deadline, previous <= deadline { continue }
            earliest = BackgroundSnapshot(connection: connection, deadline: deadline)
        }
        return earliest
    }
}

@MainActor
final class WikiCache: ObservableObject {
    private let store: ReadStore
    @Published private var entries: [Connection: SavedRead<WikiSnapshot>] = [:]

    init(store: ReadStore) { self.store = store }

    func restore(_ connection: Connection) {
        guard entries[connection] == nil else { return }
        entries[connection] = store.load(.wiki, for: connection, valid: { $0.wiki_seq >= 0 })
    }

    func remove(_ connection: Connection) { entries[connection] = nil }

    func latest(_ connection: Connection) -> SavedRead<WikiSnapshot>? { entries[connection] }

    func snapshot(for connection: Connection, at sequence: Int) -> WikiSnapshot? {
        // A publish can land between the live read and the wiki read.
        guard let wiki = latest(connection)?.value, wiki.wiki_seq >= sequence else { return nil }
        return wiki
    }

    // A legacy full snapshot can be followed by a slim one after a mini upgrade.
    // Keep the last displayed inline wiki available if the separate read fails.
    func rememberInline(_ wiki: WikiSnapshot, for connection: Connection, fetchedAt: Date) {
        restore(connection)
        if let saved = latest(connection),
           saved.fetchedAt >= fetchedAt || saved.value.wiki_seq > wiki.wiki_seq { return }
        record(SavedRead(wiki, at: fetchedAt), for: connection)
    }

    func load(for connection: Connection, at sequence: Int, read: () async throws -> WikiSnapshot) async throws {
        restore(connection)
        guard snapshot(for: connection, at: sequence) == nil else { return }
        let wiki = try await read()
        try Task.checkCancellation()
        guard wiki.wiki_seq >= sequence, wiki.wiki_seq >= (latest(connection)?.value.wiki_seq ?? 0) else {
            throw ConnectionError.message("The mini returned an older wiki.")
        }
        record(SavedRead(wiki), for: connection)
    }

    private func record(_ saved: SavedRead<WikiSnapshot>, for connection: Connection) {
        entries[connection] = saved
        store.save(saved, as: .wiki, for: connection)
    }
}

struct SettingsRead {
    private let connection: Connection
    private let store: ReadStore
    private(set) var latest: SavedRead<InstanceSettings>?
    private(set) var live = false

    init(_ connection: Connection, store: ReadStore) {
        self.connection = connection
        self.store = store
        latest = store.load(.settings, for: connection, valid: Self.complete)
    }

    private static func complete(_ settings: InstanceSettings) -> Bool {
        !settings.revision.isEmpty && !settings.groups.isEmpty && settings.groups.allSatisfy { !$0.rows.isEmpty }
    }

    mutating func invalidate() { live = false }

    mutating func record(_ settings: InstanceSettings) throws {
        guard Self.complete(settings) else {
            invalidate()
            throw ConnectionError.message("The settings response was incomplete.")
        }
        let read = SavedRead(settings)
        latest = read
        live = true
        store.save(read, as: .settings, for: connection)
    }

    // Revisions are content hashes. Order uncached reads by when they
    // started relative to submission and receipt, never by comparing hashes.
    @MainActor
    mutating func record(_ settings: InstanceSettings, generation: Int, transport: ReadTransport) throws -> Bool {
        guard generation == transport.settingsGeneration[connection, default: 0],
              transport.settingsDrafts[connection]?.saving != true else { return false }
        try record(settings)
        if transport.settingsDrafts[connection]?.saved == true { transport.settingsDrafts[connection] = nil }
        return true
    }

    func canSave(_ draft: SettingsDraft) -> Bool {
        live && latest?.value.revision == draft.base.revision && !draft.submitted
    }
}

@MainActor
final class SnapshotRefresh: ObservableObject {
    enum ManualRefresh { case reading, updated, failed }
    @Published private(set) var idleSince: ContinuousClock.Instant? = .now
    @Published private(set) var snapshotStarted: Date?
    @Published private(set) var heartbeatStarted: Date?
    @Published private(set) var serviceFailure: ReadFailure?
    @Published private(set) var manualRefresh: ManualRefresh?
    private var pendingRead: (manual: Bool, read: @MainActor () async throws -> Void)?
    var loading: Bool { snapshotStarted != nil }
    private var current: Task<Void, Never>?
    private var heartbeat: Task<Void, Never>?
    private var snapshotReads: [Connection: Task<Snapshot, Error>] = [:]
    private var backgroundRead: Task<Snapshot, Error>?
    private let read: @MainActor (Connection, String?) async throws -> Snapshot

    init(read: @escaping @MainActor (Connection, String?) async throws -> Snapshot = {
        try await $0.read(selectedPacket: $1)
    }) {
        self.read = read
    }

    // Base the fallback on the last *read*, not on attempts to open the stream.
    // A reconnect loop can run for hours without completing a single replay.
    func serviceDeadline(delivering: Bool, needsRead: Bool,
                         work: SavedRead<Snapshot>?) -> ContinuousClock.Instant? {
        guard let idle = idleSince else { return nil }
        if serviceFailure != nil { return idle + .seconds(15) }
        if needsRead { return idle }
        if !delivering { return idle + .seconds(work == nil ? 15 : 5) }
        if work?.value.hasActiveRun == true { return idle + .seconds(15) }
        if let work, let expiry = work.value.override_expires_at.flatMap(snapshotDate) {
            return idle + .seconds(max(15, expiry.timeIntervalSince(work.fetchedAt) + 1))
        }
        return nil
    }

    // Let a slow read finish. A burst of refreshes, including changes arriving
    // mid-read, needs just one follow-up using the latest selection.
    func runService(manual: Bool, _ read: @escaping @MainActor () async throws -> Void) {
        if manual { manualRefresh = .reading }
        if manual || pendingRead?.manual != true { pendingRead = (manual, read) }
        guard !loading else { return }
        run {
            while let next = self.pendingRead {
                self.pendingRead = nil
                do {
                    try await next.read()
                    guard !Task.isCancelled else { return }
                    self.serviceFailure = nil
                } catch {
                    guard !Task.isCancelled else { return }
                    self.serviceFailure = ReadFailure(error, operation: "Refresh")
                }
                if self.pendingRead?.manual != true {
                    if next.manual {
                        self.manualRefresh = self.serviceFailure == nil ? .updated : .failed
                    } else if self.serviceFailure == nil {
                        self.manualRefresh = nil
                    }
                }
            }
        }
    }

    func snapshot(for connection: Connection, background: Bool = false, selectedPacket: String? = nil) async throws -> Snapshot {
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
            return try await read(connection, selectedPacket)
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

    // A path update requests the same contact check as the timer. Leave an
    // existing check and the selected snapshot alone, even during a burst.
    func checkHeartbeat(_ poll: @escaping @MainActor () async -> Void) {
        guard heartbeat == nil else { return }
        heartbeatStarted = Date()
        heartbeat = Task {
            guard !Task.isCancelled else { return }
            await poll()
            guard !Task.isCancelled else { return }
            heartbeat = nil
            heartbeatStarted = nil
        }
    }

    func pollHeartbeats(_ poll: @escaping @MainActor () async -> Void) async {
        while !Task.isCancelled {
            do { try await Task.sleep(for: .seconds(15)) } catch { return }
            guard !Task.isCancelled else { return }
            checkHeartbeat(poll)
        }
    }

    func cancel() {
        current?.cancel()
        current = nil
        pendingRead = nil
        manualRefresh = nil
        serviceFailure = nil
        snapshotStarted = nil
        idleSince = .now
        heartbeat?.cancel()
        heartbeat = nil
        heartbeatStarted = nil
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
