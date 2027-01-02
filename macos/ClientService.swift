import Combine
import Foundation
import Security
import os

enum ClientError: LocalizedError {
    case address, incompatible, invalidCode, revoked, keychain, store, signOut, differentMini, redirect, unavailable
    case update, unchecked

    // Only an actionable refusal can pause the whole pairing. A single
    // malformed or incomplete response during a restart isn't evidence of one.
    var stopsService: Bool {
        switch self {
        case .revoked, .differentMini, .redirect, .update: return true
        default: return false
        }
    }

    var errorDescription: String? {
        switch self {
        case .address: return "Enter the mini’s .ts.net hostname or HTTPS address without a path or query."
        case .incompatible: return "This address didn’t return a compatible sm client service. Check the address and update sm on the mini."
        case .invalidCode: return "The code is invalid, expired or already used. Run sm client pair again."
        case .revoked: return "The mini no longer accepts this Mac. Sign in again in Preferences."
        case .keychain: return "Allow Keychain access to use the saved sign-in."
        case .store: return "Couldn’t save the sign-in in Keychain. Check sm client devices, revoke the unused device and pair again."
        case .signOut: return "Couldn’t remove the sign-in. Allow Keychain access and try again."
        case .differentMini: return "The SSH host and service address don’t match the same mini. Check both addresses. Use a separate SSH host for a different mini."
        case .update: return "Update sm on the mini and restart the client service to use Chief chat and make changes."
        case .unchecked: return "Can’t verify the mini over SSH. Check the SSH connection and retry in Preferences before using Chief chat or making changes."
        case .redirect: return "The service redirected the request. Enter the mini’s exact HTTPS address."
        case .unavailable: return "The mini couldn’t load this project. Try again or check sm on the mini."
        }
    }
}

enum ChatFailure: String, Error {
    case forbidden = "chat_forbidden", changed = "stream_changed", occupied
    case cursor = "invalid_cursor", lease = "lease_lost", host = "host_unavailable"
    case missed = "request_not_received", unknown = "delivery_unknown", expired = "request_expired"
    case deadline = "delivery_expired"
    case conflict = "request_conflict", busy, gone = "permission_gone", starting = "not_ready"
    case files = "invalid_attachments", upload = "invalid_upload", uploading = "upload_busy"
    case invalid = "invalid_request", large = "request_too_large"
}

// A task owns its delegate. No URL, request body or task identifier is used
// to match concurrent attempts. Metrics may arrive after a stream opens.
final class RequestTicket: Sendable {
    private let metrics = OSAllocatedUnfairLock<LinkTiming?>(initialState: nil)
    var link: LinkTiming? { metrics.withLock { $0 } }

    func collect(_ value: LinkTiming) { metrics.withLock { $0 = value } }
}

private final class DirectRequests: NSObject, URLSessionTaskDelegate {
    let log: ConnectionLog?
    let stream: ConnectionLog.Stream
    let kind: ConnectionLog.Event
    let ticket = RequestTicket()
    let start = ContinuousClock.now

    init(_ log: ConnectionLog?, _ stream: ConnectionLog.Stream, _ kind: ConnectionLog.Event) {
        self.log = log
        self.stream = stream
        self.kind = kind
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didFinishCollecting metrics: URLSessionTaskMetrics) {
        guard let last = metrics.transactionMetrics.last else { return }
        ticket.collect(.collect(last, stream: stream == .stream))
        if stream == .stream { Task { @MainActor in log?.collected(ticket) } }
    }

    func finish(_ reason: ConnectionReason, _ response: URLResponse?, waiting: Bool = false,
                end: ContinuousClock.Instant = .now) {
        guard let log else { return }
        let header = (response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Server-Timing")
        let version = (response as? HTTPURLResponse)?.value(forHTTPHeaderField: "X-Sm-Version")
        let mini = MiniTiming(header)
        if kind == .snapshot, let age = mini?.age {
            WorkObservation.current?.received(age: age, transfer: ticket.link?.transfer ?? 0, at: end)
        }
        Task { @MainActor in
            log.request(stream, kind, reason, start: start, end: end, ticket: ticket, mini: mini, waiting: waiting, version: version)
        }
    }

    // Never accept a URL supplied by a response, including a same-origin redirect.
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

struct ServiceEndpoint: Sendable {
    let address: String

    init(_ input: String) throws {
        let value = input.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        #if SM_CLIENT_TESTS
        if value.range(of: #"\Ahttp://127\.0\.0\.1:[0-9]{1,5}\z"#, options: .regularExpression) != nil {
            address = value
            return
        }
        #endif
        let origin = value.hasPrefix("https://") ? value : "https://" + value
        guard origin.range(of: #"\Ahttps://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net(?::443)?/?\z"#,
                          options: .regularExpression) != nil,
              let host = URL(string: origin)?.host, host.count <= 253 else { throw ClientError.address }
        address = "https://" + host
    }

    func request(_ path: [String], query: [String: String] = [:]) throws -> URLRequest {
        var components = URLComponents(string: address)!
        let segments = try path.map { s -> String in
            guard !s.isEmpty, s != ".", s != "..", !s.contains("/"),
                  let encoded = s.addingPercentEncoding(withAllowedCharacters: .alphanumerics) else {
                throw ClientError.incompatible
            }
            return encoded
        }
        components.percentEncodedPath = "/v1/" + segments.joined(separator: "/")
        if !query.isEmpty { components.queryItems = query.map { URLQueryItem(name: $0.key, value: $0.value) } }
        guard let url = components.url else { throw ClientError.incompatible }
        return URLRequest(url: url)
    }
}

struct ServiceEvent {
    var name = ""
    var id = ""
    var data = Data()

    mutating func line(_ line: String) {
        let fields = line.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false)
        guard fields.count == 2 else { return }
        let value = fields[1].dropFirst(fields[1].first == " " ? 1 : 0)
        switch fields[0] {
        case "event": name = String(value)
        case "id": id = String(value)
        case "data":
            if !data.isEmpty { data.append(10) }
            data.append(contentsOf: value.utf8)
        default: break // Includes keepalive comments.
        }
    }
}

// Keep the unmodified wire copy with its token. Saved views and snapshots
// with local decision effects are never eligible as bases.
private struct SnapshotBase {
    let token: String
    let data: Data

    static func expand(_ data: Data, from previous: SnapshotBase?) throws -> SnapshotBase? {
        guard var result = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let info = result.removeValue(forKey: "_refresh") as? [String: Any] else { return nil }
        guard let token = info["token"] as? String,
              token.range(of: #"\A[a-f0-9]{64}\z"#, options: .regularExpression) != nil else {
            throw ClientError.incompatible
        }
        if info["base"] != nil {
            guard let previous, info["base"] as? String == previous.token,
                  let old = try JSONSerialization.jsonObject(with: previous.data) as? [String: Any],
                  let history = old["history_id"] as? String, result["history_id"] as? String == history,
                  let reuse = info["reuse"] as? [String],
                  let packets = result["packets"] as? [Any], let originals = old["packets"] as? [[String: Any]]
            else { throw ClientError.incompatible }
            for key in reuse {
                guard result[key] == nil, let value = old[key] else { throw ClientError.incompatible }
                result[key] = value
            }
            if reuse.contains("backlog") {
                guard var items = result["backlog"] as? [[String: Any]],
                      let ages = info["ages"] as? [Double], items.count == ages.count
                else { throw ClientError.incompatible }
                for i in items.indices { items[i]["age_hours"] = ages[i] }
                result["backlog"] = items
            }
            result["packets"] = try packets.map { packet -> Any in
                if let index = packet as? Int {
                    guard originals.indices.contains(index) else { throw ClientError.incompatible }
                    return originals[index]
                }
                return packet
            }
        }
        return SnapshotBase(token: token, data: try JSONSerialization.data(withJSONObject: result))
    }
}

final class ClientService: Sendable {
    private let bases = OSAllocatedUnfairLock(initialState: [String: SnapshotBase]())

    struct Pairing: Decodable {
        let device_id, token: String
        let mini_id: String?
    }

    private let endpoint: ServiceEndpoint
    private let session: URLSession
    // Keep update pings off the HTTP/2 connection carrying large reads.
    private let updateSession: URLSession
    private let token: String
    private let log: ConnectionLog?

    init(endpoint: ServiceEndpoint, token: String, log: ConnectionLog? = nil) {
        self.endpoint = endpoint
        self.token = token
        self.log = log
        session = URLSession(configuration: Self.configuration())
        updateSession = URLSession(configuration: Self.configuration())
    }

    private static func configuration() -> URLSessionConfiguration {
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.timeoutIntervalForRequest = 30 // Older minis ping every ten seconds.
        return config
    }

    func stop() {
        updateSession.invalidateAndCancel()
        session.invalidateAndCancel()
    }

    static func uploadSession() -> URLSession {
        let config = configuration()
        config.networkServiceType = .background
        config.timeoutIntervalForResource = 15
        return URLSession(configuration: config)
    }

    func uploadConnections(_ data: Data, using uploads: URLSession) async -> Bool {
        guard !Task.isCancelled else { return false }
        do {
            var request = try authorized(["connections"])
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = data
            let delegate = DirectRequests(nil, .action, .other)
            let (_, reply) = try await uploads.data(for: request, delegate: delegate)
            return (reply as? HTTPURLResponse)?.statusCode == 204
        } catch { return false }
    }

    private enum Operation { case health, pair, projects, read, updates, chat }

    private func check(_ response: URLResponse, for operation: Operation, body: Data = Data()) throws {
        struct ServiceError: Decodable { let error: String }
        guard let http = response as? HTTPURLResponse else { throw ClientError.incompatible }
        switch http.statusCode {
        case 200:
            guard http.mimeType == (operation == .updates ? "text/event-stream" : "application/json") else {
                throw ServiceFailure.badResponse.transport
            }
        case 300..<400: throw ClientError.redirect
        case 401 where operation == .health: throw ClientError.incompatible
        case 401: throw operation == .pair ? ClientError.invalidCode : ClientError.revoked
        case 408, 429, 500...599:
            if http.statusCode == 503, operation == .read, http.mimeType == "application/json",
               (try? JSONDecoder().decode(ServiceError.self, from: body))?.error == "project_unavailable" {
                throw ClientError.unavailable
            }
            throw ServiceFailure.gateway(http.statusCode).transport
        case 404 where (try? JSONDecoder().decode(ServiceError.self, from: body))?.error == "unsupported_version":
            throw ClientError.update
        case 404 where operation == .read: throw ClientError.unavailable
        default: throw ServiceFailure.badResponse.transport
        }
    }

    private func data<T>(_ request: URLRequest, for operation: Operation, kind: ConnectionLog.Event,
                        stream: ConnectionLog.Stream = .read, waiting: Bool = false,
                        decode: (Data) throws -> T) async throws -> T {
        let trace = DirectRequests(log, stream, kind)
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: request, delegate: trace)
        } catch {
            trace.finish(Task.isCancelled ? .cancelled : ConnectionReason(error), nil)
            try Task.checkCancellation()
            throw ServiceFailure(error).transport
        }
        let end = ContinuousClock.now
        do {
            try Task.checkCancellation()
            if operation == .chat {
                try checkChat(response, data)
            } else {
                try check(response, for: operation, body: data)
                if !token.isEmpty, data.range(of: Data(token.utf8)) != nil { throw ClientError.incompatible }
            }
            let value = try decode(data)
            trace.finish(.ok, response, waiting: waiting, end: end)
            return value
        } catch {
            trace.finish(ConnectionReason(error), response, end: end)
            throw error
        }
    }

    static func validToken(_ token: String) -> Bool {
        token.range(of: #"\Asm-device\.[A-Za-z0-9_-]{43}\z"#, options: .regularExpression) != nil
    }

    static func identity(_ endpoint: ServiceEndpoint, log: ConnectionLog? = nil) async throws -> String {
        struct Health: Decodable { let service: String; let version: Int; let mini_id: String? }
        let service = ClientService(endpoint: endpoint, token: "", log: log)
        defer { service.stop() }
        return try await service.data(endpoint.request(["health"]), for: .health, kind: .health) { health in
            guard let api = try? JSONDecoder().decode(Health.self, from: health),
                  api.service == "sm-client", api.version == 1 else { throw ClientError.incompatible }
            guard let id = api.mini_id, id.range(of: #"\A[0-9a-f]{32}\z"#, options: .regularExpression) != nil
            else { throw ClientError.update }
            return id
        }
    }

    static func pair(_ endpoint: ServiceEndpoint, code: String, log: ConnectionLog? = nil) async throws -> Pairing {
        let service = ClientService(endpoint: endpoint, token: "", log: log)
        defer { service.stop() }
        var request = try endpoint.request(["pair"])
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(["code": code])
        return try await service.data(request, for: .pair, kind: .pair, stream: .action, waiting: true) { body in
            guard let result = try? JSONDecoder().decode(Pairing.self, from: body),
                  validToken(result.token), result.device_id.range(of: #"\A[0-9a-f]{24}\z"#, options: .regularExpression) != nil,
                  !result.device_id.contains(result.token), result.mini_id?.contains(result.token) != true else {
                throw ClientError.incompatible
            }
            return result
        }
    }

    private func authorized(_ path: [String], query: [String: String] = [:]) throws -> URLRequest {
        var request = try endpoint.request(path, query: query)
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        return request
    }

    private struct InvalidBase: Error {}

    func get(_ path: [String], query: [String: String] = [:]) async throws -> Data {
        try await get(path, query: query) { $0 }
    }

    func get<T>(_ path: [String], query: [String: String], decode: (Data) throws -> T) async throws -> T {
        var request = try authorized(path, query: query)
        if path.last == "snapshot" || path.contains("handins") {
            request.setValue("1", forHTTPHeaderField: "X-Sm-History")
        }
        let kind: ConnectionLog.Event
        switch path.last {
        case "catalog", "research-catalog": kind = .catalog
        default:
            kind = path.dropFirst(2).first == "handins" ? .handins : ConnectionLog.Event(rawValue: path.last ?? "") ?? .other
        }
        if kind == .snapshot, path.count == 3, query["view"] ?? "live" == "live" {
            let project = path[1]
            let base = bases.withLock { $0[project] }
            request.setValue("1", forHTTPHeaderField: "X-Sm-Refresh")
            request.setValue(base?.token, forHTTPHeaderField: "X-Sm-Base")
            let waiting = WorkObservation.current?.manual == true
            do {
                return try await data(request, for: .read, kind: kind, waiting: waiting) { bytes in
                    do {
                        let next = try SnapshotBase.expand(bytes, from: base)
                        let value = try decode(next?.data ?? bytes)
                        bases.withLock { $0[project] = next }
                        return value
                    } catch {
                        guard base != nil else { throw error }
                        throw InvalidBase()
                    }
                }
            } catch is InvalidBase {
                request.setValue(nil, forHTTPHeaderField: "X-Sm-Refresh")
                request.setValue(nil, forHTTPHeaderField: "X-Sm-Base")
                bases.withLock { $0[project] = nil }
                return try await data(request, for: .read, kind: kind, waiting: waiting, decode: decode)
            }
        }
        return try await data(request, for: path == ["projects"] ? .projects : .read, kind: kind,
                              waiting: kind == .landing || (kind == .snapshot && WorkObservation.current?.manual == true),
                              decode: decode)
    }

    func validate(_ change: PendingChange) throws {
        _ = try endpoint.request(change.path)
        guard change.body.count <= 64 * 1024, change.body.range(of: Data(token.utf8)) == nil else {
            throw ConnectionError.message("Check the size and remove any credentials from this change. Nothing sent.")
        }
    }

    @MainActor
    func post(_ change: PendingChange, replay: Bool, now: () -> Date, manualLookup: Bool = false,
              waiting: Bool = false) async -> ChangeReply {
        do {
            var request = try authorized(change.path)
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            if replay { request.setValue("1", forHTTPHeaderField: "X-Sm-Replay") }
            request.httpBody = change.body
            // A restart can wait for active work. A timeout, however
            // late, still needs a receipt before we can say what happened.
            #if SM_CLIENT_TESTS
            request.timeoutInterval = 1
            #else
            if change.waitsForWork { request.timeoutInterval = 3600 }
            #endif
            let kind: ConnectionLog.Event
            switch change.target {
            case .settings:
                kind = .save
                request.setValue("1", forHTTPHeaderField: "X-Sm-Confirm-Save")
            case .handin:
                let action = try? JSONDecoder().decode(ChangeBody.self, from: change.body).action
                kind = action == "accept" ? .accept : .dismissHandin
            case .packet:
                let action = try? JSONDecoder().decode(ChangeBody.self, from: change.body).action
                kind = ConnectionLog.Event(rawValue: action ?? "") ?? .packet
            }
            // No suspension between this check and handing the request to URLSession.
            // A receipt lookup can never execute an action.
            if let delivery = change.delivery, now() >= delivery.deadline, !(replay && manualLookup) {
                return replay ? .lost : .expired
            }
            let trace = DirectRequests(log, replay ? .receipt : .action, kind)
            let data: Data
            let response: URLResponse
            do { (data, response) = try await session.data(for: request, delegate: trace) }
            catch {
                trace.finish(Task.isCancelled ? .cancelled : ConnectionReason(error), nil)
                return .lost
            }
            let end = ContinuousClock.now
            var reason = ConnectionReason.badResponse
            defer { trace.finish(reason, response, waiting: waiting || manualLookup, end: end) }
            guard let http = response as? HTTPURLResponse else { return .lost }
            switch http.statusCode {
            case 300..<400:
                reason = .redirect
                return .redirect
            case 401:
                reason = .revoked
                return .revoked
            case 403:
                reason = .accessRemoved
                return .forbidden
            case 408, 429, 500...599: reason = ServiceFailure.gateway(http.statusCode).reason
            default: break
            }
            guard http.mimeType == "application/json", data.range(of: Data(token.utf8)) == nil else { return .lost }
            let result = ChangeReply.decode(data, status: http.statusCode, target: change.target)
            switch result {
            case .success: reason = .ok
            case .missed: reason = .missed
            case .expired: reason = .expired
            case .refused: reason = .refused
            case .unknown: reason = .unknown
            case .update: reason = .upgrade
            default: break
            }
            // Only the receipt endpoint's answer can authorize another attempt.
            if !replay, case .missed = result { return .lost }
            return result
        } catch { return .lost }
    }

    func updates(after cursor: String, baseline: Bool, trace: StreamTrace, opened: @MainActor () async throws -> Void,
                 receive: @MainActor (ServiceEvent) async throws -> Void) async throws {
        var request = try authorized(["updates"])
        request.setValue("1", forHTTPHeaderField: "X-Sm-Access")
        if baseline { request.setValue("1", forHTTPHeaderField: "X-Sm-Baseline") }
        request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        request.setValue(cursor, forHTTPHeaderField: "Last-Event-ID")
        try await events(request, trace: trace, opened: opened, receive: receive)
    }

    func chatRequest(_ project: String, mini: String, action: String? = nil, body: Data? = nil,
                     upload: Bool = false, replay: Bool = false) throws -> URLRequest {
        let path = ["projects", project, "chat"] + (action.map { [$0] } ?? [])
        var request = try authorized(path)
        request.setValue(mini, forHTTPHeaderField: "X-Sm-Mini")
        if let body {
            request.httpMethod = "POST"
            request.httpBody = body
            request.setValue(upload ? "application/octet-stream" : "application/json", forHTTPHeaderField: "Content-Type")
            if upload { request.timeoutInterval = 90 } // 60s upload plus host admission
            if replay { request.setValue("1", forHTTPHeaderField: "X-Sm-Replay") }
            if action == "attach" { request.setValue("text/event-stream", forHTTPHeaderField: "Accept") }
        }
        return request
    }

    private func checkChat(_ response: URLResponse, _ data: Data) throws {
        struct Failure: Decodable { let error: String }
        guard let http = response as? HTTPURLResponse, data.range(of: Data(token.utf8)) == nil else {
            throw ClientError.incompatible
        }
        if http.statusCode == 503, (try? JSONDecoder().decode(Failure.self, from: data))?.error == ChatFailure.host.rawValue {
            throw ChatFailure.host
        }
        if (400...499).contains(http.statusCode), ![401, 408].contains(http.statusCode),
           let code = try? JSONDecoder().decode(Failure.self, from: data).error {
            if http.statusCode == 409 && code == "different_mini" { throw ClientError.differentMini }
            if let failure = ChatFailure(rawValue: code), http.statusCode != 429 || failure == .uploading {
                // Only the service's precise refusal can release a message
                // for another attempt. A gateway error still needs a lookup.
                switch failure {
                case .missed, .lease, .busy, .starting, .deadline:
                    if http.statusCode == 409 { throw failure }
                case .uploading:
                    if http.statusCode == 429 { throw failure }
                case .forbidden:
                    if http.statusCode == 403 { throw failure }
                default: throw failure
                }
            }
        }
        try check(response, for: .read, body: data)
    }

    @MainActor
    func chatData<T>(_ request: URLRequest, waiting: Bool = false, decode: (Data) throws -> T) async throws -> T {
        let read = request.httpMethod == "GET"
        let replay = request.value(forHTTPHeaderField: "X-Sm-Replay") != nil
        let kind = ConnectionLog.Event(rawValue: request.url?.lastPathComponent ?? "") ?? .other
        return try await data(request, for: .chat, kind: kind, stream: read ? .read : replay ? .receipt : .chat,
                              waiting: waiting, decode: decode)
    }

    @MainActor
    func events(_ request: URLRequest, trace: StreamTrace, waiting: Bool = false,
                opened: @MainActor () async throws -> Void = {},
                receive: @MainActor (ServiceEvent) async throws -> Void) async throws {
        try Task.checkCancellation()
        trace.requesting()
        let attaching = request.httpMethod == "POST"
        let streamSession = attaching ? session : updateSession
        let open = DirectRequests(log, .stream, attaching ? .attach : .updates)
        let start = open.start
        let bytes: URLSession.AsyncBytes
        let response: URLResponse
        do { (bytes, response) = try await streamSession.bytes(for: request, delegate: open) }
        catch {
            open.finish(Task.isCancelled ? .cancelled : ConnectionReason(error), nil)
            throw error
        }
        defer { bytes.task.cancel() }
        do {
            if attaching, (response as? HTTPURLResponse)?.statusCode != 200 {
                var body = Data()
                for try await byte in bytes {
                    guard body.count < 4096 else { break }
                    body.append(byte)
                }
                try checkChat(response, body)
            }
            try check(response, for: .updates)
            try Task.checkCancellation()
            open.finish(.ok, response, waiting: waiting)
        } catch {
            open.finish(ConnectionReason(error), response)
            throw error
        }
        let http = response as? HTTPURLResponse
        let advertised = http?.value(forHTTPHeaderField: "X-Sm-Ping-Seconds") == "3"
        // Keep the three-miss deadline on a quick path. Allow five misses
        // after a slow open or repeated stalls, including retransmissions.
        let slow = start.duration(to: .now) >= .milliseconds(250) || trace.retryFloor > 0
        trace.connected(intermediary: advertised && http?.value(forHTTPHeaderField: "Via") != nil)
        try await opened()
        guard advertised else {
            return try await consume(bytes, trace: trace, receive: receive)
        }

        // Watch the actual transfer, independent of frame boundaries and time
        // spent applying a batch. Leave slow handshakes and ordinary reads alone.
        let watchdog = Task.detached { [task = bytes.task] in
            var count = task.countOfBytesReceived
            var last = ContinuousClock.now
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(1), tolerance: .milliseconds(50)) } catch { break }
                let received = task.countOfBytesReceived
                if received != count {
                    count = received
                    last = .now
                } else if last.duration(to: .now) >= .seconds(slow ? 15 : 9) {
                    task.cancel()
                    return true
                }
            }
            return false
        }
        do {
            try await consume(bytes, trace: trace, receive: receive)
        } catch {
            watchdog.cancel()
            if await watchdog.value { throw ServiceFailure.silent.transport }
            throw error
        }
    }

    private func consume(_ bytes: URLSession.AsyncBytes, trace: StreamTrace,
                         receive: @MainActor (ServiceEvent) async throws -> Void) async throws {
        var event = ServiceEvent()
        var line = Data()
        var first = true
        for try await byte in bytes {
            if first {
                try Task.checkCancellation()
                await trace.received(event: false)
                first = false
            }
            if byte == 13 { continue }
            guard line.count + event.data.count < 8 * 1024 * 1024 else { throw ClientError.incompatible }
            guard byte == 10 else { line.append(byte); continue }
            try Task.checkCancellation()
            if line.isEmpty {
                await trace.received(event: !event.name.isEmpty)
                if !event.name.isEmpty {
                    guard !event.id.contains(token), event.data.range(of: Data(token.utf8)) == nil else {
                        throw ClientError.incompatible
                    }
                    try await receive(event)
                }
                event = ServiceEvent()
            } else {
                guard let value = String(data: line, encoding: .utf8) else { throw ClientError.incompatible }
                event.line(value)
                line.removeAll(keepingCapacity: true)
            }
        }
        // A revoke can close the stream cleanly. Reopen to check for 401.
        throw ServiceFailure.network(.networkConnectionLost).transport
    }
}

// Only the URL error code or HTTP status can reach the message. System
// descriptions, response bodies and proxy dictionaries can contain secrets.
enum ServiceFailure {
    case network(URLError.Code)
    case gateway(Int)
    case silent, badResponse

    var reason: ConnectionReason {
        switch self {
        case .silent: return .silent
        case .badResponse: return .badResponse
        case .gateway(408): return .timeout
        case .gateway(429): return .rateLimited
        case .gateway(502...504): return .gateway
        case .gateway: return .serverError
        case .network(.timedOut): return .timeout
        case .network(.networkConnectionLost): return .lost
        case .network(.cannotFindHost), .network(.dnsLookupFailed): return .dns
        case .network(.cannotConnectToHost): return .unreachable
        case .network(.notConnectedToInternet): return .offline
        default: return .network
        }
    }

    init(_ error: Error) {
        let nsError = error as NSError
        self = .network(nsError.domain == NSURLErrorDomain ? URLError.Code(rawValue: nsError.code) : .unknown)
    }

    private var message: String {
        switch self {
        case .gateway(let status):
            return "A server replied (HTTP \(status)), but the client service behind it may be stopped. Run sm client status on the mini."
        case .network(.cannotFindHost), .network(.dnsLookupFailed):
            return "Couldn’t find the mini’s hostname. Check the spelling and Tailscale DNS."
        case .silent, .network(.timedOut):
            return "The client service timed out. Check that the mini is awake and connected to Tailscale."
        case .network(.cannotConnectToHost):
            return "Couldn’t open a connection to the mini. Check that Tailscale Serve is running."
        case .network(.networkConnectionLost):
            return "The connection to the client service dropped. Check the Tailscale connection and try again."
        case .network(.notConnectedToInternet):
            return "This Mac is offline. Reconnect to the network and Tailscale."
        case .network(.serverCertificateHasBadDate), .network(.serverCertificateUntrusted),
             .network(.serverCertificateHasUnknownRoot), .network(.serverCertificateNotYetValid),
             .network(.clientCertificateRejected), .network(.clientCertificateRequired):
            return "HTTPS certificate verification failed. Check the hostname, this Mac’s clock and the mini’s certificate."
        case .network(.secureConnectionFailed), .network(.appTransportSecurityRequiresSecureConnection):
            return "Couldn’t establish a secure HTTPS connection. Check the mini’s Tailscale Serve HTTPS setup."
        default:
            return "Can’t reach the client service. Check the address and Tailscale connection."
        }
    }

    var transport: TransportFailure {
        TransportFailure(detail: message, serviceRead: true, serviceReason: reason)
    }
}

// This is the entire preferences entry. The SSH host remains the local identity
// for saved reads and navigation even when the service is selected.
struct ServiceAccount: Codable, Equatable {
    var address = ""
    var miniID: String?
    var deviceID: String?
    var enabled = false
    var revoked = false
    var verifiedFor: String?
    var mismatch: Bool?

    func verified(_ host: String) -> Bool {
        miniID != nil && mismatch != true && verifiedFor == host + " " + address
    }

    static func load(_ host: String, defaults: UserDefaults = .standard) -> Self {
        guard let data = defaults.data(forKey: "clientService/" + host) else { return Self() }
        return (try? JSONDecoder().decode(Self.self, from: data)) ?? Self(enabled: true, revoked: true)
    }

    func save(_ host: String, defaults: UserDefaults = .standard) {
        defaults.set(try? JSONEncoder().encode(self), forKey: "clientService/" + host)
    }
}

// The ad-hoc app uses the login Keychain's normal per-app ACL. Access may
// prompt after a rebuild. Run off the main thread and share one load per session.
protocol DeviceCredentials: Actor {
    func read(_ host: String, _ endpoint: ServiceEndpoint) throws -> String
    func save(_ token: String, host: String, endpoint: ServiceEndpoint) throws
    func remove(_ host: String, _ endpoint: ServiceEndpoint) throws
}

actor DeviceKeychain: DeviceCredentials {

    private func key(_ host: String, _ endpoint: ServiceEndpoint) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "local.shape-manipulator.monitor.client",
         kSecAttrAccount as String: host + " " + endpoint.address]
    }

    func read(_ host: String, _ endpoint: ServiceEndpoint) throws -> String {
        var query = key(host, endpoint)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { throw ClientError.revoked }
        guard status == errSecSuccess,
              let data = result as? Data, let token = String(data: data, encoding: .utf8),
              ClientService.validToken(token) else { throw ClientError.keychain }
        return token
    }

    func save(_ token: String, host: String, endpoint: ServiceEndpoint) throws {
        let query = key(host, endpoint)
        let value = [kSecValueData as String: Data(token.utf8)]
        var status = SecItemAdd(query.merging(value) { _, new in new } as CFDictionary, nil)
        if status == errSecDuplicateItem {
            status = SecItemUpdate(query as CFDictionary, value as CFDictionary)
        }
        guard status == errSecSuccess else { throw ClientError.store }
    }

    func remove(_ host: String, _ endpoint: ServiceEndpoint) throws {
        let status = SecItemDelete(key(host, endpoint) as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw ClientError.signOut }
    }
}

struct DeviceAccess: Decodable, Equatable {
    let device_id: String
    var can_write: Bool
    var can_chat: Bool
}

// Reads, chat and confirmed changes choose their route here. A selected service with a locked Keychain
// or revoked token is a stopped service, never permission to invoke SSH.
@MainActor
final class ReadTransport: ObservableObject {
    static var shared = ReadTransport()
    private(set) var host: String?
    @Published private(set) var account = ServiceAccount()
    @Published private(set) var problem: ClientError?
    @Published private(set) var verificationIssue: ClientError?
    @Published private(set) var access: DeviceAccess?
    @Published private(set) var notices: [ChangeNotice] = []
    @Published private(set) var pending: [PendingChange] = []
    @Published private var confirmed: [DecisionEffect] = []
    @Published private var sshLandings: [UUID: DecisionEffect] = [:]
    private var positions: [String: ProjectPosition] = [:]
    private var snapshotThrough: [String: Int] = [:]
    private var inboxThrough: [String: Int] = [:]
    private var pendingReviews: [String: Set<String>] = [:]
    let readStore: ReadStore
    @Published var settingsDrafts: [Connection: SettingsDraft] = [:]
    private(set) var settingsGeneration: [Connection: Int] = [:]
    @Published private var journalError: String?
    private let changeDirectory: URL
    private(set) lazy var connectionLog = ConnectionLog(directory: changeDirectory.deletingLastPathComponent()
        .appending(path: "Connections", directoryHint: .isDirectory))
    private var journal: ChangeJournal?
    @Published private(set) var sending = Set<UUID>()
    private var retry: Task<Void, Never>?
    private var opening: Task<ClientService, Error>?
    private var checkingProjects: Task<Void, Error>?
    private var client: ClientService?
    private var supportsChat = false
    private var supportsDelivery = false
    let now: () -> Date
    let resolved = PassthroughSubject<(PendingChange, ChangeReply), Never>()
    let chatChanged = PassthroughSubject<Void, Never>()
    private var revision = 0
    private(set) var histories: [Connection: Int] = [:]
    private let defaults: UserDefaults
    private let credentials: any DeviceCredentials
    private let sshIdentity: (String) async throws -> String

    init(defaults: UserDefaults = .standard, credentials: any DeviceCredentials = DeviceKeychain(),
         changeDirectory: URL = ChangeJournal.root, readStore: ReadStore = .shared, now: @escaping () -> Date = Date.init,
         sshIdentity: @escaping (String) async throws -> String = Connection.miniID) {
        self.defaults = defaults
        self.credentials = credentials
        self.sshIdentity = sshIdentity
        self.changeDirectory = changeDirectory
        self.readStore = readStore
        self.now = now
    }

    var enabled: Bool { account.enabled }
    var active: Bool { enabled && problem == nil }
    private var lastChatGrant: Bool?
    private func rememberChatGrant(_ granted: Bool) {
        guard let journal, lastChatGrant != granted else { return }
        do {
            try journal.rememberGrant(granted, for: .chat)
            lastChatGrant = granted
        } catch {
            lastChatGrant = nil
        }
    }

    // A saved grant allows accepting a message locally, never opening a
    // stream or posting a command before the live access check.
    var canQueueChat: Bool {
        guard active, verificationIssue == nil, let host, account.verified(host) else { return false }
        if let access { return supportsChat && access.can_chat }
        return lastChatGrant == true
    }

    func status(unreachable: Bool, need: ConnectionStatus.Need? = nil, legacy: Bool = false) -> ConnectionStatus? {
        // A temporary failure during an initial identity check cannot prove
        // that SSH needs attention until the service itself has answered.
        let issue = verificationIssue == .unchecked && access == nil ? nil : verificationIssue
        return ConnectionStatus.choose(
            problem: enabled ? problem : nil, verification: issue, unreachable: unreachable,
            needsUpdate: legacy || (access != nil && (!supportsChat || !supportsDelivery)),
            need: need, device: enabled ? account.deviceID : nil, write: access?.can_write ?? lastGrant,
            chat: access?.can_chat ?? lastChatGrant, pendingWrite: !pending.isEmpty
        )
    }

    var chatProblem: String? {
        guard enabled else { return nil }
        if let reason = problem ?? verificationIssue { return reason.localizedDescription }
        if access != nil && !supportsChat { return "Update sm on the mini and restart the client service to use Chief chat." }
        if (access?.can_chat ?? lastChatGrant) == false, let device = account.deviceID {
            return "Chat lets this Mac ask Chief to run commands in every project. To allow chat, run this on the mini.\nsm client grant-chat \(device)"
        }
        guard let host, account.verified(host), access != nil else { return "Waiting for the mini to confirm chat access." }
        return nil
    }

    func chatDirectory(on selected: String) -> URL? {
        guard enabled, host == selected, account.verified(selected), account.deviceID != nil else { return nil }
        let root = changeDirectory.appending(path: "Chief", directoryHint: .isDirectory)
        return ChangeJournal(root: root, host: selected, account: account).directory
    }

    func chatService(on selected: String) -> (ClientService, String, URL)? {
        guard chatProblem == nil, let directory = chatDirectory(on: selected),
              let client, let mini = account.miniID else { return nil }
        return (client, mini, directory)
    }

    func chatDenied(_ service: ClientService) {
        guard client === service else { return }
        access?.can_chat = false
        rememberChatGrant(false)
        chatChanged.send()
    }

    // Keep local journal errors and outstanding changes beside their controls.
    var waitingForWriteAccess: Bool {
        enabled && (problem != nil || verificationIssue != nil || access?.can_write != true || !supportsDelivery)
    }

    // Settings and command delivery always require a live grant.
    var awaitingAccess: Bool { active && verificationIssue == nil && access == nil }

    var writeProblem: String? {
        guard enabled else { return nil }
        if let reason = problem ?? verificationIssue { return reason.localizedDescription }
        guard let host, account.verified(host), let access else { return "Waiting for the mini to confirm access." }
        if !access.can_write {
            return readOnly(access.device_id)
        }
        return journalError
    }

    private var lastGrant: Bool?

    private func rememberGrant(_ granted: Bool) {
        guard let journal, lastGrant != granted else { return }
        do {
            try journal.rememberGrant(granted)
            lastGrant = granted
        } catch {
            journalError = "Can’t save write access on this Mac. Check Application Support and reconnect."
        }
    }

    var deliveryProblem: String? {
        guard enabled, let host, account.verified(host), let device = account.deviceID,
              problem == nil, verificationIssue == nil else { return writeProblem }
        if let journalError { return journalError }
        if let access {
            if !access.can_write { return writeProblem }
            if !supportsDelivery { return "Update sm on the mini and restart the client service to send decisions and reviews." }
            return nil
        }
        guard let writer = lastGrant else { return writeProblem }
        return writer ? nil : readOnly(device)
    }

    private func readOnly(_ device: String) -> String {
        "Read-only. Go can start agents on the mini. To allow changes, run this on the mini.\nsm client grant-write \(device)"
    }

    func blocked(_ project: String, _ target: ChangeTarget) -> String? {
        if let problem = target == .settings ? writeProblem : deliveryProblem { return problem }
        if confirmingSSH(project, target) { return "Waiting for the mini to confirm." }
        if let id = unfinished(project, target) {
            if let notice = notices.first(where: { $0.id == id }) { return notice.text }
            return "Waiting for the outcome of the previous change."
        }
        return nil
    }

    func waiting(_ project: String, _ target: ChangeTarget) -> PendingChange? {
        pending.first { $0.project == project && $0.target == target }
    }

    func unfinished(_ project: String, _ target: ChangeTarget) -> UUID? {
        waiting(project, target)?.id
    }

    private func compare(_ host: String, _ endpoint: ServiceEndpoint, previous: ServiceAccount) async throws -> String {
        let id = try await ClientService.identity(endpoint, log: connectionLog)
        guard previous.miniID == nil || previous.miniID == id else { throw ClientError.differentMini }
        guard try await sshIdentity(host) == id else { throw ClientError.differentMini }
        return id
    }

    func signIn(host: String, address: String, code: String) async throws -> ServiceAccount {
        guard Connection.validHost(host) else { throw ConnectionError.message("Enter the SSH host for this mini.") }
        let endpoint = try ServiceEndpoint(address)
        let previous = ServiceAccount.load(host, defaults: defaults)
        guard previous.address.isEmpty || previous.address == endpoint.address
                || (previous.deviceID == nil && previous.miniID != nil) else { throw ClientError.differentMini }
        let id = try await compare(host, endpoint, previous: previous)
        let pairing = try await ClientService.pair(endpoint, code: code.trimmingCharacters(in: .whitespacesAndNewlines),
                                                   log: connectionLog)
        guard pairing.mini_id == id else { throw ClientError.differentMini }
        try await credentials.save(pairing.token, host: host, endpoint: endpoint)
        return ServiceAccount(address: endpoint.address, miniID: id, deviceID: pairing.device_id, enabled: true,
                              verifiedFor: host + " " + endpoint.address)
    }

    func signOut(host: String) async throws -> ServiceAccount {
        let previous = ServiceAccount.load(host, defaults: defaults)
        try await credentials.remove(host, ServiceEndpoint(previous.address))
        return ServiceAccount(address: previous.address, miniID: previous.miniID)
    }

    func select(_ host: String, account: ServiceAccount) {
        revision += 1
        if account.enabled { connectionLog.resetEvidence() }
        connectionLog.disconnect()
        client?.stop()
        client = nil
        opening?.cancel()
        opening = nil
        checkingProjects?.cancel()
        checkingProjects = nil
        self.host = host
        self.account = account
        access = nil
        supportsChat = false
        supportsDelivery = false
        verificationIssue = nil
        retry?.cancel()
        retry = nil
        journal = nil
        lastGrant = nil
        lastChatGrant = nil
        journalError = nil
        pending = []
        confirmed = []
        sshLandings = [:]
        positions = [:]
        snapshotThrough = [:]
        inboxThrough = [:]
        pendingReviews = [:]
        notices = []
        sending = []
        problem = account.enabled && (account.revoked || account.deviceID == nil) ? .revoked : nil
        if account.verified(host), account.deviceID != nil { openJournal(host) }
        chatChanged.send()
        guard active else { return }
        opening = Task { [revision] in
            let endpoint = try ServiceEndpoint(account.address)
            if !account.verified(host) {
                do {
                    let id = try await compare(host, endpoint, previous: account)
                    guard revision == self.revision else { throw CancellationError() }
                    self.account.miniID = id
                    self.account.verifiedFor = host + " " + endpoint.address
                    self.account.mismatch = nil
                    self.account.save(host, defaults: defaults)
                } catch {
                    guard revision == self.revision else { throw CancellationError() }
                    if error as? ClientError == .differentMini || account.mismatch == true {
                        self.account.mismatch = true
                        self.account.save(host, defaults: defaults)
                        throw ClientError.differentMini
                    }
                    // An existing sign-in may still read during an SSH outage or upgrade.
                    verificationIssue = error as? ClientError ?? .unchecked
                }
            }
            let token = try await credentials.read(host, endpoint)
            try Task.checkCancellation()
            return ClientService(endpoint: endpoint, token: token, log: connectionLog)
        }
    }

    func service(on selected: String) async throws -> ClientService? {
        if host == nil { select(selected, account: ServiceAccount.load(selected, defaults: defaults)) }
        guard host == selected else { throw CancellationError() }
        guard enabled else { return nil }
        if let problem { throw problem }
        if let client { return client }
        guard let opening else { throw ClientError.keychain }
        let result = await opening.result
        try Task.checkCancellation()
        guard self.opening == opening, problem == nil else { throw CancellationError() }
        do {
            let new = try result.get()
            if client == nil, account.verified(selected), let mini = account.miniID, let device = account.deviceID {
                connectionLog.connect(new, mini: mini, device: device)
            }
            client = new
            return new
        } catch {
            let reason = error as? ClientError ?? .keychain
            problem = reason
            chatChanged.send()
            throw reason
        }
    }

    func stop(_ reason: ClientError, for service: ClientService) {
        guard service === client, let host else { return }
        problem = reason
        access = nil
        if reason == .differentMini {
            account.mismatch = true
            account.save(host, defaults: defaults)
        }
        if reason == .revoked {
            account.revoked = true
            account.save(host, defaults: defaults)
        }
        revision += 1
        client = nil
        opening = nil
        connectionLog.disconnect()
        service.stop()
        chatChanged.send()
    }

    func baseline(_ data: Data, from service: ClientService, list: ProjectList? = nil,
                  resumeWrites: Bool = true) throws {
        struct Capabilities: Decodable { let mini_id: String?; let receipt_only, mac_chat, mac_delivery: Bool? }
        guard service === client else { throw CancellationError() }
        guard let api = try? JSONDecoder().decode(Capabilities.self, from: data) else {
            throw ClientError.incompatible
        }
        if let id = api.mini_id, let pinned = account.miniID, id != pinned { throw ClientError.differentMini }
        supportsDelivery = api.mac_delivery == true && api.receipt_only == true && api.mini_id != nil
        supportsChat = api.mac_chat == true && api.receipt_only == true && api.mini_id != nil
        guard api.receipt_only == true, api.mini_id != nil else {
            access = nil
            verificationIssue = .update
            chatChanged.send()
            return
        }
        if let host, account.verified(host) { verificationIssue = nil }
        try permissions(data, from: service, resumeWrites: resumeWrites)
        if let list = list ?? (try? JSONDecoder().decode(ProjectList.self, from: data)), list.valid {
            observe(list.projects)
        } else {
            positions = [:]
        }
    }

    func permissions(_ data: Data, from service: ClientService, resumeWrites: Bool = true) throws {
        guard service === client else { throw CancellationError() }
        guard let current = try? JSONDecoder().decode(DeviceAccess.self, from: data),
              current.device_id.range(of: #"\A[0-9a-f]{24}\z"#, options: .regularExpression) != nil
        else { throw ClientError.incompatible }
        guard current.device_id == account.deviceID else { throw ClientError.revoked }
        access = current
        guard let host, account.verified(host) else { chatChanged.send(); return }
        if journal == nil { openJournal(host) }
        rememberChatGrant(supportsChat && current.can_chat)
        chatChanged.send()
        if supportsDelivery { rememberGrant(current.can_write) }
        if !current.can_write {
            for change in pending where change.delivery == nil && !notices.contains(where: { $0.id == change.id }) {
                notices.append(ChangeNotice(id: change.id, text: "\(change.label) · Outcome unknown. Restore write access to check the receipt."))
            }
        }
        if resumeWrites { recover() }
    }

    // Open independently of the stream so a relaunch offline still shows
    // every saved decision, including those needing renewed consent.
    private func openJournal(_ host: String) {
        let store = ChangeJournal(root: changeDirectory, host: host, account: account)
        do {
            pending = try store.load()
            confirmed = try store.results()
            for change in pending {
                restoreAttempt(change, host: host)
                if let message = change.delivery?.unresolved {
                    notices.append(ChangeNotice(id: change.id, text: "\(change.noticeLabel) · \(message)", needsReview: true))
                }
            }
            journal = store
            lastGrant = store.lastGrant()
            lastChatGrant = store.lastGrant(.chat)
            journalError = nil
        } catch {
            journalError = "Can’t read unfinished changes on this Mac. Check Application Support and reconnect."
        }
    }

    func beginSettings(_ connection: Connection, draft: SettingsDraft) -> SettingsDraft {
        var attempt = draft
        attempt.pendingSave = UUID()
        attempt.saving = true
        attempt.failure = nil
        settingsGeneration[connection, default: 0] += 1
        settingsDrafts[connection] = attempt
        return attempt
    }

    func restoreSettings(_ connection: Connection) {
        guard settingsDrafts[connection] == nil,
              let result: SavedRead<SettingsDraft> = readStore.load(.settingsResult, for: connection),
              result.value.saved else { return }
        settingsDrafts[connection] = result.value
    }

    // Commit the display copy before retiring a service receipt. Never use
    // its base revision for another write. A fresh read replaces it in full.
    func settingsSaved(_ connection: Connection, id: UUID) {
        guard var result = settingsDrafts[connection], result.pendingSave == id else { return }
        settingsGeneration[connection, default: 0] += 1
        // A late lookup may arrive after a live read already observed this
        // edit or a successor. Never paint the earlier proposal over it.
        if !result.saving, let read: SavedRead<InstanceSettings> = readStore.load(.settings, for: connection),
           read.value.revision != result.base.revision {
            settingsDrafts[connection] = nil
            return
        }
        result.saving = false
        result.saved = true
        result.failure = nil
        settingsDrafts[connection] = result
        readStore.save(SavedRead(result), as: .settingsResult, for: connection)
        readStore.flush()
    }

    private func restoreAttempt(_ change: PendingChange, host: String) {
        let connection = Connection(host: host, instance: change.project)
        guard change.target == .settings, settingsDrafts[connection] == nil,
              let data = change.settingsDraft,
              var draft = try? JSONDecoder().decode(SettingsDraft.self, from: data) else { return }
        restoreSettings(connection)
        guard settingsDrafts[connection] == nil else { return }
        draft.saving = false
        draft.pendingSave = change.id
        draft.failure = "The save outcome is unknown. Checking the receipt when connected."
        settingsDrafts[connection] = draft
    }

    // false is reserved for an explicitly selected SSH route. Settings await
    // their result here. Decisions return as soon as the journal commits.
    func change(_ connection: Connection, target: ChangeTarget, body: ChangeBody, title: String = "",
                settings: SettingsDraft? = nil) async throws -> Bool {
        let deadline = now().addingTimeInterval(PendingChange.Delivery.limit)
        let service = try await service(on: connection.host)
        if let problem = blocked(connection.instance, target) { throw ConnectionError.message(problem) }
        guard let service else { return false }
        guard service === client, let journal, let id = account.miniID else { throw CancellationError() }
        var body = body
        body.mini_id = id
        var delivery: PendingChange.Delivery?
        if target != .settings {
            guard body.history_id != nil else {
                throw ConnectionError.message("This copy has no project history. Refresh from the client service and confirm again.")
            }
            body.device_id = account.deviceID
            body.deliver_by = Int64(deadline.timeIntervalSince1970 * 1000)
            delivery = .init(title: title, deadline: deadline)
        }
        let change = PendingChange(id: body.request_id, project: connection.instance, target: target,
                                   body: try JSONEncoder().encode(body),
                                   waitsForWork: body.restart == true,
                                   delivery: delivery, settingsDraft: try settings.map { try JSONEncoder().encode($0) })
        try service.validate(change)
        do { try journal.save(change) } catch {
            throw ConnectionError.message("Can’t save a recovery copy on this Mac. Nothing sent.")
        }
        pending.append(change)
        if delivery != nil {
            Task { try? await deliver(change, service: service, waiting: true) }
        } else {
            try await deliver(change, service: service, originalSave: true, waiting: true)
        }
        return true
    }

    func expired(_ change: PendingChange) -> Bool {
        guard let delivery = change.delivery else { return false }
        return now() >= delivery.deadline
    }

    func cancel(_ id: UUID) {
        guard pending.contains(where: { $0.id == id && $0.delivery?.phase == .waiting }) else { return }
        finish(id)
    }

    func confirmAgain(_ id: UUID) {
        guard enabled, let change = pending.first(where: { $0.id == id }), expired(change),
              change.delivery?.phase == .waiting, deliveryProblem == nil else { return }
        if replace(change, deadline: now().addingTimeInterval(PendingChange.Delivery.limit)) { recover() }
    }

    // At the deadline an ambiguous attempt can only be checked, never
    // cancelled or renewed. A miss moves it back to the expired prompt.
    func checkReceipt(_ id: UUID) {
        guard let change = pending.first(where: { $0.id == id }), expired(change),
              change.delivery?.phase == .checking, let service = client, writeProblem == nil else { return }
        Task { try? await deliver(change, service: service, manualLookup: true) }
    }

    private func replace(_ change: PendingChange, deadline: Date? = nil) -> Bool {
        guard let journal, let index = pending.firstIndex(where: { $0.id == change.id }) else { return false }
        do {
            let next = try deadline.map { try change.nextAttempt(deadline: $0) } ?? change
            try journal.save(next)
            pending[index] = next
            return true
        } catch {
            journalError = "Can’t update unfinished changes on this Mac. Check Application Support and reconnect."
            return false
        }
    }

    private func recover() {
        guard active, writeProblem == nil, let service = client else { return }
        for change in pending where !sending.contains(change.id) && !expired(change) {
            Task { try? await deliver(change, service: service) }
        }
    }

    private func retryLater(after delay: Duration = .seconds(2)) {
        guard retry == nil else { return }
        retry = Task {
            do { try await Task.sleep(for: delay) } catch { return }
            retry = nil
            recover()
        }
    }

    // The live baseline already verified the pairing, capability and grant.
    // Re-read only for a project we can't place in the reviewed history.
    private func prepare(_ change: PendingChange, service: ClientService) async throws -> ChangeReply? {
        let request = try JSONDecoder().decode(ChangeBody.self, from: change.body)
        guard request.mini_id == account.miniID, request.device_id == account.deviceID else {
            return .refused("This change belongs to another pairing. Review it on the original mini.")
        }
        func ready() -> Bool {
            guard let position = positions[change.project] else { return false }
            return position.status == "ready" && position.history_id == request.history_id
        }
        if ready() { return nil }
        do {
            // Share one fallback across a burst. Its own access check must
            // not start another round of sends for unavailable projects.
            let check = checkingProjects ?? Task {
                try baseline(try await service.get(["projects"]), from: service, resumeWrites: false)
            }
            checkingProjects = check
            defer { if checkingProjects == check { checkingProjects = nil } }
            try await check.value
        } catch {
            if let reason = error as? ClientError, reason.stopsService { stop(reason, for: service) }
            else if service === client { retryLater() }
            throw error
        }
        guard service === client, deliveryProblem == nil, !expired(change), pending.contains(change)
        else { throw CancellationError() }
        guard let position = positions[change.project], position.status == "ready", position.history_id != nil else {
            retryLater()
            throw CancellationError()
        }
        guard ready() else {
            return .refused("The project history changed. Your change wasn’t applied. Review the new version and confirm again.")
        }
        return nil
    }

    private func deliver(_ change: PendingChange, service: ClientService, originalSave: Bool = false,
                         manualLookup: Bool = false, waiting: Bool = false) async throws {
        let id = change.id
        guard service === client, writeProblem == nil, manualLookup || !expired(change),
              change.delivery == nil || supportsDelivery,
              pending.contains(change),
              !notices.contains(where: { $0.id == id && $0.needsReview }),
              sending.insert(id).inserted else { throw CancellationError() }
        defer {
            if service === client {
                sending.remove(id)
                // A miss or renewed consent during a slow read can replace the attempt.
                if let next = pending.first(where: { $0.id == id }), next.body != change.body, !expired(next) {
                    retryLater()
                }
            }
        }
        let first = change.delivery?.phase == .waiting
        var reply: ChangeReply
        if first, let refusal = try await prepare(change, service: service) {
            reply = refusal
        } else {
            if first {
                guard service === client, deliveryProblem == nil,
                      pending.contains(change) else { return }
                var checking = change
                checking.delivery?.phase = .checking
                guard replace(checking) else { return }
            }
            reply = await service.post(change, replay: !(first || originalSave), now: now,
                                       manualLookup: manualLookup, waiting: waiting)
            if (first || originalSave), case .lost = reply, service === client, writeProblem == nil, !expired(change) {
                reply = await service.post(change, replay: true, now: now, waiting: waiting)
            }
        }
        let unknown = "The outcome is unknown. Only the receipt will be checked when connected with write access."
        guard service === client else { throw ConnectionError.message(unknown) }
        func report(_ message: String, needsReview: Bool = false, routine: Bool = false) {
            notices.removeAll { $0.id == id || (routine && $0.routine) }
            notices.append(ChangeNotice(id: id, text: "\(change.noticeLabel) · \(message)", needsReview: needsReview,
                                        routine: routine))
        }
        if change.target == .settings, let host {
            let connection = Connection(host: host, instance: change.project)
            if case .success = reply {
                settingsSaved(connection, id: id)
            } else if !originalSave, settingsDrafts[connection]?.pendingSave == id {
                switch reply {
                case .missed, .expired:
                    settingsDrafts[connection]?.failure = "The mini didn’t receive this change. Review the current settings."
                case .refused(let reason, _), .unknown(let reason):
                    settingsDrafts[connection]?.failure = reason
                default: break
                }
            }
        }
        switch reply {
        case .success(let message, _, let seq):
            let effect = seq.flatMap { DecisionEffect(change, confirmed: $0) }
            if let result = effect {
                // Publish and save before deleting the lookup. A crash between
                // the two writes can only replay the already settled receipt.
                var next = confirmed.filter { $0.project != result.project || $0.target != result.target }
                next.append(result)
                guard saveResults(next) else { return }
            }
            finish(id)
            if !message.isEmpty { report(message, routine: effect != nil && !manualLookup) }
            resolved.send((change, reply))
            return
        case .missed, .expired:
            if let delivery = change.delivery {
                var deadline = delivery.deadline
                if case .expired = reply { deadline = min(now(), deadline) }
                if replace(change, deadline: deadline), now() < deadline,
                   (try? JSONDecoder().decode(ChangeBody.self, from: change.body))?.request_id == id {
                    // A reserved miss proves this path works again. Retry the
                    // first miss promptly, then back off on recurring failures.
                    retryLater(after: .milliseconds(200))
                }
                return
            }
            finish(id)
            let message = "The mini didn’t receive this change. Review the current version and confirm again."
            if !originalSave { report(message) }
            throw ConnectionError.message(message)
        case .refused(let message, _):
            finish(id)
            if !originalSave { report(message) }
            resolved.send((change, reply))
            throw ConnectionError.message(message)
        case .unknown(let message):
            if change.delivery != nil {
                var unresolved = change
                unresolved.delivery?.phase = .checking
                unresolved.delivery?.unresolved = message
                _ = replace(unresolved)
            }
            report(message, needsReview: true)
            resolved.send((change, reply))
            throw ConnectionError.message(message)
        case .revoked: stop(.revoked, for: service)
        case .redirect: stop(.redirect, for: service)
        case .update: stop(.update, for: service)
        case .forbidden:
            access?.can_write = false
            rememberGrant(false)
        case .lost:
            // No reply even to a lookup. Require fresh evidence of the
            // project for new sends, but keep checking this exact receipt.
            positions = [:]
            if !expired(change) { retryLater() }
        }
        if change.delivery == nil, !notices.contains(where: { $0.id == id }) { report(unknown) }
        throw ConnectionError.message(unknown)
    }

    private func finish(_ id: UUID) {
        do {
            try journal?.remove(id)
            pending.removeAll { $0.id == id }
            notices.removeAll { $0.id == id }
        } catch {
            journalError = "Couldn’t clear the recovery copy on this Mac. Check Application Support and reconnect."
        }
    }

    func dismiss(_ notice: ChangeNotice) {
        if notice.needsReview { finish(notice.id) }
        notices.removeAll { $0.id == notice.id }
    }

    func reset(_ connection: Connection) {
        histories[connection, default: 0] += 1
        positions[connection.instance] = nil
        snapshotThrough[connection.instance] = nil
        inboxThrough[connection.instance] = nil
        pendingReviews[connection.instance] = nil
    }

    func observe(_ projects: [ProjectPosition]) {
        positions = Dictionary(uniqueKeysWithValues: projects.map { ($0.project, $0) })
        let current = confirmed.filter { effect in
            guard let history = positions[effect.project]?.history_id else { return true }
            return history == effect.history
        }
        if current.count < confirmed.count { _ = saveResults(current) }
    }

    private func saveResults(_ results: [DecisionEffect]) -> Bool {
        confirmed = results
        do {
            try journal?.saveResults(results)
            return true
        } catch {
            journalError = "Can’t save confirmed changes on this Mac. Check Application Support and reconnect."
            return false
        }
    }

    func confirmingSSH(_ project: String, _ target: ChangeTarget) -> Bool {
        sshLandings.values.contains { $0.project == project && $0.target == target && $0.confirmed == nil }
    }

    // One in-flight command, never a journal entry or an automatic retry.
    func sendLanding(_ effect: DecisionEffect, title: String, refresh: @escaping () -> Void,
                     send: @escaping () async throws -> Int) {
        let id = UUID()
        sshLandings[id] = effect
        Task {
            do {
                let seq = try await send()
                guard sshLandings[id] != nil else { return }
                sshLandings[id]?.confirmed = seq
            } catch {
                guard sshLandings.removeValue(forKey: id) != nil else { return }
                let message = error is ConnectionError ? error.localizedDescription
                    : "The mini didn’t confirm the decision. Check the packet before trying again."
                notices.append(ChangeNotice(id: id, text: "\(effect.project) · \(title) · \(message)"))
            }
            refresh()
        }
    }

    func receivedSSH(_ connection: Connection, through: Int) {
        guard !enabled, host == connection.host, !sshLandings.isEmpty else { return }
        sshLandings = sshLandings.filter { $0.value.project != connection.instance || $0.value.applies(through: through) }
    }

    func effects(for connection: Connection) -> [DecisionEffect] {
        guard host == connection.host else { return [] }
        let project = connection.instance
        if !enabled { return sshLandings.values.filter { $0.project == project } }
        let history = positions[project]?.history_id
        var results = confirmed.filter { $0.project == project && (history == nil || history == $0.history) }
        guard deliveryProblem == nil else { return results }
        for change in pending where change.project == project {
            guard !notices.contains(where: { $0.id == change.id && $0.needsReview }),
                  let effect = DecisionEffect(change), history == nil || history == effect.history else { continue }
            results.removeAll { $0.target == change.target }
            results.append(effect)
        }
        return results
    }

    // A receipt never moves a read cursor. Keep it until each independent
    // cache has actually saved the mini's version, including after a restart.
    func savedSnapshot(_ connection: Connection, history: String, through: Int) {
        guard enabled, connection.host == host, positions[connection.instance]?.history_id == history else { return }
        snapshotThrough[connection.instance] = through
        retireResults(connection)
    }

    func savedInbox(_ connection: Connection, through: Int) {
        guard enabled, connection.host == host else { return }
        inboxThrough[connection.instance] = through
        retireResults(connection)
    }

    func savedMerges(_ connection: Connection, archive: MergeArchive) {
        guard enabled, connection.host == host else { return }
        pendingReviews[connection.instance] = archive.pendingReviews
        retireResults(connection)
    }

    private func retireResults(_ connection: Connection) {
        let project = connection.instance
        guard enabled, connection.host == host, let inbox = inboxThrough[project] else { return }
        let remaining = confirmed.filter { effect in
            guard effect.project == project, !effect.applies(through: inbox) else { return true }
            switch effect.target {
            case .packet: return effect.applies(through: snapshotThrough[project] ?? 0)
            case .handin(let id):
                // Merges may never open during this session. Only a cached
                // pending link needs to retain the confirmed review.
                if pendingReviews[project] == nil {
                    let read: SavedRead<MergeArchive>? = readStore.load(.merges, for: connection)
                    pendingReviews[project] = read?.value.pendingReviews ?? []
                }
                return pendingReviews[project]?.contains(id) == true
            case .settings: return false
            }
        }
        if remaining.count < confirmed.count { _ = saveResults(remaining) }
    }

    func read<T>(_ connection: Connection, path: [String], query: [String: String],
                 decode: (Data) throws -> T, ssh: () async throws -> T) async throws -> T {
        let service = try await service(on: connection.host)
        let route = revision
        let history = histories[connection]
        do {
            let value: T
            if let service {
                value = try await service.get(path, query: query, decode: decode)
            } else {
                value = try await ssh()
            }
            try Task.checkCancellation()
            guard route == revision, history == histories[connection] else { throw CancellationError() }
            if service != nil { MiniContact.shared.record(connection, reached: true) }
            return value
        } catch {
            try Task.checkCancellation()
            guard route == revision, history == histories[connection] else { throw CancellationError() }
            if let service {
                if let issue = error as? ClientError, issue.stopsService {
                    stop(issue, for: service)
                }
                if error is TransportFailure { positions = [:] }
                MiniContact.shared.record(connection, reached: !(error is TransportFailure))
            }
            throw error
        }
    }
}

struct ProjectPosition: Codable, Equatable {
    let project, status: String
    let through_seq: Int?
    let history_id: String?
    var reset: Bool?
}

struct ProjectList: Codable, Equatable {
    var cursor: String
    var projects: [ProjectPosition]
    var stream_baseline: Bool?
    var names: [String] { projects.map(\.project) }

    var valid: Bool {
        !cursor.isEmpty && cursor.utf8.count <= 1024 && cursor.utf8.allSatisfy { (33...126).contains($0) }
            && Set(names).count == projects.count
    }
}
