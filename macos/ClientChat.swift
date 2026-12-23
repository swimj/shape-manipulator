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

    // Unlike a command this record cannot be submitted for execution. There
    // is no lease, message text, file content or credential in the journal.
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
        let key = SHA256.hash(data: Data(project.utf8)).map { String(format: "%02x", $0) }.joined()
        self.journal = directory.appending(path: key)
    }

    private func request(_ action: String, _ body: some Encodable) throws -> URLRequest {
        try service.chatRequest(project, mini: mini, action: action, body: JSONEncoder().encode(body))
    }

    func status() async throws -> ChiefChat.Status {
        let data = try await service.chatData(service.chatRequest(project, mini: mini))
        return try JSONDecoder().decode(ChiefChat.Status.self, from: data)
    }

    func attach(_ intent: Intent, status: ChiefChat.Status?, after: Int,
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
        try await service.events(request("attach", open)) { frame in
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
        let data = try await service.chatData(request("history", command))
        let page = try JSONDecoder().decode(Page.self, from: data)
        return ChiefChat.Event(type: .history, before: page.before, nextBefore: page.next_before, frames: page.frames)
    }

    // Called from user interaction only. No heartbeat on an idle window.
    func renew() async throws {
        guard let control, lastRenewal.map({ $0.duration(to: .now) >= .seconds(10) }) ?? true else { return }
        lastRenewal = .now
        _ = try await service.chatData(request("renew", control))
    }

    func load() throws -> Pending? {
        do { return try JSONDecoder().decode(Pending.self, from: Data(contentsOf: journal)) }
        catch let error as NSError where error.domain == NSCocoaErrorDomain && error.code == NSFileReadNoSuchFileError {
            return nil
        }
    }

    func prepare(_ action: Pending.Action, text: String? = nil, attachments: [ChiefAttachment] = [],
                 id: String? = nil, allow: Bool? = nil) throws -> (Pending, URLRequest) {
        guard var command = control else { throw ChatFailure.lease }
        command.request_id = UUID()
        command.id = id
        command.allow = allow
        command.text = text
        let upload = !attachments.isEmpty
        if upload { command.files = attachments.map(\.header) }
        var data = try JSONEncoder().encode(command)
        guard data.count < 1024 * 1024 - 4096 else { throw ChatFailure.large }

        command.lease = nil
        if let text {
            command.text = nil
            command.text_sha256 = SHA256.hash(data: Data(text.utf8)).map { String(format: "%02x", $0) }.joined()
        }
        if upload {
            var digest = SHA256()
            data.append(10)
            for file in attachments {
                digest.update(data: file.data)
                data.append(file.data)
            }
            command.sha256 = digest.finalize().map { String(format: "%02x", $0) }.joined()
        }
        let request = try service.chatRequest(project, mini: mini, action: action.rawValue, body: data, upload: upload)
        let pending = Pending(action: action, receipt: try JSONEncoder().encode(command))
        try writePrivate(JSONEncoder().encode(pending), to: journal, durable: true)
        return (pending, request)
    }

    func deliver(_ pending: Pending, original: URLRequest?) async throws {
        struct Reply: Decodable { let delivered: Bool }

        func check(_ request: URLRequest) async throws {
            try Task.checkCancellation()
            let data = try await service.chatData(request)
            guard try JSONDecoder().decode(Reply.self, from: data).delivered else { throw ChatFailure.unknown }
        }
        if let original {
            do { return try await check(original) }
            catch let failure as ChatFailure where failure != .unknown { throw failure }
            catch let failure as ClientError where failure != .incompatible { throw failure }
            catch { try Task.checkCancellation() }
        }
        let lookup = try service.chatRequest(project, mini: mini, action: pending.action.rawValue,
                                             body: pending.receipt, replay: true)
        do { try await check(lookup) }
        catch ChatFailure.invalid, ChatFailure.large, ClientError.incompatible {
            // A refusal to parse a lookup tells us nothing about the original.
            throw ChatFailure.unknown
        }
    }
}
