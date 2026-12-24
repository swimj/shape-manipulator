let mode = readLine()!
let address = readLine()!
let device = readLine()!
let vault = TestCredentials()
let project = Connection(host: "fixture", instance: "demo")
let token = readLine()!
await vault.save(token, host: project.host, endpoint: try ServiceEndpoint(address))
let miniID = readLine()!
let sessionID = readLine()!
let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
let suite = "sm-recovery-test.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer { defaults.removePersistentDomain(forName: suite) }
let cache = ReadStore(directory: root.appending(path: "cache"))
let transport = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: root.appending(path: "journal")) { _ in
    fatalError("Unexpected verification")
}
ReadTransport.shared = transport
transport.select(project.host, account: ServiceAccount(address: address, miniID: miniID, deviceID: device,
                                                       enabled: true, verifiedFor: project.host + " " + address))
transport.account.save(project.host, defaults: defaults)
let chat = ChiefChat(project, defaults: defaults, store: cache) { _, _ in fatalError("Unexpected SSH") }
let inbox = InboxModel(store: NoticeStore(directory: root.appending(path: "inbox")), defaults: defaults)
if mode == "sleep" || mode == "network" {
    let monitor = NotificationDelegate(host: project.host, inbox: inbox, store: cache)
    let center = NotificationCenter()
    monitor.observeSleep(center)
    // Supply the same foreground Chief callbacks as the workspace, without a window.
    let sleep = center.publisher(for: NSWorkspace.willSleepNotification).sink { _ in chat.sleep() }
    let wake = center.publisher(for: NSWorkspace.didWakeNotification).sink { _ in chat.wake() }
    let path = monitor.$networkChange.dropFirst().sink { _ in chat.retryNow() }
    defer { sleep.cancel(); wake.cancel(); path.cancel() }
    let log = transport.connectionLog
    monitor.reconnect()
    chat.activate()
    try await until { monitor.connected && chat.ready }
    signal("connected")
    if mode == "sleep" {
        _ = readLine()
        center.post(name: NSWorkspace.willSleepNotification, object: nil)
        precondition(!monitor.connected && !chat.ready)
        precondition(log.text.contains("updates closed sleep") && log.text.contains("chief closed sleep"))
        signal("asleep")
        _ = readLine()
        center.post(name: NSWorkspace.didWakeNotification, object: nil)
        try await until { monitor.connected && chat.ready }
    } else {
        try await until { log.text.contains("updates failed rateLimited") && log.text.contains("chief failed gateway") }
        precondition(!monitor.connected && !chat.ready)
        monitor.pathChanged(.unsatisfied)
        precondition(monitor.networkChange == 0)
        // Both retries are now scheduled two seconds out. Only the path
        // change should interrupt them, without activation or a click.
        let start = ContinuousClock.now
        monitor.pathChanged(.satisfied)
        try await until { monitor.connected && chat.ready }
        precondition(start.duration(to: .now) < .milliseconds(1500))
    }
    precondition(chat.session == sessionID && transport.active)
    chat.detach()
    monitor.applicationWillTerminate(Notification(name: NSApplication.willTerminateNotification))
    signal(mode == "sleep" ? "awake" : "path recovered")
    exit(0)
}
let updates = ClientUpdates(host: project.host, inbox: inbox, store: cache, transport: transport)
var connected = false
var drops = 0
updates.updated = { _ in connected = true }
updates.disconnected = { _ in connected = false; drops += 1 }
let live = Task { await updates.follow() }
chat.activate()
try await until { connected && chat.ready }
precondition(chat.session == sessionID)
let log = transport.connectionLog
try await until { log.text.contains("updates connected") }
signal("connected")
if mode == "silence" {
    // Healthy idle streams survive both network hints and missed pings.
    for _ in 0..<20 {
        updates.retryNow()
        chat.retryNow()
        chat.wake()
        chat.activate()
    }
    try await Task.sleep(for: .seconds(11))
    precondition(connected && chat.ready && drops == 0)
    let start = ContinuousClock.now
    try Data().write(to: root.appending(path: "silent"))
    try await until { log.text.contains("chief dropped silent") && log.text.contains("updates dropped silent") }
    precondition(start.duration(to: .now) <= .seconds(11))
    try await until { connected && chat.ready && log.text.contains("updates connected recovered") }
    precondition(drops == 1 && chat.session == sessionID)
    chat.detach()
    live.cancel()
    await live.value
    log.flush()
    signal("recovered")
    exit(0)
}
if mode == "retry" {
    // An ordinary read failure must not disable either live stream.
    for status in [500, 408, 429, 200] {
        try Data(String(status).utf8).write(to: root.appending(path: "fail-snapshot"))
        do {
            _ = try await project.read()
            fatalError("Accepted a bad reply")
        } catch is TransportFailure {}
        precondition(transport.active && chat.ready)
    }
    // An older mini can legitimately go ten seconds between any two bytes.
    try await Task.sleep(for: .seconds(11))
    precondition(drops == 0 && chat.ready)
    signal("legacy idle")
    try await until { log.text.contains("updates failed rateLimited") && log.text.contains("chief failed gateway") }
    precondition(!connected && !chat.ready && transport.active)
    // Both loops now owe at least a two-second wait. Simulate activation,
    // a path hint and several user actions in a single run loop turn.
    let start = ContinuousClock.now
    for _ in 0..<20 {
        updates.retryNow()
        chat.retryNow()
        chat.activate()
    }
    try await until { chat.ready && connected && log.text.contains("updates connected recovered") }
    precondition(start.duration(to: .now) < .milliseconds(1500))
    precondition(chat.session == sessionID && chat.connectionFailure == nil)
    live.cancel()
    await live.value
    try Data().write(to: root.appending(path: "mismatch"))
    await updates.follow()
    precondition(transport.problem == .differentMini && !chat.ready)
    updates.retryNow()
    chat.retryNow()
    precondition(!transport.active && transport.account.mismatch == true)

    func checkLog() throws {
        log.flush()
        let directory = root.appending(path: "Connections")
        let persisted = try String(contentsOf: directory.appending(path: "history.json"), encoding: .utf8)
        let copy = ConnectionLog(directory: directory).text
        precondition(!copy.isEmpty && copy == log.text)
        for secret in [token, address, device, miniID, sessionID, "127.0.0.1", "fixture", "demo",
                       "Authorization", "private upstream error", "private message", "raw failure"] {
            precondition(!persisted.contains(secret) && !copy.contains(secret))
        }
    }
    precondition(log.text.contains("s down"))
    precondition(log.text.contains("s up") && log.text.contains("differentMini"))
    try checkLog()
    let trace = StreamTrace(.chief, log: log)
    let error = NSError(domain: NSURLErrorDomain, code: URLError.cannotFindHost.rawValue,
                        userInfo: [NSLocalizedDescriptionKey: "raw failure \(address) Authorization \(token) private message"])
    for _ in 0...ConnectionLog.limit { trace.failed(ConnectionReason(error)) }
    try checkLog()
    precondition(log.text.split(separator: "\n").count == ConnectionLog.limit)
    signal("retried")
    exit(0)
}
if mode == "overlap" {
    try await until { connected && log.text.contains("chief failed restarting") }
    precondition(!chat.ready && !log.text.contains("chief dropped upgrade"))
    signal("restarting")
} else {
    try await until {
        connected && chat.ready && log.text.contains("updates connected recovered") && log.text.contains("chief connected recovered")
    }
    precondition(log.text.contains("updates failed serverError") && log.text.contains("chief failed serverError"))
    precondition(chat.session == sessionID && transport.active)
    signal("client restarted")
    _ = readLine()
    let snapshot = try await project.read()
    precondition(snapshot.project == "demo" && chat.ready)
    signal("project offline")
    try await until { !chat.ready }
    precondition(log.text.contains("chief dropped upgrade"))
}
try await until { chat.ready }
precondition(chat.session == sessionID && transport.active && connected && chat.connectionFailure == nil)
precondition(transport.status(unreachable: MiniContact.shared.unreachable.contains(project)) == nil)
precondition(ServiceAccount.load(project.host, defaults: defaults) == transport.account)
precondition(transport.account.deviceID == device && transport.account.verified(project.host))
signal("chief restarted")
_ = readLine()
chat.stop()
try await until { !chat.running && chat.outstanding == nil }
live.cancel()
await live.value
precondition(log.text.contains("chief closed stopped"))
log.flush()
signal("stopped")
