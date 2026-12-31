import Combine
import CryptoKit
import Foundation
import os

// Only closed vocabularies and times cross the persistence / clipboard boundary.
// In particular, don't persist a URL, project, request ID or error description.
enum ConnectionReason: String, Codable {
    case refused, missed, expired, unknown
    case ok, open, recovered, silent, timeout, offline, dns, unreachable, lost, network
    case serverError, gateway, rateLimited, badResponse, redirect, revoked, differentMini, keychain
    case reload, upgrade, restarting, hostUnavailable, streamChanged, leaseLost
    case occupied, takenOver, stopped, accessRemoved, protocolError, sleep, cancelled

    init(_ error: Error) {
        switch error {
        case is CancellationError: self = .cancelled
        case let failure as URLError where failure.code == .cancelled: self = .cancelled
        case let failure as TransportFailure: self = failure.serviceReason ?? .network
        case ChatFailure.missed: self = .missed
        case ChatFailure.unknown: self = .unknown
        case ChatFailure.expired, ChatFailure.deadline: self = .expired
        case ClientError.invalidCode: self = .refused
        case ClientError.revoked: self = .revoked
        case ClientError.differentMini: self = .differentMini
        case ClientError.keychain: self = .keychain
        case ClientError.redirect: self = .redirect
        case ClientError.incompatible, ClientError.update: self = .protocolError
        case ChatFailure.host, ClientError.unavailable: self = .hostUnavailable
        case ChatFailure.forbidden: self = .accessRemoved
        case ChatFailure.occupied: self = .occupied
        case ChatFailure.changed, ChatFailure.cursor: self = .streamChanged
        case ChatFailure.lease: self = .leaseLost
        case is ChatFailure, is DecodingError: self = .badResponse
        default: self = ServiceFailure(error).reason
        }
    }
}

// Only optional, bounded integers from our own vocabulary. A stripped,
// duplicate or inconsistent header is absence of evidence.
struct MiniTiming: Codable {
    let total, sm, git, processing: Int64
    let age: Int64?

    init?(_ header: String?) {
        guard let header, header.utf8.count <= 256 else { return nil }
        var values: [String: Int64] = [:]
        for field in header.components(separatedBy: ",") {
            let pair = field.trimmingCharacters(in: .whitespaces).components(separatedBy: ";dur=")
            guard pair.count == 2, ["mini", "sm", "git", "processing", "age"].contains(pair[0]),
                  values[pair[0]] == nil, let value = Int64(pair[1]), (0...100_000_000_000_000).contains(value)
            else { return nil }
            values[pair[0]] = value
        }
        guard let total = values["mini"], let sm = values["sm"], let git = values["git"],
              let processing = values["processing"], total == sm + git + processing else { return nil }
        self.total = total
        self.sm = sm
        self.git = git
        self.processing = processing
        age = values["age"]
    }
}

struct LinkTiming: Codable {
    let reused, proxy: Bool
    let connect, firstByte, transfer: Int64?

    static func collect(_ transaction: URLSessionTaskTransactionMetrics, stream: Bool) -> Self {
        func ms(_ start: Date?, _ end: Date?) -> Int64? {
            guard let start, let end else { return nil }
            let interval = end.timeIntervalSince(start)
            guard (0...86400).contains(interval) else { return nil }
            return Int64(interval * 1000)
        }
        return Self(reused: transaction.isReusedConnection, proxy: transaction.isProxyConnection,
                    connect: ms(transaction.connectStartDate, transaction.connectEndDate),
                    firstByte: ms(transaction.requestEndDate, transaction.responseStartDate),
                    transfer: stream ? nil : ms(transaction.responseStartDate, transaction.responseEndDate))
    }

    var text: String {
        func ms(_ value: Int64?) -> String { value.map { "\($0) ms" } ?? "unknown" }
        return "\(reused ? "reused" : "new"), proxy \(proxy ? "yes" : "no"), connect \(ms(connect)), "
            + "first byte \(ms(firstByte)), transfer \(ms(transfer))"
    }
}

struct RequestTiming: Codable {
    var link: LinkTiming?
    let mini: MiniTiming?

    func text(total: Int64) -> String {
        let path = link?.text ?? "connection unknown"
        guard let mini else { return path + " | mini unknown" }
        let network = mini.total <= total ? "~\(total - mini.total) ms" : "unknown"
        return path + " | mini \(mini.total) ms (sm wait \(mini.sm), GitHub/Git \(mini.git), "
            + "processing \(mini.processing) ms) | network \(network)"
    }

    func hint(total: Int64) -> String? {
        guard total >= 2000, let mini, mini.total <= total else { return nil }
        let dominant = total - total / 4
        if let link, (link.connect ?? 0) + (link.transfer ?? 0) > total - mini.total + 2 { return nil }
        if mini.total >= dominant { return "Slow on the mini" }
        guard mini.total <= total / 4, let link else { return nil }
        // Don't blame the link for time waiting for a URLSession slot,
        // local decoding, or scheduling on the main thread.
        let observed = (link.connect ?? 0) + max(0, (link.firstByte ?? 0) - mini.total) + (link.transfer ?? 0)
        return observed >= dominant && observed <= total + 2 ? "Slow connection" : nil
    }
}

// A single selected read can cross a refresh task and a history check. Keep
// its age out of saved snapshots, background reads and slow-request evidence.
final class WorkObservation: Sendable {
    @TaskLocal static var current: WorkObservation?
    let manual: Bool
    private let sample = OSAllocatedUnfairLock<(Int64, ContinuousClock.Instant)?>(initialState: nil)

    init(manual: Bool) { self.manual = manual }

    func received(age: Int64, transfer: Int64, at time: ContinuousClock.Instant) {
        sample.withLock { $0 = (age + transfer, time) }
    }

    func age(at now: ContinuousClock.Instant = .now) -> Int64? {
        guard let (base, received) = sample.withLock({ $0 }) else { return nil }
        return base + Int64(received.duration(to: now) / .milliseconds(1))
    }
}

@MainActor
final class ConnectionLog: ObservableObject {
    enum Stream: String, Codable { case updates, chief, read, action, receipt, chat, stream, work }
    enum Event: String, Codable {
        case connected, dropped, failed, closed, projects, snapshot, chat, other
        case health, pair, notices, handins, settings, catalog, merges, wiki, landing, heartbeat
        case packet, go, land, rebase, dismiss, accept, dismissHandin, undefer, `defer`, save
        case noGo = "no-go", cancelLanding = "cancel-landing", urgent, notUrgent = "not-urgent"
        case attach, updates, message, history, renew, permission, interrupt, stop, change
    }
    enum Progress: String, Codable { case noBytes, bytesOnly, events }
    private struct Entry: Codable {
        let time: Date
        let stream: Stream
        let event: Event
        let reason: ConnectionReason
        let seconds: Int64?
        let milliseconds: Int64?
        let progress: Progress?
        var timing: RequestTiming?
        // Only correlate late stream metrics in memory.
        var ticket: RequestTicket?
        enum CodingKeys: CodingKey { case time, stream, event, reason, seconds, milliseconds, progress, timing }
    }

    static let limit = 600
    @Published private(set) var slowHint: String?
    private var expiry: Task<Void, Never>?
    private var resetAt = ContinuousClock.now

    func clearHint() {
        resetAt = .now
        expiry?.cancel()
        slowHint = nil
    }

    func request(_ stream: Stream, _ kind: Event, _ reason: ConnectionReason,
                 start: ContinuousClock.Instant, end: ContinuousClock.Instant,
                 ticket: RequestTicket, mini: MiniTiming?, waiting: Bool, version: String? = nil) {
        let elapsed = start.duration(to: end)
        let total = Int64(elapsed / .milliseconds(1))
        let timing = RequestTiming(link: ticket.link, mini: mini)
        if stream == .read { fastRead = reason == .ok && elapsed < .seconds(2) ? end : nil }
        let paired = start >= selectedAt && kind != .health && kind != .pair
        let service = version.flatMap { value in
            value.range(of: #"\A[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}\z"#, options: .regularExpression) == nil ? nil : value
        }
        if paired, let service { lastService = service }
        record(stream, kind, reason, milliseconds: total, timing: timing, ticket: stream == .stream ? ticket : nil,
               upload: paired, version: service ?? "unknown")
        guard waiting, start >= resetAt, reason == .ok, let hint = timing.hint(total: total) else { return }
        slowHint = hint
        expiry?.cancel()
        expiry = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(6)) } catch { return }
            self?.slowHint = nil
        }
    }

    func collected(_ ticket: RequestTicket) {
        guard let index = entries.lastIndex(where: { $0.ticket === ticket }) else { return }
        entries[index].timing?.link = ticket.link
        persist()
    }

    func displayed(_ observation: WorkObservation, previous: Snapshot?, next: Snapshot) {
        guard let previous, previous.history_id == next.history_id,
              let event = next.events.first(where: { $0.actor != "human:app" }),
              event.seq > previous.through_seq, let age = observation.age() else { return }
        record(.work, .change, .ok, milliseconds: age)
    }

    // All spool I/O runs on the history writer. Only a bounded chunk is
    // rewritten as requests finish, even after days without connectivity.
    private struct Sample: Codable {
        let id: UUID
        let app, service: String
        var dropped: Int
        let entry: Entry
    }

    private struct Spool {
        let directory: URL
        let capacity: Int

        func files() throws -> [URL] {
            guard FileManager.default.fileExists(atPath: directory.path) else { return [] }
            return try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
                .filter { $0.pathExtension == "json" && Int($0.deletingPathExtension().lastPathComponent) != nil }
                .sorted { $0.lastPathComponent < $1.lastPathComponent }
        }

        func read(_ file: URL) throws -> [Sample] {
            try JSONDecoder().decode([Sample].self, from: Data(contentsOf: file))
        }

        func append(_ sample: Sample) throws {
            let chunks = try files()
            var rows = try chunks.last.map(read) ?? []
            if let tail = chunks.last, rows.count < 64 {
                rows.append(sample)
                try writePrivate(JSONEncoder().encode(rows), to: tail)
                return
            }
            let last = chunks.last.flatMap { Int($0.deletingPathExtension().lastPathComponent) } ?? 0
            let file = directory.appending(path: String(format: "%016lld.json", last + 1))
            var next = sample
            if chunks.count >= capacity, let oldest = chunks.first {
                next.dropped = try read(oldest).reduce(0) { min(Int(Int32.max), $0 + $1.dropped + 1) }
                try FileManager.default.removeItem(at: oldest)
            }
            try writePrivate(JSONEncoder().encode([next]), to: file)
        }

        func batch() throws -> (URL, UUID, Data)? {
            guard let first = try files().first else { return nil }
            let rows = try read(first)
            guard let last = rows.last else { return nil }
            let encoder = JSONEncoder()
            encoder.dateEncodingStrategy = .custom { date, encoder in
                var value = encoder.singleValueContainer()
                try value.encode(Int64(date.timeIntervalSince1970 * 1000))
            }
            return (first, last.id, try encoder.encode(["rows": rows]))
        }

        func acknowledge(_ file: URL, through id: UUID) throws {
            // The tail may have grown or the chunk may have been evicted.
            let rows = try read(file)
            guard let index = rows.firstIndex(where: { $0.id == id }) else { return }
            let remaining = rows.dropFirst(index + 1)
            if remaining.isEmpty {
                try FileManager.default.removeItem(at: file)
            } else {
                try writePrivate(JSONEncoder().encode(Array(remaining)), to: file)
            }
        }
    }

    private var spool: Spool?
    private var uploading: Task<Void, Never>?
    private var selectedAt = ContinuousClock.now
    private var lastService = "unknown"
    private let appVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "unknown"

    func disconnect() {
        uploading?.cancel()
        uploading = nil
        spool = nil
        lastService = "unknown"
    }

    func connect(_ client: ClientService, mini: String, device: String, interval: Duration = .seconds(180), capacity: Int = 64) {
        disconnect()
        selectedAt = .now
        let key = SHA256.hash(data: Data("\(mini):\(device)".utf8)).map { String(format: "%02x", $0) }.joined()
        let pending = Spool(directory: url.deletingLastPathComponent().appending(path: key), capacity: capacity)
        spool = pending
        uploading = Task.detached(priority: .background) { [weak client, queue] in
            // Only this task invalidates its session, after any in-flight call returns.
            let session = ClientService.uploadSession()
            defer { session.invalidateAndCancel() }
            while !Task.isCancelled {
                do { try await Task.sleep(for: interval) } catch { return }
                guard let client else { return }
                await Self.drain(pending, on: queue, to: client, using: session)
            }
        }
    }

    deinit { uploading?.cancel() }

    nonisolated private static func drain(_ spool: Spool, on queue: DispatchQueue, to client: ClientService, using session: URLSession) async {
        while !Task.isCancelled {
            let batch = await withCheckedContinuation { continuation in
                queue.async { continuation.resume(returning: try? spool.batch()) }
            }
            guard let (file, id, data) = batch, await client.uploadConnections(data, using: session) else { return }
            let removed = await withCheckedContinuation { continuation in
                queue.async { continuation.resume(returning: (try? spool.acknowledge(file, through: id)) != nil) }
            }
            if !removed { return }
        }
    }

    private let url: URL
    private let queue = DispatchQueue(label: "sm.connections")
    private var entries: [Entry]

    init(directory: URL) {
        url = directory.appending(path: "history.json")
        let data = try? Data(contentsOf: url)
        let saved = data.flatMap { try? JSONDecoder().decode([Entry].self, from: $0) }
        entries = Array((saved ?? []).suffix(Self.limit))
    }

    // Keep Via evidence separate from URLSession's proxy flag. Share
    // one dismissible hint across the streams using this pairing.
    @Published var showBufferingHint = false
    private var buffered = Set<Stream>()
    private var fastRead: ContinuousClock.Instant?

    func resetEvidence() {
        clearHint()
        fastRead = nil
        buffered.removeAll()
        showBufferingHint = false
    }

    fileprivate var readsWorking: Bool {
        guard let fastRead else { return false }
        return fastRead.duration(to: .now) < .seconds(30)
    }

    fileprivate func buffering(_ stream: Stream) {
        if buffered.isEmpty { showBufferingHint = true }
        buffered.insert(stream)
    }

    fileprivate func recovered(_ stream: Stream) {
        if buffered.remove(stream) != nil && buffered.isEmpty { showBufferingHint = false }
    }

    fileprivate func record(_ stream: Stream, _ event: Event, _ reason: ConnectionReason,
                            since: ContinuousClock.Instant? = nil, milliseconds: Int64? = nil,
                            progress: Progress? = nil, timing: RequestTiming? = nil, ticket: RequestTicket? = nil,
                            upload: Bool = true, version: String? = nil) {
        entries.append(Entry(time: Date(), stream: stream, event: event, reason: reason,
                             seconds: since?.duration(to: .now).components.seconds,
                             milliseconds: milliseconds, progress: progress, timing: timing, ticket: ticket))
        if upload, let spool, let entry = entries.last {
            let sample = Sample(id: UUID(), app: appVersion, service: version ?? lastService, dropped: 0, entry: entry)
            queue.async { try? spool.append(sample) }
        }
        if entries.count > Self.limit { entries.removeFirst() }
        persist()
    }

    private func persist() {
        queue.async { [entries, url] in
            // Keep the in-memory copy available even on a full disk.
            try? writePrivate(JSONEncoder().encode(entries), to: url)
        }
    }

    func flush() { queue.sync {} }

    var isEmpty: Bool { entries.isEmpty }

    var text: String {
        entries.map { row in
            var line = "\(row.time.ISO8601Format()) \(row.stream.rawValue) \(row.event.rawValue) \(row.reason.rawValue)"
            if let seconds = row.seconds {
                line += row.event == .connected ? " after \(seconds)s down" : " after \(seconds)s up"
            }
            if let ms = row.milliseconds {
                line += row.stream == .work ? " age ~\(ms) ms" : " in \(ms) ms"
                if let timing = row.timing { line += " | " + timing.text(total: ms) }
            }
            switch row.progress {
            case .noBytes: line += " (no body bytes)"
            case .bytesOnly: line += " (bytes, no events)"
            case .events: line += " (received events)"
            case nil: break
            }
            return line
        }.joined(separator: "\n")
    }
}

// Measure each attachment separately, including downtime across failed attempts.
@MainActor
final class StreamTrace {
    private let log: ConnectionLog
    private let stream: ConnectionLog.Stream
    private var opened: ContinuousClock.Instant?
    private var dropped: ContinuousClock.Instant?

    private var progress: ConnectionLog.Progress?
    private var firstEvent: ContinuousClock.Instant?
    private var intermediary = false
    private var emptyResponses = 0
    private var stalls = 0
    private(set) var madeProgress = false

    init(_ stream: ConnectionLog.Stream, log: ConnectionLog) {
        self.stream = stream
        self.log = log
    }

    // Don't let a successful handshake, initial feed or burst of clicks
    // reset the penalty for repeatedly opening and then stalling.
    var retryFloor: Int {
        switch stalls {
        case 0, 1: return 0
        case 2: return 5
        case 3: return 15
        default: return 45
        }
    }

    func requesting() {
        progress = .noBytes
        firstEvent = nil
        intermediary = false
        madeProgress = false
    }

    func connected(intermediary: Bool) {
        self.intermediary = intermediary
        log.record(stream, .connected, dropped == nil ? .open : .recovered, since: dropped)
        opened = .now
        dropped = nil
    }

    // A cut replay that moved forward can retry promptly. Even a busy
    // replay at open doesn't prove that subsequent live frames get through.
    func advancedReplay() { madeProgress = true }

    func received(event: Bool, at now: ContinuousClock.Instant = .now) {
        guard !Task.isCancelled else { return }
        if event && progress != .events {
            firstEvent = now
            progress = .events
        } else if progress == .noBytes {
            progress = .bytesOnly
        }
        guard let firstEvent, firstEvent.duration(to: now) >= .seconds(6) else { return }
        self.firstEvent = nil
        madeProgress = true
        stalls = 0
        emptyResponses = 0
        log.recovered(stream)
    }

    func failed(_ reason: ConnectionReason) {
        if progress != nil && (reason == .silent || reason == .timeout || (reason == .lost && !madeProgress)) {
            stalls = min(stalls + 1, 4)
        }
        if reason == .silent && intermediary && progress != .events && log.readsWorking {
            emptyResponses += 1
            if emptyResponses >= 2 { log.buffering(stream) }
        } else {
            emptyResponses = 0
        }
        let interrupted = reason == .silent || reason == .timeout || reason == .lost
        log.record(stream, opened == nil ? .failed : .dropped, reason, since: opened,
                   progress: interrupted ? progress : nil)
        madeProgress = false
        opened = nil
        progress = nil
        if dropped == nil { dropped = .now }
    }

    func close(_ reason: ConnectionReason) {
        progress = nil
        guard let since = opened else { return }
        log.record(stream, .closed, reason, since: since)
        opened = nil
        dropped = nil
    }
}
