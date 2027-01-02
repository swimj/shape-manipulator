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
if mode == "retry" {
    let old = #"[{"time":800000000,"stream":"updates","event":"dropped","reason":"silent","seconds":10}]"#
    try writePrivate(Data(old.utf8), to: root.appending(path: "Connections/history.json"))
}
let transport = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: root.appending(path: "journal")) { _ in
    fatalError("Unexpected verification")
}
ReadTransport.shared = transport
transport.select(project.host, account: ServiceAccount(address: address, miniID: miniID, deviceID: device,
                                                       enabled: true, verifiedFor: project.host + " " + address))
transport.account.save(project.host, defaults: defaults)
let inbox = InboxModel(store: NoticeStore(directory: root.appending(path: "inbox")), defaults: defaults)
if mode.hasPrefix("work-") {
    let discovery = Connection(host: project.host, instance: "")
    let client = try await transport.service(on: project.host)!
    let list = try JSONDecoder().decode(ProjectList.self, from: try await client.get(["projects"]))
    var saved = UpdateCheckpoint(list: list)
    _ = try saved.reconcile(list, baseline: true)
    cache.save(SavedRead(saved), as: .updates, for: discovery)
    var snapshots = LiveSnapshotCache(store: cache)
    snapshots.record(try await project.read(), for: project)
    let refreshes = SnapshotRefresh()
    let monitor = NotificationDelegate(host: project.host, inbox: inbox, store: cache)
    let observer = monitor.resets.sink { snapshots.remove($0) }
    defer { observer.cancel() }
    @MainActor func refresh(manual: Bool) {
        refreshes.runService(manual: manual) {
            let next = try await monitor.serviceSnapshot(project, previous: snapshots[project]?.value, refreshes: refreshes)
            precondition(snapshots.record(next, for: project))
        }
        if manual { precondition(refreshes.manualRefresh == .reading && refreshes.loading) }
    }
    @MainActor func deadline() -> ContinuousClock.Instant? {
        refreshes.serviceDeadline(delivering: monitor.delivering, needsRead: false, work: snapshots[project])
    }
    @MainActor func assertSavedCursor() {
        let current: SavedRead<UpdateCheckpoint>? = cache.load(.updates, for: discovery)
        precondition(current?.value.list.cursor == list.cursor)
    }
    if mode == "work-reset" || mode == "work-cuts" {
        await inbox.refresh(project).value
        precondition(inbox.hasSavedRead(project))
        cache.save(SavedRead(try await project.readWiki()), as: .wiki, for: project)
    }
    if mode == "work-no-frames" {
        // Open at the current cursor. Even a completed baseline doesn't
        // establish delivery. Make the first change after the HTTP open.
        monitor.reconnect()
        try await until { monitor.connected }
        precondition(!monitor.delivering)
    }
    signal("saved")
    let first = readLine()!
    if mode != "work-no-frames" { monitor.reconnect() }
    if mode == "work-reset" || mode == "work-block-updates" {
        try await until { transport.connectionLog.text.contains("updates failed") }
    } else {
        try await until { transport.connectionLog.text.contains("updates connected") }
    }
    if mode == "work-cuts" {
        let limit = ContinuousClock.now + .seconds(36)
        while !monitor.delivering {
            precondition(ContinuousClock.now < limit)
            if transport.histories.isEmpty { assertSavedCursor() }
            try await Task.sleep(for: .milliseconds(50))
        }
        let other = Connection(host: project.host, instance: "other")
        precondition(transport.histories[project] == 1 && transport.histories[other] == 1)
        precondition(cache.load(.wiki, for: project) as SavedRead<WikiSnapshot>? == nil)
        refresh(manual: true)
        try await until { !refreshes.loading }
        let page = snapshots[project]!.value
        precondition(Set(page.packets.map(\.id)) == ["pkt_first", "pkt_second", "pkt_third", "pkt_fourth"])
        precondition(deadline() == nil && page.history_id != saved.histories["demo"])
        signal("caught up")
        _ = readLine()
        try await until {
            let current: SavedRead<UpdateCheckpoint>? = cache.load(.updates, for: discovery)
            return current?.value.list.projects.first?.through_seq == page.through_seq + 1
        }
        signal("live")
    } else if mode == "work-reset" {
        let original = snapshots[project]!
        signal("reading")
        _ = readLine() // A higher-sequence replacement, with discovery unavailable.
        refresh(manual: true)
        try await until { !refreshes.loading }
        precondition(refreshes.serviceFailure != nil && snapshots[project]?.fetchedAt == original.fetchedAt)
        precondition(inbox.hasSavedRead(project) && transport.histories[project] == nil)
        signal("preserved")
        _ = readLine()
        refresh(manual: true)
        try await until { !refreshes.loading }
        let replacement = snapshots[project]!
        precondition(refreshes.serviceFailure == nil && replacement.value.through_seq > original.value.through_seq)
        precondition(replacement.value.history_id != original.value.history_id)
        precondition(!inbox.hasSavedRead(project) && transport.histories[project] == 1)
        precondition(cache.load(.wiki, for: project) as SavedRead<WikiSnapshot>? == nil)
        assertSavedCursor()

        // Let the stream confirm another replacement while this read is on the wire.
        try Data().write(to: root.appending(path: "hold"))
        refresh(manual: true)
        try await until { FileManager.default.fileExists(atPath: root.appending(path: "held").path) }
        _ = readLine()
        monitor.reconnect()
        try await until { monitor.delivering && transport.histories[project] == 2 }
        precondition(snapshots[project] == nil)
        try FileManager.default.removeItem(at: root.appending(path: "hold"))
        try await until { !refreshes.loading }
        precondition(snapshots[project] == nil && cache.load(.snapshot, for: project) as SavedRead<Snapshot>? == nil)
        refresh(manual: true)
        try await until { !refreshes.loading }
        precondition(snapshots[project]?.value.packets.map(\.id) == ["pkt_newest"])
        precondition(deadline() == nil) // A healthy stream needs no idle Work poll.
        signal("discarded")
    } else {
        for i in 0..<(mode == "work-no-frames" ? 6 : 1) {
            let packet = i == 0 ? first : readLine()!
            precondition(deadline() == refreshes.idleSince! + .seconds(5))
            let limit = ContinuousClock.now + .seconds(10)
            while snapshots[project]?.value.packets.contains(where: { $0.id == "pkt_" + packet }) != true {
                precondition(ContinuousClock.now < limit, "Work stayed stale while snapshot reads were available")
                if let due = deadline(), due <= .now { refresh(manual: false) }
                try await Task.sleep(for: .milliseconds(50))
            }
            precondition(!monitor.delivering && snapshots.isLive(project, through: snapshots[project]!.value.through_seq))
            assertSavedCursor()
            signal(packet)
        }
        let date = snapshots[project]!.fetchedAt
        try Data("502".utf8).write(to: root.appending(path: "fail-snapshot"))
        refresh(manual: true)
        try await until { !refreshes.loading }
        precondition(refreshes.manualRefresh == .failed && refreshes.serviceFailure?.transport == true)
        precondition(deadline() == refreshes.idleSince! + .seconds(15))
        precondition(snapshots[project]?.fetchedAt == date)
        refresh(manual: true)
        try await until { !refreshes.loading }
        precondition(refreshes.manualRefresh == .updated && snapshots[project]!.fetchedAt > date)
        precondition(deadline() == refreshes.idleSince! + .seconds(5))
        precondition(transport.status(unreachable: MiniContact.shared.unreachable.contains(project)) == nil)
        assertSavedCursor()
        if mode == "work-no-frames" {
            precondition(!transport.connectionLog.showBufferingHint)
            // A slow automatic refresh plus a burst of requests owes one fresh read.
            func requests() throws -> Int {
                try String(contentsOf: root.appending(path: "reads"), encoding: .utf8).split(separator: "\n").count
            }
            let before = try requests()
            try Data().write(to: root.appending(path: "hold"))
            refresh(manual: false)
            try await until { FileManager.default.fileExists(atPath: root.appending(path: "held").path) }
            for _ in 0..<10 { refresh(manual: true) }
            try await Task.sleep(for: .milliseconds(5500))
            precondition(deadline() == nil && (try? requests()) == before + 1)
            try FileManager.default.removeItem(at: root.appending(path: "hold"))
            try await until { !refreshes.loading }
            precondition(refreshes.manualRefresh == .updated && (try? requests()) == before + 2)
        } else if mode == "work-partial" {
            try Data("401".utf8).write(to: root.appending(path: "fail-snapshot"))
            refresh(manual: true)
            try await until { !refreshes.loading }
            precondition(transport.problem == .revoked && !transport.active)
        } else if mode == "work-block-updates" {
            signal("check identity")
            _ = readLine()
            refresh(manual: true)
            try await until { !refreshes.loading }
            precondition(transport.problem == .differentMini && !transport.active)
            precondition(snapshots[project]?.value.history_id == saved.histories[project.instance])
        }
        signal("manual")
    }
    monitor.applicationWillTerminate(Notification(name: NSApplication.willTerminateNotification))
    exit(0)
}
if mode == "buffer" {
    let monitor = NotificationDelegate(host: project.host, inbox: inbox, store: cache)
    let chat = monitor.chiefs.chat(for: project)
    let log = transport.connectionLog
    let refreshes = SnapshotRefresh()
    var snapshots = LiveSnapshotCache(store: cache)
    var hints = 0
    let subscription = log.$showBufferingHint.sink { if $0 { hints += 1 } }
    defer { subscription.cancel() }
    monitor.reconnect()
    chat.activate()
    try await until { monitor.connected && log.text.contains("chief connected") }
    precondition(!monitor.delivering && !chat.ready)
    signal("connected")

    let deadline = ContinuousClock.now + .seconds(52)
    var polled = false
    while log.text.components(separatedBy: "dropped silent").count < 7 {
        precondition(!monitor.delivering && !chat.ready && ContinuousClock.now < deadline)
        if let due = refreshes.serviceDeadline(delivering: monitor.delivering, needsRead: false,
                                               work: snapshots[project]), due <= .now {
            refreshes.runService(manual: false) {
                let next = try await monitor.serviceSnapshot(project, previous: snapshots[project]?.value, refreshes: refreshes)
                precondition(snapshots.record(next, for: project))
            }
        }
        if !polled, snapshots[project]?.value.packets.contains(where: { $0.id == "pkt_buffered" }) == true {
            polled = true
            signal("polling")
        }
        if log.showBufferingHint { log.showBufferingHint = false }
        // Typing or activating repeatedly cannot defeat the cooldown.
        monitor.reconnect()
        chat.retryNow()
        chat.activate()
        try await Task.sleep(for: .milliseconds(150))
    }
    precondition(polled && hints == 1 && log.text.contains("bytes, no events"))
    precondition(log.text.contains("read snapshot ok") && log.text.contains(" ms") && !log.text.contains("private-proxy"))
    try FileManager.default.removeItem(at: root.appending(path: "buffer"))
    try await Task.sleep(for: .seconds(4))
    try await until { monitor.delivering && chat.ready }
    precondition(chat.session == sessionID && hints == 1)
    @MainActor func highWater() -> Int? {
        let saved: SavedRead<UpdateCheckpoint>? = cache.load(.updates, for: Connection(host: project.host, instance: ""))
        return saved?.value.list.projects.first?.through_seq
    }
    let through = snapshots[project]!.value.through_seq
    precondition(highWater() == through)
    signal("recovered")
    try await until { highWater() == through + 1 }
    monitor.applicationWillTerminate(Notification(name: NSApplication.willTerminateNotification))
    signal("live")
    exit(0)
}
if mode == "sleep" || mode == "network" || mode == "unflushed" {
    let monitor = NotificationDelegate(host: project.host, inbox: inbox, store: cache)
    let chat = monitor.chiefs.chat(for: project)
    let center = NotificationCenter()
    monitor.observeSleep(center)
    let log = transport.connectionLog
    monitor.reconnect()
    chat.activate()
    if mode == "unflushed" {
        signal("connected")
        // URLSession can withhold even the response until a body byte
        // arrives. The request timeout must back off and recover too.
        let deadline = ContinuousClock.now + .seconds(45)
        while !monitor.delivering || !chat.ready {
            precondition(ContinuousClock.now < deadline)
            try await Task.sleep(for: .milliseconds(100))
        }
        precondition(log.text.components(separatedBy: "(no body bytes)").count == 3)
        precondition(chat.session == sessionID && !log.showBufferingHint)
        monitor.applicationWillTerminate(Notification(name: NSApplication.willTerminateNotification))
        signal("live")
        exit(0)
    }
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
let chat = ChiefChat(project, defaults: defaults, store: cache) { _, _ in fatalError("Unexpected SSH") }
let updates = ClientUpdates(host: project.host, inbox: inbox, store: cache, transport: transport)
var connected = false
var drops = 0
var liveChanges = 0
updates.updated = { batch in
    connected = true
    if !batch.baseline && batch.changed.contains(project.instance) { liveChanges += 1 }
}
updates.disconnected = { _ in connected = false; drops += 1 }
let live = Task { await updates.follow() }
chat.activate()
try await until { connected && chat.ready }
precondition(chat.session == sessionID)
let log = transport.connectionLog
try await until { log.text.contains("updates connected") }
signal("connected")
if mode == "host-loss" {
    try await until { !chat.running }
    precondition(chat.stateLabel == "Stopped" && chat.session == sessionID && connected)
    live.cancel()
    await live.value
    signal("paused")
    exit(0)
}
if mode == "slow" {
    try await Task.sleep(for: .seconds(16))
    try await until { liveChanges > 0 }
    precondition(drops == 0 && connected && chat.ready && chat.session == sessionID)
    precondition(!log.text.contains("dropped") && !log.text.contains("failed") && !log.showBufferingHint)
    chat.detach()
    live.cancel()
    await live.value
    log.flush()
    signal("live")
    exit(0)
}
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
    precondition(inbox.refreshing(project) && FileManager.default.fileExists(atPath: root.appending(path: "held").path))
    let start = ContinuousClock.now
    try Data().write(to: root.appending(path: "silent"))
    try await until { log.text.contains("chief dropped silent") && log.text.contains("updates dropped silent") }
    precondition(start.duration(to: .now) <= .seconds(11))
    precondition(log.text.components(separatedBy: "(received events)").count == 3 && !log.showBufferingHint)
    try await until { connected && chat.ready && log.text.contains("updates connected recovered") }
    precondition(drops == 1 && chat.session == sessionID)
    // No changes during the gap. Let the original page finish, with no
    // cancellation or second read queued by the matching baseline.
    try FileManager.default.removeItem(at: root.appending(path: "hold-notices"))
    try await until { inbox.verified([project]) && !inbox.refreshing(project) }
    precondition(log.text.components(separatedBy: "read notices ").count == 2)
    chat.detach()
    live.cancel()
    await live.value
    log.flush()
    signal("recovered")
    exit(0)
}
if mode == "retry" {
    precondition(log.text.contains("updates dropped silent after 10s up"))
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
    precondition(log.text.contains("read snapshot serverError") && log.text.contains(" ms"))
    try checkLog()
    let trace = StreamTrace(.chief, log: log)
    log.request(.read, .snapshot, .ok, start: .now - .milliseconds(320), end: .now,
                ticket: RequestTicket(), mini: nil, waiting: false)
    for floor in [0, 5, 15, 45, 45] {
        trace.requesting()
        trace.connected(intermediary: true)
        // An initial event on every attempt cannot hide repeated stalls,
        // but also isn't evidence of a proxy holding the entire response.
        trace.received(event: true)
        trace.advancedReplay()
        trace.failed(.silent)
        precondition(trace.retryFloor == floor && !log.showBufferingHint)
    }
    trace.requesting()
    trace.connected(intermediary: false)
    let now = ContinuousClock.now
    trace.received(event: true, at: now)
    trace.received(event: false, at: now + .seconds(6))
    precondition(trace.retryFloor == 0)
    trace.close(.cancelled)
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
