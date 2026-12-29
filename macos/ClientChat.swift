import CryptoKit
import Foundation

// One attachment to the hosted conversation. Only this stream receives events.
// Commands use separate short requests with the lease from this attachment.
@MainActor
final class ClientChat {
    enum Intent { case automatic, open, start }

    private struct Open: Encodable {
        var mode: String
        var stream, session: String?
        var after: Int?
    }

    private struct Command: Encodable {
        let stream: String
        var lease: String?
        var request_id: UUID?
        var before: Int?
        var passive: Bool?
        var id: String?
        var allow: Bool?
        var text: String?
        var files: [ChiefAttachment.Header]?
        var text_sha256, sha256: String?
    }

    // The lookup itself contains no lease, message text, file bytes or
    // credential. It cannot be submitted for execution.
    struct Pending: Codable {
        enum Action: String, Codable { case message, permission, interrupt, stop }
        let action: Action
        let receipt: Data
    }

    let service: ClientService
    let journal: URL
    private let project: String
    private let mini: String
    private var control: Command?
    private var lastRenewal: ContinuousClock.Instant?

    init(_ connection: Connection, service: ClientService, mini: String, directory: URL) {
        self.service = service
        self.project = connection.instance
        self.mini = mini
        self.journal = ChiefOutbox.receipt(directory, project: project)
    }

    private func request(_ action: String, _ body: some Encodable) throws -> URLRequest {
        try service.chatRequest(project, mini: mini, action: action, body: JSONEncoder().encode(body))
    }

    func status() async throws -> ChiefChat.Status {
        try await service.chatData(service.chatRequest(project, mini: mini)) { data in
            guard let status = try? JSONDecoder().decode(ChiefChat.Status.self, from: data) else {
                // A partial discovery response says nothing about ownership or Stop.
                throw ClientError.unavailable
            }
            return status
        }
    }

    func attach(_ intent: Intent, status: ChiefChat.Status?, after: Int, trace: StreamTrace,
                receive: @MainActor (ChiefChat.Event) -> Bool) async throws {
        let open: Open
        if intent == .start {
            open = Open(mode: "start")
        } else if let status, let stream = status.stream, UUID(uuidString: stream) != nil {
            if status.running {
                open = Open(mode: intent == .automatic ? "reconnect" : "takeover", stream: stream, after: after)
            } else if intent == .open || status.deliberate_stop == false,
                      let session = status.session, UUID(uuidString: session) != nil {
                open = Open(mode: intent == .automatic ? "auto_resume" : "resume", stream: stream, session: session)
            } else { throw ClientError.incompatible }
        } else { throw ClientError.incompatible }

        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        try await service.events(request("attach", open), trace: trace, waiting: intent != .automatic) { frame in
            let event = try decoder.decode(ChiefChat.Event.self, from: frame.data)
            guard event.type.rawValue == frame.name, ![.absent, .history, .reset].contains(event.type),
                  open.session == nil || event.session == nil || event.session == open.session else {
                throw ClientError.incompatible
            }
            if event.type == .attached {
                guard let stream = event.stream, UUID(uuidString: stream) != nil,
                      status?.running != true || stream == open.stream,
                      let lease = event.lease, UUID(uuidString: lease) != nil else { throw ClientError.incompatible }
                self.control = Command(stream: stream, lease: lease)
            }
            guard receive(event) else { throw CancellationError() }
        }
    }

    func history(before: Int, passive: Bool) async throws -> ChiefChat.Event {
        struct Page: Decodable {
            let before, next_before: Int
            let frames: [ChiefChat.HistoryFrame]
        }
        guard var command = control else { throw ChatFailure.lease }
        command.before = before
        if passive { command.passive = true }
        let page = try await service.chatData(request("history", command), waiting: !passive) {
            try JSONDecoder().decode(Page.self, from: $0)
        }
        return ChiefChat.Event(type: .history, before: page.before, nextBefore: page.next_before, frames: page.frames)
    }

    // Called from user interaction only. No heartbeat on an idle window.
    func renew() async throws {
        guard let control, lastRenewal.map({ $0.duration(to: .now) >= .seconds(10) }) ?? true else { return }
        lastRenewal = .now
        try await service.chatData(request("renew", control)) { _ in }
    }

    func load() throws -> Pending? {
        do { return try JSONDecoder().decode(Pending.self, from: Data(contentsOf: journal)) }
        catch let error as NSError where error.domain == NSCocoaErrorDomain && error.code == NSFileReadNoSuchFileError {
            return nil
        }
    }

    private nonisolated static func encode(_ command: Command) throws -> Data {
        let data = try JSONEncoder().encode(command)
        guard data.count < 1024 * 1024 - 4096 else { throw ChatFailure.large }
        return data
    }

    // Stream, lease and request IDs have fixed width. Reject an oversized
    // submission before clearing the composer, even with no current lease.
    nonisolated static func checkSize(_ message: ChiefMessage) throws {
        let id = UUID().uuidString
        _ = try encode(Command(stream: id, lease: id, request_id: UUID(), text: message.text,
                               files: message.files.isEmpty ? nil : message.files))
    }

    func prepare(_ action: Pending.Action, id: String? = nil, allow: Bool? = nil) throws -> (Pending, URLRequest) {
        guard var command = control, action != .message else { throw ChatFailure.lease }
        command.request_id = UUID()
        command.id = id
        command.allow = allow
        let original = try request(action.rawValue, command)
        command.lease = nil
        let pending = Pending(action: action, receipt: try JSONEncoder().encode(command))
        try writePrivate(JSONEncoder().encode(pending), to: journal, durable: true)
        return (pending, original)
    }

    // The caller commits the compact lookup with the queued message before
    // using this request. Never persist the lease or reuse it on reattachment.
    func prepare(_ message: ChiefMessage, bytes: Data?) throws -> (Pending, URLRequest) {
        guard var command = control else { throw ChatFailure.lease }
        command.request_id = UUID()
        command.text = message.text
        if bytes != nil { command.files = message.files }
        var data = try Self.encode(command)
        command.lease = nil
        command.text = nil
        command.text_sha256 = SHA256.hash(data: Data(message.text.utf8)).map { String(format: "%02x", $0) }.joined()
        if let bytes {
            data.append(10)
            data.append(bytes)
            command.sha256 = SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
        }
        var original = try service.chatRequest(project, mini: mini, action: "message", body: data, upload: bytes != nil)
        original.setValue(String(Int64(message.deadline.timeIntervalSince1970 * 1000)), forHTTPHeaderField: "X-Sm-Deliver-By")
        return (Pending(action: .message, receipt: try JSONEncoder().encode(command)), original)
    }

    func deliver(_ pending: Pending, original: URLRequest?, canReplay: () -> Bool = { true }) async throws {
        struct Reply: Decodable { let delivered: Bool }

        func check(_ request: URLRequest) async throws {
            try Task.checkCancellation()
            try await service.chatData(request, waiting: original != nil) { data in
                guard try JSONDecoder().decode(Reply.self, from: data).delivered else { throw ChatFailure.unknown }
            }
        }
        if let original {
            do { return try await check(original) }
            catch let failure as ChatFailure where failure != .unknown && failure != .uploading { throw failure }
            catch let failure as ClientError where failure != .incompatible { throw failure }
            catch { try Task.checkCancellation() }
        }
        guard canReplay() else { throw CancellationError() }
        let lookup = try service.chatRequest(project, mini: mini, action: pending.action.rawValue,
                                             body: pending.receipt, replay: true)
        do { try await check(lookup) }
        catch ChatFailure.invalid, ChatFailure.large, ChatFailure.uploading, ChatFailure.upload, ClientError.incompatible {
            // A refusal to parse a lookup tells us nothing about the original.
            throw ChatFailure.unknown
        }
    }
}
