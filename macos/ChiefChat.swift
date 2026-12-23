import Carbon.HIToolbox
import Combine
import SwiftUI

// Only the visible chat view owns a stream. The app keeps drafts across connection and view changes.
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
        var deliberateStop: Bool?
        var id: String?
        var plan: String?
        var session: String?
        var text: String?
        var tool: String?
        var reason: String?
        var stream: String?
        var lease: String?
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

    struct Status: Decodable {
        enum Kind: String, Decodable { case status }
        let type: Kind
        let running: Bool
        let session: String?
        let attached: Bool?
        let stream: String?
        let if_detached: Bool?
        let owner: String?
        let deliberate_stop: Bool?
        let restarting: Bool?
        let reason: String?
        let text: String?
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
    private var foreground = true
    private var sleeping = false
    @Published private var resuming = false
    @Published private var pauseReason: String?
    private var resumeAttempts = 0
    private var readySince: ContinuousClock.Instant?
    private var lastResumeError: String?
    private var waitingForDetach = false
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

    private let transport = ReadTransport.shared
    private var accessChanges: AnyCancellable?
    @Published private(set) var usingService = false
    @Published private(set) var serviceProblem: String?
    private var channel: ClientChat?
    private var history: Task<Void, Never>?
    private var renewal: Task<Void, Never>?
    private var delivery: Task<Void, Never>?
    private var receiptFile: URL?
    private var sentDraft: (receipt: Data, text: String, files: [UUID])?
    @Published private(set) var outstanding: ClientChat.Pending?
    @Published private(set) var deliveryProblem: String?
    @Published private(set) var reviewReceipt = false
    private var endedWhileStopping: Event?
    var canControl: Bool { ready && serviceProblem == nil && outstanding == nil }

    init(_ connection: Connection, defaults: UserDefaults, store: ReadStore? = nil,
         makeProcess: @escaping (Connection, [String]) throws -> Process) {
        self.connection = connection
        self.defaults = defaults
        self.store = store
        self.makeProcess = makeProcess
        restoreTranscript()
        accessChanges = transport.chatChanged.sink { [weak self] in self?.changeRoute() }
        changeRoute()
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
        guard !takenOver, serviceProblem == nil, outstanding == nil else { return }
        if running {
            guard ready else { return }
            startAfterStop = true
            stop()
            if !stopping { startAfterStop = false }
            return
        }
        visible = true
        resetAttempts()
        ifDetached = false
        blocked = false
        if usingService {
            openService(.start)
            return
        }
        defaults.removeObject(forKey: connection.chiefSessionKey)
        store?.remove(.chief, for: connection)
        clearTranscript()
        connect(["--attach"])
    }

    // Explicit navigation and the in-chat controls can reclaim another device's session.
    func reattach() {
        visible = true
        if ready {
            interact()
            return
        }
        guard !running || retry != nil || (lookup != nil && !opening && !attached) else { return }
        restoreTranscript()
        resetAttempts()
        blocked = false
        ifDetached = false
        takenOver = false
        if usingService {
            opening = true
            stoppedSession = nil
            openService(.open)
        } else if let stoppedSession {
            self.stoppedSession = nil
            resume(stoppedSession)
        } else {
            opening = true
            discover()
        }
    }

    func activate(foreground: Bool = true) {
        visible = true
        self.foreground = foreground
        guard !opening, !running || retry != nil else { return }
        restoreTranscript()
        automatic()
    }

    func deactivate() {
        foreground = false
        // Keep a live conversation, but don't let a pending lookup or timer launch one.
        if !ready && !stopping && !opening {
            closeStream()
            running = false
        }
    }

    func wake() {
        if sleeping {
            // Sleep closed the stream. If still in the background, leave
            // activation free to discover the host when we return.
            sleeping = false
            running = false
            opening = false
        }
        automatic()
    }

    func sleep() {
        sleeping = true
        if stopping { detach() }
        else { closeStream() }
    }

    private func automatic() {
        guard visible, foreground, !sleeping, !blocked, !takenOver, stoppedSession == nil, !stopping else { return }
        opening = false
        pauseReason = nil
        if usingService { openService(.automatic) }
        else { findConversation(automatic: true) }
    }

    private func resetAttempts() {
        resumeAttempts = 0
        lastResumeError = nil
        pauseReason = nil
        waitingForDetach = false
        delay = 1
    }

    private func pause(_ reason: String, occupied: Bool = false) {
        closeStream()
        opening = false
        running = false
        takenOver = occupied
        pauseReason = reason
    }

    private func occupied(draining: Bool) {
        // On a transport switch the old SSH relay can briefly still own the socket.
        if draining && !waitingForDetach {
            waitingForDetach = true
            retryLater()
        } else {
            pause("Another device has control.", occupied: true)
        }
    }

    // Only the mini can distinguish Stop from expiry, upgrade or a crash.
    // Never substitute a local session for the pair checked under the host lock.
    private func shouldResume(_ status: Status) -> Bool {
        noConversation = status.session == nil && (usingService || defaults.string(forKey: connection.chiefSessionKey) == nil)
        guard !noConversation else { pause("No previous conversation"); return false }
        guard status.deliberate_stop == false,
              let id = status.session, UUID(uuidString: id) != nil,
              let stream = status.stream, UUID(uuidString: stream) != nil else {
            pause(status.deliberate_stop == true ? "Stopped" : "The mini can’t confirm why Chief stopped.")
            return false
        }
        guard visible, foreground, !sleeping else { pause("Stopped"); return false }
        if status.reason == "failed" {
            pause(status.text.map(Self.publicText) ?? "Chief couldn’t restart on the mini.")
            return false
        }
        if status.restarting == true {
            // The mini owns these retries. Rediscover the successor and its owner.
            retryLater()
            return false
        }
        // An older mini or a configured idle expiry can still need a client launch.
        guard resumeAttempts < 3 else {
            blocked = true
            pause(lastResumeError ?? "Chief couldn’t stay connected after three attempts.")
            return false
        }
        resumeAttempts += 1
        return true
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
        guard !usingService else { return }
        closeStream()
        noConversation = false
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
                        occupied(draining: true)
                    } else if automatic && status.if_detached != true {
                        pause("Update sm on the mini for safe automatic connection.")
                    } else {
                        ifDetached = automatic
                        discover(stream: status.stream)
                    }
                } else if automatic {
                    guard shouldResume(status), let id = status.session, let stream = status.stream else { return }
                    ifDetached = true
                    connect(["--attach", "--resume", id, "--stream", stream, "--if-detached"], resuming: id)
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
        guard !usingService else { return }
        closeStream()
        resuming = id != nil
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
        incompatible()
    }

    private func incompatible() {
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
        if stopping {
            let wasVisible = visible
            detach()
            visible = wasVisible
            return
        }
        if resuming, let failure = connectionFailure { lastResumeError = failure.detail }
        closeStream()
        opening = false
        guard foreground, visible, !sleeping else { running = false; return }
        running = true
        retry = Task { [delay] in
            do { try await Task.sleep(for: .seconds(delay)) } catch { return }
            automatic()
        }
        delay = min(15, delay * 2)
    }

    private func closeStream() {
        if let readySince, readySince.duration(to: .now) >= .seconds(30) { resetAttempts() }
        readySince = nil
        resuming = false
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
        history?.cancel()
        history = nil
        renewal?.cancel()
        renewal = nil
        channel = nil
        endedWhileStopping = nil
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
        sleeping = false
        closeStream()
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
        guard canControl, !stopping else { return }
        if usingService && !sendService(.stop) { return }
        stopping = true
        blocked = true
        ready = false
        if !usingService { send(Request(type: "stop")) }
    }

    // Keep showing the committed screen until its replacement has caught up.
    // A failed handshake, partial reset or lost history page rolls back the cursor.
    private func replace(with next: Cursor, prefix: ArraySlice<ChiefBlock> = []) {
        if priorCursor == nil { priorCursor = cursor }
        cursor = next
        replacement = ChiefTranscript(prefix: prefix)
        if let reading = transcript.readingBlock, prefix.contains(where: { $0.id == reading }) {
            replacement?.readingBlock = reading
        }
        loadingHistory = false
    }

    private var display: ChiefTranscript { replacement ?? transcript }

    private func line(_ text: String) {
        // Diagnostic text from older relays can include internal identifiers.
        display.append(.notice, Self.publicText(text))
    }

    private static func publicText(_ text: String) -> String {
        text.replacingOccurrences(
            of: #"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b"#,
            with: "[hidden]", options: .regularExpression)
    }

    private func receive(_ event: Event, from ssh: Process, handover: Bool) -> Bool {
        guard process === ssh else { return false }
        MiniContact.ssh.record(connection, reached: true)
        return receive(event, handover: handover)
    }

    private func receive(_ event: Event, handover: Bool = false) -> Bool {
        if connectionFailure != nil { connectionFailure = nil }
        guard event.protocol == nil || event.protocol == Self.protocolVersion,
              event.validPayload(resetting: resetting),
              attached || [.attached, .absent, .error].contains(event.type) else {
            incompatible()
            return false
        }
        if let seq = event.seq {
            if !resetting, seq <= cursor.sequence { return true }
            // A reset's first numbered frame follows its unnumbered replay.
            guard (resetting && cursor.sequence == 0) || seq - 1 == cursor.sequence else {
                if !caughtUp && requestedCursor && !handover && !usingService {
                    discover(fromStart: true)
                } else {
                    incompatible()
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
            guard (usingService ? event.lease != nil : event.protocol == Self.protocolVersion),
                  !attached, let next = event.stream, !next.isEmpty else {
                incompatible()
                return false
            }
            let confirmed = cursor.stream != nil && next != cursor.stream && event.continuedFrom == cursor.stream
                && session != nil && event.session == session && UUID(uuidString: next) != nil
            if handover && !confirmed {
                incompatible()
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
                    incompatible()
                    return false
                }
                cursor.session = id
            }
            attached = true
        case .reset:
            guard !caughtUp, !resetting else {
                incompatible()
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
                incompatible()
                return false
            }
            resetting = false
            cursor.sequence = through
            cursor.session = event.session ?? session
            busy = working
            caughtUp = true
            subscribed = available
        case .absent, .ended, .takenOver:
            if event.type == .ended, startAfterStop, outstanding?.action == .stop {
                // Wait for both the receipt and the end of this exact stream.
                endedWhileStopping = event
                return false
            }
            let upgrade = event.reason == "upgrade" && event.stream == cursor.stream
                && event.session == session && session != nil && cursor.stream != nil
            if event.type == .absent, opening, !stopping, !handover {
                if upgrade, let stream = cursor.stream, let id = session,
                   UUID(uuidString: stream) != nil, UUID(uuidString: id) != nil {
                    opening = false
                    connect(["--attach", "--resume", id, "--stream", stream], resuming: id, handover: true)
                } else if requestedCursor, event.stream == nil {
                    discover(fromStart: true)
                } else if event.reason == nil || event.reason == "idle" || event.reason == "failed" {
                    findConversation(automatic: false)
                } else {
                    detach()
                }
                return false
            }
            if event.type == .absent, resuming, ifDetached, event.reason != "attached" {
                retryLater()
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
            // An upgrade can replace the mini between the end frame and discovery.
            // Only a fresh status with an explicit false flag permits a launch.
            if !stopping, event.type == .ended || event.type == .absent,
               event.deliberateStop == false || (upgrade && event.deliberateStop == nil && caughtUp) {
                if !upgrade { lastResumeError = event.text.map(Self.publicText) }
                retryLater()
                return false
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
            if event.deliberateStop == true { pauseReason = "Stopped" }
            // Keep the service takeover notice out of a partially streamed reply.
            if !upgrade, !(usingService && takenOver), let text = event.text { line(text) }
            return false
        case .ready:
            guard let id = event.session, session == nil || id == session else {
                incompatible()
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
                incompatible()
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
            if frames.isEmpty { loadEarlier(passive: true) }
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
                if !usingService, !attached, requestedCursor, !handover, event.text == "Invalid chief host session cursor." {
                    discover(fromStart: true)
                } else if resuming && ifDetached && event.text?.hasPrefix("Incompatible chief host protocol") != true {
                    lastResumeError = Self.publicText(event.text ?? "Chief host error.")
                    retryLater()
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
            loadEarlier(passive: true)
        }
        if let replacement {
            if transcript.hasMessages, !replacement.hasMessages, !subscribed || loadingHistory { return true }
            // Idle expiry can lose the entire live stream. Match the old reading
            // position against redacted history, never splice a stale prefix into it.
            if let id = transcript.readingBlock, replacement.readingBlock == nil,
               let session, session == priorCursor?.session, cursor.stream != priorCursor?.stream,
               let anchor = transcript.blocks.first(where: { $0.id == id }), anchor.kind != .notice {
                if let match = replacement.blocks.last(where: {
                    $0.kind == anchor.kind && $0.text == anchor.text && $0.tools == anchor.tools
                }) {
                    replacement.readingBlock = match.id
                } else if hasEarlier && subscribed && replacement.blocks.count < transcript.blocks.count {
                    loadEarlier(passive: true)
                    return true
                }
            }
            transcript = replacement
            self.replacement = nil
            priorCursor = nil
        }
        if subscribed && !stopping && !ready {
            ready = true
            readySince = .now
            waitingForDetach = false
            resuming = false
            delay = 1
        }
        saveTranscript(streaming: event.type == .text || event.type == .tool)
        return true
    }

    func loadEarlier(passive: Bool = false) {
        guard caughtUp, subscribed, !stopping, hasEarlier, !loadingHistory else { return }
        loadingHistory = true
        if usingService { loadServiceHistory(passive: passive) }
        else { send(Request(type: "history", before: cursor.historyBefore)) }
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
        interact()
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
        interact()
        attachments.removeAll { $0.id == id }
        attachmentError = nil
    }

    var canSubmit: Bool {
        canControl && !busy && !preparing && !uploading &&
            (!attachments.isEmpty || !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
    }

    func submit() {
        guard canSubmit else { return }
        if usingService {
            attachmentError = nil
            sendService(.message)
            return
        }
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
        guard canControl, let id = event.id, pending.contains(where: { $0.id == id }) else { return }
        if usingService {
            sendService(.permission, id: id, allow: allow)
            return
        }
        pending.removeAll { $0.id == id }
        send(Request(type: "permission", id: id, allow: allow))
    }

    func interrupt() {
        guard canControl && busy else { return }
        if usingService { sendService(.interrupt) }
        else { send(Request(type: "interrupt")) }
    }

    var composerHint: String {
        if let serviceProblem { return serviceProblem }
        if running { return stateLabel }
        if takenOver { return "Choose Take over to send from this Mac." }
        if noConversation { return "Start a new conversation to send your draft." }
        return "Choose Resume to continue this conversation."
    }

    var stateLabel: String {
        if serviceProblem != nil { return "Chief chat unavailable" }
        if stopping { return "Stopping…" }
        if noConversation { return "No previous conversation" }
        if !running {
            if takenOver { return "Another device has control." }
            return pauseReason ?? "Stopped"
        }
        if !ready { return resuming || (retry != nil && resumeAttempts > 0) ? "Resuming…" : "Connecting…" }
        if deliveryProblem != nil && outstanding != nil { return "Check delivery" }
        if uploading || (outstanding?.action == .message && !attachments.isEmpty) { return "Uploading…" }
        if outstanding?.action == .message { return "Sending…" }
        return busy ? "Working…" : "Ready"
    }
}

// Service discovery, ownership and receipts are separate from the shared
// transcript reducer. No service error can select or launch an SSH relay.
extension ChiefChat {
    private func changeRoute() {
        let wrongHost = transport.host != nil && transport.host != connection.host
        let selected = transport.enabled || wrongHost
        let issue = wrongHost ? "Select this mini in Preferences." : transport.chatProblem
        guard usingService != selected || serviceProblem != issue else { return }
        let requested = usingService && opening && serviceProblem != nil
        let wasVisible = visible
        if stopping || running || channel != nil { detach() }
        visible = wasVisible
        opening = false
        delivery?.cancel()
        delivery = nil
        if outstanding != nil {
            deliveryProblem = Self.uncertain
            outstanding = nil
            receiptFile = nil
        }
        reviewReceipt = false
        usingService = selected
        serviceProblem = issue
        connectionFailure = nil
        noConversation = false
        guard visible, issue == nil else { return }
        if requested && selected { reattach() }
        else { automatic() }
    }

    private func openService(_ intent: ClientChat.Intent, fromStart: Bool = false) {
        guard let (client, mini, directory) = transport.chatService(on: connection.host) else {
            // A deliberate open during initial verification can wait for its
            // first baseline. A refused grant never queues a takeover.
            opening = intent == .open && transport.active && transport.access == nil && transport.verificationIssue == nil
            return
        }
        closeStream()
        let link = ClientChat(connection, service: client, mini: mini, directory: directory)
        channel = link
        recoverDelivery(link)
        noConversation = false
        running = true
        lookup = Task {
            guard !Task.isCancelled, channel === link else { return }
            var status: Status?
            do {
                if intent != .start {
                    let found = try await link.status()
                    guard channel === link else { return }
                    status = found
                    connectionFailure = nil
                    MiniContact.shared.record(connection, reached: true)
                    if !found.running {
                        if intent == .automatic && !shouldResume(found) { return }
                        guard found.session != nil else {
                            noConversation = true
                            pause("No previous conversation")
                            return
                        }
                        resuming = true
                    }
                }
                requestedCursor = !fromStart && status?.running == true && status?.stream == cursor.stream
                try await link.attach(intent, status: status, after: requestedCursor ? cursor.sequence : 0) { event in
                    guard self.channel === link else { return false }
                    MiniContact.shared.record(self.connection, reached: true)
                    return self.receive(event)
                }
            } catch {
                guard channel === link, !Task.isCancelled, !(error is CancellationError) else { return }
                // On a rejected cursor the host hasn't assigned control yet.
                // A retry must never inherit an explicit takeover.
                if case ChatFailure.cursor = error, requestedCursor, !attached {
                    openService(.automatic, fromStart: true)
                } else if case ChatFailure.occupied = error, status?.owner == "mac" {
                    occupied(draining: true)
                } else {
                    serviceFailed(error, link)
                }
            }
        }
    }

    private func lostAccess(_ error: Error, _ link: ClientChat) -> Bool {
        if case ChatFailure.forbidden = error {
            transport.chatDenied(link.service)
            return true
        }
        if let reason = error as? ClientError, [.revoked, .redirect, .differentMini].contains(reason) {
            transport.stop(reason, for: link.service)
            return true
        }
        return false
    }

    private func serviceFailed(_ error: Error, _ link: ClientChat) {
        guard channel === link, !lostAccess(error, link) else { return }
        switch error {
        case ChatFailure.occupied:
            occupied(draining: false)
        case ChatFailure.changed, ChatFailure.lease:
            retryLater()
        case ChatFailure.host:
            connectionFailure = ReadFailure(ConnectionError.message(
                "Can’t reach the Chief host. Check the mini’s desktop login and update sm on the mini."))
            retryLater()
        case ClientError.unavailable:
            connectionFailure = ReadFailure(error)
            retryLater()
        case is DecodingError, is ChatFailure, ClientError.incompatible:
            incompatible()
        default:
            MiniContact.shared.record(connection, reached: false)
            let failure = error as? TransportFailure ?? ServiceFailure(error).transport(for: transport.account.address)
            connectionFailure = ReadFailure(failure)
            retryLater()
        }
    }

    private func loadServiceHistory(passive: Bool) {
        guard let link = channel, let before = cursor.historyBefore else { return }
        history = Task {
            do {
                let event = try await link.history(before: before, passive: passive)
                guard channel === link else { return }
                _ = receive(event)
            } catch { serviceFailed(error, link) }
        }
    }

    func interact() {
        guard ready, let link = channel, renewal == nil else { return }
        renewal = Task {
            defer { if channel === link { renewal = nil } }
            do { try await link.renew() }
            catch { serviceFailed(error, link) }
        }
    }

    private static let uncertain = "Delivery is uncertain. Check the chat on the mini before trying again."

    @discardableResult
    private func sendService(_ action: ClientChat.Pending.Action, id: String? = nil, allow: Bool? = nil) -> Bool {
        guard canControl, let link = channel else { return false }
        do {
            let message = action == .message
            let (pending, original) = try link.prepare(action, text: message ? draft : nil,
                                                       attachments: message ? attachments : [], id: id, allow: allow)
            if message { sentDraft = (pending.receipt, draft, attachments.map(\.id)) }
            deliveryProblem = nil
            deliver(pending, on: link, original: original)
            return true
        } catch ChatFailure.large {
            deliveryProblem = "Message exceeds the 1 MiB limit."
        } catch {
            deliveryProblem = "Couldn’t save a receipt on this Mac. Nothing sent."
        }
        return false
    }

    private func recoverDelivery(_ link: ClientChat) {
        guard delivery == nil, !reviewReceipt else { return }
        do {
            if let pending = try link.load() { deliver(pending, on: link, original: nil) }
        } catch {
            serviceProblem = "Can’t read the unfinished chat receipt on this Mac. Check Application Support and reconnect."
        }
    }

    private func deliver(_ pending: ClientChat.Pending, on link: ClientChat, original: URLRequest?) {
        outstanding = pending
        receiptFile = link.journal
        delivery = Task {
            var refused: String?
            var reconnect = false
            do {
                try await link.deliver(pending, original: original)
            } catch {
                guard !Task.isCancelled else { return }
                if lostAccess(error, link) { return }
                switch error {
                case ChatFailure.missed: refused = "The mini didn’t receive this request. Check the chat and try again."
                case ChatFailure.lease:
                    refused = "This Mac lost control before delivery."
                    reconnect = true
                case ChatFailure.busy: refused = "Chief is busy. Wait for the turn to finish."
                case ChatFailure.starting: refused = "Chief isn’t ready. Try again after connecting."
                case ChatFailure.gone: refused = "That permission request is no longer pending."
                case ChatFailure.uploading: refused = "Another file upload is in progress. Try again when it finishes."
                case ChatFailure.files, ChatFailure.upload: refused = "Check the attached files and try again."
                case ChatFailure.invalid, ChatFailure.large: refused = "The mini refused this request. Check the message and files."
                default:
                    deliveryProblem = Self.uncertain
                    reviewReceipt = error is ChatFailure
                    if pending.action == .stop { cancelStop() }
                    delivery = nil
                    if !reviewReceipt {
                        delivery = Task {
                            do { try await Task.sleep(for: .seconds(15)) } catch { return }
                            delivery = nil
                            if visible { recoverDelivery(link) }
                        }
                    }
                    return
                }
            }
            guard !Task.isCancelled else { return }
            delivery = nil
            deliveryProblem = refused
            if let sent = sentDraft, sent.receipt == pending.receipt {
                sentDraft = nil
                // An SSE echo precedes SDK acceptance. Only a positive receipt
                // clears this submission. Preserve edits and later attachments.
                if refused == nil {
                    if draft == sent.text { draft = "" }
                    else if !sent.text.isEmpty, draft.hasPrefix(sent.text + "\n\n") {
                        draft.removeFirst((sent.text + "\n\n").count)
                    }
                    attachments.removeAll { sent.files.contains($0.id) }
                }
            }
            clearReceipt()
            if refused != nil && pending.action == .stop { cancelStop() }
            else if let ended = endedWhileStopping, pending.action == .stop { _ = receive(ended) }
            if reconnect && channel === link { retryLater() }
        }
    }

    private func cancelStop() {
        guard stopping || stoppedSession != nil else { return }
        startAfterStop = false
        stoppedSession = nil
        stopping = false
        blocked = false
        automatic()
    }

    private func clearReceipt() {
        guard let receiptFile else { return }
        do {
            try FileManager.default.removeItem(at: receiptFile)
            self.receiptFile = nil
            outstanding = nil
            reviewReceipt = false
        } catch {
            deliveryProblem = "Couldn’t clear the chat receipt. Check Application Support and reconnect."
        }
    }

    func dismissDelivery() {
        deliveryProblem = nil
        if reviewReceipt {
            sentDraft = nil
            clearReceipt()
        }
    }
}

// Only user-initiated scrolling changes whether we follow. In particular,
// AppKit doesn't send didLiveScroll when a reply grows or the pane shrinks.
private struct ChiefScrollObserver: NSViewRepresentable {
    @Binding var following: Bool
    let interact: () -> Void

    final class Probe: NSView {
        var following: Binding<Bool> = .constant(true)
        var interact: () -> Void = {}

        @objc func scrolled(_ notification: Notification) {
            guard let scroll = enclosingScrollView, notification.object as? NSScrollView === scroll else { return }
            interact()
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
        probe.interact = interact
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
            .background(ChiefScrollObserver(following: $following, interact: chat.interact))
            .onGeometryChange(for: Bool.self) { geometry in
                (geometry.bounds(of: .scrollView)?.minY ?? 0) <= 1
            } action: { reachedTop in
                if reachedTop && !atTop { chat.loadEarlier(passive: true) }
                atTop = reachedTop
            }
        }
        // Anchor size changes during layout, including wrapping inside a
        // single block. Keep the top visible ID for paging and restoration.
        .defaultScrollAnchor(following ? .bottom : nil)
        .scrollPosition(id: $visibleBlock, anchor: .top)
        .onChange(of: visibleBlock) { transcript.readingBlock = following ? nil : visibleBlock }
        .onChange(of: following) { transcript.readingBlock = following ? nil : visibleBlock }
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
                Text(verbatim: chat.composerHint).font(.caption).foregroundStyle(.secondary)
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
                ChiefDraftField(text: Binding(get: { chat.draft }, set: {
                    chat.draft = $0
                    chat.interact()
                }), heightLimit: heightLimit, submit: chat.submit, attach: chat.attach)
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
// removing that pane ends its stream. Packet selection belongs to Work alone.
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
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @ObservedObject private var sshContact = MiniContact.ssh
    @ObservedObject private var serviceContact = MiniContact.shared
    @ViewState private var height: CGFloat = .infinity
    @ObservedObject var chat: ChiefChat
    var close: (() -> Void)? = nil

    var body: some View {
        let contact = chat.usingService ? serviceContact : sshContact
        let approving = chat.ready && !chat.pending.isEmpty
        VStack(spacing: 10) {
            HStack {
                if close != nil { Text("Chief").font(.headline) }
                if !reduceMotion && chat.running && !chat.stopping && (!chat.ready || chat.busy) {
                    ProgressView().controlSize(.small)
                }
                VStack(alignment: .leading, spacing: 2) {
                    Text(verbatim: chat.stateLabel).foregroundStyle(.secondary)
                    if !chat.ready, let updated = chat.lastUpdated {
                        ReadStatus(updated: updated, unreachable: close == nil && contact.unreachable.contains(chat.connection),
                                   failure: chat.connectionFailure)
                    }
                    if let failure = chat.connectionFailure {
                        ReadProblem(failure: failure, saved: chat.lastUpdated != nil)
                        if chat.running { Button("Retry") { chat.wake() } }
                    }
                }
                Spacer()
                if let problem = chat.serviceProblem {
                    Text(verbatim: problem).font(.callout).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                } else if chat.running {
                    Button("Interrupt") { chat.interrupt() }.disabled(!chat.canControl || !chat.busy)
                    Button("Stop") { chat.requestStop() }.disabled(!chat.canControl)
                } else if chat.noConversation {
                    Button("Start a new conversation") { chat.startNewConversation() }
                        .disabled(chat.outstanding != nil)
                } else {
                    Button(chat.takenOver ? "Take over" : "Resume") { chat.reattach() }
                }
                if chat.serviceProblem == nil && !chat.takenOver && !chat.noConversation {
                    Menu {
                        Button("Start a new conversation…") { chat.confirmNew = true }
                            .disabled(chat.outstanding != nil || (chat.running && !chat.ready))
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
            if let problem = chat.deliveryProblem {
                HStack {
                    Text(verbatim: problem).font(.callout).textSelection(.enabled)
                    if chat.outstanding == nil || chat.reviewReceipt {
                        Button(chat.reviewReceipt ? "I’ve checked" : "Dismiss") { chat.dismissDelivery() }.buttonStyle(.link)
                    }
                }
            }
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
                    }.disabled(!chat.canControl)
                }.padding(10).background(.quaternary, in: RoundedRectangle(cornerRadius: 8))
            }
            // In a short stacked pane, leave room to inspect the command.
            // The draft and any attachments stay in the shared model.
            if !approving || height >= 360 {
                ChiefComposer(chat: chat, heightLimit: height * (approving ? 0.2 : 0.4))
            }
        }.padding(.horizontal).padding(.vertical, 10)
        .onAppear { chat.activate(foreground: NSApp.isActive) }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didResignActiveNotification)) { _ in
            chat.deactivate()
        }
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
