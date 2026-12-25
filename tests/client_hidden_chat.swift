// One app, two projects and no window. Use the real workspace pane and
// application delegate with a synthetic clock and workspace notifications.
let address = readLine()!
let device = readLine()!
let vault = TestCredentials()
let project = Connection(host: "fixture", instance: "demo")
let other = Connection(host: project.host, instance: "second")
await vault.save(readLine()!, host: project.host, endpoint: try ServiceEndpoint(address))
let mini = readLine()!
let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
let cache = ReadStore(directory: root.appending(path: "cache"))
let defaults = UserDefaults(suiteName: "sm-hidden-test." + UUID().uuidString)!
var clock = Date()
let route = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: root.appending(path: "journal"),
                          now: { clock })
ReadTransport.shared = route
route.select(project.host, account: ServiceAccount(address: address, miniID: mini, deviceID: device, enabled: true,
                                                  verifiedFor: project.host + " " + address))
let inbox = InboxModel(store: NoticeStore(directory: root.appending(path: "inbox")), defaults: defaults)
private let monitor = NotificationDelegate(host: project.host, inbox: inbox, store: cache)
let center = NotificationCenter()
monitor.observeSleep(center)
let chats = monitor.chiefs
let a = chats.chat(for: project)
let b = chats.chat(for: other)
let box = ChiefOutbox(route.chatDirectory(on: project.host)!, project: project.instance)
let log = route.connectionLog

func sync(_ phase: String) {
    signal(phase)
    precondition(readLine() == "ok")
}
@MainActor func submit(_ chat: ChiefChat, _ text: String) {
    chat.draft = text
    precondition(chat.canSubmit)
    chat.submit()
    precondition(chat.draft.isEmpty)
}
@MainActor func users(_ chat: ChiefChat) -> [String] {
    chat.transcript.blocks.filter { $0.kind == .user }.map(\.text)
}
@MainActor func beginTurn(_ chat: ChiefChat) async throws {
    chat.activate()
    try await until { chat.ready && !chat.busy }
    submit(chat, "wait")
    try await until { chat.messages.isEmpty && chat.busy && users(chat).last == "wait" }
}
@MainActor func leavePane(_ chat: ChiefChat, full: Bool) async throws {
    func workspace(_ chat: ChiefChat?) -> some View {
        WorkspacePanes(chat: chat, fullChat: full, close: {}) { Text("Work") }
    }
    let panes = NSHostingView(rootView: workspace(chat))
    panes.setFrameSize(CGSize(width: 900, height: 540))
    panes.layoutSubtreeIfNeeded()
    await Task.yield()
    precondition(chat.canControl)
    panes.rootView = workspace(nil)
    panes.layoutSubtreeIfNeeded()
    try await until { !chat.canControl }
    precondition(chat.ready && chat.busy)
}

_ = NSApplication.shared
monitor.reconnect()
try await until { monitor.connected }
precondition(!a.running && !b.running)
try await beginTurn(a)
let transcript = a.transcript
let session = a.session
submit(a, "first")
submit(a, "next")
try await leavePane(a, full: true)
let anchor = transcript.blocks[0].id
transcript.readingBlock = anchor
a.detach() // Project selection can also detach the disappearing pane.
try await beginTurn(b)
precondition(b.session != session)
submit(b, "other project")
try await leavePane(b, full: false)
b.deactivate()
b.detach() // Closing the workspace while the app keeps running.
clock.addTimeInterval(420)
precondition([a, b].allSatisfy { $0.ready && !$0.expired($0.messages[0]) })
sync("hidden")

// Both streams dropped. Reconnect with no window, without renewing the lease.
try await until {
    a.ready && b.ready && log.text.components(separatedBy: "chief connected recovered").count == 3
}
a.interact()
b.interact()
clock.addTimeInterval(420)
precondition(a.messages.allSatisfy { !a.expired($0) } && !b.expired(b.messages[0]))
sync("recovered")
try await until { [a, b].allSatisfy { !$0.running && $0.messages.isEmpty } }
chats.wake()
chats.retryNow()
precondition(!a.running && !b.running)
sync("drained")

// Catch even the last reply after the HTTP receipt closed the hidden stream.
a.activate()
b.activate()
try await until { a.ready && b.ready && !a.busy && !b.busy }
precondition(a === chats.chat(for: project) && a.session == session)
precondition(a.transcript === transcript && transcript.readingBlock == anchor)
precondition(users(a) == ["wait", "first", "next"] && users(b) == ["wait", "other project"])
precondition(transcript.blocks.filter { $0.kind == .chief }.map(\.text) == ["done", "done", "done"])
b.detach()
sync("returned")

// A hidden approval remains pending, even on a late UI callback. Returning
// while it waits uses the same attachment, then the phone takes control.
try await beginTurn(a)
submit(a, "behind permission")
a.detach()
sync("waiting")
try await until { !a.pending.isEmpty }
a.answer(a.pending[0], allow: true)
clock.addTimeInterval(310)
a.activate()
precondition(a.ready && a.busy && a.canControl && a.displayedApproval != nil)
a.detach()
precondition(!a.expired(a.messages[0]))
sync("permission")
try await until { a.takenOver && !a.running }
chats.wake()
monitor.pathChanged(.satisfied)
precondition(!a.running && a.messages[0].attempt == nil)
a.cancelMessage(a.messages[0].id)
sync("displaced")

// Sleep counts. Neither wake nor a fresh message behind an expired one
// should keep this hidden connection open.
try await beginTurn(b)
submit(b, "sleep counts")
b.detach()
clock.addTimeInterval(420)
center.post(name: NSWorkspace.willSleepNotification, object: nil)
precondition(!b.ready && !b.expired(b.messages[0]))
clock.addTimeInterval(301)
center.post(name: NSWorkspace.didWakeNotification, object: nil)
try await until { monitor.connected }
precondition(!b.running && b.expired(b.messages[0]))
sync("expired")
b.activate()
try await until { b.ready && b.busy }
submit(b, "only in the original conversation")
b.detach()
precondition(!b.running && !b.expired(b.messages[1]))
b.activate()
try await until { b.ready && b.busy }
b.cancelMessage(b.messages[0].id)
b.detach()
let original = b.session
center.post(name: NSWorkspace.willSleepNotification, object: nil)
sync("asleep")

// The host stopped for an upgrade while asleep. Even a resumable pair
// cannot authorize a hidden launch. A later fresh host needs Send here.
center.post(name: NSWorkspace.didWakeNotification, object: nil)
try await until { monitor.connected && !b.running }
precondition(b.messages[0].attempt == nil)
sync("stopped")
b.reattach()
b.detach() // Explicit navigation ends while discovery is in progress.
try await until { !b.running }
precondition(b.session == original && b.messages[0].attempt == nil)
sync("changed")
b.activate()
try await until { b.ready }
precondition(b.session != original && b.differentConversation(b.messages[0]) && users(b).isEmpty)
b.detach()
precondition(!b.running)

// Expiry during reconnect must end retries even without another stream event.
a.reattach()
try await until { a.ready && !a.busy }
try await beginTurn(a)
submit(a, "expire while disconnected")
a.detach()
a.sleep()
try Data().write(to: root.appending(path: "unavailable"))
clock.addTimeInterval(299.5)
a.wake()
try await until { log.text.contains("chief failed hostUnavailable") }
clock.addTimeInterval(1)
try await until { !a.running }
precondition(a.expired(a.messages[0]) && a.messages[0].attempt == nil)
try FileManager.default.removeItem(at: root.appending(path: "unavailable"))
a.cancelMessage(a.messages[0].id)

// A normal quit saves the connected wait but leaves the deadline running.
a.activate()
try await until { a.ready && a.busy }
submit(a, "quit counts")
a.detach()
clock.addTimeInterval(420)
monitor.applicationWillTerminate(Notification(name: NSApplication.willTerminateNotification))
let saved = try box.load()
precondition(!a.ready && saved.count == 1 && !a.expired(saved[0]) && saved[0].pausedAt == nil)
clock.addTimeInterval(301)
precondition(a.expired(saved[0]))
signal("quit")
