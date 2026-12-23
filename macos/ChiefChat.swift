import Carbon.HIToolbox
import Combine
import SwiftUI

// Only the visible chat view owns a relay. The app keeps drafts across view and window changes.
@MainActor
final class ChiefChats {
    private var chats: [Connection: ChiefChat] = [:]
    private let defaults: UserDefaults
    private let store: ReadStore?
    private let makeProcess: (Connection, [String]) throws -> Process

    init(defaults: UserDefaults = .standard, store: ReadStore? = nil, makeProcess: @escaping (Connection, [String]) throws -> Process = {
        try $0.sshProcess("chief-host", arguments: $1)
    }) {
        self.defaults = defaults
        self.store = store
        self.makeProcess = makeProcess
    }

    func existing(_ target: Connection) -> ChiefChat? { chats[target] }

    func chat(for target: Connection) -> ChiefChat {
        if let chat = chats[target] { return chat }
        let chat = ChiefChat(target, defaults: defaults, store: store, makeProcess: makeProcess)
        chats[target] = chat
        return chat
    }
}

@MainActor
final class ChiefBlock: ObservableObject, Identifiable {
    enum Kind: String, Codable { case user, chief, tools, notice }
    struct Saved: Codable {
        let kind: Kind
        let text: String
        let tools: [String]
    }

    var saved: Saved { Saved(kind: kind, text: text, tools: tools) }
    let kind: Kind
    @Published fileprivate(set) var text: String
    @Published fileprivate(set) var tools: [String]

    init(_ kind: Kind, text: String = "", tools: [String] = []) {
        self.kind = kind
        self.text = text
        self.tools = tools
    }

    var toolSummary: String {
        var names: [String] = []
        var counts: [String: Int] = [:]
        for tool in tools {
            let name = tool.hasPrefix("mcp__sm__") ? String(tool.dropFirst("mcp__sm__".count)) : tool
            if counts[name] == nil { names.append(name) }
            counts[name, default: 0] += 1
        }
        let labels = names.prefix(3).map { name in
            let count = counts[name] ?? 1
            return count == 1 ? name : "\(name) ×\(count)"
        }
        let count = tools.count == 1 ? "1 tool" : "\(tools.count) tools"
        return count + " · " + labels.joined(separator: ", ") + (names.count > 3 ? ", …" : "")
    }
}

@MainActor
final class ChiefTranscript: ObservableObject {
    @Published private(set) var blocks: [ChiefBlock] = []
    // Keep the reading position with this transcript, including across detaches.
    var readingBlock: ChiefBlock.ID?
    private var tail: ChiefBlock?

    init(prefix: ArraySlice<ChiefBlock> = []) {
        blocks = Array(prefix)
    }

    var hasTail: Bool { tail != nil }

    init(saved: [ChiefBlock.Saved], hasTail: Bool) {
        blocks = saved.map { ChiefBlock($0.kind, text: $0.text, tools: $0.tools) }
        if hasTail { tail = blocks.last }
    }

    func append(_ kind: ChiefBlock.Kind, _ value: String) {
        if kind == .chief, let tail, tail.kind == .chief {
            tail.text.append(value)
        } else if kind == .tools, let tail, tail.kind == .tools {
            tail.tools.append(value)
        } else {
            let block = kind == .tools ? ChiefBlock(kind, tools: [value]) : ChiefBlock(kind, text: value)
            blocks.append(block)
            tail = block
        }
    }

    func endTurn() { tail = nil }

    var hasMessages: Bool { blocks.contains { $0.kind != .notice } }

    func prepend(_ page: ChiefTranscript) {
        // Keep the live tail, including a reply still streaming into it.
        blocks.insert(contentsOf: page.blocks, at: 0)
    }
}

@MainActor
final class ChiefChat: ObservableObject {
    private static let protocolVersion = 3

    struct HistoryFrame: Decodable {
        enum Kind: String, Decodable { case user, text, tool }
        let type: Kind
        let text: String?
        let tool: String?
    }

    struct Event: Decodable {
        enum Kind: String, Decodable {
            case attached, reset, absent, ended, ready, history, user, text, tool, permission, resolved, error, end
            case initialized = "init", caughtUp = "caught_up", takenOver = "taken_over"
        }
        let type: Kind
        var `protocol`: Int?
        var continuedFrom: String?
        var id: String?
        var plan: String?
        var session: String?
        var text: String?
        var tool: String?
        var reason: String?
        var stream: String?
        var seq: Int?
        var through: Int?
        var before: Int?
        var nextBefore: Int?
        var frames: [HistoryFrame]?
        var ready: Bool?
        var busy: Bool?

        func validPayload(resetting: Bool) -> Bool {
            if let seq, seq < 1 { return false }
            let displayEvent = seq != nil || resetting
            switch type {
            case .user, .text: return displayEvent && text != nil
            case .tool: return displayEvent && tool?.isEmpty == false
            case .ready: return displayEvent && session?.isEmpty == false && (before ?? 0) >= 0
            case .history:
                guard seq == nil, !resetting, let before, let nextBefore, nextBefore >= 0, nextBefore < before,
                      let frames, frames.count <= 64 else { return false }
                return frames.allSatisfy { $0.type == .tool ? $0.tool?.isEmpty == false : $0.text != nil }
            case .end: return displayEvent
            // The host can refresh an outstanding request without a new sequence.
            case .permission: return id?.isEmpty == false && tool != nil && text != nil && reason != nil
            case .resolved: return seq != nil && id?.isEmpty == false
            case .initialized: return seq != nil
            case .error: return text != nil
            case .attached, .reset, .absent, .ended, .caughtUp, .takenOver: return seq == nil
            }
        }
    }

    struct Request: Encodable {
        let type: String
        var text: String?
        var files: [ChiefAttachment.Header]?
        var id: String?
        var allow: Bool?
        var before: Int?
    }

    private struct Status: Decodable {
        enum Kind: String, Decodable { case status }
        let type: Kind
        let running: Bool
        let session: String?
        let attached: Bool?
        let stream: String?
        let if_detached: Bool?
    }

    // The cursor always describes the blocks alongside it, including a partially
    // streamed tool group or message. An earlier history page has its own cursor.
    private struct Cursor: Codable {
        var stream: String?
        var session: String?
        var sequence = 0
        var historyBefore: Int?
        var prefixCount = 0
        var continued = false
        var sawUpgradeEnd = false
    }

    private struct Archive: Codable {
        let cursor: Cursor
        let blocks: [ChiefBlock.Saved]
        let hasTail: Bool

        func matches(_ session: String?) -> Bool {
            guard let session, UUID(uuidString: session) != nil, session == cursor.session,
                  let stream = cursor.stream, UUID(uuidString: stream) != nil else { return false }
            return cursor.sequence >= 0 && (cursor.historyBefore ?? 0) >= 0
                && (0...blocks.count).contains(cursor.prefixCount)
                && (!hasTail || blocks.count > cursor.prefixCount)
        }
    }

    @Published private(set) var transcript = ChiefTranscript()
    @Published private(set) var pending: [Event] = []
    @Published private(set) var running = false
    @Published private(set) var ready = false
    @Published private(set) var busy = false
    @Published private(set) var loadingHistory = false
    @Published private(set) var lastUpdated: Date?
    private var cursor = Cursor()
    var hasEarlier: Bool { (cursor.historyBefore ?? 0) > 0 }
    var session: String? { cursor.session }
    private var pendingSave: Task<Void, Never>?
    @Published var draft = ""
    @Published private(set) var attachments: [ChiefAttachment] = []
    @Published private(set) var preparing = false
    @Published private var uploadDraft: String?
    var uploading: Bool { uploadDraft != nil }
    @Published var attachmentError: String?
    @Published var confirmNew = false
    @Published var confirmStop = false
    @Published private(set) var stopping = false
    @Published private(set) var takenOver = false
    @Published private(set) var noConversation = false
    private var startAfterStop = false
    private var visible = false
    private var opening = false  // One explicit navigation, never carried into a retry.
    private var blocked = false
    private var requestedCursor = false
    private var ifDetached = false
    private var stoppedSession: String?
    private var lookup: Task<Void, Never>?
    private let makeProcess: (Connection, [String]) throws -> Process
    let connection: Connection
    @Published private(set) var connectionFailure: ReadFailure?
    private let defaults: UserDefaults
    private let store: ReadStore?
    private var process: Process?
    private var input: FileHandle?
    private var attached = false
    private var unacknowledged: String?
    private var caughtUp = false
    private var subscribed = false
    private var replacement: ChiefTranscript?
    private var priorCursor: Cursor?
    private var resetting = false
    private var retry: Task<Void, Never>?
    private var keepalive: Task<Void, Never>?
    private var delay = 1
    private let writes = DispatchQueue(label: "sm.chief.stdin")

    init(_ connection: Connection, defaults: UserDefaults, store: ReadStore? = nil,
         makeProcess: @escaping (Connection, [String]) throws -> Process) {
        self.connection = connection
        self.defaults = defaults
        self.store = store
        self.makeProcess = makeProcess
        restoreTranscript()
    }

    private func restoreTranscript() {
        let savedID = defaults.string(forKey: connection.chiefSessionKey)
        guard !running, let store, lastUpdated == nil || session != savedID else { return }
        if let saved: SavedRead<Archive> = store.load(.chief, for: connection, valid: { $0.matches(savedID) }) {
            cursor = saved.value.cursor
            transcript = ChiefTranscript(saved: saved.value.blocks, hasTail: saved.value.hasTail)
            lastUpdated = saved.fetchedAt
        } else if lastUpdated != nil {
            clearTranscript()
        }
    }

    private func clearTranscript() {
        stoppedSession = nil
        cursor = Cursor()
        lastUpdated = nil
        transcript = ChiefTranscript()
        loadingHistory = false
    }

    // Persist only redacted display data. Drafts, file bytes and permission
    // controls stay in memory. Coalesce text deltas during a long response.
    private func saveTranscript(streaming: Bool = false) {
        guard replacement == nil, let session, UUID(uuidString: session) != nil else { return }
        if defaults.string(forKey: connection.chiefSessionKey) != session {
            store?.remove(.chief, for: connection)
            defaults.set(session, forKey: connection.chiefSessionKey)
        }
        if streaming {
            guard pendingSave == nil else { return }
            pendingSave = Task {
                do { try await Task.sleep(for: .milliseconds(500)) } catch { return }
                saveTranscript()
            }
            return
        }
        pendingSave?.cancel()
        pendingSave = nil
        lastUpdated = Date()
        guard let store, let lastUpdated else { return }
        let archive = Archive(cursor: cursor, blocks: transcript.blocks.map(\.saved), hasTail: transcript.hasTail)
        guard archive.matches(session) else { return }
        store.save(SavedRead(archive, at: lastUpdated), as: .chief, for: connection)
    }

    func discuss(_ packet: Packet) {
        guard packet.canDiscuss else { return }
        let title = packet.title.split(whereSeparator: \.isNewline).joined(separator: " ")
        discuss("Let’s discuss packet \(packet.handle ?? packet.id) · \(title)")
    }

    func discuss(_ line: String) {
        if !draft.contains(line) {
            draft += (draft.isEmpty ? "" : "\n\n") + line
        }
        reattach()
    }

    func startNewConversation() {
        guard !takenOver else { return }
        if running {
            guard ready else { return }
            startAfterStop = true
            stop()
            return
        }
        visible = true
        ifDetached = false
        blocked = false
        defaults.removeObject(forKey: connection.chiefSessionKey)
        store?.remove(.chief, for: connection)
        clearTranscript()
        connect(["--attach"])
    }

    // Only explicitly choosing Chief or Discuss can authorize a resume. A launch,
    // restored destination, path change or transport retry can only reattach.
    func reattach() {
        visible = true
        guard !running || retry != nil || (lookup != nil && !opening) else { return }
        restoreTranscript()
        blocked = false
        ifDetached = false
        takenOver = false
        if let stoppedSession {
            self.stoppedSession = nil
            resume(stoppedSession)
        } else {
            opening = true
            discover()
        }
    }

    func activate() {
        visible = true
        guard !running || retry != nil else { return }
        restoreTranscript()
        automatic()
    }

    func wake() {
        guard visible else { return }
        automatic()
    }

    func sleep() {
        if stopping { detach() }
        else { closeRelay() }
    }

    private func automatic() {
        guard visible, !blocked, !takenOver, stoppedSession == nil, !stopping else { return }
        opening = false
        findConversation(automatic: true)
    }

    private func discover(stream: String? = nil, fromStart: Bool = false) {
        let target = fromStart ? nil : stream ?? cursor.stream
        let after = target != nil && target == cursor.stream ? cursor.sequence : 0
        var args = ["--reattach", "--after", String(after)]
        if let target { args += ["--stream", target] }
        if ifDetached { args.append("--if-detached") }
        connect(args)
    }

    private func findConversation(automatic: Bool) {
        closeRelay()
        running = true
        lookup = Task {
            do {
                try Task.checkCancellation()
                let ssh = try makeProcess(connection, ["--status"])
                let status = try await SSHRead(kind: "chief-host", connection: connection).run(ssh, timeout: 30) {
                    try JSONDecoder().decode(Status.self, from: $0)
                }
                try Task.checkCancellation()
                lookup = nil
                connectionFailure = nil
                opening = false
                if status.running {
                    // A just-closed SSH relay can still be draining. Wait for it
                    // to detach instead of taking another client's conversation.
                    if automatic && status.attached != false {
                        retryLater()
                    } else {
                        ifDetached = automatic && status.if_detached == true
                        discover(stream: status.stream)
                    }
                } else if automatic {
                    running = false
                    noConversation = defaults.string(forKey: connection.chiefSessionKey) == nil && status.session == nil
                } else {
                    let saved = defaults.string(forKey: connection.chiefSessionKey)
                        .flatMap(UUID.init(uuidString:))
                    guard let id = saved?.uuidString.lowercased() ?? status.session else {
                        detach()
                        noConversation = true
                        return
                    }
                    resume(id)
                }
            } catch {
                guard !Task.isCancelled else { return }
                opening = false
                connectionFailure = ReadFailure(error)
                retryLater()
            }
        }
    }

    private func resume(_ id: String) {
        guard UUID(uuidString: id) != nil else {
            detach()
            line("Could not identify the last conversation on the chief host.")
            return
        }
        connect(["--attach", "--resume", id], resuming: id)
    }

    private func connect(_ arguments: [String], resuming id: String? = nil, handover: Bool = false) {
        closeRelay()
        requestedCursor = arguments.contains("--stream")
        noConversation = false
        do {
            let ssh = try makeProcess(connection, arguments + ["--keepalive"])
            let stdin = Pipe()
            let stdout = Pipe()
            ssh.standardInput = stdin
            ssh.standardOutput = stdout
            ssh.standardError = FileHandle.nullDevice
            try ssh.run()
            process = ssh
            input = stdin.fileHandleForWriting
            _ = fcntl(stdin.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1)
            running = true
            takenOver = false
            keepalive = Task {
                while !Task.isCancelled {
                    do { try await Task.sleep(for: .seconds(15)) } catch { return }
                    guard process === ssh else { return }
                    write(Data([10]))
                }
            }
            Task.detached {
                var data = Data()
                let decoder = JSONDecoder()
                decoder.keyDecodingStrategy = .convertFromSnakeCase
                var handshakeComplete = false
                do {
                    for try await byte in stdout.fileHandleForReading.bytes {
                        if byte == 10 {
                            guard let event = try? decoder.decode(Event.self, from: data),
                                  id == nil || event.session == nil || event.session == id else {
                                await self.incompatible(ssh)
                                return
                            }
                            if event.type == .caughtUp { handshakeComplete = true }
                            guard await self.receive(event, from: ssh, handover: handover) else { return }
                            data.removeAll(keepingCapacity: true)
                        } else {
                            if data.count >= 1024 * 1024 - 1 {
                                await self.incompatible(ssh)
                                return
                            }
                            data.append(byte)
                        }
                    }
                    if !handshakeComplete {
                        // A relay rejecting the command can exit without a frame.
                        // SSH itself returns 255 on transport failure.
                        ssh.waitUntilExit()
                        if ssh.terminationReason == .exit && ssh.terminationStatus != 255 {
                            await self.incompatible(ssh)
                            return
                        }
                    }
                } catch { } // A lost connection can end partway through a frame.
                await self.lost(ssh)
            }
        } catch {
            connectionFailure = ReadFailure(error)
            retryLater()
        }
    }

    private func incompatible(_ ssh: Process) {
        guard process === ssh else { return }
        MiniContact.ssh.record(connection, reached: true)
        blocked = true
        detach()
        line("Incompatible chief host protocol. Update the app and sm on the mini.")
    }

    private func lost(_ ssh: Process) {
        guard process === ssh else { return }
        MiniContact.ssh.record(connection, reached: false)
        connectionFailure = ReadFailure(TransportFailure(detail: "Chief relay closed without a reply."))
        retryLater()
    }

    private func retryLater() {
        guard !stopping else { detach(); return }
        closeRelay()
        opening = false
        running = true
        retry = Task { [delay] in
            do { try await Task.sleep(for: .seconds(delay)) } catch { return }
            automatic()
        }
        delay = min(15, delay * 2)
    }

    private func closeRelay() {
        if pendingSave != nil { saveTranscript() }
        if let priorCursor {
            cursor = priorCursor
            self.priorCursor = nil
            replacement = nil
            loadingHistory = false
        }
        resetting = false
        if let unacknowledged {
            if draft.isEmpty { draft = unacknowledged }
            self.unacknowledged = nil
            attachmentError = "Message delivery is uncertain. Check the chat before sending again."
        }
        recoverUpload()
        lookup?.cancel()
        lookup = nil
        retry?.cancel()
        retry = nil
        keepalive?.cancel()
        keepalive = nil
        if let input { writes.async { try? input.close() } }
        if let ssh = process {
            DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
                if ssh.isRunning { ssh.terminate() }
            }
        }
        process = nil
        input = nil
        ready = false
        attached = false
        caughtUp = false
        subscribed = false
        confirmNew = false
        confirmStop = false
        pending = []
    }

    func detach() {
        connectionFailure = nil
        if stopping { stoppedSession = session }
        closeRelay()
        visible = false
        opening = false
        running = false
        stopping = false
        startAfterStop = false
        busy = false
        delay = 1
    }

    private func recoverUpload() {
        guard uploading else { return }
        uploadDraft = nil
        attachmentError = "The chief didn’t confirm this upload. Check the chat before sending again."
    }

    func requestStop() {
        if busy { confirmStop = true } else { stop() }
    }

    func stop() {
        guard ready, !stopping else { return }
        stopping = true
        blocked = true
        ready = false
        send(Request(type: "stop"))
    }

    // Keep showing the committed screen until its replacement has caught up.
    // A failed handshake, partial reset or lost history page rolls back the cursor.
    private func replace(with next: Cursor, prefix: ArraySlice<ChiefBlock> = []) {
        if priorCursor == nil { priorCursor = cursor }
        cursor = next
        replacement = ChiefTranscript(prefix: prefix)
        loadingHistory = false
    }

    private var display: ChiefTranscript { replacement ?? transcript }

    private func line(_ text: String) {
        // Diagnostic text from older relays can include internal identifiers.
        display.append(.notice, text.replacingOccurrences(
            of: #"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b"#,
            with: "[hidden]", options: .regularExpression))
    }

    private func receive(_ event: Event, from ssh: Process, handover: Bool) -> Bool {
        guard process === ssh else { return false }
        MiniContact.ssh.record(connection, reached: true)
        if connectionFailure != nil { connectionFailure = nil }
        guard event.protocol == nil || event.protocol == Self.protocolVersion,
              event.validPayload(resetting: resetting),
              attached || [.attached, .absent, .error].contains(event.type) else {
            incompatible(ssh)
            return false
        }
        if let seq = event.seq {
            if !resetting, seq <= cursor.sequence { return true }
            // A reset's first numbered frame follows its unnumbered replay.
            guard (resetting && cursor.sequence == 0) || seq - 1 == cursor.sequence else {
                if !caughtUp && requestedCursor && !handover {
                    discover(fromStart: true)
                } else {
                    incompatible(ssh)
                }
                return false
            }
            cursor.sequence = seq
        }
        if !busy, [.user, .text, .tool, .permission].contains(event.type) { busy = true }
        switch event.type {
        case .attached:
            opening = false
            stoppedSession = nil
            guard event.protocol == Self.protocolVersion, !attached, let next = event.stream, !next.isEmpty else {
                incompatible(ssh)
                return false
            }
            let confirmed = cursor.stream != nil && next != cursor.stream && event.continuedFrom == cursor.stream
                && session != nil && event.session == session && UUID(uuidString: next) != nil
            if handover && !confirmed {
                incompatible(ssh)
                return false
            }
            if next != cursor.stream || !requestedCursor {
                var start = Cursor(stream: next, session: event.session)
                // Without the final end frame there can be a gap between the
                // cached cursor and the upgrade. Reload that launch from history.
                if confirmed, cursor.sawUpgradeEnd {
                    start.continued = true
                    start.prefixCount = transcript.blocks.count
                    if transcript.hasMessages { start.historyBefore = cursor.historyBefore }
                    replace(with: start, prefix: transcript.blocks[...])
                } else {
                    replace(with: start)
                }
            } else if let id = event.session {
                guard session == nil || session == id else {
                    incompatible(ssh)
                    return false
                }
                cursor.session = id
            }
            attached = true
        case .reset:
            guard !caughtUp, !resetting else {
                incompatible(ssh)
                return false
            }
            var start = cursor
            start.sequence = 0
            replace(with: start, prefix: display.blocks.prefix(start.prefixCount))
            resetting = true
            pending = []
        case .caughtUp:
            guard !caughtUp, let through = event.through, through >= 0,
                  let working = event.busy, let available = event.ready,
                  (resetting && cursor.sequence == 0) || through == cursor.sequence,
                  event.session == nil || session == nil || event.session == session else {
                incompatible(ssh)
                return false
            }
            resetting = false
            cursor.sequence = through
            cursor.session = event.session ?? session
            busy = working
            caughtUp = true
            delay = 1
            subscribed = available
        case .absent, .ended, .takenOver:
            let upgrade = event.reason == "upgrade" && event.stream == cursor.stream
                && event.session == session && session != nil && cursor.stream != nil
            if event.type == .absent, opening, !stopping, !handover {
                if upgrade, let stream = cursor.stream, let id = session,
                   UUID(uuidString: stream) != nil, UUID(uuidString: id) != nil {
                    opening = false
                    connect(["--attach", "--resume", id, "--stream", stream], resuming: id, handover: true)
                } else if requestedCursor, event.stream == nil {
                    discover(fromStart: true)
                } else if event.reason == nil {
                    findConversation(automatic: false)
                } else {
                    detach()
                }
                return false
            }
            if event.type == .absent, requestedCursor, event.stream == nil, event.reason == nil,
               !handover, !stopping {
                // The host changed between status and reattach. Recheck ownership.
                retryLater()
                return false
            }
            if event.type == .ended, upgrade, caughtUp, !stopping {
                cursor.sawUpgradeEnd = true
                saveTranscript()
            }
            // Only the host's final acknowledgement authorizes the fresh
            // launch. A takeover, lost relay or navigation cancels the request.
            let restart = startAfterStop && event.type == .ended
            let wasVisible = visible
            detach()
            visible = wasVisible
            if restart {
                startNewConversation()
                return false
            }
            takenOver = event.type == .takenOver || event.reason == "attached"
            if !upgrade, let text = event.text { line(text) }
            return false
        case .ready:
            guard let id = event.session, session == nil || id == session else {
                incompatible(ssh)
                return false
            }
            cursor.session = id
            subscribed = true
            if !cursor.continued { line("Connected · " + (event.plan ?? "Claude")) }
            // The successor's end includes the previous live stream. Avoid
            // asking for turns already displayed in the retained prefix.
            let end = event.before ?? 0
            if cursor.historyBefore == nil { cursor.historyBefore = end }
            if let before = cursor.historyBefore, before > end {
                cursor.historyBefore = 0
                loadingHistory = false
            }
        case .history:
            guard caughtUp, loadingHistory, event.before == cursor.historyBefore, let frames = event.frames else {
                incompatible(ssh)
                return false
            }
            let page = ChiefTranscript()
            for frame in frames {
                switch frame.type {
                case .user: page.append(.user, frame.text ?? "")
                case .text: page.append(.chief, frame.text ?? "")
                case .tool: page.append(.tools, frame.tool ?? "")
                }
            }
            cursor.historyBefore = event.nextBefore
            loadingHistory = false
            cursor.prefixCount += page.blocks.count
            if frames.isEmpty { loadEarlier() }
            else { display.prepend(page) }
        case .initialized: break
        case .user:
            if let uploadDraft {
                // Discuss can append a new question while the editor is locked.
                if draft == uploadDraft { draft = "" }
                else if !uploadDraft.isEmpty, draft.hasPrefix(uploadDraft + "\n\n") {
                    draft.removeFirst((uploadDraft + "\n\n").count)
                }
                self.uploadDraft = nil
                attachments.removeAll()
            }
            unacknowledged = nil
            display.append(.user, event.text ?? "")
        case .text:
            display.append(.chief, event.text ?? "")
        case .tool:
            display.append(.tools, event.tool ?? "")
        case .permission:
            if !pending.contains(where: { $0.id == event.id }) { pending.append(event) }
        case .resolved: pending.removeAll { $0.id == event.id }
        case .error:
            if event.seq == nil && !resetting {
                if !attached, requestedCursor, !handover, event.text == "Invalid chief host session cursor." {
                    discover(fromStart: true)
                } else {
                    detach()
                    line(event.text ?? "Chief host error.")
                }
                return false
            }
            if let working = event.busy {
                busy = working
                uploadDraft = nil
            }
            line(event.text ?? "Chief host error.")
        case .end:
            display.endTurn()
            pending = []
            busy = false
        }
        guard caughtUp else { return true }
        // Wait for both subscription and replay. A lost page is retried with
        // its uncommitted cursor even if a turn arrived in the meantime.
        if subscribed, event.type == .ready || event.type == .caughtUp, loadingHistory || !display.hasMessages {
            loadingHistory = false
            loadEarlier()
        }
        if let replacement {
            if transcript.hasMessages, !replacement.hasMessages, !subscribed || loadingHistory { return true }
            transcript = replacement
            self.replacement = nil
            priorCursor = nil
        }
        if subscribed && !stopping && !ready { ready = true }
        saveTranscript(streaming: event.type == .text || event.type == .tool)
        return true
    }

    func loadEarlier() {
        guard caughtUp, subscribed, !stopping, hasEarlier, !loadingHistory else { return }
        loadingHistory = true
        send(Request(type: "history", before: cursor.historyBefore))
    }

    private func write(_ data: Data, files: [Data] = []) {
        guard let input, let ssh = process else { return }
        writes.async {
            do {
                try input.write(contentsOf: data)
                // A single queue entry keeps keepalives and commands out of the payload.
                for file in files { try input.write(contentsOf: file) }
            } catch {
                Task { @MainActor in self.lost(ssh) }
            }
        }
    }

    private func send(_ request: Request) {
        guard let data = try? JSONEncoder().encode(request) else { return }
        write(data + Data([10]))
    }

    func attach(_ sources: [ChiefAttachment.Source]) {
        guard !uploading, !sources.isEmpty else { return }
        guard !preparing else {
            attachmentError = "Wait for the current files to load, then attach more."
            return
        }
        guard sources.count + attachments.count <= ChiefAttachment.maxFiles else {
            attachmentError = "Attach up to 10 files per message."
            return
        }
        attachmentError = nil
        preparing = true
        let available = ChiefAttachment.totalLimit - attachments.reduce(0) { $0 + $1.data.count }
        Task {
            defer { preparing = false }
            do {
                let additions = try await Task.detached {
                    var remaining = available
                    return try sources.map { source in
                        let file = try ChiefAttachment(source, remaining: remaining)
                        remaining -= file.data.count
                        return file
                    }
                }.value
                attachments.append(contentsOf: additions)
            } catch {
                attachmentError = error.localizedDescription
            }
        }
    }

    func removeAttachment(_ id: UUID) {
        guard !uploading else { return }
        attachments.removeAll { $0.id == id }
        attachmentError = nil
    }

    var canSubmit: Bool {
        ready && !busy && !preparing && !uploading &&
            (!attachments.isEmpty || !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
    }

    func submit() {
        guard canSubmit else { return }
        let hasFiles = !attachments.isEmpty
        let request = Request(type: hasFiles ? "upload" : "message", text: draft,
                              files: hasFiles ? attachments.map(\.header) : nil)
        let limit = 1024 * 1024 - (hasFiles ? 4096 : 128)
        guard let data = try? JSONEncoder().encode(request), data.count < limit else {
            line("Message exceeds the 1 MiB limit.")
            return
        }
        busy = true
        attachmentError = nil
        if hasFiles {
            // Leave the bytes and text in the composer until the host echoes acceptance.
            uploadDraft = draft
            write(data + Data([10]), files: attachments.map(\.data))
            return
        }
        // Only the host's redacted user event enters the transcript, even after a lost acknowledgement.
        unacknowledged = draft
        write(data + Data([10]))
        draft = ""
    }

    func answer(_ event: Event, allow: Bool) {
        guard ready, let id = event.id, pending.contains(where: { $0.id == id }) else { return }
        pending.removeAll { $0.id == id }
        send(Request(type: "permission", id: id, allow: allow))
    }

    func interrupt() { if ready && busy { send(Request(type: "interrupt")) } }

    var stateLabel: String {
        if stopping { return "Stopping…" }
        if noConversation { return "No previous conversation" }
        if !running {
            if takenOver { return "Connected elsewhere" }
            return stoppedSession == nil ? "Open Chief (⌘1) to resume" : "Stopped · Open Chief (⌘1) to resume"
        }
        if !ready { return "Connecting…" }
        if uploading { return "Uploading…" }
        return busy ? "Working…" : "Ready"
    }
}

// Only user-initiated scrolling changes whether we follow. In particular,
// AppKit doesn't send didLiveScroll when a reply grows or the pane shrinks.
private struct ChiefScrollObserver: NSViewRepresentable {
    @Binding var following: Bool

    final class Probe: NSView {
        var following: Binding<Bool> = .constant(true)

        @objc func scrolled(_ notification: Notification) {
            guard let scroll = enclosingScrollView, notification.object as? NSScrollView === scroll else { return }
            let clip = scroll.contentView
            let gap = clip.isFlipped
                ? clip.documentRect.maxY - clip.bounds.maxY
                : clip.bounds.minY - clip.documentRect.minY
            let atBottom = gap <= 1
            if following.wrappedValue != atBottom { following.wrappedValue = atBottom }
        }
    }

    func makeNSView(context: Context) -> Probe {
        let probe = Probe()
        NotificationCenter.default.addObserver(probe, selector: #selector(Probe.scrolled(_:)),
                                               name: NSScrollView.didLiveScrollNotification, object: nil)
        return probe
    }

    func updateNSView(_ probe: Probe, context: Context) {
        probe.following = $following
    }
}

private struct ChiefTranscriptView: View {
    @ObservedObject var chat: ChiefChat
    @ObservedObject var transcript: ChiefTranscript
    @ViewState private var visibleBlock: ChiefBlock.ID?
    @ViewState private var atTop = true
    @ViewState private var following: Bool

    init(chat: ChiefChat, transcript: ChiefTranscript) {
        self.chat = chat
        self.transcript = transcript
        _visibleBlock = ViewState(initialValue: transcript.readingBlock)
        _following = ViewState(initialValue: transcript.readingBlock == nil)
    }

    var body: some View {
        ScrollView {
            // Keep the paging control outside the targets so the first
            // visible message stays anchored even at the very top.
            if chat.hasEarlier {
                Button(chat.loadingHistory ? "Loading…" : "Load earlier messages") { chat.loadEarlier() }
                    .buttonStyle(.link).disabled(!chat.ready || chat.loadingHistory)
                    .padding(.bottom, 14)
            }
            LazyVStack(alignment: .leading, spacing: 14) {
                ForEach(transcript.blocks) { block in
                    ChiefBlockView(block: block)
                }
            }
            .scrollTargetLayout()
            .background(ChiefScrollObserver(following: $following))
            .onGeometryChange(for: Bool.self) { geometry in
                (geometry.bounds(of: .scrollView)?.minY ?? 0) <= 1
            } action: { reachedTop in
                if reachedTop && !atTop { chat.loadEarlier() }
                atTop = reachedTop
            }
        }
        // Anchor size changes during layout, including wrapping inside a
        // single block. Keep the top visible ID for paging and restoration.
        .defaultScrollAnchor(following ? .bottom : nil)
        .scrollPosition(id: $visibleBlock, anchor: .top)
        .onDisappear { transcript.readingBlock = following ? nil : visibleBlock }
    }
}

private struct ChiefBlockView: View {
    @ObservedObject var block: ChiefBlock

    var body: some View {
        switch block.kind {
        case .user, .chief:
            VStack(alignment: .leading, spacing: 5) {
                Text(block.kind == .user ? "You" : "Chief")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(block.kind == .user ? Color.secondary : Color.accentColor)
                Markdown(block.text)
            }
        case .tools:
            DisclosureGroup {
                ForEach(block.tools.indices, id: \.self) { index in
                    Text(verbatim: block.tools[index])
                        .font(.caption.monospaced()).textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
            } label: {
                Text(verbatim: block.toolSummary).lineLimit(1).font(.callout)
            }.foregroundStyle(.secondary)
        case .notice:
            Text(verbatim: block.text).font(.callout).foregroundStyle(.secondary).textSelection(.enabled)
        }
    }
}

private final class ChiefDraftView: NSTextView {
    var onEdit: (String) -> Void = { _ in }
    var onSubmit: () -> Void = {}
    var onAttach: ([ChiefAttachment.Source]) -> Void = { _ in }

    override var readablePasteboardTypes: [NSPasteboard.PasteboardType] {
        ChiefAttachment.pasteTypes + super.readablePasteboardTypes
    }

    override var acceptableDragTypes: [NSPasteboard.PasteboardType] {
        ChiefAttachment.pasteTypes + super.acceptableDragTypes
    }

    // Keep normal text insertion, selection and undo entirely with the plain-text editor.
    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
        if let items = sender.draggingPasteboard.pasteboardItems, readAttachments(items) { return true }
        return super.performDragOperation(sender)
    }

    override func readSelection(from board: NSPasteboard, type: NSPasteboard.PasteboardType) -> Bool {
        if let items = board.pasteboardItems, readAttachments(items) { return true }
        return super.readSelection(from: board, type: type)
    }

    func readAttachments(_ items: [NSPasteboardItem]) -> Bool {
        guard isEditable else { return false }
        let sources = ChiefAttachment.sources(from: items)
        guard !sources.isEmpty else { return false }
        onAttach(sources)
        return true
    }

    override func didChangeText() {
        super.didChangeText()
        onEdit(string)
    }

    override func insertTab(_ sender: Any?) { window?.selectNextKeyView(self) }
    override func insertBacktab(_ sender: Any?) { window?.selectPreviousKeyView(self) }

    override func keyDown(with event: NSEvent) {
        // Let the input method consume Return while choosing a candidate.
        guard !hasMarkedText(), event.keyCode == kVK_Return || event.keyCode == kVK_ANSI_KeypadEnter else {
            super.keyDown(with: event)
            return
        }
        switch event.modifierFlags.intersection([.shift, .option, .command, .control]) {
        case []: onSubmit()
        case .shift, .option: insertNewline(nil)
        default: super.keyDown(with: event)
        }
    }
}

private struct ChiefDraftField: NSViewRepresentable {
    @Binding var text: String
    let heightLimit: CGFloat
    let submit: () -> Void
    let attach: ([ChiefAttachment.Source]) -> Void

    private static let font = NSFont.systemFont(ofSize: NSFont.systemFontSize)

    func makeNSView(context: Context) -> NSScrollView {
        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.drawsBackground = false

        let editor = ChiefDraftView(frame: scroll.contentView.bounds)
        editor.isRichText = false
        editor.importsGraphics = false
        editor.smartInsertDeleteEnabled = false
        editor.allowsUndo = true
        editor.font = Self.font
        editor.drawsBackground = false
        editor.isVerticallyResizable = true
        editor.isHorizontallyResizable = false
        editor.autoresizingMask = [.width]
        editor.textContainer?.widthTracksTextView = true
        editor.setAccessibilityLabel("Message the chief")
        scroll.documentView = editor
        return scroll
    }

    func updateNSView(_ scroll: NSScrollView, context: Context) {
        let editor = scroll.documentView as! ChiefDraftView
        editor.onEdit = { text = $0 }
        editor.onSubmit = submit
        editor.onAttach = attach
        if editor.isEditable != context.environment.isEnabled {
            editor.isEditable = context.environment.isEnabled
        }
        // Model changes clear a sent draft or restore an unacknowledged one.
        // Never replace the selection or marked text on ordinary view updates.
        if editor.string != text && !editor.hasMarkedText() {
            editor.undoManager?.removeAllActions(withTarget: editor)
            editor.string = text
            editor.scrollRangeToVisible(editor.selectedRange())
        }
    }

    func sizeThatFits(_ proposal: ProposedViewSize, nsView: NSScrollView, context: Context) -> CGSize? {
        guard let width = proposal.width, width.isFinite else { return nil }
        let layout = NSLayoutManager()
        let line = layout.defaultLineHeight(for: Self.font)
        let cap = max(line, min(15 * line, heightLimit))
        if text.isEmpty || width == 0 { return CGSize(width: width, height: line) }

        // SwiftUI probes multiple widths. Measure without reflowing the live editor.
        let storage = NSTextStorage(string: text, attributes: [.font: Self.font])
        let container = NSTextContainer(size: CGSize(width: width, height: .greatestFiniteMagnitude))
        layout.addTextContainer(container)
        storage.addLayoutManager(layout)
        layout.ensureLayout(forBoundingRect: CGRect(x: 0, y: 0, width: width, height: cap), in: container)
        // The empty line after a final newline has no glyphs.
        let bottom = max(layout.usedRect(for: container).maxY, layout.extraLineFragmentRect.maxY)
        return CGSize(width: width, height: min(cap, max(line, ceil(bottom))))
    }
}

private struct ChiefComposer: View {
    @ObservedObject var chat: ChiefChat
    let heightLimit: CGFloat

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !chat.ready {
                Text("Sending is unavailable until the chief is ready.").font(.caption).foregroundStyle(.secondary)
            }
            if !chat.attachments.isEmpty {
                ChiefAttachmentStrip(chat: chat)
            }
            if let error = chat.attachmentError {
                HStack {
                    Text(verbatim: error).font(.callout).foregroundStyle(.red)
                    Button("Dismiss") { chat.attachmentError = nil }.buttonStyle(.link)
                }
            }
            HStack(alignment: .bottom) {
                Button {
                    let panel = NSOpenPanel()
                    panel.allowsMultipleSelection = true
                    panel.canChooseDirectories = false
                    panel.prompt = "Attach"
                    panel.begin { result in
                        if result == .OK { chat.attach(panel.urls.map(ChiefAttachment.Source.file)) }
                    }
                } label: {
                    if chat.preparing {
                        ProgressView().controlSize(.small)
                    } else {
                        Image(systemName: "paperclip")
                    }
                }
                .disabled(chat.preparing).help("Attach files or images").accessibilityLabel("Attach files")
                ChiefDraftField(text: $chat.draft, heightLimit: heightLimit, submit: chat.submit, attach: chat.attach)
                    .overlay(alignment: .topLeading) {
                        if chat.draft.isEmpty {
                            Text("Message the chief").foregroundStyle(.placeholder)
                                .padding(.leading, 5).allowsHitTesting(false).accessibilityHidden(true)
                        }
                    }
                    .padding(.vertical, 4)
                    .background(.background, in: RoundedRectangle(cornerRadius: 5))
                    .overlay(RoundedRectangle(cornerRadius: 5).stroke(.separator).allowsHitTesting(false))
                Button("Send") { chat.submit() }.disabled(!chat.canSubmit)
            }
        }
        .disabled(chat.uploading)
    }
}

// Keep Chief at one structural position across Work, ⌘1 and resizes. Only
// removing that pane ends its relay. Packet selection belongs to Work alone.
struct WorkspacePanes<Content: View>: View {
    let chat: ChiefChat?
    let fullChat: Bool
    let close: () -> Void
    @ViewBuilder let content: () -> Content

    var body: some View {
        GeometryReader { geometry in
            let stacked = geometry.size.width < 720
            let layout = stacked ? AnyLayout(VStackLayout(spacing: 0)) : AnyLayout(HStackLayout(spacing: 0))
            layout {
                if !fullChat {
                    content()
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .frame(height: stacked && chat != nil ? geometry.size.height * 0.4 : nil)
                }
                if chat != nil && !fullChat { Divider() }
                if let chat {
                    ChiefView(chat: chat, close: fullChat ? nil : close)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .onDisappear { chat.detach() }
                }
            }
        }
    }
}

struct ChiefView: View {
    @ObservedObject private var contact = MiniContact.ssh
    @ViewState private var height: CGFloat = .infinity
    @ObservedObject var chat: ChiefChat
    var close: (() -> Void)? = nil

    var body: some View {
        let approving = chat.ready && !chat.pending.isEmpty
        VStack(spacing: 10) {
            HStack {
                if close != nil { Text("Chief").font(.headline) }
                if chat.ready && chat.busy { ProgressView().controlSize(.small) }
                VStack(alignment: .leading, spacing: 2) {
                    if chat.ready || !chat.running || chat.stopping || chat.lastUpdated == nil {
                        Text(chat.stateLabel).foregroundStyle(.secondary)
                    }
                    if !chat.ready, let updated = chat.lastUpdated {
                        ReadStatus(updated: updated, unreachable: close == nil && contact.unreachable.contains(chat.connection),
                                   failure: chat.connectionFailure)
                    }
                    if let failure = chat.connectionFailure {
                        ReadProblem(failure: failure, saved: chat.lastUpdated != nil)
                        if chat.lastUpdated == nil { Button("Retry") { chat.wake() } }
                    }
                }
                Spacer()
                if chat.running {
                    Button("Interrupt") { chat.interrupt() }.disabled(!chat.ready || !chat.busy)
                    Button("Stop") { chat.requestStop() }.disabled(!chat.ready)
                } else if chat.noConversation {
                    Button("Start a new conversation") { chat.startNewConversation() }
                }
                if !chat.takenOver && !chat.noConversation {
                    Menu {
                        Button("Start a new conversation…") { chat.confirmNew = true }
                            .disabled(chat.running && !chat.ready)
                    } label: {
                        Label("More", systemImage: "ellipsis.circle")
                    }
                    .menuStyle(.borderlessButton)
                    .labelStyle(.iconOnly).help("More")
                    .fixedSize()
                    .alert("Start a new conversation?", isPresented: $chat.confirmNew) {
                        Button("Start New", role: .destructive) { chat.startNewConversation() }
                        Button("Cancel", role: .cancel) {}
                    } message: {
                        if chat.busy || !chat.pending.isEmpty {
                            Text("The current turn will end and pending permissions will be denied. Chief will start without the context of this conversation.")
                        } else if chat.running {
                            Text("This session will end. Chief will start without the context of this conversation.")
                        } else {
                            Text("Chief will start without the context of this conversation.")
                        }
                    }
                }
                if let close {
                    Button(action: close) { Label("Close Chief", systemImage: "xmark") }
                        .labelStyle(.iconOnly).buttonStyle(.plain).help("Close Chief")
                }
            }
            Divider()
            ChiefTranscriptView(chat: chat, transcript: chat.transcript)
                .id(ObjectIdentifier(chat.transcript))
            if chat.ready, let request = chat.pending.first {
                VStack(alignment: .leading, spacing: 6) {
                    Text(verbatim: request.tool ?? "Permission").bold()
                    ScrollView {
                        Text(verbatim: request.reason ?? "").frame(maxWidth: .infinity, alignment: .leading)
                        Text(verbatim: request.text ?? "").font(.callout.monospaced())
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }.frame(minHeight: 44, maxHeight: 120).textSelection(.enabled)
                    HStack {
                        Spacer()
                        Button("Deny") { chat.answer(request, allow: false) }
                        Button("Allow") { chat.answer(request, allow: true) }
                    }
                }.padding(10).background(.quaternary, in: RoundedRectangle(cornerRadius: 8))
            }
            // In a short stacked pane, leave room to inspect the command.
            // The draft and any attachments stay in the shared model.
            if !approving || height >= 360 {
                ChiefComposer(chat: chat, heightLimit: height * (approving ? 0.2 : 0.4))
            }
        }.padding(.horizontal).padding(.vertical, 10)
        .onAppear { chat.activate() }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            chat.activate()
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.willTerminateNotification)) { _ in
            chat.detach()
            ReadStore.shared.flush()
        }
        .onGeometryChange(for: CGFloat.self) { $0.size.height } action: { height = $0 }
        .alert("Stop this Chief session?", isPresented: $chat.confirmStop) {
            Button("Stop", role: .destructive) { chat.stop() }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("The current turn will end and pending permissions will be denied.")
        }
    }
}
