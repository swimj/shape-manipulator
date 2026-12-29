import Combine
import Foundation

struct MergeItem: Identifiable {
    struct ID: Hashable {
        let connection: Connection
        let seq: Int
    }

    let connection: Connection
    let entry: MergeEntry
    let date: Date
    let isNew: Bool
    var id: ID { ID(connection: connection, seq: entry.seq) }

    static func saved(packet: String, for connection: Connection, store: ReadStore = .shared) -> MergeItem? {
        let read: SavedRead<MergeArchive>? = store.load(.merges, for: connection)
        guard let entry = read?.value.entries.first(where: { $0.packet_id == packet }),
              let date = snapshotDate(entry.ts) else { return nil }
        return MergeItem(connection: connection, entry: entry, date: date, isNew: false)
    }

    func open(in workspace: inout Workspace) {
        if let packet = entry.packet_id { workspace[connection].openPacket(packet) }
    }
}

struct MergeDay: Identifiable {
    let id: Date
    let items: [MergeItem]
}

@MainActor
final class MergesModel: ObservableObject {
    private let store: ReadStore
    private let read: (Connection, Int, Int?) async throws -> MergePage
    @Published private(set) var saved: [Connection: SavedRead<MergeArchive>] = [:]
    @Published private(set) var errors: [Connection: ReadFailure] = [:]
    @Published private(set) var live: Set<Connection> = []
    @Published private(set) var loading: Set<Connection> = []
    // The archive advances for next time. This visit keeps the same boundary across refreshes.
    private var previous: [Connection: Int] = [:]

    init(store: ReadStore = .shared, read: @escaping (Connection, Int, Int?) async throws -> MergePage = {
        try await $0.merges(after: $1, before: $2)
    }) {
        self.store = store
        self.read = read
    }

    func days(_ connections: [Connection], calendar: Calendar = .current) -> [MergeDay] {
        let items = connections.flatMap { connection -> [MergeItem] in
            guard let archive = saved[connection]?.value else { return [] }
            let boundary = previous[connection] ?? archive.through
            return archive.entries.compactMap { entry in
                guard entry.kind == "packet_merged", let date = snapshotDate(entry.ts) else { return nil }
                return MergeItem(connection: connection, entry: entry, date: date, isNew: entry.seq > boundary)
            }
        }.sorted {
            if $0.date != $1.date { return $0.date > $1.date }
            if $0.connection != $1.connection { return $0.connection.instance < $1.connection.instance }
            return $0.entry.seq > $1.entry.seq
        }
        let groups = Dictionary(grouping: items) { calendar.startOfDay(for: $0.date) }
        return groups.map { MergeDay(id: $0.key, items: $0.value) }.sorted { $0.id > $1.id }
    }

    private func page(_ connection: Connection, after: Int, before: Int? = nil,
                      minimum: Int) async throws -> MergePage {
        let page = try await read(connection, after, before)
        try Task.checkCancellation()
        guard page.through_seq >= minimum, !page.has_more || !page.entries.isEmpty else {
            throw ConnectionError.message("The mini returned an older or incomplete merge history.")
        }
        var upper = before
        for entry in page.entries {
            guard entry.seq > after, entry.seq <= page.through_seq, upper.map({ entry.seq < $0 }) ?? true,
                  snapshotDate(entry.ts) != nil else {
                throw ConnectionError.message("The mini returned an invalid merge entry.")
            }
            upper = entry.seq
        }
        return page
    }

    func restore(_ connection: Connection) {
        if saved[connection] == nil {
            saved[connection] = store.load(.merges, for: connection)
            previous[connection] = saved[connection]?.value.through
        }
    }

    func refresh(_ connection: Connection, older: Bool = false, reveal: Int? = nil) async {
        restore(connection)
        let prior = saved[connection]
        loading.insert(connection)
        defer { loading.remove(connection) }
        do {
            let result: SavedRead<MergeArchive>
            if older {
                guard let prior, prior.value.hasMore, let before = prior.value.entries.last?.seq else { return }
                let more = try await page(connection, after: 0, before: before, minimum: prior.value.through)
                let next = MergeArchive(through: prior.value.through, entries: prior.value.entries + more.entries,
                                        hasMore: more.has_more)
                result = SavedRead(next, at: prior.fetchedAt)
            } else {
                let after = prior?.value.through ?? 0
                var batch = try await page(connection, after: after, minimum: after)
                let through = batch.through_seq
                let reviews = batch.handin_reviews
                let completions = batch.completion_updates
                var entries = batch.entries
                // Fill the entire gap before moving a saved cursor, even after a long absence.
                while prior != nil, batch.has_more, let before = entries.last?.seq {
                    batch = try await page(connection, after: after, before: before, minimum: through)
                    entries += batch.entries
                }
                var cached = prior?.value.entries ?? []
                if let completions, !completions.isEmpty {
                    let replacements = Dictionary(completions.map { ($0.seq, $0) }, uniquingKeysWith: { first, _ in first })
                    for index in cached.indices {
                        let prior = cached[index]
                        if let update = replacements[prior.seq], update.packet_id == prior.packet_id,
                           update.kind == prior.kind, update.ts == prior.ts {
                            cached[index] = update
                        }
                    }
                }
                if let reviews, !reviews.isEmpty {
                    for index in cached.indices {
                        cached[index].concerns = cached[index].concerns?.map { concern in
                            var updated = concern
                            updated.state = reviews[concern.handin_id] ?? concern.state
                            return updated
                        }
                    }
                }
                entries += cached
                // A delayed notification can point below the first saved page.
                var hasMore = prior?.value.hasMore ?? batch.has_more
                while let reveal, hasMore, let before = entries.last?.seq, before > reveal {
                    let more = try await page(connection, after: 0, before: before, minimum: through)
                    entries += more.entries
                    hasMore = more.has_more
                }
                let next = MergeArchive(through: through, entries: entries, hasMore: hasMore)
                result = SavedRead(next)
                previous[connection] = previous[connection] ?? through
            }
            store.save(result, as: .merges, for: connection) {
                ReadTransport.shared.savedMerges(connection, archive: result.value)
            }
            saved[connection] = result
            errors[connection] = nil
            if !older { live.insert(connection) }
        } catch {
            guard !Task.isCancelled else { return }
            live.remove(connection)
            let detail = error.localizedDescription
            errors[connection] = detail.contains("invalid choice: 'merges'")
                ? ReadFailure(ConnectionError.message("Recent merges are available in Work."), needsUpdate: true)
                : ReadFailure(error)
        }
    }
}
