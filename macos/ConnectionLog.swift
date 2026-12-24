import Foundation

// Only closed vocabularies and times cross the persistence / clipboard boundary.
// In particular, don't persist a URL, project, request ID or error description.
enum ConnectionReason: String, Codable {
    case open, recovered, silent, timeout, offline, dns, unreachable, lost, network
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
final class ConnectionLog {
    enum Stream: String, Codable { case updates, chief }
    enum Event: String, Codable { case connected, dropped, failed, closed }
    private struct Entry: Codable {
        let time: Date
        let stream: Stream
        let event: Event
        let reason: ConnectionReason
        let seconds: Int64?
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

    fileprivate func record(_ stream: Stream, _ event: Event, _ reason: ConnectionReason, since: ContinuousClock.Instant?) {
        entries.append(Entry(time: Date(), stream: stream, event: event, reason: reason,
                             seconds: since?.duration(to: .now).components.seconds))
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

    init(_ stream: ConnectionLog.Stream, log: ConnectionLog) {
        self.stream = stream
        self.log = log
    }

    func connected() {
        log.record(stream, .connected, dropped == nil ? .open : .recovered, since: dropped)
        opened = .now
        dropped = nil
    }

    func failed(_ reason: ConnectionReason) {
        log.record(stream, opened == nil ? .failed : .dropped, reason, since: opened)
        opened = nil
        if dropped == nil { dropped = .now }
    }

    func close(_ reason: ConnectionReason) {
        guard let since = opened else { return }
        log.record(stream, .closed, reason, since: since)
        opened = nil
        dropped = nil
    }
}
