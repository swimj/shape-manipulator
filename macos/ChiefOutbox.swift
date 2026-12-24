import CryptoKit
import Foundation

struct ChiefMessage: Identifiable, Codable {
    enum Target: Equatable, Codable {
        // Before the host reports a conversation UUID, bind to the particular
        // opening, then its stream. Never treat an unknown ID as a wildcard.
        case unassigned, opening(UUID), stream(String), session(String)
    }

    enum Problem: String, Codable { case refused, unknown }

    let id: UUID
    let text: String
    let files: [ChiefAttachment.Header]
    var target: Target
    var deadline: Date
    var attempt: ClientChat.Pending?
    var problem: Problem?

    // Pause only while we can observe a live turn. Closing the stream
    // commits the time credit. A restart never restores a paused clock.
    var pausedAt: Date?
    private enum CodingKeys: CodingKey { case id, text, files, target, deadline, attempt, problem }

    func expired(at now: Date) -> Bool { (pausedAt ?? now) >= deadline }

    mutating func resumeClock(at now: Date) {
        guard let pausedAt else { return }
        deadline.addTimeInterval(max(0, now.timeIntervalSince(pausedAt)))
        self.pausedAt = nil
    }

    func checkedSize() throws -> Int {
        guard files.count <= ChiefAttachment.maxFiles,
              files.allSatisfy({ (0...ChiefAttachment.fileLimit).contains($0.size) }) else { throw ChatFailure.files }
        let total = files.reduce(0) { $0 + $1.size }
        guard total <= ChiefAttachment.totalLimit else { throw ChatFailure.files }
        return total
    }
}

// One ordered journal per paired project. The index is the commit point for
// enqueue, cancellation, a possible send and receipt resolution. Keep immutable
// file bytes separate so a turn or receipt never has to rewrite a 20 MiB batch.
struct ChiefOutbox: Equatable {
    let directory: URL
    private var index: URL { directory.appending(path: "messages") }

    static func receipt(_ directory: URL, project: String) -> URL {
        let key = SHA256.hash(data: Data(project.utf8)).map { String(format: "%02x", $0) }.joined()
        return directory.appending(path: key)
    }

    init(_ directory: URL, project: String) {
        self.directory = Self.receipt(directory, project: project).appendingPathExtension("outbox")
    }

    private func payload(_ message: ChiefMessage) -> URL { directory.appending(path: message.id.uuidString) }

    func load() throws -> [ChiefMessage] {
        let messages: [ChiefMessage]
        do { messages = try JSONDecoder().decode([ChiefMessage].self, from: Data(contentsOf: index)) }
        catch let error as NSError where error.domain == NSCocoaErrorDomain && error.code == NSFileReadNoSuchFileError {
            messages = []
        }
        guard Set(messages.map(\.id)).count == messages.count,
              messages.dropFirst().allSatisfy({ $0.attempt == nil }),
              messages.first?.attempt.map({ $0.action == .message }) ?? true else {
            throw CocoaError(.fileReadCorruptFile)
        }
        // A quit between the two file operations can leave an unreferenced
        // copy. Only sweep this project's dedicated directory after decoding.
        if FileManager.default.fileExists(atPath: directory.path) {
            let keep = Set(messages.map { $0.id.uuidString })
            for file in try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil) {
                let name = file.lastPathComponent
                if name.hasPrefix(".private.") || (UUID(uuidString: name) != nil && !keep.contains(name)) {
                    try FileManager.default.removeItem(at: file)
                }
            }
        }
        return messages
    }

    func save(_ messages: [ChiefMessage]) throws {
        if messages.isEmpty { try FileManager.default.removeItem(at: index) }
        else { try writePrivate(JSONEncoder().encode(messages), to: index, durable: true) }
    }

    func append(_ message: ChiefMessage, attachments: [ChiefAttachment], to messages: [ChiefMessage]) throws {
        let size = try message.checkedSize()
        try ClientChat.checkSize(message)
        if !attachments.isEmpty {
            var bytes = Data(capacity: size)
            for file in attachments { bytes.append(file.data) }
            try writePrivate(bytes, to: payload(message), durable: true)
        }
        do { try save(messages + [message]) }
        catch {
            try? removeFiles(message)
            throw error
        }
    }

    func bytes(_ message: ChiefMessage) throws -> Data? {
        guard !message.files.isEmpty else { return nil }
        let size = try message.checkedSize()
        let bytes = try Data(contentsOf: payload(message))
        guard bytes.count == size else { throw CocoaError(.fileReadCorruptFile) }
        return bytes
    }

    func removeFiles(_ message: ChiefMessage) throws {
        if !message.files.isEmpty { try FileManager.default.removeItem(at: payload(message)) }
    }
}
