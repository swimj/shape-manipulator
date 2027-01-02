import Combine
import CryptoKit
import Foundation

struct InboxItem: Identifiable {
    struct ID: Hashable {
        let connection: Connection
        let seq: Int
        var problem: String? = nil
    }

    let connection: Connection
    let notice: InboxNotice
    let read: Bool
    var group: NoticeClass { rank == .update ? .update : .needsReply }
    var id: ID { ID(connection: connection, seq: notice.seq, problem: notice.seq == 0 ? notice.packet_id : nil) }
    var line: String
    let rank: Rank
    enum Rank: Int { case stuck, decision, olderQuestion, update }

    init(connection: Connection, notice: InboxNotice, read: Bool, group: NoticeClass, now: Date) {
        self.connection = connection
        self.notice = notice
        self.read = read
        self.line = notice.line
        if group == .update {
            rank = .update
        } else if notice.kind == "tension_opened", let date = snapshotDate(notice.ts),
                  now.timeIntervalSince(date) >= 7 * 86400 {
            rank = .olderQuestion
        } else if ["packet_proposed", "packet_flagged", "packet_reproposed_after_go",
                   "sync_due", "tension_opened", "handin_received"].contains(notice.kind) {
            rank = .decision
        } else {
            rank = .stuck
        }
    }

    func open(in workspace: inout Workspace) {
        if let packet = notice.packet_id { workspace[connection].openPacket(packet) }
    }
}

struct NoticeArchive: Codable {
    static let historyLimit = 200
    var through = 0
    // During paging the cursor can be ahead of the last complete Needs you list.
    var currentThrough: Int?
    var fetchedAt: Date?
    var notices: [InboxNotice] = []
    var read: Set<Int> = []
    // Legacy files have neither field. Keep their cursor and last known
    // classes until the first successful read, even if it has no new rows.
    var waiting: Set<Int>?
    var seeding: Bool? = true
    var covered: Set<BannerID>?
    // Keep current failures, blocked merges and syncs even beyond the history limit.
    var actionable: [InboxNotice]?
    // The last complete view is independent of event retention and banner coverage.
    var needsYou: [InboxNotice]?
    var attention: [WorkProblem]?
    var recovered: [InboxNotice]?
    var cleared: Set<Int>?

    var current: [InboxNotice] {
        if let needsYou { return needsYou }
        let requests = notices.filter { group(for: $0) == .needsReply }
        return requests + (actionable ?? []) + (recovered ?? [])
    }

    // Walk newest first so clearing the latest feedback never uncovers an older turn.
    var updates: [InboxNotice] {
        var packets = Set(current.compactMap(\.packet_id) + (attention ?? []).map(\.packet_id))
        return notices.reversed().filter { row in
            switch row.kind {
            case "packet_merged":
                if let packet = row.packet_id { packets.insert(packet) }
                return false
            case "pr_feedback_finished":
                if let packet = row.packet_id, !packets.insert(packet).inserted { return false }
            case "research_finished", "research_thread_finished": break
            case "service_deploy_failed", "service_restart_failed", "service_rollback_failed":
                guard needsYou == nil else { return false }
            default: return false
            }
            return row.class == .update && cleared?.contains(row.seq) != true
        }
    }

    func items(for connection: Connection, now: Date, effects: [DecisionEffect] = []) -> [InboxItem] {
        var rows = current
        for problem in attention ?? [] {
            // A returned answer and the original stop are one problem.
            rows.removeAll { $0.packet_id == problem.packet_id && $0.kind == "run_blocked" }
            rows.append(InboxNotice(seq: 0, ts: "", kind: "work_problem", project: connection.instance,
                                    line: problem.reason, packet_id: problem.packet_id, handle: problem.handle,
                                    title: problem.title, class: .needsReply))
        }
        for effect in effects where effect.applies(through: currentThrough ?? 0) {
            switch effect.target {
            case .handin(let id):
                rows.removeAll { $0.kind == "handin_received" && $0.reference == id }
            case .packet(let id):
                rows.removeAll { $0.packet_id == id && effect.clearsRequest(id, seq: $0.seq) }
                // Like a work problem this local row has no notice to mark.
                if effect.packet == .undefer && !rows.contains(where: { $0.packet_id == id }) {
                    rows.append(InboxNotice(seq: 0, ts: "", kind: "packet_proposed", project: connection.instance,
                                            line: "Awaiting decision", packet_id: id, handle: nil,
                                            title: effect.title, class: .needsReply))
                }
            case .settings: break
            }
        }
        // An open PR can need feedback and have a blocked merge at the same time.
        var waiting: [InboxItem] = []
        var index: [String: Int] = [:]
        for row in rows.sorted(by: { $0.seq > $1.seq }) {
            if let packet = row.packet_id {
                if let position = index[packet] {
                    waiting[position].line += " · " + row.line
                    continue
                }
                index[packet] = waiting.count
            }
            waiting.append(InboxItem(connection: connection, notice: row, read: read.contains(row.seq),
                                     group: .needsReply, now: now))
        }
        return waiting + updates.map {
            InboxItem(connection: connection, notice: $0, read: read.contains($0.seq), group: .update, now: now)
        }
    }

    func group(for notice: InboxNotice) -> NoticeClass {
        guard let waiting, notice.class == .needsReply else { return notice.class }
        return waiting.contains(notice.seq) ? .needsReply : .update
    }

    mutating func prune() {
        // Pages arrive in sequence order. Never evict an outstanding request.
        let history = notices.filter { group(for: $0) == .update }
        let expired = Set(history.dropLast(Self.historyLimit).map(\.seq))
        notices.removeAll { expired.contains($0.seq) }
        read.formIntersection(notices.map(\.seq) + current.map(\.seq))
        cleared?.subtract(expired)
    }
}

// Serialize local edits with page commits, off the UI thread. One atomic file
// per connection makes a cursor without its corresponding rows impossible.
actor NoticeStore {
    nonisolated let briefs: ReadStore
    private let directory: URL
    private let write: @Sendable (Data, URL) throws -> Void
    private var archives: [Connection: NoticeArchive] = [:]

    init(directory: URL = URL.applicationSupportDirectory
        .appending(path: "Shape Manipulator/Inbox", directoryHint: .isDirectory),
         write: @escaping @Sendable (Data, URL) throws -> Void = { try $0.write(to: $1, options: .atomic) }) {
        self.directory = directory
        briefs = ReadStore(directory: directory.appending(path: "Briefs", directoryHint: .isDirectory))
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
        } catch let error as NSError where error.domain == NSCocoaErrorDomain && error.code == NSFileReadNoSuchFileError {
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

    func reset(_ connection: Connection) throws {
        _ = try save(NoticeArchive(), for: connection)
    }

    func append(_ page: NoticePage, for connection: Connection, readStart: Int? = nil,
                recovered: [InboxNotice]? = nil) throws -> NoticeArchive {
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
            if archive.currentThrough != page.through_seq {
                archive.currentThrough = page.through_seq
                changed = true
            }
            if archive.needsYou != page.needs_you || archive.attention != page.attention || archive.recovered != recovered {
                archive.recovered = recovered
                archive.needsYou = page.needs_you
                archive.attention = page.attention
                changed = true
            }
            let current = Banner.current(archive, attention: page.attention, for: connection)
            let active = Set(current.flatMap(\.covers))
            let covered = seeding ? active : active.intersection(archive.covered ?? [])
            if archive.covered != covered {
                archive.covered = covered
                changed = true
            }
        }
        // Keep the latest confirmation in memory without rewriting unchanged archives.
        if !page.has_more { archive.fetchedAt = Date() }
        guard changed else {
            archives[connection] = archive
            return archive
        }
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
        if dismiss {
            let visible = sequences.intersection(archive.updates.map(\.seq))
            guard !visible.isEmpty else { return archive }
            archive.cleared = (archive.cleared ?? []).union(visible)
        } else {
            let present = sequences.intersection(archive.notices.map(\.seq) + archive.current.map(\.seq))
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
    @Published private(set) var errors: [Connection: ReadFailure] = [:]
    @Published private var complete: Set<Connection> = []
    @Published private var fetching: [Connection: Task<Void, Never>] = [:]
    private var pending: Set<Connection> = []
    private var retries: [Connection: Task<Void, Never>] = [:]
    private var results: AnyCancellable?
    private var reviews: [InboxItem.ID: HandinReview] = [:]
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
        results = ReadTransport.shared.resolved.sink { [weak self] change, reply in
            guard let self, change.target != .settings, let host = ReadTransport.shared.host else { return }
            let connection = Connection(host: host, instance: change.project)
            if case .handin(let id) = change.target {
                for review in self.reviews.values where review.connection == connection && review.id == id {
                    review.received(reply)
                }
            }
            self.changed(connection)
        }
    }

    static func connections(selected: Connection, projects: [String], currentOnly: Bool) -> [Connection] {
        if currentOnly || projects.isEmpty { return [selected] }
        return projects.map { Connection(host: selected.host, instance: $0) }
    }

    func items(for connections: [Connection], now: Date = Date()) -> [InboxItem] {
        connections.flatMap { connection in
            let effects = ReadTransport.shared.effects(for: connection)
            return archives[connection]?.items(for: connection, now: now, effects: effects) ?? []
        }.sorted {
            if $0.rank != $1.rank { return $0.rank.rawValue < $1.rank.rawValue }
            if $0.notice.ts != $1.notice.ts { return $0.notice.ts > $1.notice.ts }
            if $0.notice.seq != $1.notice.seq { return $0.notice.seq > $1.notice.seq }
            return $0.connection.instance < $1.connection.instance
        }
    }

    func review(for item: InboxItem,
                read: @escaping (Connection, String) async throws -> HandinDetail = { try await $0.handin($1) },
                write: @escaping (Connection, HandinDetail, HandinAction, String) async throws -> HandinResult? = {
                    try await $0.reviewHandin($1.id, action: $2, value: $3, history: $1.history_id, summary: $1.summary)
                }) -> HandinReview? {
        guard item.notice.kind == "handin_received", item.notice.can_review == true,
              let id = item.notice.reference else { return nil }
        if let review = reviews[item.id], review.id == id { return review }
        let connection = item.connection
        let review = HandinReview(connection: connection, id: id, cache: store.briefs, read: {
            try await read(connection, id)
        }, write: {
            try await write(connection, $0, $1, $2)
        })
        reviews[item.id] = review
        return review
    }

    func canReview(_ connection: Connection, id: String) -> Bool {
        verified([connection]) && items(for: [connection]).contains {
            $0.notice.reference == id && $0.notice.can_review == true
        }
    }

    func refreshAfterReview(_ connection: Connection) async {
        // A poll already in flight may have read the state before the decision.
        await fetching[connection]?.value
        await refresh(connection).value
    }

    func fetchedAt(_ connection: Connection) -> Date? { archives[connection]?.fetchedAt }

    func hasSavedRead(_ connection: Connection) -> Bool {
        guard let archive = archives[connection] else { return false }
        return archive.seeding != true || archive.through > 0
    }

    func refreshing(_ connection: Connection) -> Bool { fetching[connection] != nil }

    func verified(_ connections: [Connection]) -> Bool {
        !connections.isEmpty && connections.allSatisfy { complete.contains($0) && errors[$0] == nil }
    }

    func restore(_ connections: [Connection]) async {
        for connection in connections where archives[connection] == nil {
            let cached = try? await store.load(connection)
            if archives[connection] == nil { archives[connection] = cached }
        }
    }

    func keep(_ connections: Set<Connection>) {
        complete.formIntersection(connections)
        pending.formIntersection(connections)
        for (connection, task) in retries where !connections.contains(connection) {
            task.cancel()
            retries[connection] = nil
        }
        for (connection, task) in fetching where !connections.contains(connection) {
            task.cancel()
            fetching[connection] = nil
        }
        sessions = sessions.filter { connections.contains($0.key) }
    }

    func stop() { keep([]) }

    func reset(_ connection: Connection) async throws {
        fetching.removeValue(forKey: connection)?.cancel()
        retries.removeValue(forKey: connection)?.cancel()
        pending.remove(connection)
        complete.remove(connection)
        sessions[connection] = nil
        for review in reviews.values where review.connection == connection { review.invalidate() }
        reviews = reviews.filter { $0.key.connection != connection }
        if archives[connection] == nil { archives[connection] = try? await store.load(connection) }
        clearBriefs(for: connection, keeping: [])
        try await store.reset(connection)
        archives[connection] = NoticeArchive()
    }

    private func clearBriefs(for connection: Connection, keeping ids: Set<String>) {
        for row in archives[connection]?.current ?? [] where row.can_review == true {
            if let id = row.reference, !ids.contains(id) {
                store.briefs.remove(.handin, for: HandinReview.key(connection, id))
            }
        }
    }

    // A change that arrives during a page read may have committed after that
    // read's transaction began. Coalesce a burst into one *subsequent* fetch.
    func changed(_ connection: Connection, catchingUp: Bool = false) {
        // Summarize missed arrivals on return without interrupting a page.
        if catchingUp { sessions[connection] = nil }
        if fetching[connection] != nil { pending.insert(connection) }
        else { refresh(connection) }
    }

    private func finished(_ connection: Connection) {
        fetching[connection] = nil
        if pending.remove(connection) != nil {
            refresh(connection)
        } else if errors[connection] != nil, ReadTransport.shared.active {
            retries[connection] = Task {
                do { try await Task.sleep(for: .seconds(15)) } catch { return }
                guard ReadTransport.shared.active else { return }
                retries[connection] = nil
                refresh(connection)
            }
        }
    }

    func ready(_ banner: Banner) -> Banner? {
        let connection = banner.target.connection
        guard banner.kind.enabled(in: defaults), let archive = archives[connection] else { return nil }
        let effects = ReadTransport.shared.effects(for: connection)
        func cleared(_ candidate: Banner) -> Bool {
            guard let packet = candidate.target.packet,
                  [.proposal, .runFailure, .workProblem].contains(candidate.kind) else { return false }
            return effects.contains {
                $0.applies(through: archive.currentThrough ?? 0)
                    && $0.clearsRequest(packet, seq: candidate.target.sequence ?? 0)
            }
        }
        if banner.kind == .onReturn {
            return sessions[connection]?.summary(for: connection, covered: archive.covered ?? [],
                                                  defaults: defaults, original: banner, excluding: cleared)
        }
        if cleared(banner) { return nil }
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

    // Older minis can identify a failure on --waiting without sending its row.
    // Read just the missing sequences, never feeding history back into banners.
    private func recover(_ page: NoticePage, archive: NoticeArchive, for connection: Connection) async throws -> [InboxNotice]? {
        guard !page.has_more, page.needs_you == nil else { return nil }
        var missing = page.waiting_seqs.union(page.actionable_seqs ?? [])
        missing.subtract(archive.notices.map(\.seq))
        missing.subtract((archive.actionable ?? []).map(\.seq))
        missing.subtract(page.notices.map(\.seq))
        guard !missing.isEmpty else { return nil }
        var rows = (archive.recovered ?? []).filter { missing.remove($0.seq) != nil }
        while let first = missing.min() {
            guard first > 0, first <= page.through_seq else {
                throw ConnectionError.message("Invalid waiting sequence for \(connection.instance).")
            }
            let history = try await read(connection, first - 1, false)
            try Task.checkCancellation()
            rows += history.notices.filter { missing.remove($0.seq) != nil }
            guard !missing.contains(first) else {
                throw ConnectionError.message("The mini omitted waiting work from the Inbox.")
            }
        }
        return rows
    }

    @discardableResult
    func refresh(_ connection: Connection) -> Task<Void, Never> {
        if let active = fetching[connection] { return active }
        retries.removeValue(forKey: connection)?.cancel()
        let task = Task {
            defer { if !Task.isCancelled { finished(connection) } }
            do {
                let cached = try await store.load(connection)
                try Task.checkCancellation()
                archives[connection] = cached
                var archive = cached
                var arrivals: [InboxNotice] = []
                while !Task.isCancelled {
                    let page = try await read(connection, archive.through, archive.seeding == true)
                    try Task.checkCancellation()
                    // The history cap can prune the start of a long live poll.
                    var seen = Set<Int>()
                    arrivals += page.notices.filter { $0.seq > archive.through && seen.insert($0.seq).inserted }
                    let recovered = try await recover(page, archive: archive, for: connection)
                    archive = try await store.append(page, for: connection, readStart: cached.through, recovered: recovered)
                    try Task.checkCancellation()
                    if !page.has_more {
                        clearBriefs(for: connection, keeping: Set(archive.current.compactMap(\.reference)))
                    }
                    archives[connection] = archive
                    if page.has_more {
                        complete.remove(connection)
                        continue
                    }
                    errors[connection] = nil
                    complete.insert(connection)
                    ReadTransport.shared.savedInbox(connection, through: archive.through)
                    for (key, review) in reviews where key.connection == connection && !review.sending {
                        let pending = canReview(connection, id: review.id)
                        if ReadTransport.shared.unfinished(connection.instance, .handin(review.id)) != nil { continue }
                        if !pending { reviews[key] = nil }
                        if review.uncertain || (!pending && review.presented) {
                            Task { await review.load() }
                        }
                    }
                    // Use the final page’s waiting set, even for requests on an earlier page.
                    let banners = sessions[connection, default: BannerSession()]
                        .committed(archive, after: cached.through, attention: page.attention,
                                   for: connection, defaults: defaults, arrivals: arrivals)
                    if !banners.isEmpty { deliver(banners) }
                    break
                }
            } catch {
                if !Task.isCancelled {
                    sessions[connection] = nil
                    errors[connection] = ReadFailure(error)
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
                errors[connection] = ReadFailure(error)
            }
        }
    }
}

// Persist only a brief the user opened. Editable drafts stay in memory.
@MainActor
final class HandinReview: ObservableObject, Identifiable {
    let connection: Connection
    let id: String
    @Published private(set) var detail: HandinDetail?
    var presented = false
    private var readAgain = false
    @Published private(set) var loading = false
    @Published private(set) var sending = false
    @Published private(set) var uncertain = false
    @Published private(set) var stillPending = false
    @Published private(set) var changeError: String?
    @Published private(set) var readFailure: ReadFailure?
    @Published private(set) var outcome: HandinResult?
    @Published var wording = ""
    @Published var reason = ""
    private let read: () async throws -> HandinDetail
    private let write: (HandinDetail, HandinAction, String) async throws -> HandinResult?
    private let cache: ReadStore
    private var invalidated = false

    static func key(_ connection: Connection, _ id: String) -> Connection {
        Connection(host: connection.host, instance: connection.instance + "/" + id)
    }

    init(connection: Connection, id: String, cache: ReadStore,
         read: @escaping () async throws -> HandinDetail,
         write: @escaping (HandinDetail, HandinAction, String) async throws -> HandinResult?) {
        self.connection = connection
        self.id = id
        self.cache = cache
        self.read = read
        self.write = write
        let saved: SavedRead<HandinDetail>? = cache.load(.handin, for: Self.key(connection, id),
                                                         valid: { $0.id == id && $0.state == .pending })
        detail = saved?.value
        wording = saved?.value.summary ?? ""
    }

    var expected: HandinState? {
        guard outcome == nil, !invalidated else { return nil }
        return ReadTransport.shared.effects(for: connection).first {
            $0.target == .handin(id) && $0.history == detail?.history_id
        }?.review
    }

    var canSubmit: Bool {
        detail?.state == .pending && outcome == nil && !sending && !uncertain && !invalidated
            && ReadTransport.shared.unfinished(connection.instance, .handin(id)) == nil
    }

    func invalidate() {
        invalidated = true
        changeError = "This project’s history was replaced. Reopen the current hand-in to review it."
    }

    func received(_ reply: ChangeReply) {
        switch reply {
        case .success(_, let result?, _):
            outcome = result
            cache.remove(.handin, for: Self.key(connection, id))
        case .unknown(let message):
            changeError = message
            Task { await load() }
        case .refused(let message, let current):
            if let current, current.state != .pending {
                outcome = current
                cache.remove(.handin, for: Self.key(connection, id))
            } else {
                changeError = message
                Task { await load() }
            }
        default: break
        }
    }

    func load() async {
        guard !sending, outcome == nil else { return }
        // A poll may see a decision while a read of the pending brief is in flight.
        if loading {
            readAgain = true
            return
        }
        loading = true
        defer { loading = false }
        do {
            let brief = try await read()
            guard !invalidated, outcome == nil, !Task.isCancelled else { return }
            if let previous = detail?.history_id, let next = brief.history_id, previous != next {
                invalidate()
                return
            }
            if detail == nil { wording = brief.summary }
            detail = brief
            if brief.state != .pending {
                outcome = HandinResult(state: brief.state, applied: false)
                cache.remove(.handin, for: Self.key(connection, id))
            } else {
                cache.save(SavedRead(brief), as: .handin, for: Self.key(connection, id))
            }
            if uncertain { stillPending = brief.state == .pending }
            uncertain = false
            readFailure = nil
        } catch {
            if !Task.isCancelled { readFailure = ReadFailure(error) }
        }
        if readAgain {
            readAgain = false
            Task { await load() }
        }
    }

    func submit(_ action: HandinAction, in inbox: InboxModel) async {
        guard canSubmit, let detail,
              ReadTransport.shared.blocked(connection.instance, .handin(id)) == nil else { return }
        sending = true
        stillPending = false
        changeError = nil
        let service = ReadTransport.shared.enabled
        do {
            let value = action == .accept ? (wording == detail.summary ? "" : wording) : reason
            if let result = try await write(detail, action, value) { outcome = result }
        } catch {
            if service { changeError = error.localizedDescription }
            else { uncertain = true }
        }
        sending = false
        if !service { await inbox.refreshAfterReview(connection) }
    }
}
