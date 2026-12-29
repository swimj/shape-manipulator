let first = readLine()! == "first"
let address = readLine()!
let device = readLine()!
let vault = TestCredentials()
let project = Connection(host: "fixture", instance: "demo")
await vault.save(readLine()!, host: project.host, endpoint: try ServiceEndpoint(address))
let mini = readLine()!
let python = readLine()!
let files = FileManager.default
let root = URL(fileURLWithPath: files.currentDirectoryPath)
let suite = "sm-chat-test.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer { defaults.removePersistentDomain(forName: suite) }
let cache = ReadStore(directory: root.appending(path: "cache"))
var checks = 0
var clock = Date()
let route = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: root.appending(path: "journal"),
                          now: { clock }) { _ in
    checks += 1
    precondition(checks == 1, "SSH offline after first check")
    return mini
}
ReadTransport.shared = route
var account = ServiceAccount(address: address, deviceID: device, enabled: true)
route.select(project.host, account: account)
let service = try await route.service(on: project.host)!
account = route.account
precondition(account.verified(project.host))
let chats = ChiefChats(defaults: defaults, store: cache) { _, arguments in
    // SSH is available only during the deliberate connection switch.
    precondition(!route.enabled, "Service chat must never invoke SSH")
    let process = Process()
    process.executableURL = URL(fileURLWithPath: python)
    process.arguments = ["-m", "shape_manipulator.cli", "chief-host"] + arguments
    return process
}
let chat = chats.chat(for: project)
let inbox = InboxModel(store: NoticeStore(directory: root.appending(path: "inbox")), defaults: defaults)
@MainActor func follow() -> Task<Void, Never> {
    let updates = ClientUpdates(host: project.host, inbox: inbox, store: cache, transport: route)
    return Task { await updates.follow() }
}
func mark(_ name: String, _ value: String = "") throws {
    try Data(value.utf8).write(to: root.appending(path: name), options: .atomic)
}
func sync(_ name: String) {
    signal(name)
    precondition(readLine() == "ok")
}
if !first {
    clock.addTimeInterval(600)
    let committed = chat.messages.first!
    precondition(chat.expired(committed) && committed.attempt != nil)
    let live = follow()
    chat.activate()
    try await until { chat.ready && !chat.pending.isEmpty && chat.outstanding == nil }
    precondition(chat.transcript.blocks.filter { $0.kind == .user }.count == 1)
    chat.cancelMessage(committed.id)
    chat.confirmMessage(committed.id, in: chat.session)
    precondition(chat.messages.count == 1 && !chat.canControl)
    chat.checkMessage(committed.id)
    try await until { chat.messages.isEmpty }
    try mark("fault", "lost")
    chat.interrupt()
    try await until { chat.pending.isEmpty && chat.outstanding == nil }
    chat.stop()
    try await until { !chat.running && chat.outstanding == nil }
    live.cancel()
    signal("recovered")
    exit(0)
}

// A service that only supports receipt-only settings changes is too old.
let baseline = try await service.get(["projects"])
var old = try JSONSerialization.jsonObject(with: baseline) as! [String: Any]
old["mac_chat"] = nil
try route.baseline(JSONSerialization.data(withJSONObject: old), from: service)
chat.reattach()
precondition(chat.serviceProblem?.contains("Update sm") == true && route.writeProblem == nil)
var live = follow()
try await until { chat.serviceProblem?.contains("sm client grant-chat " + device) == true }
chat.reattach()
chat.startNewConversation()
chat.draft = "keep until allowed"
chat.submit()
precondition(!chat.canSubmit && chat.messages.isEmpty && chat.draft == "keep until allowed")
precondition(chat.composerHint.contains("sm client grant-chat " + device))
precondition(!chat.running && route.writeProblem == nil)
signal("writer")
try await until { route.writeProblem != nil && chat.serviceProblem == nil && chat.noConversation }
precondition(!chat.running && checks == 1)
signal("launch")
chat.startNewConversation()
// Queue before a fresh start even has a stream. Lose the first POST,
// then interrupt its replacement after admission but before forwarding.
chat.draft = "The missed message"
try mark("fault", "miss")
try mark("unknown")
chat.submit()
precondition(chat.draft.isEmpty && chat.messages.first?.text == "The missed message")
try await until { chat.ready && chat.messages.first?.problem == .unknown }
let sessionID = chat.session!
let uncertain = chat.messages[0]
precondition(uncertain.attempt != nil && !chat.busy && !chat.canControl)
chat.cancelMessage(uncertain.id)
precondition(chat.messages.count == 1)
chat.discardAfterReview(uncertain.id)
precondition(chat.messages.isEmpty)

try mark("drop")
try mark("fault", "lost")
chat.draft = "overflow /Users/mini/log sm-device.never-send"
chat.submit()
try await until { chat.ready && chat.pending.count == 1 && !chat.commandPending }
let timings = route.connectionLog.text
for row in ["stream attach ok", "read chat ok", "chat message gateway", "chat message badResponse",
            "receipt message ok"] {
    precondition(timings.contains(row + " in "), row)
}
for secret in ["never-send", "missed message", "demo", sessionID, address, device] {
    precondition(!timings.contains(secret))
}
let promptID = chat.pending[0].id
precondition(chat.draft.isEmpty && chat.pending[0].text == "cat /tmp/note")
let users = chat.transcript.blocks.filter { $0.kind == .user }
precondition(users.map(\.text) == ["overflow /Users/mini/log [redacted]"])
precondition(chat.transcript.blocks.filter { $0.kind == .chief }.map(\.text) ==
    [String(repeating: "word ", count: 2050) + "checking."])
chat.draft = "keep this"
signal("prompt")
try await until { chat.serviceProblem?.contains("grant-chat") == true && !chat.running }
precondition(!chat.ready && chat.draft == "keep this" && route.active)
signal("removed")
try await until { chat.ready && chat.pending.first?.id == promptID }
signal("back")
try await until { chat.takenOver && !chat.running }
chat.wake()
chat.activate()
precondition(!chat.running && chat.draft == "keep this")
chat.submit()
precondition(chat.messages.count == 1 && chat.composerHint.contains("Take over"))
sync("displaced")
// Simulate a cold launch without a local takeover flag while the phone is idle.
let restored = ChiefChat(project, defaults: defaults, store: cache) { _, _ in fatalError("Unexpected SSH") }
restored.activate()
try await until { restored.takenOver }
precondition(restored.transcript.blocks.filter { $0.kind == .user }.count == 1)
precondition(restored.messages.first?.text == "keep this" && restored.messages[0].attempt == nil)
restored.detach()
chat.cancelMessage(chat.messages[0].id)
chat.draft = "keep this"
sync("occupied")
chat.discuss("packet xy")
try await until { chat.ready && chat.pending.first?.id == promptID }
precondition(chat.draft == "keep this\n\npacket xy")
let discussion = chat.draft
chat.draft = "cancel while reconnecting"
chat.submit()
clock.addTimeInterval(450)
chat.sleep()
precondition(!chat.canControl && chat.displayedApproval?.id == promptID)
clock.addTimeInterval(20)
chat.wake()
precondition(!chat.expired(chat.messages[0]))
chat.cancelMessage(chat.messages[0].id)
chat.draft = discussion
precondition(chat.canSubmit && !chat.canControl && chat.messages.isEmpty)
try await until { chat.ready && chat.pending.first?.id == promptID }
let file = root.appending(path: "big.txt")
try Data(repeating: 120, count: ChiefAttachment.fileLimit).write(to: file)
chat.attach([.file(file), .file(file)])
try await until { !chat.preparing }
precondition(chat.attachments.count == 2 && chat.busy)
chat.submit()
precondition(chat.messages.count == 1 && chat.messages[0].attempt == nil && chat.attachments.isEmpty)
clock.addTimeInterval(600)
precondition(!chat.expired(chat.messages[0]) && chat.canControl)
try mark("fault", "lost")
try mark("lose-upload")
chat.answer(chat.pending[0], allow: true)
try await until { !chat.commandPending && !chat.busy && chat.pending.isEmpty && chat.messages.isEmpty }
precondition(chat.transcript.blocks.contains { $0.text.hasSuffix("allow.") })
chat.interact()
chat.interact()
precondition(chat.transcript.blocks.filter { $0.kind == .user }.count == 2 && chat.draft.isEmpty)
signal("upload")

chat.draft = "private-draft"
chat.attach([.file(file)])
try await until { !chat.preparing }
let selected = chat.attachments.first!.id
let transcript = chat.transcript
transcript.readingBlock = users[0].id
live.cancel()
var ssh = account
ssh.enabled = false
route.select(project.host, account: ssh)
try await until { chat.ready && !chat.usingService }
precondition(chat.session == sessionID && chat.transcript === transcript)
route.select(project.host, account: account)
live = follow()
try await until { chat.ready && chat.usingService }
precondition(chat.draft == "private-draft" && chat.attachments.first?.id == selected)
precondition(chat.session == sessionID && chat.transcript === transcript && transcript.readingBlock == users[0].id)
precondition(chat.transcript.blocks.filter { $0.kind == .user }.count == 2 && checks == 1)
cache.flush()
let saved = try Data(contentsOf: cache.path(.chief, for: project))
precondition(saved.count < 100_000 && saved.range(of: Data("private-draft".utf8)) == nil)
sync("switched")
try mark("fault", "lost")
chat.stop()
try await until { !chat.running && chat.outstanding == nil }
chat.wake()
chat.activate()
precondition(!chat.running)
sync("stopped")
// A newly opened project has no local Stop flag. Both an explicit Stop
// and a legacy status require a deliberate resume.
let cold = ChiefChat(project, defaults: defaults, store: cache) { _, _ in fatalError("Unexpected SSH") }
cold.activate(foreground: false)
cold.wake()
precondition(!cold.running)
cold.activate()
try await until { !cold.running }
precondition(cold.stateLabel == "Stopped" && !cold.noConversation)
cold.draft = "do not restart"
cold.submit()
precondition(cold.messages.first?.attempt == nil && cold.composerHint.contains("Resume"))
sync("legacy")
cold.wake()
try await until { !cold.running }
precondition(cold.stateLabel.contains("can’t confirm"))
cold.deactivate()
cold.sleep()
cold.wake()
precondition(!cold.running)
sync("failures")
cold.activate()
try await until { !cold.running }
precondition(cold.stateLabel.contains("Chief host"))
cold.activate()
cold.wake()
precondition(!cold.running)
cold.cancelMessage(cold.messages[0].id)
cold.detach()
sync("manual")
chat.reattach()
try await until { chat.ready && !chat.loadingHistory }
precondition(chat.session == sessionID && chat.hasEarlier)
sync("idle")
chat.loadEarlier(passive: true)
try await until { !chat.loadingHistory }
precondition(chat.hasEarlier)
sync("passive")
chat.loadEarlier()
try await until { !chat.loadingHistory }
let history = (0..<15).map { "history \($0) /tmp/example [redacted]" }
precondition(chat.transcript.blocks.filter { $0.kind == .user }.map(\.text) == history)
chat.transcript.readingBlock = chat.transcript.blocks[2].id
let beforeUpgrade = chat.transcript.readingBlock
signal("history")
try await until { !chat.ready }
signal("upgrade")
try await until { chat.ready }
precondition(chat.session == sessionID && chat.transcript.readingBlock == beforeUpgrade)
precondition(chat.transcript.blocks.filter { $0.kind == .user }.map(\.text) == history)
precondition(chat.draft == "private-draft" && chat.attachments.first?.id == selected)
signal("restart")
try mark("fault", "slow")
chat.startNewConversation()
chat.draft = "only for the old conversation"
chat.submit()
chat.draft = "private-draft"
try await until { chat.ready && chat.session != sessionID }
precondition(!chat.transcript.hasMessages && chat.draft == "private-draft")
let oldMessage = chat.messages[0]
precondition(chat.differentConversation(oldMessage) && oldMessage.attempt == nil)
chat.cancelMessage(oldMessage.id)
signal("fresh")
clock = Date()
try mark("fault", "quit")
chat.submit()
try await Task.sleep(for: .seconds(20))
fatalError("Expected test to simulate process loss")
