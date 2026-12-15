import SwiftUI

// The mini owns the conversation. This window owns only a cursor and an SSH relay.
@MainActor
final class ChiefChat: ObservableObject {
    struct Event: Decodable {
        enum Kind: String, Decodable {
            case attached, reset, absent, ended, ready, user, text, tool, permission, resolved, error, end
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
        var ready: Bool?
        var busy: Bool?
    }

    struct Request: Encodable {
        let type: String
        var text: String?
        var id: String?
        var allow: Bool?
    }

    @Published private(set) var transcript = ""
    @Published private(set) var pending: [Event] = []
    @Published private(set) var running = false
    @Published private(set) var ready = false
    @Published private(set) var busy = false
    @Published var session = ""
    @Published var draft = ""
    @Published var confirmStop = false
    @Published private(set) var stopping = false
    @Published private(set) var takenOver = false
    private let makeProcess: (Connection, [String]) throws -> Process
    private var connection: Connection?
    private var process: Process?
    private var input: FileHandle?
    private var stream: String?
    private var sequence = 0
    private var attached = false
    private var priorTranscript: String?
    private var unacknowledged: String?
    private var caughtUp = false
    private var resetTranscript: String?
    private var continuing = false
    private var retry: Task<Void, Never>?
    private var keepalive: Task<Void, Never>?
    private var delay = 1
    private let writes = DispatchQueue(label: "sm.chief.stdin")

    init(makeProcess: @escaping (Connection, [String]) throws -> Process = {
        try $0.sshProcess("chief-host", arguments: $1)
    }) {
        self.makeProcess = makeProcess
    }

    func select(_ target: Connection) {
        guard connection != target else { return }
        detach()
        connection = target
        clearTranscript()
        session = ""
        draft = ""
    }

    func start(_ target: Connection, resume: Bool) {
        select(target)
        guard !running else { return }
        clearTranscript()
        if !resume { session = "" }
        connect(["--attach"] + (resume ? ["--resume", session] : []))
    }

    func reattach(_ target: Connection) {
        select(target)
        guard !running else { return }
        reconnect()
    }

    func wake() {
        if running { reconnect() }
    }

    func sleep() {
        // Leave the intent to reconnect in place for the wake notification.
        closeRelay()
    }

    private func reconnect() {
        // Always discover first. Only a matching upgrade end can authorize a resume.
        var args = ["--reattach", "--after", String(sequence)]
        if let stream { args += ["--stream", stream] }
        connect(args)
    }

    private func connect(_ arguments: [String], handover: Bool = false) {
        closeRelay()
        guard let connection else { return }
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
                            guard let event = try? decoder.decode(Event.self, from: data) else {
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
            detach()
            line("Could not start chief. " + error.localizedDescription)
        }
    }

    private func incompatible(_ ssh: Process) {
        guard process === ssh else { return }
        detach()
        line("Incompatible Chief tab protocol. Update the app and sm on the mini.")
    }

    private func lost(_ ssh: Process) {
        guard process === ssh else { return }
        closeRelay()
        retry = Task { [delay] in
            do { try await Task.sleep(for: .seconds(delay)) } catch { return }
            reconnect()
        }
        delay = min(15, delay * 2)
    }

    private func closeRelay() {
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
        resetTranscript = nil
        confirmStop = false
        pending = []
    }

    func detach() {
        closeRelay()
        running = false
        stopping = false
        busy = false
        delay = 1
    }

    func requestStop() {
        if busy { confirmStop = true } else { stop() }
    }

    func stop() {
        guard ready, !stopping else { return }
        stopping = true
        ready = false
        send(Request(type: "stop"))
    }

    private func clearTranscript() {
        stream = nil
        sequence = 0
        priorTranscript = nil
        unacknowledged = nil
        transcript = ""
        continuing = false
        takenOver = false
    }

    private func append(_ text: String) {
        if resetTranscript != nil { resetTranscript?.append(text) }
        else { transcript += text }
    }

    private func line(_ text: String) {
        if !(resetTranscript ?? transcript).isEmpty { append("\n\n") }
        append(text)
        continuing = false
    }

    private func receive(_ event: Event, from ssh: Process, handover: Bool) -> Bool {
        guard process === ssh else { return false }
        guard (event.protocol ?? 1) == 1,
              attached || [.attached, .absent, .error].contains(event.type) else {
            incompatible(ssh)
            return false
        }
        if let seq = event.seq, resetTranscript == nil {
            guard seq > sequence else { return true }
            guard seq == sequence + 1 else {
                lost(ssh)
                return false
            }
            sequence = seq
        }
        switch event.type {
        case .attached:
            guard !attached, let next = event.stream, !next.isEmpty else {
                incompatible(ssh)
                return false
            }
            if let stream, stream != next {
                // The host checked the upgrade record under its lifetime lock.
                // Keep prior launches outside this stream's replay and resets.
                guard event.continuedFrom == stream, event.session == session, UUID(uuidString: next) != nil else {
                    incompatible(ssh)
                    return false
                }
                priorTranscript = transcript.isEmpty ? nil : transcript
                sequence = 0
                continuing = false
            } else if handover {
                incompatible(ssh)
                return false
            } else if stream == nil {
                clearTranscript()
            }
            stream = next
            attached = true
        case .reset:
            // Keep the last complete display if an upgrade interrupts this reset.
            // Commit both text and cursor at caught_up.
            resetTranscript = priorTranscript ?? ""
            continuing = false
            pending = []
        case .caughtUp:
            guard let through = event.through, let working = event.busy, let available = event.ready,
                  resetTranscript != nil || through == sequence,
                  priorTranscript == nil || event.session == session else {
                incompatible(ssh)
                return false
            }
            if let resetTranscript {
                transcript = resetTranscript
                self.resetTranscript = nil
            }
            sequence = through
            session = event.session ?? session
            busy = working
            caughtUp = true
            delay = 1
            ready = available && !stopping
            if stopping { send(Request(type: "stop")) }
        case .absent, .ended, .takenOver:
            let canResume = event.type == .ended || (event.type == .absent && !handover)
            if canResume, !stopping, event.reason == "upgrade",
               let stream, UUID(uuidString: stream) != nil, event.stream == stream, let id = event.session,
               UUID(uuidString: id) != nil, session == id || session.isEmpty {
                session = id
                // A send that lost the race never got a user echo. Leave it
                // editable, never replay it into the resumed conversation.
                if let unacknowledged, draft.isEmpty { draft = unacknowledged }
                unacknowledged = nil
                connect(["--attach", "--resume", id, "--stream", stream], handover: true)
                return false
            }
            let wasConnected = stream != nil
            detach()
            takenOver = event.type == .takenOver
            stream = nil
            sequence = 0
            if let text = event.text { line(text) }
            else if wasConnected { line("Chief session is no longer running.") }
            return false
        case .ready:
            guard let id = event.session, priorTranscript == nil || id == session else {
                incompatible(ssh)
                return false
            }
            session = id
            ready = caughtUp && !stopping
            if priorTranscript == nil { line("Connected · " + (event.plan ?? "Claude")) }
        case .initialized: break
        case .user:
            unacknowledged = nil
            line("You\n" + (event.text ?? ""))
            busy = true
        case .text:
            if !continuing { line("Chief\n") }
            continuing = true
            append(event.text ?? "")
            busy = true
        case .tool:
            line("Tool · " + (event.tool ?? ""))
            busy = true
        case .permission:
            if !pending.contains(where: { $0.id == event.id }) { pending.append(event) }
            busy = true
        case .resolved: pending.removeAll { $0.id == event.id }
        case .error:
            line(event.text ?? "Chief error.")
            if event.seq == nil && resetTranscript == nil {
                detach()
                return false
            }
        case .end:
            continuing = false
            pending = []
            busy = false
        }
        return true
    }

    private func write(_ data: Data) {
        guard let input, let ssh = process else { return }
        writes.async {
            do {
                try input.write(contentsOf: data)
            } catch {
                Task { @MainActor in self.lost(ssh) }
            }
        }
    }

    private func send(_ request: Request) {
        guard let data = try? JSONEncoder().encode(request) else { return }
        write(data + Data([10]))
    }

    func submit() {
        guard ready, !busy, !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        let request = Request(type: "message", text: draft)
        guard let data = try? JSONEncoder().encode(request), data.count < 1024 * 1024 - 128 else {
            line("Message exceeds the 1 MiB limit.")
            return
        }
        busy = true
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

    func leave(_ target: Connection) {
        if connection == target { detach() }
    }
}

struct ChiefView: View {
    @ObservedObject var chat: ChiefChat
    let connection: Connection

    var body: some View {
        VStack(spacing: 12) {
            HStack {
                if chat.running {
                    if !chat.ready || chat.busy { ProgressView().controlSize(.small) }
                    Text(chat.stopping ? "Stopping…" : chat.ready ? chat.session : "Connecting…").textSelection(.enabled)
                        .font(.caption.monospaced())
                    Spacer()
                    Button("Interrupt") { chat.interrupt() }.disabled(!chat.ready || !chat.busy)
                    Button("Stop") { chat.requestStop() }.disabled(!chat.ready)
                } else if chat.takenOver {
                    Button("Reattach") { chat.reattach(connection) }
                } else {
                    Button("New chat") { chat.start(connection, resume: false) }
                    TextField("Conversation ID", text: $chat.session)
                    Button("Resume") { chat.start(connection, resume: true) }
                        .disabled(UUID(uuidString: chat.session) == nil)
                }
            }
            Divider()
            ScrollViewReader { proxy in
                ScrollView {
                    Text(verbatim: chat.transcript).textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    Color.clear.frame(height: 1).id("bottom")
                }
                .onChange(of: chat.transcript) { proxy.scrollTo("bottom") }
            }
            if chat.ready, let request = chat.pending.first {
                VStack(alignment: .leading, spacing: 6) {
                    Text(request.tool ?? "Permission").bold()
                    ScrollView {
                        Text(verbatim: request.text ?? "").font(.body.monospaced())
                            .frame(maxWidth: .infinity, alignment: .leading)
                        Text(verbatim: request.reason ?? "").frame(maxWidth: .infinity, alignment: .leading)
                    }.frame(maxHeight: 120).textSelection(.enabled)
                    HStack {
                        Spacer()
                        Button("Deny") { chat.answer(request, allow: false) }
                        Button("Allow") { chat.answer(request, allow: true) }
                    }
                }.padding().background(.quaternary, in: RoundedRectangle(cornerRadius: 8))
            }
            HStack {
                TextField("Message the chief", text: $chat.draft, axis: .vertical)
                    .lineLimit(1...5)
                    .onSubmit { chat.submit() }
                Button("Send") { chat.submit() }
                    .disabled(!chat.ready || chat.busy || chat.draft.isEmpty)
            }
        }.padding()
        .onAppear { chat.reattach(connection) }
        .onDisappear { chat.leave(connection) }
        .alert("Stop this Chief session?", isPresented: $chat.confirmStop) {
            Button("Stop", role: .destructive) { chat.stop() }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("The current turn will end and pending permissions will be denied.")
        }
    }
}
