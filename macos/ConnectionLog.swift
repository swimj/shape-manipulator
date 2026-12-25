import Combine
import Foundation

// Only closed vocabularies and times cross the persistence / clipboard boundary.
// In particular, don't persist a URL, project, request ID or error description.
enum ConnectionReason: String, Codable {
    case ok, open, recovered, silent, timeout, offline, dns, unreachable, lost, network
    case serverError, gateway, rateLimited, badResponse, redirect, revoked, differentMini, keychain
    case reload, upgrade, restarting, hostUnavailable, streamChanged, leaseLost
    case occupied, takenOver, stopped, accessRemoved, protocolError, sleep, cancelled

    init(_ error: Error) {
        switch error {
        case let failure as TransportFailure: self = failure.serviceReason ?? .network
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

@MainActor
final class ConnectionLog: ObservableObject {
    enum Stream: String, Codable { case updates, chief, read }
    enum Event: String, Codable { case connected, dropped, failed, closed, projects, snapshot, chat, other }
    enum Progress: String, Codable { case noBytes, bytesOnly, events }
    private struct Entry: Codable {
        let time: Date
        let stream: Stream
        let event: Event
        let reason: ConnectionReason
        let seconds: Int64?
        let milliseconds: Int64?
        let progress: Progress?
    }

    static let limit = 200
    private let url: URL
    private let queue = DispatchQueue(label: "sm.connections")
    private var entries: [Entry]

    init(directory: URL) {
        url = directory.appending(path: "history.json")
        let data = try? Data(contentsOf: url)
        let saved = data.flatMap { try? JSONDecoder().decode([Entry].self, from: $0) }
        entries = Array((saved ?? []).suffix(Self.limit))
    }

    // Keep evidence of an intermediary out of the file and clipboard. Share
    // one dismissible hint across the streams using this pairing.
    @Published var showBufferingHint = false
    private var buffered = Set<Stream>()
    private var fastRead: ContinuousClock.Instant?

    func resetEvidence() {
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

    func read(_ kind: Event, _ reason: ConnectionReason, elapsed: Duration) {
        fastRead = reason == .ok && elapsed < .seconds(2) ? .now : nil
        record(.read, kind, reason, milliseconds: Int64(elapsed / .milliseconds(1)))
    }

    fileprivate func record(_ stream: Stream, _ event: Event, _ reason: ConnectionReason,
                            since: ContinuousClock.Instant? = nil, milliseconds: Int64? = nil,
                            progress: Progress? = nil) {
        entries.append(Entry(time: Date(), stream: stream, event: event, reason: reason,
                             seconds: since?.duration(to: .now).components.seconds,
                             milliseconds: milliseconds, progress: progress))
        if entries.count > Self.limit { entries.removeFirst() }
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
            if let ms = row.milliseconds { line += " in \(ms) ms" }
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
