import SwiftUI

// One conversation per window. Project selection owns its lifetime, independently of polling.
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
    private var process: Process?
    private var input: FileHandle?
    private var continuing = false
    private let writes = DispatchQueue(label: "sm.chief.stdin")

    func start(_ connection: Connection, resume: Bool) {
        guard !running else { return }
        do {
            let arguments = resume ? ["--resume", session] : []
            try open(connection.sshProcess("chief-host", arguments: arguments))
        } catch {
            line("Could not start chief. " + error.localizedDescription)
        }
    }

    func open(_ ssh: Process) throws {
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
        transcript = ""
        continuing = false
        Task {
            do {
                for try await frame in stdout.fileHandleForReading.bytes.lines {
                    guard process === ssh else { return }
                    receive(try JSONDecoder().decode(Event.self, from: Data(frame.utf8)))
                }
                guard process === ssh else { return }
                line("Chief disconnected.")
            } catch {
                guard process === ssh else { return }
                line("Could not read the chief stream.")
            }
            stop()
        }
    }

    func stop() {
        if let input {
            writes.async { try? input.close() }
        }
        // Allow remote EOF to close the SDK client and release the session lock.
        if let ssh = process {
            DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
                if ssh.isRunning { ssh.terminate() }
            }
        }
        process = nil
        input = nil
        running = false
        ready = false
        busy = false
        pending = []
    }

    func reset() {
        stop()
        session = ""
        transcript = ""
        draft = ""
    }

    private func line(_ text: String) {
        if !transcript.isEmpty { transcript += "\n\n" }
        transcript += text
        continuing = false
    }

    private func receive(_ event: Event) {
        switch event.type {
        case "ready":
            session = event.session ?? ""
            ready = true
            line("Connected · " + (event.plan ?? "Claude"))
        case "text":
            if !continuing { line("Chief\n") }
            continuing = true
            transcript += event.text ?? ""
            busy = true
        case "tool":
            line("Tool · " + (event.tool ?? ""))
            busy = true
        case "permission": pending.append(event)
        case "resolved": pending.removeAll { $0.id == event.id }
        case "error": line(event.text ?? "Chief error.")
        case "end":
            continuing = false
            pending = []
            busy = false
        default: break
        }
    }

    private func send(_ request: Request) {
        guard let input, let ssh = process, let data = try? JSONEncoder().encode(request) else { return }
        writes.async {
            do {
                try input.write(contentsOf: data + Data([10]))
            } catch {
                Task { @MainActor in
                    guard self.process === ssh else { return }
                    self.line("Could not send to chief.")
                    self.stop()
                }
            }
        }
    }

    func submit() {
        guard ready, !busy, !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        busy = true
        line("You\n" + draft)
        send(Request(type: "message", text: draft))
        draft = ""
    }

    func answer(_ event: Event, allow: Bool) {
        guard let id = event.id, pending.contains(where: { $0.id == id }) else { return }
        pending.removeAll { $0.id == id }
        send(Request(type: "permission", id: id, allow: allow))
    }

    func interrupt() { send(Request(type: "interrupt")) }
}

struct ChiefView: View {
    @ObservedObject var chat: ChiefChat
    let connection: Connection

    var body: some View {
        VStack(spacing: 12) {
            HStack {
                if chat.running {
                    if !chat.ready || chat.busy { ProgressView().controlSize(.small) }
                    Text(chat.ready ? chat.session : "Connecting…").textSelection(.enabled)
                        .font(.caption.monospaced())
                    Spacer()
                    Button("Interrupt") { chat.interrupt() }.disabled(!chat.busy)
                    Button("Stop") { chat.stop() }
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
            if let request = chat.pending.first {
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
    }
}
