import SwiftUI

// The mini owns the conversation. This window owns only a cursor and an SSH relay.
@MainActor
final class ChiefChat: ObservableObject {
    struct Event: Decodable {
        let type: String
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
    private var caughtUp = false
    private var restoring = false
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
        // A reconnect can never create a new conversation or resume a stopped one.
        var args = ["--reattach", "--after", String(sequence)]
        if let stream { args += ["--stream", stream] }
        connect(args)
    }

    private func connect(_ arguments: [String]) {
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
                do {
                    for try await byte in stdout.fileHandleForReading.bytes {
                        if byte == 10 {
                            let event = try decoder.decode(Event.self, from: data)
                            guard await self.receive(event, from: ssh) else { return }
                            data.removeAll(keepingCapacity: true)
                        } else {
                            if data.count >= 1024 * 1024 { break }
                            data.append(byte)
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
        caughtUp = false
        restoring = false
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
        transcript = ""
        continuing = false
        takenOver = false
    }

    private func line(_ text: String) {
        if !transcript.isEmpty { transcript += "\n\n" }
        transcript += text
        continuing = false
    }

    private func receive(_ event: Event, from ssh: Process) -> Bool {
        guard process === ssh else { return false }
        if let seq = event.seq, !restoring {
            guard seq > sequence else { return true }
            guard seq == sequence + 1 else {
                lost(ssh)
                return false
            }
            sequence = seq
        }
        switch event.type {
        case "attached":
            if stream != event.stream { clearTranscript() }
            stream = event.stream
        case "reset":
            // Transcript frames are unnumbered. Commit the cursor only at caught_up.
            restoring = true
            sequence = 0
            continuing = false
            transcript = ""
            pending = []
        case "caught_up":
            restoring = false
            sequence = event.through ?? sequence
            session = event.session ?? session
            busy = event.busy ?? false
            caughtUp = true
            delay = 1
            ready = event.ready == true && !stopping
            if stopping { send(Request(type: "stop")) }
        case "absent", "ended", "taken_over":
            let wasConnected = stream != nil
            detach()
            takenOver = event.type == "taken_over"
            stream = nil
            sequence = 0
            if let text = event.text { line(text) }
            else if wasConnected { line("Chief session is no longer running.") }
            return false
        case "ready":
            session = event.session ?? ""
            ready = caughtUp && !stopping
            line("Connected · " + (event.plan ?? "Claude"))
        case "user":
            line("You\n" + (event.text ?? ""))
            busy = true
        case "text":
            if !continuing { line("Chief\n") }
            continuing = true
            transcript += event.text ?? ""
            busy = true
        case "tool":
            line("Tool · " + (event.tool ?? ""))
            busy = true
        case "permission":
            if !pending.contains(where: { $0.id == event.id }) { pending.append(event) }
            busy = true
        case "resolved": pending.removeAll { $0.id == event.id }
        case "error":
            line(event.text ?? "Chief error.")
            if event.seq == nil && stream == nil {
                detach()
                return false
            }
        case "end":
            continuing = false
            pending = []
            busy = false
        default: break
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
