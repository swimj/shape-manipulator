// Drive a real service and Chief host across Mac processes. The synthetic
// clock advances only on this Mac. The job on the mini still checks deadlines.
let phase = readLine()!
let address = readLine()!
let device = readLine()!
let vault = TestCredentials()
let project = Connection(host: "fixture", instance: "demo")
await vault.save(readLine()!, host: project.host, endpoint: try ServiceEndpoint(address))
let mini = readLine()!
let files = FileManager.default
let root = URL(fileURLWithPath: files.currentDirectoryPath)
let journal = root.appending(path: "journal")
let defaults = UserDefaults(suiteName: "sm-messages-test." + UUID().uuidString)!
var clock = Date()
let account = ServiceAccount(address: address, miniID: mini, deviceID: device, enabled: true,
                             verifiedFor: project.host + " " + address)
let route = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: journal, now: { clock })
ReadTransport.shared = route
route.select(project.host, account: account)
let cache = ReadStore(directory: root.appending(path: "cache"))
let chats = ChiefChats(defaults: defaults, store: cache) { _, _ in fatalError("Unexpected SSH") }
let chat = chats.chat(for: project)
let box = ChiefOutbox(route.chatDirectory(on: project.host)!, project: project.instance)

@MainActor func connect() async throws {
    let service = try await route.service(on: project.host)!
    try route.baseline(try await service.get(["projects"]), from: service)
}
@MainActor func submit(_ text: String) {
    chat.draft = text
    precondition(chat.canSubmit)
    chat.submit()
    precondition(chat.draft.isEmpty && chat.attachments.isEmpty)
}
@MainActor func users() -> [String] {
    chat.transcript.blocks.filter { $0.kind == .user }.map(\.text)
}
func sync(_ phase: String) {
    signal(phase)
    precondition(readLine() == "ok")
}
let source = root.appending(path: "queued.txt")
let content = Data("only inside the attachment".utf8)
if phase == "first" {
    try await connect()
    chat.activate()
    try await until { chat.noConversation }
    // Failure to save leaves both the draft and its selection editable.
    try content.write(to: source)
    chat.attach([.file(source)])
    try await until { !chat.preparing }
    try files.createDirectory(at: box.directory.deletingLastPathComponent(), withIntermediateDirectories: true)
    try Data().write(to: box.directory)
    chat.draft = "draft survives"
    chat.submit()
    precondition(chat.attachmentError != nil && chat.draft == "draft survives" && chat.attachments.count == 1)
    try files.removeItem(at: box.directory)
    chat.removeAttachment(chat.attachments[0].id)
    chat.draft = String(repeating: "x", count: 1024 * 1024)
    chat.submit()
    precondition(chat.attachmentError?.contains("1 MiB") == true && !chat.draft.isEmpty && chat.messages.isEmpty)

    signal("launch")
    chat.startNewConversation()
    try Data("miss".utf8).write(to: root.appending(path: "fault"))
    submit("during start")
    submit("second")
    submit("cancel before ready")
    chat.cancelMessage(chat.messages.last!.id)
    precondition(chat.messages.count == 2 && !chat.ready)
    // The lookup reserved the missing ID. Drop this lease before the retry.
    try await until {
        chat.ready && !files.fileExists(atPath: "fault") && !chat.checkingMessage && chat.messages.first?.attempt == nil
    }
    chat.sleep()
    chat.wake()
    try await until { chat.messages.isEmpty && !chat.busy && users().count == 2 }
    precondition(users() == ["during start", "second"])

    // A sleep after committing the possible send, before URLSession, cannot
    // sneak a POST past the deadline or offer Cancel while the attempt exists.
    submit("last instant")
    let last = chat.messages[0]
    chat.cancelMessage(last.id)
    precondition(chat.messages[0].attempt != nil)
    clock.addTimeInterval(301)
    try await until { chat.messages.first?.attempt == nil }
    precondition(chat.expired(chat.messages[0]))
    chat.cancelMessage(last.id)
    clock = Date()
    chat.sleep()
    submit("wait for approval")
    clock.addTimeInterval(150)
    chat.attach([.file(source)])
    try await until { !chat.preparing }
    submit("saved text")
    try files.removeItem(at: source)
    let saved = try box.load()
    let bytes = try box.bytes(saved[1])
    precondition(bytes == content && saved.count == 2 && saved[1].files.first?.name == "queued.txt")
    precondition(!chat.expired(saved[0]) && !chat.expired(saved[1]))
    cache.flush()
    let transcript = try Data(contentsOf: cache.path(.chief, for: project))
    precondition(transcript.range(of: Data("saved text".utf8)) == nil && transcript.range(of: content) == nil)
    signal("quit")
} else if phase == "resume" {
    // No live baseline on launch. Neither another device nor another
    // project may read the payload, even at the same service address.
    clock.addTimeInterval(301)
    precondition(chat.messages.count == 2 && chat.expired(chat.messages[0]) && !chat.expired(chat.messages[1]))
    precondition(chats.chat(for: Connection(host: project.host, instance: "other")).messages.isEmpty)
    var other = account
    other.deviceID = String(repeating: "a", count: 24)
    route.select(project.host, account: other)
    precondition(chat.messages.isEmpty && !chat.canQueueMessage)
    route.select(project.host, account: account)
    chat.activate()
    precondition(route.access == nil && chat.messages.count == 2)
    submit("offline after relaunch")
    try await connect()
    try await until { chat.ready }
    precondition(chat.messages.count == 3 && chat.messages.allSatisfy { $0.attempt == nil })
    sync("expired")
    chat.confirmMessage(chat.messages[0].id, in: nil)
    try await until { chat.messages.isEmpty && !chat.busy && users().count == 5 }
    let delivered = users()
    precondition(delivered[0...2] == ["during start", "second", "wait for approval"])
    precondition(delivered[3].contains("saved text") && delivered[3].contains("queued.txt"))
    precondition(delivered[4] == "offline after relaunch")

    // A reconnect and a long sleep both preserve the shared Work composer.
    chat.sleep()
    chat.wake()
    chat.discuss("from a proposal")
    precondition(chat === chats.chat(for: project) && chat.canSubmit && !chat.ready)
    chat.submit()
    try await until { chat.messages.isEmpty && !chat.busy && users().count == 6 }
    precondition(users().last == "from a proposal")
    chat.sleep()
    submit("sleep counts")
    clock.addTimeInterval(300)
    chat.wake()
    try await until { chat.ready }
    precondition(chat.expired(chat.messages[0]) && chat.messages[0].attempt == nil)
    chat.cancelMessage(chat.messages[0].id)
    let remaining = try files.contentsOfDirectory(atPath: box.directory.path)
    precondition(remaining.isEmpty)
    // Crash with both the echo and the end visible, before we have the
    // receipt. The next launch must look up this ID automatically.
    clock = Date()
    try Data("quit".utf8).write(to: root.appending(path: "fault"))
    submit("committed before crash")
    try await until { users().count == 7 && !chat.busy && files.fileExists(atPath: "committed") }
    precondition(chat.messages.first?.attempt != nil)
    sync("committed")
} else {
    precondition(chat.messages.count == 1 && chat.messages.first?.attempt != nil)
    chat.activate()
    try await connect()
    try await until { chat.ready && chat.messages.isEmpty && !chat.busy }
    precondition(users().filter { $0 == "committed before crash" }.count == 1)
    chat.stop()
    try await until { !chat.running && !chat.commandPending }
    signal("done")
}
