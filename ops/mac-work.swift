// Compiled alongside a temporary, instrumented copy of ShapeMonitor.swift.
private func mark(_ event: String, _ values: Int...) {
    let at = Double(clock_gettime_nsec_np(CLOCK_UPTIME_RAW)) / 1e9
    print(at, event, values.map(String.init).joined(separator: " "))
    fflush(stdout)
}

// Observe the snapshot handed to WorkView (including local predictions).
// Finish the layout pass in an unshown window. This isn't a display timestamp.
private struct WorkMarker: NSViewRepresentable {
    let snapshot: Snapshot
    static var latest: Snapshot?
    static var window: NSWindow!

    func makeNSView(context: Context) -> NSView { NSView() }
    func updateNSView(_ view: NSView, context: Context) {
        let queued = snapshot.packets.filter { $0.group == "Queued" }.count
        if let old = Self.latest, old.through_seq == snapshot.through_seq,
           old.packets.filter({ $0.group == "Queued" }).count == queued { return }
        Self.latest = snapshot
        DispatchQueue.main.async {
            Self.window.contentView!.layoutSubtreeIfNeeded()
            mark("work", snapshot.through_seq, queued, snapshot.packets.count)
        }
    }
}

@main
private struct MeasureWork {
    @MainActor static func main() throws {
        let home = URL(fileURLWithPath: FileManager.default.currentDirectoryPath).resolvingSymlinksInPath()
        precondition(URL.applicationSupportDirectory.resolvingSymlinksInPath().path.hasPrefix(home.path + "/"))
        let project = Connection(host: "fixture", instance: "demo")
        let address = readLine()!
        let device = readLine()!
        let token = readLine()!
        let mini = readLine()!
        let account = ServiceAccount(address: address, miniID: mini, deviceID: device, enabled: true,
                                     verifiedFor: project.host + " " + address)
        UserDefaults.standard.setVolatileDomain([
            "sshHost": project.host, "smInstance": project.instance,
            "clientService/" + project.host: try JSONEncoder().encode(account)
        ], forName: UserDefaults.argumentDomain)

        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)
        let vault = TestCredentials()
        let route = ReadTransport(credentials: vault, sshIdentity: { _ in fatalError("Unexpected SSH") })
        ReadTransport.shared = route
        let monitor = NotificationDelegate(host: project.host, inbox: InboxModel(), store: .shared)
        let refreshes = SnapshotRefresh()
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 740, height: 580),
                              styleMask: [.borderless], backing: .buffered, defer: true)
        WorkMarker.window = window
        var subscriptions = Set<AnyCancellable>()
        monitor.batches.sink { mark($0.baseline ? "baseline" : "changes") }.store(in: &subscriptions)
        monitor.$delivering.removeDuplicates().sink { mark($0 ? "live" : "down") }.store(in: &subscriptions)
        monitor.disconnections.sink { _ in mark("drop") }.store(in: &subscriptions)
        route.resolved.sink { _, reply in
            guard case .success(_, _, let seq?) = reply else { fatalError("Decision failed") }
            mark("ack", seq)
        }.store(in: &subscriptions)

        let endpoint = try ServiceEndpoint(address)
        Task { @MainActor in
            await vault.save(token, host: project.host, endpoint: endpoint)
            route.select(project.host, account: account)
            let overview = Overview(refreshes: refreshes, monitor: monitor, settingsDrafts: .constant([:]))
            let host = NSHostingView(rootView: overview)
            window.contentView = host
            host.layoutSubtreeIfNeeded()
            // Unshown windows don't get a normal display clock.
            Timer.scheduledTimer(withTimeInterval: 1.0 / 60, repeats: true) { _ in
                MainActor.assumeIsolated { host.layoutSubtreeIfNeeded() }
            }
            while let line = await Task.detached(operation: { readLine() }).value {
                guard let work = WorkMarker.latest, route.enabled else { fatalError("Work not ready") }
                mark("submit")
                for id in line.split(separator: " ") {
                    let packet = work.packets.first { $0.id == "pkt_" + id }!
                    precondition(packet.group == "Needs you")
                    try! await project.decide(.go, packetID: packet.id, note: "", through: work.through_seq,
                                             history: work.history_id, title: packet.title)
                }
                mark("saved")
            }
            exit(0)
        }
        withExtendedLifetime(subscriptions) { app.run() }
    }
}
