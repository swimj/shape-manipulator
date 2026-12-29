import SwiftUI
import Combine
import UserNotifications
import Network
import Carbon.HIToolbox
#if SM_UPDATES
import Sparkle

@MainActor
private final class AppUpdates: NSObject, ObservableObject, SPUUpdaterDelegate {
    private lazy var updater = SPUUpdater(
        hostBundle: .main, applicationBundle: .main,
        userDriver: SPUStandardUserDriver(hostBundle: .main, delegate: nil), delegate: self
    )
    private var probeTimer: AnyCancellable?
    @Published private(set) var canCheck = false
    @Published private(set) var updateAvailable = false

    override init() {
        super.init()
        do { try updater.start() } catch {
            NSLog("Couldn't start Sparkle: %@", error.localizedDescription)
            return
        }
        updater.publisher(for: \.canCheckForUpdates).assign(to: &$canCheck)
        probe()
        probeTimer = Timer.publish(every: 4 * 60 * 60, tolerance: 60, on: .main, in: .common)
            .autoconnect().sink { [weak self] _ in self?.probe() }
    }

    private func probe() {
        guard !updater.sessionInProgress else { return }
        updater.checkForUpdateInformation()
    }

    func checkForUpdates() {
        updater.checkForUpdates()
    }

    func updater(_ updater: SPUUpdater, didFindValidUpdate item: SUAppcastItem) {
        updateAvailable = true
    }

    func updater(_ updater: SPUUpdater, didAbortWithError error: Error) {
        // Sparkle also reports an up-to-date app through this callback.
        updateAvailable = false
    }

    func updater(_ updater: SPUUpdater, userDidMake choice: SPUUserUpdateChoice,
                 forUpdate item: SUAppcastItem, state: SPUUserUpdateState) {
        if choice == .skip { updateAvailable = false }
    }
}
#endif

private enum RefreshInterval: Int, CaseIterable {
    case fifteenSeconds = 15, oneMinute = 60, fiveMinutes = 300, twentyMinutes = 1200

    var label: String { self == .fifteenSeconds ? "15 s" : "\(rawValue / 60) min" }
}

@MainActor
private final class NotificationDelegate: NSObject, NSApplicationDelegate, ObservableObject, UNUserNotificationCenterDelegate {
    let inbox: InboxModel
    private let store: ReadStore
    private(set) lazy var chiefs = ChiefChats(store: store)

    override init() {
        inbox = InboxModel()
        store = .shared
        super.init()
    }

    #if SM_CLIENT_TESTS
    init(host: String, inbox: InboxModel, store: ReadStore) {
        self.host = host
        self.inbox = inbox
        self.store = store
        super.init()
    }
    #endif

    @Published var pending: BannerTarget?
    var openOverview: (() -> Void)?
    var windowOpen = false
    private var host = ""
    private var interval = RefreshInterval.fiveMinutes
    private var projects: Set<Connection> = []
    private var polling: Task<Void, Never>?
    private(set) var updates: ClientUpdates?
    let batches = PassthroughSubject<UpdateCheckpoint.Batch, Never>()
    let resets = PassthroughSubject<Connection, Never>()
    let disconnections = PassthroughSubject<ReadFailure, Never>()
    @Published private(set) var connected = false
    @Published private(set) var delivering = false
    private var transport: ReadTransport { .shared }
    private var deliveries: [Connection: Task<Void, Never>] = [:]
    private var generation = UUID()
    private var merges: [Connection: [Banner]] = [:]
    private var timers: [Connection: Task<Void, Never>] = [:]
    private let network = NWPathMonitor()
    private var path: NWPath?
    @Published private(set) var networkChange = 0

    func applicationWillTerminate(_ notification: Notification) {
        network.cancel()
        chiefs.terminate()
        reset()
        SharedSSH.app.select("")
        store.flush()
        transport.connectionLog.flush()
    }

    func applicationWillFinishLaunching(_ notification: Notification) {
        if let initial = UserDefaults.standard.string(forKey: "sshHost") {
            host = initial
            SharedSSH.app.select(initial)
            transport.select(initial, account: ServiceAccount.load(initial))
        }
        UNUserNotificationCenter.current().delegate = self
        inbox.deliver = { [weak self] banners in self?.enqueue(banners) }
        observeSleep(NSWorkspace.shared.notificationCenter)
        network.pathUpdateHandler = { [weak self] next in
            Task { @MainActor in
                guard let self else { return }
                if let path = self.path, path != next { self.pathChanged(next.status) }
                self.path = next
            }
        }
        network.start(queue: DispatchQueue(label: "sm.network-path"))
    }

    func observeSleep(_ center: NotificationCenter) {
        center.addObserver(self, selector: #selector(sleep), name: NSWorkspace.willSleepNotification, object: nil)
        center.addObserver(self, selector: #selector(wake), name: NSWorkspace.didWakeNotification, object: nil)
    }

    func pathChanged(_ status: NWPath.Status) {
        if transport.enabled {
            if status == .satisfied {
                updates?.retryNow()
                chiefs.retryNow()
            }
        } else {
            for project in projects { inbox.refresh(project) }
            if !host.isEmpty { networkChange += 1 }
        }
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        updates?.retryNow()
        chiefs.retryNow()
    }

    @objc private func sleep() {
        transport.connectionLog.clearHint()
        chiefs.sleep()
        updates?.sleep()
        reset()
    }

    @objc private func wake() {
        chiefs.wake()
        reconnect()
    }

    private func reset() {
        polling?.cancel()
        updates = nil
        connected = false
        delivering = false
        inbox.stop()
        for timer in timers.values { timer.cancel() }
        timers.removeAll()
        merges.removeAll()
        generation = UUID()
    }

    @objc func reconnect() {
        if let updates {
            updates.retryNow()
            return
        }
        reset()
        poll()
    }

    func serviceSnapshot(_ project: Connection, previous: Snapshot?, refreshes: SnapshotRefresh,
                         selectedPacket: String? = nil, background: Bool = false) async throws -> Snapshot {
        guard let updates, transport.active else { throw CancellationError() }
        let generation = transport.histories[project]
        let next = try await refreshes.snapshot(for: project, background: background, selectedPacket: selectedPacket)
        guard self.updates === updates else { throw CancellationError() }
        try await updates.check(next, for: project, previous: previous, generation: generation, connected: connected)
        try Task.checkCancellation()
        guard self.updates === updates, transport.active else { throw CancellationError() }
        return next
    }

    func configure(host: String, interval: RefreshInterval, account: ServiceAccount? = nil) {
        let saved = ServiceAccount.load(host)
        var choice = account ?? saved
        // Verification or revocation may finish while Preferences is open.
        if choice.deviceID != nil && choice.deviceID == saved.deviceID {
            let enabled = choice.enabled
            choice = saved
            choice.enabled = enabled
        }
        if self.host != host || transport.account != choice ||
            (account != nil && (transport.problem != nil || transport.verificationIssue != nil)) {
            if account != nil { choice.save(host) }
            transport.select(host, account: choice)
            reset()
            projects.removeAll()
            SharedSSH.app.select(host)
            self.host = host
        }
        self.interval = interval
        if let updates {
            // The stream outlives the workspace. Bring a reopened window up
            // to date without disconnecting the Inbox.
            if connected {
                Task { @MainActor [weak self] in
                    guard self?.updates === updates, self?.connected == true else { return }
                    updates.refreshViews()
                }
            } else { updates.retryNow() }
            return
        }
        poll()
    }

    func discovered(_ names: [String], on host: String) {
        guard host == self.host else { return }
        let current = Set(names.map { Connection(host: host, instance: $0) })
        inbox.keep(current)
        for connection in current.subtracting(projects) { inbox.refresh(connection) }
        projects = current
    }

    // A slow project never gates the next one's notices. With the window open
    // Overview supplies discovery and extra selected reads on heartbeat changes.
    private func poll() {
        polling?.cancel()
        guard !host.isEmpty else { return }
        if transport.enabled {
            let stream = ClientUpdates(host: host, inbox: inbox, store: store, transport: transport)
            updates = stream
            stream.connecting = { [weak self] in self?.delivering = false }
            stream.delivering = { [weak self] in
                if self?.delivering == false { self?.delivering = true }
            }
            stream.resetView = { [weak self] project in
                self?.timers.removeValue(forKey: project)?.cancel()
                self?.merges[project] = nil
                self?.resets.send(project)
            }
            stream.updated = { [weak self] batch in
                guard let self else { return }
                self.projects = Set(batch.names.map { Connection(host: self.host, instance: $0) })
                self.connected = true
                self.batches.send(batch)
            }
            stream.disconnected = { [weak self] failure in
                self?.delivering = false
                self?.connected = false
                self?.disconnections.send(failure)
            }
            polling = Task { await stream.follow() }
            return
        }
        polling = Task {
            while !Task.isCancelled {
                for project in projects { inbox.refresh(project) }
                if !windowOpen {
                    let root = Connection(host: host, instance: "")
                    if let names = try? await root.instances(), !Task.isCancelled {
                        discovered(names, on: root.host)
                    }
                }
                do { try await Task.sleep(for: .seconds(interval.rawValue)) } catch { return }
            }
        }
    }

    private func enqueue(_ banners: [Banner]) {
        for banner in banners where banner.kind.enabled() {
            guard banner.kind == .merge else { post(banner); continue }
            let connection = banner.target.connection
            merges[connection, default: []].append(banner)
            guard timers[connection] == nil else { continue }
            timers[connection] = Task {
                do { try await Task.sleep(for: .seconds(20)) } catch { return }
                timers[connection] = nil
                if let group = merges.removeValue(forKey: connection) { post(.merged(group)) }
            }
        }
    }

    private func post(_ banner: Banner) {
        let connection = banner.target.connection
        let prior = deliveries[connection]
        let history = transport.histories[connection]
        // Keep each chain across resets so an in-flight add can finish saving
        // its coverage before a replacement summary is considered.
        deliveries[connection] = Task { [generation] in
            await prior?.value
            guard self.generation == generation, history == transport.histories[connection],
                  projects.contains(connection), inbox.ready(banner) != nil else { return }
            let center = UNUserNotificationCenter.current()
            do {
                guard try await center.requestAuthorization(options: [.alert]),
                      self.generation == generation, projects.contains(connection) else { return }
                if banner.kind == .onReturn {
                    await inbox.refresh(connection).value
                }
                guard self.generation == generation, history == transport.histories[connection],
                      projects.contains(connection), let banner = inbox.ready(banner) else { return }
                let content = UNMutableNotificationContent()
                content.title = banner.title
                content.body = banner.body
                content.sound = nil
                content.userInfo = ["target": try JSONEncoder().encode(banner.target)]
                let request = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
                try await center.add(request)
                if history == transport.histories[connection] { try await inbox.posted(banner) }
            } catch {
                NSLog("Couldn't post banner: %@", error.localizedDescription)
            }
        }
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
                                            willPresent notification: UNNotification) async -> UNNotificationPresentationOptions {
        [.banner, .list]
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
                                            didReceive response: UNNotificationResponse) async {
        guard response.actionIdentifier == UNNotificationDefaultActionIdentifier else { return }
        let data = response.notification.request.content.userInfo["target"] as? Data
        await MainActor.run {
            if let data { pending = try? JSONDecoder().decode(BannerTarget.self, from: data) }
            NSApp.activate()
            openOverview?()
            if let window = NSApp.windows.first(where: { $0.identifier?.rawValue == "overview" })
                ?? NSApp.windows.first(where: { $0.canBecomeMain && $0.isMiniaturized }) {
                if window.isMiniaturized { window.deminiaturize(nil) }
                window.makeKeyAndOrderFront(nil)
            }
        }
    }
}

#if !SM_CLIENT_TESTS
private struct ProjectSelection: FocusedValueKey {
    typealias Value = ProjectSelection
    let projects: [String]
    let selection: Binding<String>
    let show: (Destination) -> Void
    let preferences: () -> Void
    let draftProjects: Set<String>

    func cycle(by step: Int) {
        selection.wrappedValue = Workspace.cycle(selection.wrappedValue, in: projects, by: step)
    }

    var picker: some View {
        Picker("Project", selection: selection) {
            ForEach(projects, id: \.self) { name in
                Text(name + (draftProjects.contains(name) ? " · Settings draft" : "")).tag(name)
            }
        }
        .pickerStyle(.inline)
    }
}

private extension FocusedValues {
    var projectSelection: ProjectSelection? {
        get { self[ProjectSelection.self] }
        set { self[ProjectSelection.self] = newValue }
    }
}

private struct ProjectCommands: Commands {
    @FocusedValue(\.projectSelection) private var selection

    var body: some Commands {
        CommandGroup(replacing: .appSettings) {
            Button("Preferences…") { selection?.preferences() }
                .keyboardShortcut(",").disabled(selection == nil)
        }
        CommandGroup(after: .toolbar) {
            Group {
                Button("Chief") { selection?.show(.chief) }.keyboardShortcut("1")
                Button("Work") { selection?.show(.work) }.keyboardShortcut("2")
                Button("Inbox") { selection?.show(.inbox) }.keyboardShortcut("3")
                Button("Backlog") { selection?.show(.backlog) }.keyboardShortcut("4")
                Button("Merges") { selection?.show(.merges) }.keyboardShortcut("5")
                Button("Wiki") { selection?.show(.wiki) }
                Button("Recent activity") { selection?.show(.activity) }
                Button("Project Settings") { selection?.show(.settings) }
            }
            .disabled(selection?.selection.wrappedValue.isEmpty ?? true)
        }
        CommandMenu("Project") {
            Group {
                Button("Next Project") { selection?.cycle(by: 1) }
                Button("Previous Project") { selection?.cycle(by: -1) }
            }
            .disabled((selection?.projects.count ?? 0) < 2)
            if let selection, !selection.projects.isEmpty {
                Divider()
                selection.picker
            }
        }
    }
}

@main
struct ShapeMonitor: App {
    @NSApplicationDelegateAdaptor(NotificationDelegate.self) private var notificationDelegate
    @StateObject private var refreshes = SnapshotRefresh()
    @ViewState private var settingsDrafts: [Connection: SettingsDraft] = [:]
    #if SM_UPDATES
    @StateObject private var updates = AppUpdates()
    #endif

    var body: some Scene {
        // A primary Window quits on close. Give the group one stable value so
        // notification clicks reuse the same workspace, including when minimized.
        WindowGroup("Shape Manipulator", id: "overview", for: String.self) { _ in
            Overview(refreshes: refreshes, monitor: notificationDelegate, settingsDrafts: $settingsDrafts)
                #if SM_UPDATES
                .environmentObject(updates)
                #endif
        } defaultValue: { "overview" }
        .defaultSize(width: 740, height: 580)
        .windowToolbarStyle(.unified(showsTitle: false))
        .commands {
            CommandGroup(replacing: .newItem) {
                Button("Show Shape Manipulator") { notificationDelegate.openOverview?() }.keyboardShortcut("n")
            }
            ProjectCommands()
            #if SM_UPDATES
            CommandGroup(after: .appInfo) {
                Button("Check for Updates…", action: updates.checkForUpdates)
                    .disabled(!updates.canCheck)
            }
            #endif
        }
    }
}

private struct StreamHint: View {
    @ObservedObject var log: ConnectionLog

    var body: some View {
        if log.showBufferingHint {
            HStack {
                Text("Reads work, but live streams open without sending events. A proxy may be buffering them. Check whether your proxy app passes streaming responses through immediately.")
                    .fixedSize(horizontal: false, vertical: true)
                Spacer()
                Button("Dismiss") { log.showBufferingHint = false }
            }
            .font(.callout).padding(8)
        }
    }
}

private struct Overview: View {
    @ObservedObject var refreshes: SnapshotRefresh
    @ObservedObject private var connectionLog = ReadTransport.shared.connectionLog
    @ObservedObject private var contact = MiniContact.shared
    private var unreachable: Bool { contact.unreachable.contains(connection) }
    #if SM_UPDATES
    @EnvironmentObject private var updates: AppUpdates
    #endif
    @AppStorage("sshHost") private var host = ""
    @AppStorage("smInstance") private var instance = ""
    @AppStorage("snapshotRefreshInterval") private var refreshInterval = RefreshInterval.fiveMinutes
    @ViewState private var discovered: [String]?
    @ViewState private var cachedProjects: [String] = []
    private var projects: [String] { discovered ?? cachedProjects }
    @ViewState private var connectionChange = 0
    @ObservedObject private var transport = ReadTransport.shared
    @ViewState private var resetViews: [Connection: Int] = [:]
    @ViewState private var mergeChanges: [Connection: Int] = [:]
    @ViewState private var serviceBackground = PendingSnapshots()
    private var service: Bool { transport.enabled }
    @ViewState private var sleeping = false
    private var streamReady: Bool { !service || (monitor.connected && transport.active) }
    private var projectReady: Bool { streamReady || (transport.active && snapshots.isLive(connection)) }

    @ViewState private var projectKeyMonitor: Any?
    @ViewState private var discoveryError: ReadFailure?
    @ViewState private var heartbeatError: ReadFailure?
    @ViewState private var snapshots = LiveSnapshotCache(store: .shared)
    @ObservedObject var monitor: NotificationDelegate
    @Environment(\.openWindow) private var openWindow
    private var inbox: InboxModel { monitor.inbox }
    @ViewState private var reveal: InboxItem.ID?
    @ViewState private var inboxCurrentOnly = false
    @ViewState private var mergeReveal: MergeItem.ID?
    @ViewState private var mergesCurrentOnly = false
    @ViewState private var mergesRefresh = 0
    @ViewState private var openedMerge: MergeItem?
    private var chiefs: ChiefChats { monitor.chiefs }
    @Binding var settingsDrafts: [Connection: SettingsDraft]
    @StateObject private var wikiCache = WikiCache(store: .shared)
    @ViewState private var error: ReadFailure?
    @ViewState private var confirmation: PacketDecision?
    @ViewState private var settings = false
    @ViewState private var workspace = Workspace()
    private var connection: Connection { Connection(host: host, instance: instance) }
    private var snapshot: Snapshot? {
        snapshots[connection]?.value.displaying(transport.effects(for: connection), selected: workspace[connection].packetID)
    }

    private var discoveryReady: Bool { streamReady && discovered != nil && discoveryError == nil }

    @ViewState private var legacy = false
    private var windowStatus: ConnectionStatus? {
        let chatVisible = workspace[connection].showsChief && confirmation == nil
        return transport.status(unreachable: unreachable, need: chatVisible ? .chat : nil, legacy: legacy)
    }

    private func respond(_ action: ConnectionStatus.Action) {
        switch action {
        case .preferences: settings = true
        case .keychain, .check:
            monitor.configure(host: host, interval: refreshInterval, account: transport.account)
        case .retry:
            refresh()
            chiefs.existing(connection)?.retryNow()
        case .copy: break // Handled by the prompt.
        }
    }

    private var view: Destination { workspace[connection].destination }
    private var readError: ReadFailure? {
        if service { return refreshes.serviceFailure }
        let failures = [error, discoveryError, heartbeatError].compactMap { $0 }
        return failures.first { !$0.transport } ?? failures.first
    }

    var body: some View {
        VStack(spacing: 0) {
            if let status = windowStatus, !status.inComposer {
                ConnectionPrompt(status: status, perform: respond).id(status)
            }
            if service && transport.active { StreamHint(log: transport.connectionLog) }
            // Keep the controls reachable when a pending item leaves the list,
            // the window reopens in another view or the active project changes.
            let elsewhere = transport.pending.filter { change in
                guard change.delivery != nil else { return false }
                if case .packet(let id) = change.target, change.project == instance, view == .work,
                   workspace[connection].packetID == id, let snapshot, workspace[connection].selectedPacket(in: snapshot) != nil {
                    return false
                }
                return true
            }
            if !elsewhere.isEmpty {
                DeliverySummary(changes: elsewhere)
            }
            if let notice = transport.notices.last(where: { !$0.routine }) {
                HStack {
                    Text(verbatim: notice.text).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                    Spacer()
                    Button(notice.needsReview ? "I’ve checked" : "Dismiss") { transport.dismiss(notice) }
                }.padding(8)
            }
            if service, refreshes.manualRefresh == .failed, let failure = readError, transport.problem == nil {
                HStack {
                    Text("Couldn’t refresh Work.").help(failure.detail)
                    if windowStatus?.action != .retry {
                        Button("Retry") { refresh() }.buttonStyle(.borderless)
                    }
                }.font(.callout).padding(.horizontal)
            } else if transport.problem == nil,
               instance.isEmpty || (view.usesSnapshot && (view != .wiki || snapshot?.includedWiki != nil)) {
                if let readError {
                    ReadProblem(failure: readError).padding(.horizontal)
                }
            }
            if !host.isEmpty, !instance.isEmpty {
                WorkspacePanes(chat: workspace[connection].showsChief ? chiefs.chat(for: connection) : nil,
                               fullChat: view == .chief, close: { workspace[connection].reviewOpen = false }) {
                    content
                }
                .task(id: missingPacket) {
                    if let id = missingPacket, openedMerge?.connection != connection || openedMerge?.entry.packet_id != id {
                        openedMerge = MergeItem.saved(packet: id, for: connection)
                    }
                }
                .id(connection)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if host.isEmpty {
                VStack(spacing: 12) {
                    Text("Connect to your Mac mini").font(.title3)
                    Button("Preferences…") { settings = true }
                }.frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                placeholder
            }
        }
        .frame(minWidth: 520, minHeight: 360)
        .navigationTitle(projectTitle)
        .focusedSceneValue(\.projectSelection, projectSelection)
        .toolbar {
            if #available(macOS 26, *) {
                projectMenu.sharedBackgroundVisibility(.hidden)
                viewPicker.sharedBackgroundVisibility(.hidden)
            } else {
                projectMenu
                viewPicker
            }
            ToolbarItem {
                Menu {
                    Button("Merges") { show(.merges) }
                    Button("Backlog") { show(.backlog) }
                    Button("Wiki") { show(.wiki) }
                    Button("Recent activity") { show(.activity) }
                    Divider()
                    Button(settingsTitle) { show(.settings) }
                } label: {
                    Label("More views", systemImage: settingsDrafts[connection] == nil
                          ? "ellipsis.circle" : "ellipsis.circle.fill")
                    .foregroundStyle(settingsDrafts[connection] == nil ? Color.primary : Color.orange)
                }
                .disabled(instance.isEmpty)
                .help(settingsDrafts[connection] == nil ? "More views" : settingsTitle)
            }
            ToolbarItem {
                Button {
                    if transport.problem == .update { respond(.check) }
                    refresh()
                } label: {
                    Label("Refresh", systemImage: "arrow.clockwise")
                }
                .keyboardShortcut("r").disabled(host.isEmpty).help("Refresh (⌘R)")
            }
            #if SM_UPDATES
            if updates.updateAvailable {
                ToolbarItem {
                    Button(action: updates.checkForUpdates) {
                        Label("Update available", systemImage: "arrow.down.circle.fill")
                    }
                    .help("Update available").disabled(!updates.canCheck)
                }
            }
            #endif
        }
        .sheet(item: $confirmation) { decision in
            DecisionConfirmation(decision: decision, canSubmit: {
                decision.connection == connection && decision.reset == transport.histories[connection]
            }) {
                if decision.connection == connection {
                    snapshots.invalidate()
                    refresh(discoverProjects: false)
                } else {
                    snapshots.remove(decision.connection)
                }
            }
        }
        .sheet(isPresented: $settings) {
            PreferencesForm(host: host, interval: refreshInterval) { newHost, interval, account in
                refreshInterval = interval
                if host != newHost {
                    discovered = nil
                    discoveryError = nil
                    select("")
                    host = newHost
                    restoreProjects()
                }
                settings = false
                prepareForChange()
                monitor.configure(host: newHost, interval: interval, account: account)
                if !service { refresh() }
            }
        }
        .onPreferenceChange(MiniUpdateRequired.self) { legacy = $0 }
        .environment(\.windowStatus, windowStatus)
        .onAppear {
            sleeping = false
            monitor.windowOpen = true
            monitor.openOverview = { [openWindow] in openWindow(id: "overview", value: "overview") }
            monitor.configure(host: host, interval: refreshInterval)
            monitorProjectShortcuts()
            if !host.isEmpty {
                restoreProjects()
                snapshots.invalidate()
                snapshots.restore(connection)
                if !service { refresh() }
            }
        }
        .onDisappear {
            monitor.windowOpen = false
            if service { refreshes.cancel() }
            chiefs.existing(connection)?.detach()
            if let projectKeyMonitor { NSEvent.removeMonitor(projectKeyMonitor) }
            projectKeyMonitor = nil
        }
        .onReceive(monitor.resets) { resetView($0) }
        .onReceive(monitor.batches) { apply($0) }
        .onReceive(transport.resolved) { change, _ in
            guard change.target != .settings else { return }
            if change.project == instance {
                snapshots.invalidate()
                refresh(discoverProjects: false)
            } else {
                serviceBackground.enqueue(Connection(host: host, instance: change.project))
            }
        }
        .onReceive(transport.$notices) { notices in
            // A late receipt may finish after a tab or project switch. Keep
            // any edits Justin has made since the original confirmation.
            for (project, draft) in settingsDrafts {
                if let id = draft.pendingSave, notices.contains(where: { $0.id == id && $0.saved }) {
                    settingsDrafts[project] = nil
                }
            }
        }
        .onReceive(monitor.disconnections) { failure in
            discoveryError = transport.problem == nil ? failure : nil
        }
        .task(id: nextRefresh) { [nextRefresh] in await autoRefresh(at: nextRefresh) }
        .task(id: nextBackground) { [nextBackground] in await refreshBackground(nextBackground) }
        .task(id: service ? nil : connection) { [connection] in
            guard !service, !connection.host.isEmpty, !connection.instance.isEmpty else { return }
            await refreshes.pollHeartbeats { await heartbeat(connection) }
        }
        .onReceive(NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.willSleepNotification)) { _ in
            sleeping = true
            if service { refreshes.cancel() }
            snapshots.invalidate()
        }
        .onReceive(NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.didWakeNotification)) { _ in
            sleeping = false
            snapshots.invalidate()
            connectionChange += 1
            if !host.isEmpty && !service { refresh() }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            guard service, transport.active, !sleeping, !instance.isEmpty else { return }
            connectionChange += 1
            refresh(discoverProjects: false, views: false)
        }
        .onChange(of: monitor.networkChange) {
            guard !service else { return }
            chiefs.existing(connection)?.wake()
            if !instance.isEmpty {
                refreshes.checkHeartbeat { [connection] in await heartbeat(connection) }
            } else if !host.isEmpty, !refreshes.loading {
                refresh()
            }
        }
        .onChange(of: monitor.pending, initial: true) { openBanner() }
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.didEndSheetNotification)) { _ in
            DispatchQueue.main.async { openBanner() }
        }
    }

    private func prepareForChange() {
        refreshes.cancel()
        snapshots.invalidate()
        serviceBackground = PendingSnapshots()
        error = nil
        heartbeatError = nil
        discoveryError = nil
        connectionChange += 1
        mergesRefresh += 1
    }

    private func resetView(_ project: Connection) {
        serviceBackground.remove(project)
        snapshots.remove(project)
        wikiCache.remove(project)
        workspace[project].backToList()
        if openedMerge?.connection == project { openedMerge = nil }
        resetViews[project, default: 0] += 1
    }

    // Called only for the open workspace. Inbox and its stream outlive the window.
    private func apply(_ batch: UpdateCheckpoint.Batch) {
        discoveryError = nil
        discovered = batch.names
        snapshots.keepProjects(batch.names, on: host)
        serviceBackground.keep(batch.names)
        let switchProject = !batch.names.contains(instance)
        if switchProject { select(batch.names.first ?? "") }
        for name in batch.changed where name != instance {
            serviceBackground.enqueue(Connection(host: host, instance: name))
        }
        if view == .merges {
            for name in batch.changed { mergeChanges[Connection(host: host, instance: name), default: 0] += 1 }
        }
        guard !instance.isEmpty, switchProject || batch.changed.contains(instance) else { return }
        snapshots.invalidate()
        connectionChange += 1
        refresh(discoverProjects: false, views: false)
    }

    private func heartbeat(_ selected: Connection) async {
        do {
            let seq = try await selected.heartbeat()
            guard !Task.isCancelled, selected == connection else { return }
            heartbeatError = nil
            snapshots.heartbeat(seq, for: selected)
            if !refreshes.loading, hasReadError || unreachable || !snapshots.isLive(selected, through: seq) { refresh() }
        } catch {
            guard !Task.isCancelled, selected == connection else { return }
            if heartbeatError == nil { connectionChange += 1 }
            snapshots.invalidate()
            heartbeatError = ReadFailure(error, operation: "Heartbeat")
        }
    }

    private func openBanner() {
        // Leave an in-progress settings edit or decision note in its sheet.
        guard let target = monitor.pending, !NSApp.windows.contains(where: { $0.attachedSheet != nil }) else { return }
        monitor.pending = nil
        // A notification left over from another host must never redirect SSH.
        guard target.connection.host == host else { return }
        if connection != target.connection { select(target.connection.instance) }
        target.open(in: &workspace)
        mergeReveal = target.mergeID
        reveal = target.packet == nil && mergeReveal == nil ? target.item : nil
        if target.packet == nil && target.item == nil { inboxCurrentOnly = true }
        if mergeReveal == nil, let item = target.item { Task { await inbox.mark([item]) } }
        refresh(discoverProjects: false)
    }

    private var hasReadError: Bool { readError != nil }

    private var nextRefresh: ContinuousClock.Instant? {
        guard !host.isEmpty, !sleeping, let idle = refreshes.idleSince else { return nil }
        let needsRead = snapshots.needsSelectedRead(connection, discovered: discovered)
        if service {
            guard transport.active else { return nil }
            return refreshes.serviceDeadline(delivering: monitor.delivering, needsRead: needsRead,
                                             work: view == .work ? snapshots[connection] : nil)
        }
        if hasReadError { return idle + .seconds(15) }
        if needsRead { return idle }
        return idle + .seconds(refreshInterval.rawValue)
    }

    private func autoRefresh(at deadline: ContinuousClock.Instant?) async {
        guard let deadline else { return }
        do { try await Task.sleep(until: deadline, clock: .continuous) } catch { return }
        guard deadline == nextRefresh else { return }
        refresh(discoverProjects: !service, views: !service)
    }

    private var nextBackground: BackgroundSnapshot? {
        if service { return transport.active && monitor.delivering ? serviceBackground.next : nil }
        return snapshots.nextBackground(for: connection, projects: discovered ?? [], interval: .seconds(refreshInterval.rawValue))
    }

    @MainActor
    private func refreshBackground(_ request: BackgroundSnapshot?) async {
        guard let request else { return }
        if let deadline = request.deadline {
            do { try await Task.sleep(until: deadline, clock: .continuous) } catch { return }
        }
        guard !Task.isCancelled, request == nextBackground else { return }
        let revision = serviceBackground.revision(request.connection)
        let next = try? await readSnapshot(request.connection, background: true)
        guard !Task.isCancelled, request == nextBackground else { return }
        let saved = snapshots.record(next, for: request.connection, background: true)
        if let revision { serviceBackground.finish(request.connection, revision: revision, saved: saved) }
        inbox.snapshot(saved ? next : nil, for: request.connection)
    }

    private var missingPacket: String? {
        guard view == .work, let id = workspace[connection].packetID, workspace[connection].archivedSource == nil,
              snapshot.flatMap({ workspace[connection].selectedPacket(in: $0) }) == nil else { return nil }
        return id
    }

    @ViewBuilder
    private var content: some View {
        if view == .settings {
            ProjectSettings(connection: connection, connectionChange: connectionChange, ready: projectReady,
                            serviceFailure: service ? readError : nil, reconnect: { refresh() },
                            drafts: $settingsDrafts) { [connection] in
                if connection == self.connection {
                    snapshots.invalidate()
                    refresh(discoverProjects: false)
                }
            }
            .id(resetViews[connection])
        } else if view == .merges {
            MergesView(selected: connection, projects: projects, discoveryError: discoveryError,
                       ready: streamReady, reconnect: { refresh() }, refresh: mergesRefresh, changes: mergeChanges,
                       currentOnly: $mergesCurrentOnly, reveal: $mergeReveal) { item in
                openedMerge = item
                item.open(in: &workspace)
                if item.connection != connection { select(item.connection.instance) }
                refresh(discoverProjects: false)
            }
            .id(resetViews.values.reduce(0, +))
        } else if let id = missingPacket, let item = openedMerge, item.connection == connection,
                  id == item.entry.packet_id {
            ArchivedMerge(item: item) { workspace[connection].backToList() }
        } else if view == .inbox {
            InboxView(model: inbox, reveal: $reveal, currentOnly: $inboxCurrentOnly,
                      selected: connection, projects: projects, discovered: streamReady && discovered != nil,
                      discoveryError: discoveryError, discoveryReady: discoveryReady,
                      ready: streamReady, reconnect: { refresh() }) { target, id, source in
                workspace[target].openPacket(id, source: source)
                if target != connection { select(target.instance) }
                // The notice can arrive ahead of the snapshot, even on the selected project.
                refresh(discoverProjects: false)
            } discuss: { target, id in
                if target != connection { select(target.instance) }
                let chat = chiefs.chat(for: target)
                workspace[target].show(.chief)
                chat.discuss("Let’s discuss hand-in " + id + ".")
            }
        } else if view == .wiki, snapshot?.includedWiki == nil {
            WikiTab(connection: connection, sequence: snapshot?.wiki_seq, ready: projectReady,
                    snapshotError: readError, retrySnapshot: { refresh() }, cache: wikiCache)
        } else if let snapshot {
            switch view {
            case .work:
                WorkView(snapshot: snapshot, state: $workspace[connection]) { [connection] packet, action in
                    confirmation = PacketDecision(connection: connection, packet: packet, action: action,
                                                  through: snapshot.through_seq, history: snapshot.history_id,
                                                  reset: transport.histories[connection])
                } discuss: { [connection] packet in
                    chiefs.chat(for: connection).discuss(packet)
                }
            case .backlog:
                BacklogView(items: snapshot.backlog, fetchedAt: snapshots[connection]?.fetchedAt ?? Date())
            case .activity: RecentActivity(snapshot: snapshot)
            case .wiki:
                if let wiki = snapshot.includedWiki, let date = snapshots[connection]?.fetchedAt {
                    WikiView(snapshot: wiki).task(id: date) { [connection] in
                        wikiCache.rememberInline(wiki, for: connection, fetchedAt: date)
                    }
                }
            case .settings, .chief, .inbox, .merges: EmptyView()
            }
        } else {
            placeholder
        }
    }

    private var placeholder: some View {
        Group {
            if windowStatus != nil || readError?.connectionIssue == true || refreshes.manualRefresh == .failed {
                Text("No saved view available.").foregroundStyle(.secondary)
            } else if readError != nil {
                Button("Retry") { refresh() }
            } else if discovered != nil && instance.isEmpty {
                Text("No projects on this mini.").foregroundStyle(.secondary)
            } else {
                Text("Loading…").foregroundStyle(.secondary)
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private var settingsTitle: String {
        guard let draft = settingsDrafts[connection] else { return "Project Settings" }
        let status = draft.saving ? "Saving…" : draft.failure == nil ? "Unsaved" : "Save failed"
        return "Project Settings · " + status
    }

    private func returnToPrimary() {
        let primary = workspace[connection].primary
        workspace[connection].show(primary)
    }

    private func show(_ destination: Destination) {
        guard !instance.isEmpty else { return }
        workspace[connection].show(destination)
        if destination == .chief { chiefs.chat(for: connection).reattach() }
    }

    private var projectTitle: String { snapshot?.project ?? (instance.isEmpty ? "Shape Manipulator" : instance) }

    private var projectSelection: ProjectSelection {
        ProjectSelection(projects: projects, selection: Binding(get: { instance }, set: { project in
            guard project != instance else { return }
            select(project)
            refresh(discoverProjects: false)
        }), show: show, preferences: { settings = true },
           draftProjects: Set(settingsDrafts.keys.filter { $0.host == host }.map(\.instance)))
    }

    private func monitorProjectShortcuts() {
        // Leave field editing and sheet cancellation to AppKit.
        guard projectKeyMonitor == nil else { return }
        projectKeyMonitor = NSEvent.addLocalMonitorForEvents(matching: [.keyDown, .leftMouseDown, .rightMouseDown]) { event in
            if service && !sleeping {
                if !streamReady { monitor.reconnect() }
                chiefs.existing(connection)?.retryNow()
            }
            guard event.type == .keyDown else { return event }
            guard let window = event.window, window.isMainWindow, window.isKeyWindow,
                  window.attachedSheet == nil else { return event }
            let modifiers = event.modifierFlags.intersection([.control, .shift, .option, .command, .function])
            guard (window.firstResponder as? NSTextView)?.isEditable != true else { return event }
            if event.keyCode == kVK_Escape, modifiers.subtracting(.function).isEmpty {
                if !view.isPrimary {
                    returnToPrimary()
                } else if view == .work, workspace[connection].packetID != nil {
                    workspace[connection].backToList()
                } else {
                    return event
                }
                return nil
            }
            guard event.keyCode == kVK_Tab, projects.count > 1 else { return event }
            switch modifiers {
            case .control: projectSelection.cycle(by: 1)
            case [.control, .shift]: projectSelection.cycle(by: -1)
            default: return event
            }
            return nil
        }
    }

    private var projectMenu: some ToolbarContent {
        ToolbarItem(placement: .navigation) {
            VStack(alignment: .leading, spacing: 1) {
                Menu {
                    if !projects.isEmpty {
                        projectSelection.picker
                        Divider()
                    }
                    Button("Preferences…") { settings = true }
                } label: {
                    Text(projectTitle).font(.headline).lineLimit(1).truncationMode(.middle)
                }
                .menuStyle(.borderlessButton).frame(width: 126, alignment: .leading)
                .accessibilityLabel("Switch project, " + projectTitle)
                .help("Switch project · " + projectTitle + " (⌃⇥ / ⌃⇧⇥)")
                if service, refreshes.manualRefresh == .reading {
                    Text("Refreshing…").font(.caption).foregroundStyle(.secondary)
                } else if service, readError == nil, let hint = connectionLog.slowHint {
                    Text(hint).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                } else if let fetchedAt = snapshots[connection]?.fetchedAt,
                          (view.usesSnapshot && (view != .wiki || snapshot?.includedWiki != nil))
                          || (service && refreshes.manualRefresh == .updated) {
                    ReadStatus(updated: fetchedAt, failure: readError, showSeconds: service)
                } else if view == .chief, settingsDrafts[connection] != nil {
                    Text("Settings draft").font(.caption).foregroundStyle(.orange)
                }
            }
        }
    }

    private var viewPicker: some ToolbarContent {
        ToolbarItem(placement: .automatic) {
            if view.isPrimary {
                PrimaryPicker(selection: view, show: show)
                    .fixedSize().help("Chief (⌘1), Work (⌘2) or Inbox (⌘3)")
                    .disabled(instance.isEmpty)
            } else {
                Button { returnToPrimary() } label: {
                    Label(view.rawValue, systemImage: "chevron.left").labelStyle(.titleAndIcon)
                }.help("Back to " + workspace[connection].primary.rawValue + " (Esc)")
            }
        }
    }

    private func restoreProjects() {
        // Cached names are for navigation only. Wait for discovery to schedule background work.
        let key = Connection(host: host, instance: "")
        cachedProjects = ReadStore.shared.load(.projects, for: key)?.value ?? []
        if instance.isEmpty, let first = cachedProjects.first { select(first) }
    }

    private func select(_ project: String) {
        if service { refreshes.cancel() }
        chiefs.existing(connection)?.detach()
        error = nil
        heartbeatError = nil
        instance = project
        serviceBackground.remove(connection)
        snapshots.invalidate()
        snapshots.restore(Connection(host: host, instance: project))
    }

    @MainActor
    private func readSnapshot(_ project: Connection, background: Bool = false) async throws -> Snapshot {
        let packet = workspace[project].packetID
        if service {
            return try await monitor.serviceSnapshot(project, previous: snapshots[project]?.value, refreshes: refreshes,
                                                     selectedPacket: packet, background: background)
        }
        return try await refreshes.snapshot(for: project, background: background, selectedPacket: packet)
    }

    @MainActor
    private func readSelected(_ selected: Connection, manual: Bool = false) async throws {
        do {
            let observation = service ? WorkObservation(manual: manual) : nil
            let next = try await WorkObservation.$current.withValue(observation) {
                try await readSnapshot(selected)
            }
            guard !Task.isCancelled, selected == connection else { return }
            let previous = snapshots[selected]?.value
            guard snapshots.record(next, for: selected) else {
                throw ConnectionError.message("The mini returned an older or incomplete snapshot.")
            }
            if let observation, view == .work, !sleeping {
                connectionLog.displayed(observation, previous: previous, next: next)
            }
            inbox.snapshot(next, for: selected)
        } catch {
            guard !Task.isCancelled, selected == connection else { return }
            snapshots.record(nil, for: selected)
            inbox.snapshot(nil, for: selected)
            throw error
        }
    }

    @MainActor
    private func refresh(discoverProjects: Bool = true, views: Bool = true) {
        if views && view == .merges { mergesRefresh += 1 }
        if service {
            guard transport.active, !sleeping else { return }
            if discoverProjects {
                monitor.reconnect()
                connectionChange += 1
            }
            refreshes.runService(manual: discoverProjects) {
                if instance.isEmpty {
                    guard let updates = monitor.updates else { throw CancellationError() }
                    let names = try await updates.readProjects().names
                    try Task.checkCancellation()
                    cachedProjects = names
                    guard let first = names.first else {
                        discovered = []
                        return
                    }
                    discovered = nil
                    instance = first
                    snapshots.restore(connection)
                }
                let selected = connection
                try await readSelected(selected, manual: discoverProjects)
                if discoverProjects, !Task.isCancelled, selected == connection { inbox.refresh(selected) }
            }
            return
        }
        let discoveryHost = connection
        refreshes.run {
            if discoverProjects || discovered == nil {
                do {
                    let names = try await discoveryHost.instances()
                    guard !Task.isCancelled else { return }
                    discoveryError = nil
                    discovered = names
                    monitor.discovered(names, on: discoveryHost.host)
                    ReadStore.shared.save(SavedRead(names), as: .projects,
                                          for: Connection(host: discoveryHost.host, instance: ""))
                    snapshots.keepProjects(names, on: discoveryHost.host)
                    if !names.contains(instance) { select(names.first ?? "") }
                } catch {
                    guard !Task.isCancelled else { return }
                    discoveryError = ReadFailure(error, operation: "Project discovery")
                }
            }
            guard !instance.isEmpty else { return }
            let selected = connection
            inbox.refresh(selected)
            do {
                try await readSelected(selected)
                guard !Task.isCancelled, selected == connection else { return }
                error = nil
                heartbeatError = nil
            } catch {
                if !Task.isCancelled, selected == connection {
                    if self.error == nil { connectionChange += 1 }
                    self.error = ReadFailure(error, operation: "Snapshot")
                }
            }
        }
    }
}

// Keep the workspace steady during a burst of confirmations. Expand only
// the changes that need attention, including those no longer in Work.
private struct DeliverySummary: View {
    let changes: [PendingChange]
    @ObservedObject private var transport = ReadTransport.shared

    var body: some View {
        TimelineView(.periodic(from: .now, by: 1)) { _ in
            let prompts = changes.filter {
                transport.expired($0) || $0.delivery?.unresolved != nil || !transport.enabled
            }
            let waiting = changes.count - prompts.count
            if waiting > 0 {
                HStack {
                    Text(transport.deliveryProblem == nil
                         ? "Waiting for the mini to confirm \(waiting) \(waiting == 1 ? "change" : "changes")…"
                         : "Delivery paused. Check the connection and write access.")
                    Spacer()
                }.font(.caption).foregroundStyle(.secondary).padding(.horizontal, 12).padding(.vertical, 4)
            }
            if !prompts.isEmpty {
                ScrollView {
                    ForEach(prompts) { change in
                        DeliveryControls(change: change, showTitle: true)
                    }
                }.frame(height: min(100, CGFloat(prompts.count * 36)))
            }
        }
    }
}

private struct DeliveryLabel: View {
    let project: String
    let target: ChangeTarget
    @ObservedObject private var transport = ReadTransport.shared

    var body: some View {
        if transport.confirmingSSH(project, target) {
            Text("Confirming…").font(.caption).foregroundStyle(.secondary)
        } else if let change = transport.waiting(project, target), change.delivery != nil {
            TimelineView(.periodic(from: .now, by: 1)) { _ in
                let paused = !transport.enabled || transport.deliveryProblem != nil || change.delivery?.unresolved != nil
                Text(transport.expired(change) ? "Needs confirmation" : paused ? "Check delivery" : "Confirming…")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
    }
}

private struct DeliveryControls: View {
    let change: PendingChange
    var showTitle = false
    @ObservedObject private var transport = ReadTransport.shared

    var body: some View {
        if let delivery = change.delivery {
            TimelineView(.periodic(from: .now, by: 1)) { _ in
                HStack {
                    if showTitle {
                        Text(verbatim: "\(change.project) · \(delivery.title)").lineLimit(1)
                            .help(change.label + "\n" + delivery.title)
                    }
                    if let notice = transport.notices.first(where: { $0.id == change.id && $0.needsReview }) {
                        Text("Outcome unknown. Check the mini.").help(notice.text)
                        Button("I’ve checked") { transport.dismiss(notice) }
                    } else if transport.expired(change) {
                        if delivery.phase == .waiting {
                            if !showTitle { Text(verbatim: delivery.title).lineLimit(1) }
                            Text("Five minutes passed. Send it?").font(.callout)
                            Button("Send now") { transport.confirmAgain(change.id) }
                                .disabled(!transport.enabled || transport.deliveryProblem != nil)
                            Button("Discard", role: .destructive) { transport.cancel(change.id) }
                        } else {
                            if transport.sending.contains(change.id) {
                                Text("Waiting for the mini to confirm…")
                            } else {
                                Text("Five minutes passed. The mini may have received this.")
                                Button("Check receipt") { transport.checkReceipt(change.id) }
                                    .disabled(transport.waitingForWriteAccess || transport.writeProblem != nil)
                            }
                        }
                    } else if !transport.enabled || transport.deliveryProblem != nil {
                        Text("Delivery paused. Check the connection and write access.").font(.caption)
                    } else {
                        Text("Waiting for the mini to confirm…").font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer()
                }
            }
            if !transport.enabled {
                Text("Switch back to the client service in Preferences to resume delivery.").font(.caption)
            }
        }
    }
}

private struct PacketDecision: Identifiable {
    let id = UUID()
    let connection: Connection
    let packet: Packet
    let action: PacketAction
    let through: Int
    let history: String?
    let reset: Int?
}

private struct DecisionConfirmation: View {
    let decision: PacketDecision
    let canSubmit: () -> Bool
    let refresh: () -> Void
    @Environment(\.dismiss) private var dismiss
    @ViewState private var note = ""
    @ViewState private var live: LandingPreview?
    @ViewState private var lookupFailed = false
    @ViewState private var reviewedChanges = false
    @ViewState private var submitting = false
    @ViewState private var error: String?
    @ObservedObject private var transport = ReadTransport.shared
    private var blocked: String? { transport.blocked(decision.connection.instance, .packet(decision.packet.id)) }
    private var review: LandingReview {
        let saved = decision.packet.landing_preview
        return LandingReview(recorded: saved?.prs.last?.id == decision.packet.id ? saved : nil, live: live)
    }
    private var revision: String? {
        decision.action == .land ? review.revision(reviewedChanges: reviewedChanges) : nil
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(decision.action.label).font(.title2)
            Text(verbatim: "\(decision.packet.handle ?? decision.packet.id)  \(decision.packet.title)").font(.headline)
            Text(verbatim: decision.action.confirmation(for: decision.packet))
            if decision.action == .land {
                if let preview = review.details {
                    Text(verbatim: "Landing on " + preview.base).font(.headline)
                    ScrollView {
                        VStack(alignment: .leading, spacing: 10) {
                            ForEach(preview.prs) { pr in
                                VStack(alignment: .leading, spacing: 3) {
                                    Text(verbatim: pr.handle + " · " + pr.pr_url)
                                    if let head = pr.head {
                                        Text(verbatim: String(head.prefix(12))).font(.caption.monospaced())
                                            .foregroundStyle(.secondary).help(head)
                                    }
                                    if let reason = pr.reason, !reason.isEmpty {
                                        Text(verbatim: reason).font(.caption)
                                    }
                                    if !pr.failed.isEmpty {
                                        Text(verbatim: "Failed checks · " + pr.failed.joined(separator: ", "))
                                            .foregroundStyle(.orange)
                                    }
                                }
                            }
                        }.frame(maxWidth: .infinity, alignment: .leading).textSelection(.enabled)
                    }.frame(maxHeight: 200)
                }
                if review.changed {
                    Toggle("The PRs or commits changed. I’ve reviewed the updated list.", isOn: $reviewedChanges)
                        .toggleStyle(.checkbox).disabled(submitting)
                } else if lookupFailed {
                    Text("Live details unavailable. sm will check GitHub before landing.")
                        .font(.caption).foregroundStyle(.secondary)
                } else if live == nil && error == nil {
                    ProgressView(revision == nil ? "Looking up PRs and checks…" : "Showing saved details. Checking GitHub…")
                        .controlSize(.small)
                }
            } else if decision.action == .cancelLanding, let landing = decision.packet.landing {
                ScrollView {
                    Text(verbatim: landing.prs.joined(separator: "\n")).textSelection(.enabled)
                }.frame(maxHeight: 120)
            }
            if decision.action.takesNote {
                let label = decision.action == .dismiss ? "Reason (required)" : "Note (optional)"
                TextField(label, text: $note, axis: .vertical).textFieldStyle(.roundedBorder)
                    .disabled(submitting || error != nil)
            }
            if let error {
                ScrollView { Text(verbatim: error).foregroundStyle(.red).textSelection(.enabled) }
                    .frame(maxHeight: 100)
            } else if !submitting {
                WritePrompt(blocked: blocked)
            }
            HStack {
                if submitting {
                    ProgressView(transport.enabled ? "Saving…" : "Sending…").controlSize(.small)
                    Button("Refresh", action: refresh).keyboardShortcut("r")
                }
                if !submitting, error == nil, blocked == nil, !canSubmit() {
                    Text("The project changed. Reopen the packet to review it.").font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                Button(error == nil ? (decision.action == .cancelLanding ? "Keep landing" : "Cancel") : "Close") { dismiss() }
                    .keyboardShortcut(.cancelAction).disabled(submitting)
                if error == nil {
                    Button(decision.action.label, action: submit)
                        .keyboardShortcut(.defaultAction)
                        .disabled(blocked != nil || !canSubmit() || submitting || (decision.action == .land && revision == nil) || (decision.action == .dismiss && note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty))
                }
            }
        }
        .padding(24).frame(width: 440)
        .interactiveDismissDisabled(submitting)
        .task(id: decision.id) {
            guard decision.action == .land else { return }
            do {
                let details = try await decision.connection.landingPreview(decision.packet.id)
                guard !submitting, !Task.isCancelled else { return }
                live = details
            } catch {
                guard !submitting, !Task.isCancelled else { return }
                if revision != nil {
                    lookupFailed = true
                } else {
                    self.error = "Couldn’t confirm this review PR and its open parents. Refresh Work and review their status before retrying."
                }
            }
        }
    }

    private func submit() {
        let confirmed = revision
        guard !submitting, blocked == nil, decision.action != .land || confirmed != nil else { return }
        guard canSubmit() else {
            error = "Refresh the packet and review it before confirming."
            return
        }
        submitting = true
        Task { @MainActor [decision, note] in
            do {
                try await decision.connection.decide(decision.action, packetID: decision.packet.id, note: note,
                                                     through: decision.through, history: decision.history,
                                                     title: decision.packet.title, revision: confirmed, refreshLanding: refresh)
                dismiss()
            } catch {
                self.error = error is TransportFailure
                    ? "The mini didn’t confirm the decision. Check the packet before trying again."
                    : error.localizedDescription
            }
            submitting = false
            if !transport.enabled && decision.action != .land && decision.action != .cancelLanding { refresh() }
        }
    }
}

private struct PreferencesForm: View {
    @ViewState var host: String
    @ViewState var interval: RefreshInterval
    @ViewState private var enabled = Set(BannerKind.allCases.filter { $0.enabled() })
    @ViewState private var denied = false
    @ObservedObject private var transport = ReadTransport.shared
    @ViewState private var account = ServiceAccount()
    @ViewState private var copiedLog = false
    @ViewState private var address = ""
    @ViewState private var code = ""
    @ViewState private var busy = false
    @ViewState private var error: String?
    private var selected: String { host.trimmingCharacters(in: .whitespaces) }
    private var canPair: Bool {
        account.deviceID == nil || account.revoked || (transport.host == selected && transport.problem == .revoked)
    }
    let save: (String, RefreshInterval, ServiceAccount) -> Void
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack {
                Text("Preferences").font(.title2)
                Spacer()
                Text(transport.problem != nil ? "Client service paused" :
                     transport.enabled ? "Using client service" : "Using SSH").foregroundStyle(.secondary)
            }
            Form {
                TextField("SSH host", text: $host, prompt: Text("user@mini or SSH alias"))
                if account.deviceID != nil || account.revoked {
                    Picker("Connection", selection: $account.enabled) {
                        Text("Client service").tag(true)
                        Text("SSH").tag(false)
                    }.pickerStyle(.segmented)
                }
                if canPair {
                    TextField("Service address", text: $address, prompt: Text("mini.example.ts.net"))
                        .disabled(account.deviceID != nil || (!account.address.isEmpty && account.miniID == nil))
                    SecureField("One-use code", text: $code)
                }
                if account.deviceID != nil {
                    HStack {
                        if !canPair { Text(verbatim: account.address).lineLimit(1).truncationMode(.middle) }
                        Button("Sign Out") { authenticate(pair: false) }
                    }
                    if transport.host == selected, let access = transport.access {
                        Text("Service permissions").font(.headline)
                        Text("Write \(access.can_write ? "allowed" : "off") · Chief chat \(access.can_chat ? "allowed" : "off")")
                        Text(verbatim: "Device \(access.device_id)").font(.caption.monospaced()).textSelection(.enabled)
                    } else {
                        Text("Select the client service and apply to check write and chat permissions.").font(.caption)
                    }
                }
                Picker("SSH auto-refresh", selection: $interval) {
                    ForEach(RefreshInterval.allCases, id: \.self) { Text($0.label).tag($0) }
                }.disabled(account.enabled)
            }
            Text(canPair ? "Run sm client pair Laptop on this SSH host. Sign In checks that both addresses reach the same mini before sending the code." :
                 "Sign Out removes the Keychain item and selects SSH.")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            Text("The selected connection handles Chief chat, reads, packet decisions, hand-in reviews and settings saves, including server restarts.")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            if let error {
                Text(verbatim: error).font(.callout).foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
            }
            Divider()
            Text("Banners for all projects").font(.headline)
            Text(account.enabled ? "While the app runs, the update stream follows every project, even with the window closed. Merges wait 20 seconds for grouping." :
                 "Only while the app is running, even with the window closed. Allow one refresh interval (\(interval.label)) plus read time. Merges wait 20 seconds for grouping. Older minis need an open window for extra Work problems.")
                .font(.callout).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            if denied {
                Label("Notifications denied. Allow Shape Manipulator in System Settings → Notifications.",
                      systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
            LazyVGrid(columns: [GridItem(.flexible(), alignment: .leading), GridItem(.flexible(), alignment: .leading)],
                      alignment: .leading, spacing: 8) {
                ForEach(BannerKind.allCases, id: \.self) { kind in
                    Toggle(kind.label, isOn: Binding(get: { enabled.contains(kind) }, set: { value in
                        if value { enabled.insert(kind) } else { enabled.remove(kind) }
                    }))
                }
            }
            HStack {
                Button(copiedLog ? "Log Copied" : "Copy Connection Log") {
                    let pasteboard = NSPasteboard.general
                    pasteboard.clearContents()
                    copiedLog = pasteboard.setString(transport.connectionLog.text, forType: .string)
                }
                .help("Copy recent update and Chief connections from this Mac.")
                .disabled(transport.connectionLog.isEmpty)
                .task(id: copiedLog) {
                    guard copiedLog else { return }
                    try? await Task.sleep(for: .seconds(2))
                    copiedLog = false
                }
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                if busy { ProgressView().controlSize(.small) }
                Button(code.isEmpty ? "Apply" : "Sign In") {
                    if code.isEmpty { apply(account) } else { authenticate(pair: true) }
                }.keyboardShortcut(.defaultAction).disabled(selected.isEmpty || (!code.isEmpty && address.isEmpty))
            }
        }.padding(24).frame(width: 525)
            .disabled(busy).interactiveDismissDisabled(busy)
            .onChange(of: selected, initial: true) {
                account = ServiceAccount.load(selected)
                address = account.address
                code = ""
                error = nil
            }
            .task { await checkAuthorization() }
            .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
                Task { await checkAuthorization() }
            }
    }

    private func apply(_ choice: ServiceAccount) {
        for kind in BannerKind.allCases {
            UserDefaults.standard.set(enabled.contains(kind), forKey: kind.preferenceKey)
        }
        save(selected, interval, choice)
    }

    private func authenticate(pair: Bool) {
        guard !busy else { return }
        busy = true
        error = nil
        Task { @MainActor in
            defer { busy = false; code = "" }
            do {
                let choice = pair ? try await transport.signIn(host: selected, address: address, code: code)
                                  : try await transport.signOut(host: selected)
                apply(choice)
            } catch {
                self.error = (error as? TransportFailure)?.serviceRead == false
                    ? "Check the SSH connection to the mini." : error.localizedDescription
            }
        }
    }

    private func checkAuthorization() async {
        let status = await UNUserNotificationCenter.current().notificationSettings()
        denied = status.authorizationStatus == .denied
    }
}

private func sectionHeading(_ name: String, scheme: ColorScheme) -> some View {
    let rgb: Int
    switch name {
    case "Needs you": rgb = 0xeaa450
    case "In progress": rgb = 0x558f99
    case "Queued": rgb = 0xe37963
    case "Recently merged": rgb = 0x93b9ad
    case "Open questions": rgb = 0xa983a2
    case "Recent activity": rgb = 0x395a76
    default: rgb = -1
    }
    guard rgb >= 0 else { return Text(name).font(.system(size: 14, weight: .semibold)).foregroundStyle(Color.primary) }
    // Shade the icon colors on light surfaces and tint them on dark surfaces.
    func channel(_ value: Int) -> Double {
        let component = Double(value & 255) / 255
        return scheme == .dark ? component + (1 - component) * 0.36 : component * 0.66
    }
    return Text(name).font(.system(size: 14, weight: .semibold))
        .foregroundStyle(Color(red: channel(rgb >> 16), green: channel(rgb >> 8), blue: channel(rgb)))
}

/// A scrolling column of sections. Every gap is set here, so no table-view header metrics apply.
private struct Sheet<Content: View>: View {
    @ViewBuilder let content: Content
    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 22) { content }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 20).padding(.vertical, 14)
        }
    }
}

private struct SheetSection<Header: View, Content: View>: View {
    @ViewBuilder let header: Header
    @ViewBuilder let content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            header.padding(.bottom, 5)
            Divider()
            content
        }
    }
}

/// A row that expands in place. The set remembers rows toggled away from their default.
private struct Row<Label: View, Detail: View>: View {
    let id: String
    @Binding var toggled: Set<String>
    var startsExpanded = false
    @ViewBuilder let label: Label
    @ViewBuilder let detail: Detail
    var body: some View {
        let wasToggled = toggled.contains(id)
        let open = startsExpanded != wasToggled
        VStack(alignment: .leading, spacing: 0) {
            Button {
                if wasToggled { toggled.remove(id) } else { toggled.insert(id) }
            } label: {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Image(systemName: "chevron.right").font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(.secondary).rotationEffect(.degrees(open ? 90 : 0)).frame(width: 10)
                    label.frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding(.vertical, 5).contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityValue(open ? "Expanded" : "Collapsed")
            if open { detail.padding(.leading, 18).padding(.top, 2).padding(.bottom, 10) }
            Divider()
        }
    }
}

private struct PacketTitle: View {
    let packet: Packet

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            if let handle = packet.handle {
                Text(handle).font(.body.monospaced()).foregroundStyle(.secondary)
            }
            if let size = packet.size {
                Text(size).font(.caption).foregroundStyle(.secondary).fixedSize()
                    .accessibilityLabel("Size \(size)")
            }
            Markdown.inline(packet.title)
            if packet.urgent == 1 {
                Text("Urgent").font(.caption).foregroundStyle(.secondary).fixedSize()
                    .help("Urgent hand-offs start in their own lane as soon as they are ready.")
            }
            if packet.state == "proposed", packet.revised_seq != nil {
                Text("Revised").font(.caption).foregroundStyle(.secondary).fixedSize()
            } else if packet.revision_kept_go == 1 {
                Text("Revised after go").font(.caption).foregroundStyle(.secondary).fixedSize()
            }
            if packet.waitingOnShaper {
                Text("Waiting on shaper").font(.caption).foregroundStyle(.secondary).fixedSize()
            }
            if packet.state == "pr_open", ["MERGED", "CLOSED"].contains(packet.pr_state ?? "") {
                Text("Awaiting harvest").font(.caption).foregroundStyle(.secondary).fixedSize()
            }
            if packet.state == "merge_blocked", packet.feedback_stage == nil, packet.check_fix?.stage == nil,
               packet.rebase_stage == nil, packet.restack_attention != 1 {
                Text("PR needs merge").font(.caption).foregroundStyle(.secondary)
            }
            if packet.state == "blocked", packet.stop_reason == "check_in" || packet.stop_reason == "handback" {
                Text(verbatim: packet.attentionReason).font(.caption).foregroundStyle(.secondary)
            }
            if packet.state == "blocked", packet.stop_reason == "plan_ready" {
                Text("Plan ready to join").font(.caption).foregroundStyle(.secondary)
            }
        }
    }
}

private struct AttachCommandButton: View {
    let command: String
    @ViewState private var hovering = false
    @ViewState private var copiedUntil: ContinuousClock.Instant?

    var body: some View {
        Button {
            let pasteboard = NSPasteboard.general
            pasteboard.clearContents()
            if pasteboard.setString(command, forType: .string) {
                copiedUntil = .now + .milliseconds(1500)
            }
        } label: {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(verbatim: command).font(.body.monospaced())
                Group {
                    if copiedUntil != nil {
                        Text("Copied")
                    } else {
                        Image(systemName: "doc.on.doc")
                    }
                }
                .font(.caption).foregroundStyle(hovering ? .primary : .secondary)
                .fixedSize()
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .help("Click to copy")
        .accessibilityLabel("Copy \(command)")
        .task(id: copiedUntil) { [copiedUntil] in
            guard let copiedUntil else { return }
            do { try await Task.sleep(until: copiedUntil, clock: .continuous) } catch { return }
            if self.copiedUntil == copiedUntil { self.copiedUntil = nil }
        }
    }
}

private struct RunActivityRow: View {
    let started: Date
    let entries: [ActivityEntry]
    @Binding var expanded: Bool

    private func label(_ entry: ActivityEntry) -> Text {
        switch entry.kind {
        case "agent": return Markdown.inline(entry.text)
        case "command": return Text(verbatim: "$ " + entry.text)
        case "edit": return Text(verbatim: "edit: " + entry.text)
        case "error": return Text(verbatim: "error: " + entry.text)
        case "steer": return Text(verbatim: "Shaper steer · " + entry.text)
        case "chief_steer": return Text(verbatim: "Justin via chief · " + entry.text)
        case "revision": return Text(verbatim: "Revised after go · " + entry.text)
        default: return Text(verbatim: entry.text)
        }
    }

    var body: some View {
        DisclosureGroup(isExpanded: $expanded) {
            VStack(alignment: .leading, spacing: 5) {
                if entries.isEmpty {
                    Text("Waiting for activity").foregroundStyle(.secondary)
                }
                ForEach(entries.indices, id: \.self) { i in
                    let entry = entries[i]
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text(snapshotDate(entry.ts)?.formatted(date: .omitted, time: .standard) ?? entry.ts)
                            .monospacedDigit().foregroundStyle(.secondary)
                        label(entry).textSelection(.enabled)
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.vertical, 5)
        } label: {
            TimelineView(.periodic(from: started, by: 60)) { tick in
                let minutes = max(0, Int(tick.date.timeIntervalSince(started) / 60))
                HStack(spacing: 4) {
                    Text("running for \(minutes) min").monospacedDigit().fixedSize()
                    if let latest = entries.last {
                        Text("·")
                        label(latest).lineLimit(1)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
                .onTapGesture { expanded.toggle() }
            }
        }
        .font(.callout)
    }
}

private struct PacketDetail: View {
    let packet: Packet
    let snapshot: Snapshot
    let confirm: (Packet, PacketAction) -> Void
    @ViewState private var activityExpanded = false
    @ObservedObject private var transport = ReadTransport.shared

    private var prLinks: AttributedString {
        var links = AttributedString()
        var urls = packet.completion?.prs ?? packet.merged_prs ?? []
        if urls.isEmpty, let primary = packet.pr_url { urls = [primary] }
        for raw in urls {
            guard let url = URL(string: raw), url.scheme == "https", url.host != nil else { continue }
            if !links.characters.isEmpty { links += AttributedString("   ") }
            let number = Int(url.lastPathComponent)
            var link = AttributedString(number.map { "PR #\($0)" } ?? "Open pull request")
            link.link = url
            links += link
        }
        return links
    }

    private var status: some View {
        VStack(alignment: .leading, spacing: 6) {
            PacketTitle(packet: packet).font(.title3.weight(.semibold)).textSelection(.enabled)
            Text(verbatim: packet.statusLabel).foregroundStyle(.secondary)
            if let settings = packet.packetSettings(routes: snapshot.implementer_routes) {
                Text(verbatim: settings).font(.callout).foregroundStyle(.secondary)
            }
            if let parent = packet.parentLabel(in: snapshot) {
                Text(verbatim: "Builds on " + parent)
            }
            if let reason = packet.dispatch_wait {
                Text(verbatim: reason).foregroundStyle(.orange)
            }
            if let reason = packet.route_wait {
                Text(verbatim: reason).foregroundStyle(.orange)
            }
            if let waiting = packet.waiting_on {
                Text(verbatim: "Waiting on " + waiting)
            }
            if let issue = packet.dependency_issue {
                Text(verbatim: "Dependency issue · parent " + issue).foregroundStyle(.orange)
            }
            if let link = packet.checkInLink {
                Link(destination: link) { Text(verbatim: "Open in Codex · sm: " + packet.title) }
                Text("With you until the agent signals review complete. You can also ask Chief to hand it back.")
                    .font(.callout).foregroundStyle(.secondary)
            }
            if let command = packet.attach_command {
                AttachCommandButton(command: command).id(command)
            }
        }
    }

    @ViewBuilder
    private var pullRequest: some View {
        let links = prLinks
        let state = packet.state == "merged" ? "MERGED" : packet.pr_state
        if !links.characters.isEmpty || state != nil {
            HStack(alignment: .firstTextBaseline) {
                if links.characters.isEmpty { Text("Pull request") }
                else { Text(links) }
                if let state {
                    // A failed harvest can leave the earlier PR observation in the snapshot.
                    Text(["failed", "shelved"].contains(packet.state) ? "Last recorded as " + state.lowercased() : state.capitalized)
                        .foregroundStyle(.secondary)
                }
                if packet.pr_conflicting == 1, ["pr_open", "merge_blocked"].contains(packet.state) {
                    Text("Merge conflict").foregroundStyle(.orange)
                }
            }
        }
        if let landing = packet.landing {
            Text(verbatim: landing.summary)
                .foregroundStyle(landing.stage == "needs_you" ? Color.orange : Color.primary)
                .textSelection(.enabled)
        }
        if let checks = packet.check_fix {
            Text(verbatim: checks.label).font(.headline)
            if !checks.failed.isEmpty {
                Text(verbatim: "Failed at " + checks.head.prefix(12) + " · " + checks.failed.joined(separator: ", "))
            }
            if let attention = checks.attention { Text(verbatim: attention).foregroundStyle(.orange) }
            if let diagnosis = checks.diagnosis, diagnosis != checks.attention {
                if let head = checks.diagnosed_head {
                    Text(verbatim: (checks.outcomeLabel ?? "Unverified diagnosis") + " · " + head.prefix(12))
                        .font(.caption).foregroundStyle(.secondary)
                }
                Text(verbatim: diagnosis).textSelection(.enabled)
            }
        }
        if let stage = packet.feedback_stage {
            Text(verbatim: packet.restack_note ?? "PR feedback · " + stage)
        } else if let restack = packet.restack_note, restack != packet.question,
                  packet.landing?.reason.hasSuffix(restack) != true {
            note("Restack", restack)
        }
        if let label = packet.feedbackLabel {
            if let question = packet.feedback_question, question != packet.feedback_reply {
                note(label, question)
                if let reply = packet.feedback_reply { note("Agent reply", reply) }
            } else if let reply = packet.feedback_reply {
                note(label, reply)
            }
        }
    }

    private func note(_ title: String, _ message: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).font(.headline)
            Markdown(message)
        }
    }

    @ViewBuilder
    private var guidance: some View {
        if let entries = packet.guidance, !entries.isEmpty {
            VStack(alignment: .leading, spacing: 10) {
                Text("Guidance").font(.headline)
                ForEach(entries) { entry in
                    VStack(alignment: .leading, spacing: 3) {
                        HStack(alignment: .firstTextBaseline) {
                            Text(verbatim: entry.author).fontWeight(.medium)
                            Text(verbatim: entry.stateLabel)
                                .foregroundStyle(["undelivered", "unconfirmed"].contains(entry.status) ? Color.orange : Color.secondary)
                        }
                        .font(.callout)
                        Text(verbatim: entry.message).fixedSize(horizontal: false, vertical: true)
                        if let reason = entry.reason {
                            Text(verbatim: reason).font(.callout).foregroundStyle(.secondary)
                        }
                    }
                }
            }
            .textSelection(.enabled)
        }
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                status
                if let label = packet.shelvedLabel, let reason = packet.shelve_reason { note(label, reason) }
                if let decision = packet.decision_note { note("Decision note", decision) }
                guidance
                if let issue = packet.reply_issue { note("Needs you", issue) }
                if let question = packet.question {
                    let label = packet.answered || packet.reply_issue != nil ? "Answered question" : "Question"
                    note(packet.stop_reason == "check_in" ? "Check-in" : packet.stop_reason == "handback" ? "Hand-back" : label, question)
                }
                if let failure = packet.failure, packet.rebase_stage == nil,
                   packet.state != "merge_blocked" || packet.restack_attention != 1 {
                    note("Failure", failure)
                }
                pullRequest
                if transport.confirmingSSH(snapshot.project, .packet(packet.id)) {
                    DeliveryLabel(project: snapshot.project, target: .packet(packet.id))
                } else if let change = transport.waiting(snapshot.project, .packet(packet.id)), change.delivery != nil {
                    DeliveryControls(change: change)
                } else if !packet.actions.isEmpty {
                    HStack(spacing: 8) {
                        ForEach(packet.actions, id: \.self) { action in
                            Button(action.label) { confirm(packet, action) }
                                .help(action.confirmation(for: packet))
                        }
                    }
                }
                if let entries = packet.activity, let started = packet.run_started_at.flatMap(snapshotDate) {
                    Divider()
                    RunActivityRow(started: started, entries: entries, expanded: $activityExpanded)
                }
                if packet.completion_pending == true {
                    Divider()
                    Text("Summary pending").foregroundStyle(.secondary)
                } else if let completion = packet.completion {
                    Divider()
                    Text("Completion").font(.title3.weight(.semibold))
                    if !completion.summary.isEmpty { Markdown(completion.summary) }
                    CompletionDetails(completion: completion)
                }
                Divider()
                Text("Brief").font(.title3.weight(.semibold))
                Markdown(packet.body_md)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 20).padding(.vertical, 14)
        }
    }
}

private struct HandChecks: View {
    let checks: [String]?

    var body: some View {
        if let checks, !checks.isEmpty {
            VStack(alignment: .leading, spacing: 4) {
                Text("Hand checks").font(.headline)
                ForEach(checks.indices, id: \.self) { index in
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        Text("•").foregroundStyle(.secondary)
                        Text(verbatim: checks[index]).lineSpacing(2)
                    }
                }
            }
        }
    }
}

private struct CompletionDetails: View {
    let completion: Completion

    @ViewBuilder
    private func section(_ title: String, entries: [String]) -> some View {
        if !entries.isEmpty {
            VStack(alignment: .leading, spacing: 4) {
                Text(title).font(.headline)
                ForEach(entries.indices, id: \.self) { i in
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        Text("•").foregroundStyle(.secondary)
                        Markdown(entries[i])
                    }
                }
            }
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            section("Changes", entries: completion.changes)
            section("Decisions", entries: completion.decisions)
            HandChecks(checks: completion.hand_checks)
            section(completion.followUpTitle, entries: completion.follow_ups)
            if !completion.wiki_delta.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(alignment: .firstTextBaseline) {
                        Text("Wiki delta").font(.headline)
                        Text(completion.wiki_pending ? "Pending" : "Ingested").font(.caption).foregroundStyle(.secondary)
                    }
                    ForEach(completion.wiki_delta.indices, id: \.self) { i in
                        let entry = completion.wiki_delta[i]
                        Text(entry.page).font(.system(.caption, design: .monospaced)).foregroundStyle(.secondary)
                        Markdown(entry.change)
                    }
                }
            }
            let format = Date.ISO8601FormatStyle(includingFractionalSeconds: true)
            if let date = try? format.parse(completion.harvested_at) {
                Text("Harvested \(date.formatted(date: .abbreviated, time: .shortened))")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }
        .padding(.top, 4)
    }
}

private struct WorkSection<Content: View>: View {
    let title: String
    @ViewBuilder let content: Content
    @Environment(\.colorScheme) private var scheme
    @Binding var isExpanded: Bool

    init(_ title: String, expanded: Binding<Bool>, @ViewBuilder content: () -> Content) {
        self.title = title
        self.content = content()
        _isExpanded = expanded
    }

    var body: some View {
        DisclosureGroup(isExpanded: $isExpanded) {
            VStack(alignment: .leading, spacing: 0) {
                Divider()
                content
            }
        } label: {
            sectionHeading(title, scheme: scheme)
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
                .onTapGesture { isExpanded.toggle() }
        }
    }
}

struct WorkView: View {
    let snapshot: Snapshot
    @Binding var state: ProjectViewState
    let confirm: (Packet, PacketAction) -> Void
    let discuss: (Packet) -> Void
    @ViewState private var scrollFraction: CGFloat = 0

    // Store departures from the default, including sections that start open.
    private func expansion(_ key: String, initially: Bool = false) -> Binding<Bool> {
        Binding(get: { state.expanded.contains(key) != initially }, set: { open in
            if open == initially { state.expanded.remove(key) }
            else { state.expanded.insert(key) }
        })
    }

    @ViewBuilder
    private func packetRow(_ packet: Packet) -> some View {
        Button {
            state.openPacket(packet.id)
        } label: {
            HStack(spacing: 8) {
                VStack(alignment: .leading, spacing: 3) {
                    PacketTitle(packet: packet).lineLimit(1)
                    let feedback = packet.feedback_stage == nil ? packet.feedbackLabel : "PR feedback in progress"
                    let details = packet.shelved_at == nil
                        ? [packet.reply_issue, packet.statusLabel, packet.check_fix?.label, feedback,
                           packet.routeSummary, packet.dependencyNote]
                        : [packet.shelvedLabel, packet.shelve_reason]
                    let summary = details
                        .compactMap { $0 }.joined(separator: " · ")
                    Text(verbatim: summary).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                DeliveryLabel(project: snapshot.project, target: .packet(packet.id))
                Image(systemName: "chevron.right").font(.caption.weight(.semibold)).foregroundStyle(.secondary)
            }
            .padding(.vertical, 6).contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        Divider()
    }

    @ViewBuilder
    private func packetSection(_ name: String, units: [WorkUnit], initiallyExpanded: Bool = true) -> some View {
        let section = units.filter { $0.group == name }
        if !section.isEmpty {
            WorkSection(name, expanded: expansion("section:" + name, initially: initiallyExpanded)) {
                ForEach(section) { unit in
                    if let label = unit.stackLabel {
                        Text(verbatim: label).font(.body.monospaced()).padding(.vertical, 5)
                    }
                    ForEach(unit.packets) { packet in packetRow(packet) }
                }
            }
        }
    }

    var body: some View {
        ZStack {
            // Preserve the actual list scroll view and its exact offset while reading a packet.
            list
                .opacity(state.packetID == nil ? 1 : 0)
                .allowsHitTesting(state.packetID == nil)
                .disabled(state.packetID != nil)
                .accessibilityHidden(state.packetID != nil)
            if let id = state.packetID {
                VStack(alignment: .leading, spacing: 0) {
                    let packet = state.selectedPacket(in: snapshot)
                    HStack {
                        Button { state.backToList() } label: {
                            Label("Back to Work", systemImage: "chevron.left")
                        }
                        .buttonStyle(.plain).help("Back to Work (Esc)")
                        Spacer()
                        if let packet, packet.canDiscuss {
                            Button("Discuss with Chief") {
                                state.reviewOpen = true
                                discuss(packet)
                            }
                            .help("Add this packet to the Chief draft without sending it")
                        }
                    }
                    .padding(.horizontal, 20).padding(.vertical, 10)
                    Divider()
                    if let packet {
                        PacketDetail(packet: packet, snapshot: snapshot, confirm: confirm).id(id)
                    } else {
                        Text("This packet is no longer available.").foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                    }
                }
            }
        }
    }

    private var list: some View {
        ScrollViewReader { proxy in
            ScrollView {
                sections
                    .id("work")
                    .onGeometryChange(for: CGFloat.self) { geometry in
                        ProjectViewState.scrollFraction(viewport: geometry.bounds(of: .scrollView),
                                                        height: geometry.size.height)
                    } action: { scrollFraction = $0 }
            }
            .onAppear {
                // Align the same fraction of the content and viewport, including
                // positions inside a long open question on macOS 14.
                if state.workScroll > 0 {
                    proxy.scrollTo("work", anchor: UnitPoint(x: 0, y: state.workScroll))
                }
            }
            .onDisappear { state.workScroll = scrollFraction }
        }
    }

    private var sections: some View {
        let units = snapshot.workUnits
        return VStack(alignment: .leading, spacing: 22) {
            packetSection("Needs you", units: units)
            if !snapshot.tensions.isEmpty {
                WorkSection("Open questions", expanded: expansion("section:Open questions", initially: true)) {
                    ForEach(snapshot.tensions) { tension in
                        Row(id: tension.id, toggled: $state.expanded) { Markdown.inline(tension.title) } detail: { Markdown(tension.body) }
                    }
                }
            }
            packetSection("In progress", units: units)
            packetSection("Queued", units: units)
            packetSection("Shelved", units: units, initiallyExpanded: false)
            packetSection("Deferred", units: units, initiallyExpanded: false)
            packetSection("Recently merged", units: units)
            if snapshot.packets.isEmpty && snapshot.tensions.isEmpty {
                Text("No packets or open questions.").foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 20).padding(.vertical, 14)
    }
}

private struct MergeText: View {
    @ObservedObject private var transport = ReadTransport.shared
    let item: MergeItem
    let live: Bool

    var body: some View {
        let entry = item.entry
        VStack(alignment: .leading, spacing: 6) {
            if let concerns = entry.concerns, !concerns.isEmpty {
                ForEach(concerns, id: \.handin_id) { original in
                    let concern = original.displaying(transport.effects(for: item.connection))
                    VStack(alignment: .leading, spacing: 2) {
                        Text(verbatim: concern.summary).fontWeight(.medium)
                        HStack(spacing: 5) {
                            // An archived or offline copy cannot confirm a pending review.
                            if concern.state != .pending {
                                Image(systemName: "checkmark.circle")
                            } else if live {
                                Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.orange)
                            }
                            Text(verbatim: "Hand-in \(concern.handin_id)")
                            if live || concern.state != .pending {
                                Text(verbatim: "· \(concern.outcome)")
                            }
                            DeliveryLabel(project: item.connection.instance, target: .handin(concern.handin_id))
                        }
                        .font(.callout).foregroundStyle(.secondary)
                    }
                }
            } else if let reason = entry.attention_reason, !reason.isEmpty {
                Text(verbatim: reason).fontWeight(.medium)
            }
            HStack(alignment: .firstTextBaseline) {
                Text(verbatim: item.connection.instance).fontWeight(.semibold)
                if let handle = entry.handle { Text(verbatim: handle).monospaced() }
                if item.isNew { Text("New").foregroundStyle(Color.accentColor).fontWeight(.semibold) }
                Spacer()
                Text(item.date, style: .time)
            }
            .font(.callout).foregroundStyle(.secondary)
            Text(verbatim: entry.title).font(.headline)
            Text(verbatim: entry.text).lineSpacing(3)
            HandChecks(checks: entry.hand_checks)
        }
        .multilineTextAlignment(.leading).lineLimit(nil).fixedSize(horizontal: false, vertical: true)
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

private struct MergeSuggestion: View {
    let entry: MergeEntry

    var body: some View {
        if let idea = entry.idea {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Image(systemName: "lightbulb").foregroundStyle(Color.accentColor)
                VStack(alignment: .leading, spacing: 5) {
                    HStack(spacing: 10) {
                        Text("Idea").fontWeight(.semibold)
                        if let handle = entry.handle, let raw = entry.pr_url { reference(handle, raw) }
                        ForEach(idea.related, id: \.handle) { ref in reference(ref.handle, ref.pr_url) }
                    }
                    .font(.callout)
                    Text(verbatim: idea.text).lineSpacing(3)
                        .fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                }
            }
            .padding(12).frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.accentColor.opacity(0.07), in: RoundedRectangle(cornerRadius: 8))
        }
    }

    @ViewBuilder
    private func reference(_ handle: String, _ raw: String) -> some View {
        if let url = URL(string: raw), url.scheme == "https", url.host != nil {
            Link(destination: url) {
                HStack(spacing: 2) {
                    Text(verbatim: handle).monospaced()
                    Image(systemName: "arrow.up.right").font(.caption2)
                }
            }.help("Open pull request for \(handle)")
        }
    }
}

private struct MergesView: View {
    let selected: Connection
    let projects: [String]
    let discoveryError: ReadFailure?
    let ready: Bool
    let reconnect: () -> Void
    let refresh: Int
    let changes: [Connection: Int]
    @Binding var currentOnly: Bool
    @Binding var reveal: MergeItem.ID?
    let open: (MergeItem) -> Void
    @StateObject private var model = MergesModel()
    @ViewState private var retry = 0
    @ViewState private var olderPage = 0
    @ViewState private var lastRequest: [Connection: Int] = [:]

    var body: some View {
        let connections = InboxModel.connections(selected: selected, projects: projects, currentOnly: currentOnly)
        let days = model.days(connections)
        let items = days.flatMap(\.items)
        let boundary = items.last(where: \.isNew)?.id
        let target = items.first { $0.id == reveal }?.id
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Picker("Show", selection: $currentOnly) {
                    Text("All projects").tag(false)
                    Text("Current project").tag(true)
                }.pickerStyle(.segmented).labelsHidden().fixedSize()
            }
            .padding(.horizontal, 20)
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 0) {
                        if ready, let discoveryError { ReadProblem(failure: discoveryError) }
                        ForEach(connections, id: \.self) { connection in
                            ProjectReadStatus(connection: connection,
                                              updated: model.saved[connection]?.fetchedAt,
                                              failure: ready ? model.errors[connection] : discoveryError) {
                                if ready { retry += 1 } else { reconnect() }
                            }
                        }
                        if days.isEmpty && connections.allSatisfy({ model.saved[$0] != nil }) {
                            Text("No merges yet.").foregroundStyle(.secondary).padding(.vertical)
                        }
                        ForEach(days) { day in
                            Section {
                                ForEach(day.items) { item in
                                    VStack(alignment: .leading, spacing: 10) {
                                        Button { open(item) } label: {
                                            MergeText(item: item, live: ready && model.live.contains(item.connection))
                                                .contentShape(Rectangle())
                                        }.buttonStyle(.plain)
                                        MergeSuggestion(entry: item.entry)
                                    }
                                    .padding(.vertical, 14).id(item.id)
                                    if item.id == boundary {
                                        HStack {
                                            Rectangle().frame(height: 1)
                                            Label("New since your last visit", systemImage: "arrow.up").font(.caption.weight(.medium)).fixedSize()
                                            Rectangle().frame(height: 1)
                                        }.foregroundStyle(Color.accentColor)
                                    } else { Divider() }
                                }
                            } header: {
                                Text(day.id.formatted(.dateTime.weekday(.wide).month(.wide).day().year()))
                                    .font(.title3.weight(.semibold)).padding(.top, 14)
                            }
                        }
                        if connections.contains(where: { model.saved[$0]?.value.hasMore == true }) {
                            Button("Load older merges") { olderPage += 1 }
                                .disabled(!ready || !model.loading.isEmpty).padding(.vertical, 16)
                        }
                    }
                    .frame(maxWidth: 740, alignment: .leading).padding(.horizontal, 20)
                    .frame(maxWidth: .infinity)
                }
                .task(id: target) {
                    guard let target else { return }
                    proxy.scrollTo(target, anchor: .center)
                    reveal = nil
                }
            }
        }
        .preference(key: MiniUpdateRequired.self, value: connections.contains { model.errors[$0]?.needsUpdate == true })
        // Keep reads active when their status rows scroll out of the lazy stack.
        .background {
            ForEach(connections, id: \.self) { connection in
                Color.clear.task(id: [ready ? 1 : 0, changes[connection] ?? 0, refresh, retry, olderPage]) {
                    model.restore(connection)
                    guard ready else { return }
                    let older = olderPage != (lastRequest[connection] ?? 0)
                    lastRequest[connection] = olderPage
                    let target = reveal?.connection == connection ? reveal?.seq : nil
                    await model.refresh(connection, older: older, reveal: target)
                    while !Task.isCancelled, ReadTransport.shared.active, !older, model.errors[connection] != nil {
                        do { try await Task.sleep(for: .seconds(15)) } catch { return }
                        await model.refresh(connection, reveal: target)
                    }
                }
            }
        }
    }
}

private struct ProjectReadStatus: View {
    let connection: Connection
    let updated: Date?
    let failure: ReadFailure?
    let retry: () -> Void

    var body: some View {
        if let failure, failure.message != nil {
            HStack {
                Text(verbatim: connection.instance).font(.caption.weight(.medium))
                if let updated { ReadStatus(updated: updated, failure: failure) }
                ReadProblem(failure: failure)
                Button("Retry", action: retry).buttonStyle(.borderless)
            }
        }
    }
}

// Keep a useful read-only destination after the packet ages out of Work.
private struct ArchivedMerge: View {
    let item: MergeItem
    let back: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Button(action: back) { Label("Back to Work", systemImage: "chevron.left") }
                .buttonStyle(.plain).padding(.horizontal, 20).padding(.vertical, 10)
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    Text("Merged \(item.date.formatted(date: .long, time: .omitted))").foregroundStyle(.secondary)
                    MergeText(item: item, live: false)
                    MergeSuggestion(entry: item.entry)
                    if let raw = item.entry.pr_url, let url = URL(string: raw), url.scheme == "https", url.host != nil {
                        Link("Open pull request", destination: url)
                    }
                }
                .textSelection(.enabled).padding(20)
            }
        }
    }
}

private struct InboxView: View {
    @ObservedObject private var transport = ReadTransport.shared
    @ObservedObject var model: InboxModel
    @Binding var reveal: InboxItem.ID?
    @Binding var currentOnly: Bool
    let selected: Connection
    let projects: [String]
    let discovered: Bool
    let discoveryError: ReadFailure?
    let discoveryReady: Bool
    let ready: Bool
    let reconnect: () -> Void
    let open: (Connection, String, Packet?) -> Void
    let discuss: (Connection, String) -> Void
    @ViewState private var reviewing: HandinReview?
    @ViewState private var selection: Set<InboxItem.ID> = []
    @ViewState private var expanded: Set<InboxItem.ID> = []
    @FocusState private var listFocused: Bool

    var body: some View {
        let connections = InboxModel.connections(selected: selected, projects: projects, currentOnly: currentOnly)
        let items = model.items(for: connections)
        let visible = Set(items.map(\.id))
        let targets = selection.intersection(visible)
        let waiting = items.filter { $0.rank == .stuck || $0.rank == .decision }
        let older = items.filter { $0.rank == .olderQuestion }
        let updates = items.filter { $0.group == .update }
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Picker("Show", selection: $currentOnly) {
                    Text("All projects").tag(false)
                    Text("Current project").tag(true)
                }.pickerStyle(.segmented).labelsHidden().fixedSize()
                Spacer()
                if !updates.isEmpty {
                    Button("Clear updates") { dismiss(Set(updates.map(\.id))) }
                        .help("Clear updates for the projects shown")
                }
            }.padding(.horizontal)
            ScrollViewReader { proxy in
                List(selection: $selection) {
                    if ready, let discoveryError {
                        ReadProblem(failure: discoveryError).selectionDisabled()
                    }
                    ForEach(connections, id: \.self) { connection in
                        ProjectReadStatus(connection: connection,
                                          updated: model.fetchedAt(connection),
                                          failure: ready ? model.errors[connection] : discoveryError) {
                            if ready { model.refresh(connection) } else { reconnect() }
                        }.selectionDisabled()
                    }
                    if !waiting.isEmpty {
                        Section("Needs you") { rows(waiting) }
                    }
                    if !older.isEmpty {
                        Section("Older shaper questions") { rows(older) }
                    }
                    if waiting.isEmpty && older.isEmpty {
                        empty(connections)
                    }
                    ForEach(connections, id: \.self) { connection in
                        let news = updates.filter { $0.connection == connection }
                        if !news.isEmpty {
                            Section("Updates · \(connection.instance)") { rows(news) }
                        }
                    }
                }
                .task(id: connections) { await model.restore(connections) }
                .listStyle(.inset)
                .focused($listFocused)
                .onAppear { listFocused = true }
                .onChange(of: currentOnly) { listFocused = true }
                .onChange(of: visible) {
                    selection.formIntersection(visible)
                    expanded.formIntersection(visible)
                }
                .contextMenu(forSelectionType: InboxItem.ID.self) { ids in
                    if !ids.isEmpty { actions(for: ids, in: items) }
                } primaryAction: { ids in
                    activate(ids, in: items)
                }
                .onKeyPress(keys: [.return, .delete, .deleteForward], phases: .down) { press in
                    guard !targets.isEmpty, press.modifiers.intersection([.command, .control, .option, .shift]).isEmpty
                    else { return .ignored }
                    if press.key == .return { activate(targets, in: items) }
                    else { dismiss(targets) }
                    return .handled
                }
                .onDeleteCommand { dismiss(targets) }
                .onChange(of: reveal, initial: true) {
                    if let reveal, reveal.connection != selected { currentOnly = false }
                }
                .task(id: reveal.flatMap { visible.contains($0) ? $0 : nil }) {
                    guard let id = reveal, visible.contains(id) else { return }
                    selection = [id]
                    expanded.insert(id)
                    proxy.scrollTo(id, anchor: .center)
                    reveal = nil
                }
            }
        }
        .padding(.top, 12)
        .toolbar {
            ToolbarItemGroup { actions(for: targets, in: items) }
        }
        .sheet(item: $reviewing, onDismiss: { listFocused = true }) { review in
            HandinSheet(review: review, inbox: model, discoveryReady: discoveryReady,
                        open: open, discuss: discuss)
        }
    }

    @ViewBuilder
    private func rows(_ items: [InboxItem]) -> some View {
        ForEach(items) { item in row(item).tag(item.id).id(item.id) }
    }

    @ViewBuilder
    private func empty(_ connections: [Connection]) -> some View {
        if discovered && model.verified(connections) {
            Label(currentOnly ? "Nothing waiting in this project." : "You’re clear across all projects.",
                  systemImage: "checkmark.circle")
                .foregroundStyle(.secondary).selectionDisabled()
        }
    }

    @ViewBuilder
    private func actions(for ids: Set<InboxItem.ID>, in items: [InboxItem]) -> some View {
        Button {
            Task { await model.mark(ids) }
        } label: {
            Label("Mark read", systemImage: "checkmark.circle")
        }
        .help("Mark selected notices read")
        .disabled(!items.contains { ids.contains($0.id) && !$0.read && $0.notice.seq != 0 })
        Button { dismiss(ids) } label: {
            Label("Dismiss updates", systemImage: "xmark.circle")
        }
        .help("Dismiss selected updates (Delete)")
        .disabled(!items.contains { ids.contains($0.id) && $0.group == .update })
    }

    private func dismiss(_ ids: Set<InboxItem.ID>) {
        Task { await model.mark(ids, dismiss: true) }
    }

    private func activate(_ ids: Set<InboxItem.ID>, in items: [InboxItem]) {
        guard ids.count == 1, let item = items.first(where: { ids.contains($0.id) }) else { return }
        Task { await model.mark(ids) }
        if let packet = item.notice.packet_id { open(item.connection, packet, nil) }
        else if let review = model.review(for: item) { reviewing = review }
        else if !expanded.insert(item.id).inserted { expanded.remove(item.id) }
    }

    private func row(_ item: InboxItem) -> some View {
        let notice = item.notice
        let date = snapshotDate(notice.ts)
        let isOpen = expanded.contains(item.id)
        return VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(verbatim: item.connection.instance).foregroundStyle(.secondary)
                Text(verbatim: item.line).fontWeight(item.read || item.rank == .olderQuestion ? .regular : .semibold)
                if notice.can_review == true, let id = notice.reference {
                    DeliveryLabel(project: item.connection.instance, target: .handin(id))
                } else if let id = notice.packet_id {
                    DeliveryLabel(project: item.connection.instance, target: .packet(id))
                }
                Spacer()
                Text(date?.formatted(.dateTime.month().day().hour().minute()) ?? notice.ts)
                    .font(.caption).foregroundStyle(.secondary)
            }
            if let title = notice.title {
                Text(verbatim: [notice.handle, title].compactMap { $0 }.joined(separator: " · "))
                    .lineLimit(isOpen ? nil : 2)
            }
            if let link = notice.checkInLink {
                Link(destination: link) { Text(verbatim: "Open in Codex · sm: " + (notice.title ?? "")) }
                if let detail = notice.detail { Text(verbatim: detail).lineLimit(3) }
            }
            if let source = notice.source_packet {
                Text(verbatim: "\(source.handle) · \(source.title)")
                    .font(.callout).foregroundStyle(.secondary)
                if let pr = source.pr_url {
                    Text(verbatim: pr).font(.caption).textSelection(.enabled)
                }
            }
            if isOpen {
                if let detail = notice.detail {
                    Text(verbatim: detail).fixedSize(horizontal: false, vertical: true)
                }
                if let reference = notice.reference {
                    if notice.kind == "merge_check_failed", let url = URL(string: reference),
                       url.scheme == "https", let host = url.host, url.user == nil, url.password == nil {
                        Link(destination: url) { Text(verbatim: "View check on \(host)") }
                            .help(reference)
                    } else {
                        Text(verbatim: reference).font(.caption).textSelection(.enabled)
                    }
                }
                Text(hint(notice)).font(.callout).foregroundStyle(.secondary)
            }
        }
        .foregroundStyle(item.rank == .olderQuestion ? .secondary : .primary)
        .padding(.vertical, 5)
    }

    private func hint(_ notice: InboxNotice) -> String {
        switch notice.kind {
        case "tension_opened": "Answer this question in Chief."
        case "handin_received": "Review this hand-in with Chief. Upgrade sm on the mini to accept or dismiss it here."
        case "sync_due": "Start the sync in Chief."
        case "merge_check_failed": "Ask Chief to dismiss check \(notice.seq) or wait for a passing run."
        case "research_finished", "research_thread_finished": "Ask Chief about this research."
        default: "Ask Chief for the service status."
        }
    }
}

private struct HandinSheet: View {
    @ObservedObject var review: HandinReview
    @ObservedObject var inbox: InboxModel
    let discoveryReady: Bool
    let open: (Connection, String, Packet?) -> Void
    let discuss: (Connection, String) -> Void
    @Environment(\.dismiss) private var close
    @ViewState private var dismissing = false

    @ObservedObject private var contact = MiniContact.shared
    @ObservedObject private var transport = ReadTransport.shared
    private var blocked: String? { transport.blocked(review.connection.instance, .handin(review.id)) }
    private var online: Bool {
        discoveryReady && inbox.verified([review.connection]) && !contact.unreachable.contains(review.connection)
    }
    private var enabled: Bool {
        blocked == nil && review.canSubmit
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("Hand-in").font(.title2.bold())
                Text(verbatim: review.connection.instance).foregroundStyle(.secondary)
                Spacer()
                Text(verbatim: review.id).font(.caption.monospaced()).textSelection(.enabled)
            }
            Divider()
            ScrollView {
                if let brief = review.detail { content(brief) }
            }
            Divider()
            if let error = review.changeError {
                Text(verbatim: error).foregroundStyle(.orange).textSelection(.enabled)
            }
            if let result = review.outcome {
                Label(message(result), systemImage: "checkmark.circle")
            } else if let change = transport.waiting(review.connection.instance, .handin(review.id)), change.delivery != nil {
                if let expected = review.expected {
                    Text(expected == .accepted ? "Accepted into intake." : "Dismissed.")
                }
                DeliveryControls(change: change)
            } else {
                if !review.sending { WritePrompt(blocked: blocked) }
                if review.uncertain {
                    Text("Result uncertain. The mini didn’t confirm the action. It won’t be sent again automatically.")
                        .foregroundStyle(.orange)
                } else if review.stillPending {
                    Text("No confirmation received. The last read shows this hand-in is still pending.")
                }
                if review.sending {
                    ProgressView(transport.enabled ? "Saving…" : "Sending…").controlSize(.small)
                } else if review.detail == nil {
                    if let failure = review.readFailure { ReadProblem(failure: failure) }
                    Button("Reload hand-in") { Task { await review.load() } }
                        .disabled(!online || review.loading)
                }
                if review.detail != nil {
                    if dismissing {
                        TextField("Reason for dismissing (optional)", text: $review.reason, axis: .vertical)
                            .lineLimit(2...5).disabled(!enabled)
                    } else {
                        Text("Intake wording").font(.headline)
                        TextField("Intake wording", text: $review.wording, axis: .vertical)
                            .lineLimit(2...5).disabled(!enabled)
                    }
                }
            }
            HStack {
                Button("Discuss with Chief") {
                    close()
                    discuss(review.connection, review.id)
                }
                .help("Add the hand-in ID to a Chief draft without sending it")
                Spacer()
                Button("Close") { close() }.keyboardShortcut(.cancelAction)
                if review.outcome == nil && transport.unfinished(review.connection.instance, .handin(review.id)) == nil {
                    if dismissing {
                        Button("Cancel dismissal") { dismissing = false }
                        Button("Dismiss hand-in", role: .destructive) {
                            Task { await review.submit(.dismiss, in: inbox) }
                        }.disabled(!enabled)
                    } else {
                        Button("Dismiss…") { dismissing = true }.disabled(!enabled)
                        Button("Accept into intake") {
                            Task { await review.submit(.accept, in: inbox) }
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(!enabled || review.wording.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    }
                }
            }
            .disabled(review.sending)
        }
        .padding(20)
        .frame(width: 640, height: 600)
        .interactiveDismissDisabled(review.sending)
        .onAppear { review.presented = true }
        .onDisappear { review.presented = false }
        .task(id: online) {
            if online { await review.load() }
        }
    }

    private func message(_ result: HandinResult) -> String {
        switch result.state {
        case .accepted: result.applied ? "Accepted into intake." : "Already accepted into intake."
        case .dismissed: result.applied ? "Dismissed." : "Already dismissed."
        case .reference: "Already filed as a private reference."
        case .pending: "Awaiting review."
        }
    }

    private func content(_ brief: HandinDetail) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(verbatim: brief.summary).font(.title3.bold())
            Text(verbatim: "From " + brief.source).foregroundStyle(.secondary)
            if let packet = brief.source_packet {
                Button {
                    close()
                    open(review.connection, packet.id, packet)
                } label: {
                    Text(verbatim: (packet.handle ?? packet.id) + " · " + packet.title)
                }.buttonStyle(.link).disabled(review.sending)
                if let pr = packet.pr_url { Text(verbatim: pr) }
            }
            if !brief.labels.isEmpty { Text(verbatim: brief.labels.joined(separator: " · ")).font(.callout) }
            Text(verbatim: brief.body)
            if !brief.refs.isEmpty {
                Text("References").font(.headline)
                Text(verbatim: brief.refs.joined(separator: "\n"))
            }
            if !brief.attachments.isEmpty {
                Text("Attachments").font(.headline)
                ForEach(brief.attachments.indices, id: \.self) { index in
                    let file = brief.attachments[index]
                    Text(verbatim: "\(file.name) · \(file.type) · \(file.size) bytes")
                }
            }
        }
        .textSelection(.enabled)
        .fixedSize(horizontal: false, vertical: true)
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

private struct RecentActivity: View {
    let snapshot: Snapshot
    @ViewState private var expanded: Set<String> = []

    private func activityTime(_ timestamp: String) -> String {
        snapshotDate(timestamp)?.formatted(.dateTime.month(.abbreviated).day().hour().minute()) ?? timestamp
    }

    var body: some View {
        Sheet {
            VStack(alignment: .leading, spacing: 0) {
                if let steers = snapshot.recent_steers, !steers.isEmpty {
                    Row(id: "handoff-steers", toggled: $expanded) { Text("Hand-off steers") } detail: {
                        VStack(alignment: .leading, spacing: 8) {
                            ForEach(steers) { steer in
                                VStack(alignment: .leading) {
                                    Text(verbatim: steer.handle + " · " + steer.author + " · " + steer.status)
                                        .font(.caption).foregroundStyle(.secondary)
                                    Text(verbatim: steer.message)
                                    if let reason = steer.reason { Text(verbatim: reason).foregroundStyle(.secondary) }
                                }
                                .textSelection(.enabled)
                            }
                        }
                    }
                }
                if !snapshot.events.isEmpty {
                    Grid(alignment: .leading, horizontalSpacing: 12, verticalSpacing: 5) {
                        GridRow {
                            Text("Seq").gridColumnAlignment(.trailing)
                            Text("Date")
                            Text("Action")
                            Text("Packet")
                        }
                        .font(.caption.weight(.semibold)).foregroundStyle(.secondary)
                        Divider()
                        ForEach(snapshot.events) { event in
                            GridRow(alignment: .firstTextBaseline) {
                                Text("#\(event.seq)").monospacedDigit().foregroundStyle(.secondary)
                                Text(activityTime(event.ts)).font(.caption).foregroundStyle(.secondary)
                                Text(verbatim: event.action)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                Text(event.handle ?? "").font(.body.monospaced()).foregroundStyle(.secondary)
                            }
                            .help(event.subject + " · " + event.ts)
                            Divider()
                        }
                    }
                    .padding(.top, 5)
                }
                Row(id: "run-costs", toggled: $expanded) { Text("Run costs") } detail: {
                    VStack(alignment: .leading, spacing: 4) {
                        ForEach(snapshot.runs) { run in
                            LabeledContent(run.role) {
                                if let reads = run.code_reads {
                                    Text("\(reads) code \(reads == 1 ? "read" : "reads")")
                                }
                                Text(run.cost_usd.map { String(format: "$%.4f", $0) } ?? "Unreported")
                            }
                        }
                    }
                }
            }
        }
    }
}

struct BacklogView: View {
    let items: [BacklogItem]?
    let fetchedAt: Date

    var body: some View {
        if let items, !items.isEmpty {
            List(items) { item in
                VStack(alignment: .leading, spacing: 5) {
                    HStack(alignment: .firstTextBaseline) {
                        Text(item.text)
                        Spacer()
                        Text(fetchedAt.addingTimeInterval(-item.age_hours * 3600).formatted(.relative(presentation: .named)))
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    if item.state == "held" {
                        HStack(alignment: .firstTextBaseline) {
                            Text("held").fontWeight(.semibold)
                            if let reason = item.hold_reason { Markdown.inline(reason) }
                        }.font(.callout)
                    }
                    ForEach(item.tensions) { tension in
                        HStack(alignment: .firstTextBaseline) {
                            Image(systemName: "questionmark.bubble").foregroundStyle(.secondary)
                                .accessibilityLabel("Open question")
                            VStack(alignment: .leading, spacing: 2) {
                                Markdown.inline(tension.title).fontWeight(.medium)
                                Markdown(tension.body)
                            }
                        }
                    }
                }
                .padding(.vertical, 4)
                .textSelection(.enabled)
            }
            .listStyle(.plain)
        } else if items == nil {
            Color.clear.preference(key: MiniUpdateRequired.self, value: true)
        } else {
            Text("No open or held intake items.")
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }
}

private struct WikiTab: View {
    let connection: Connection
    let sequence: Int?
    let ready: Bool
    let snapshotError: ReadFailure?
    let retrySnapshot: () -> Void
    @ObservedObject var cache: WikiCache
    @ViewState private var error: ReadFailure?
    @ViewState private var attempt = 0

    var body: some View {
        VStack {
            if let saved = cache.latest(connection) {
                ReadStatus(updated: saved.fetchedAt, failure: error ?? snapshotError)
                if let error { ReadProblem(failure: error) }
                WikiView(snapshot: saved.value)
            } else if let detail = error ?? snapshotError, detail.message != nil {
                ReadProblem(failure: detail)
                Button("Retry Wiki") {
                    if !ready || sequence == nil { retrySnapshot() } else { attempt += 1 }
                }
            } else {
                Text("No saved wiki available.").foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .task(id: [sequence, attempt, ready ? 1 : 0]) {
            cache.restore(connection)
            guard ready, let sequence else { return }
            while !Task.isCancelled {
                do {
                    try await cache.load(for: connection, at: sequence) { try await connection.readWiki() }
                    error = nil
                    return
                } catch {
                    guard !Task.isCancelled else { return }
                    self.error = ReadFailure(error, operation: "Wiki")
                    if ReadTransport.shared.problem != nil { return }
                    try? await Task.sleep(for: .seconds(15))
                }
            }
        }
    }
}

struct WikiView: View {
    let snapshot: WikiSnapshot
    @Environment(\.colorScheme) private var scheme
    @ViewState private var toggled: Set<String> = []
    var body: some View {
        Sheet {
            SheetSection { sectionHeading("Pages", scheme: scheme) } content: {
                if snapshot.wiki.isEmpty { Text("The wiki is empty.").foregroundStyle(.secondary).padding(.vertical, 5) }
                ForEach(snapshot.wiki) { page in
                    Row(id: "page:" + page.path, toggled: $toggled) { Text(page.path) } detail: { Markdown(page.content) }
                }
            }
            if !snapshot.diffs.isEmpty {
                SheetSection { sectionHeading("Recent compactions", scheme: scheme) } content: {
                    ForEach(snapshot.diffs) { DiffView(diff: $0, toggled: $toggled) }
                }
            }
            if let rebuild = snapshot.rebuild {
                SheetSection { sectionHeading("Weekly comparison", scheme: scheme) } content: {
                    DiffView(diff: rebuild, toggled: $toggled)
                }
            }
        }
        // Links between wiki pages open the target page in place.
        .environment(\.openURL, OpenURLAction { url in
            guard url.scheme == nil, let page = snapshot.wiki.first(where: { $0.path == url.path }) else {
                return .systemAction
            }
            toggled.insert("page:" + page.path)
            return .handled
        })
    }
}

struct DiffView: View {
    let diff: WikiDiff
    @Binding var toggled: Set<String>
    var body: some View {
        Row(id: "diff:\(diff.seq)", toggled: $toggled) {
            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    let format = Date.ISO8601FormatStyle(includingFractionalSeconds: true)
                    if let date = try? format.parse(diff.ts) { Text(date.formatted(date: .abbreviated, time: .shortened)) }
                    else { Text(diff.ts) }
                    Spacer()
                    Text(diff.changes.count == 1 ? "1 page" : "\(diff.changes.count) pages").foregroundStyle(.secondary)
                }
                if let summary = diff.summary { Markdown.inline(summary).font(.callout) }
            }
        } detail: {
            VStack(alignment: .leading, spacing: 0) {
                if diff.changes.isEmpty { Text("No pages changed.").foregroundStyle(.secondary) }
                ForEach(diff.changes.keys.sorted(), id: \.self) { path in
                    Row(id: "diff:\(diff.seq):" + path, toggled: $toggled, startsExpanded: true) { Text(path) } detail: {
                        DiffText(patch: diff.changes[path] ?? "")
                    }
                }
            }
        }
    }
}

private struct DiffText: View {
    let patch: String
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        Text(highlighted).font(.system(.callout, design: .monospaced))
            .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
    }

    private var highlighted: AttributedString {
        var result = AttributedString()
        var inHunk = false
        patch.enumerateSubstrings(in: patch.startIndex..<patch.endIndex, options: [.byLines, .substringNotRequired]) {
            _, _, range, _ in
            let line = patch[range]  // The enclosing range includes the original line ending.
            var span = AttributedString(line)
            if line.hasPrefix("@@") {
                inHunk = true
                span.foregroundColor = .blue
            } else if !inHunk || line.hasPrefix("\\") {
                span.foregroundColor = .secondary
            } else if line.hasPrefix("+") {
                span.foregroundColor = scheme == .dark ? .green : Color(red: 0.09, green: 0.40, blue: 0.20)
            } else if line.hasPrefix("-") {
                span.foregroundColor = scheme == .dark ? .red : Color(red: 0.68, green: 0.14, blue: 0.16)
            }
            result.append(span)
        }
        return result
    }
}

// SwiftUI Picker only reports changes. The native control sends its action
// even when Justin clicks the selected Chief segment again.
private struct PrimaryPicker: NSViewRepresentable {
    private static let choices: [Destination] = [.chief, .work, .inbox]
    @Environment(\.isEnabled) var enabled
    let selection: Destination
    let show: (Destination) -> Void

    final class Coordinator: NSObject {
        var show: ((Destination) -> Void)?
        @objc func selectSegment(_ sender: NSSegmentedControl) {
            guard choices.indices.contains(sender.selectedSegment) else { return }
            show?(choices[sender.selectedSegment])
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeNSView(context: Context) -> NSSegmentedControl {
        NSSegmentedControl(labels: Self.choices.map(\.rawValue), trackingMode: .selectOne,
                           target: context.coordinator, action: #selector(Coordinator.selectSegment))
    }

    func updateNSView(_ control: NSSegmentedControl, context: Context) {
        context.coordinator.show = show
        control.selectedSegment = Self.choices.firstIndex(of: selection) ?? -1
        control.isEnabled = enabled
    }
}
#endif
