import SwiftUI
import UserNotifications
import Network
import Carbon.HIToolbox
#if SM_UPDATES
import Combine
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

// Use the property wrapper on Command Line Tools installations without SwiftUI macros.
typealias ViewState<Value> = SwiftUI.State<Value>

private enum RefreshInterval: Int, CaseIterable {
    case fifteenSeconds = 15, oneMinute = 60, fiveMinutes = 300, twentyMinutes = 1200

    var label: String { self == .fifteenSeconds ? "15 s" : "\(rawValue / 60) min" }
}

private final class NotificationDelegate: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    func applicationWillFinishLaunching(_ notification: Notification) {
        UNUserNotificationCenter.current().delegate = self
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
                                            willPresent notification: UNNotification) async -> UNNotificationPresentationOptions {
        [.banner, .list]
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
                                            didReceive response: UNNotificationResponse) async {
        guard response.actionIdentifier == UNNotificationDefaultActionIdentifier else { return }
        await MainActor.run {
            NSApp.activate()
            if let window = NSApp.windows.first(where: \.canBecomeMain) {
                if window.isMiniaturized { window.deminiaturize(nil) }
                window.makeKeyAndOrderFront(nil)
            }
        }
    }
}

private struct ProjectSelection: FocusedValueKey {
    typealias Value = ProjectSelection
    let projects: [String]
    let selection: Binding<String>

    func cycle(by step: Int) {
        guard projects.count > 1, let index = projects.firstIndex(of: selection.wrappedValue) else { return }
        selection.wrappedValue = projects[(index + step + projects.count) % projects.count]
    }

    var picker: some View {
        Picker("Project", selection: selection) {
            ForEach(projects, id: \.self) { Text($0).tag($0) }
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
        CommandMenu("Project") {
            Group {
                Button("Next Project") { selection?.cycle(by: 1) }
                    .keyboardShortcut(.tab, modifiers: .control)
                Button("Previous Project") { selection?.cycle(by: -1) }
                    .keyboardShortcut(.tab, modifiers: [.control, .shift])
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
    #if SM_UPDATES
    @StateObject private var updates = AppUpdates()
    #endif

    var body: some Scene {
        Window("Shape Manipulator", id: "overview") {
            Overview(refreshes: refreshes)
                #if SM_UPDATES
                .environmentObject(updates)
                #endif
        }
        .defaultSize(width: 740, height: 580)
        .windowToolbarStyle(.unified(showsTitle: false))
        .commands {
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

private struct Overview: View {
    @ObservedObject var refreshes: SnapshotRefresh
    #if SM_UPDATES
    @EnvironmentObject private var updates: AppUpdates
    #endif
    @AppStorage("sshHost") private var host = ""
    @AppStorage("smInstance") private var instance = ""
    @AppStorage("snapshotRefreshInterval") private var refreshInterval = RefreshInterval.fiveMinutes
    @ViewState private var projects: [String] = []
    @ViewState private var projectKeyMonitor: Any?
    @ViewState private var discoveryError: String?
    @ViewState private var heartbeatError: String?
    @ViewState private var snapshots = LiveSnapshotCache()
    @StateObject private var chief = ChiefChat()
    @StateObject private var wikiCache = WikiCache()
    @ViewState private var arrivalBaseline: Snapshot?
    @ViewState private var error: String?
    @ViewState private var confirmation: PacketDecision?
    @ViewState private var settings = false
    @ViewState private var tab = "Work"
    @ViewState private var selectionID = UUID()
    @ViewState private var notificationDelivery: Task<Void, Never>?
    private var connection: Connection { Connection(host: host, instance: instance) }
    private var snapshot: Snapshot? { snapshots[connection]?.snapshot }

    var body: some View {
        VStack(spacing: 0) {
            if let error = error ?? discoveryError ?? heartbeatError {
                Text(error).foregroundStyle(.red).textSelection(.enabled).padding()
            }
            if let snapshot {
                Group {
                    if tab == "Chief" {
                        ChiefView(chat: chief, connection: connection)
                    } else if tab == "Work" {
                        WorkView(snapshot: snapshot) { packet, action in
                            confirmation = PacketDecision(connection: connection, packet: packet, action: action,
                                                          through: snapshot.through_seq)
                        }
                    } else if tab == "Backlog" { BacklogView(items: snapshot.backlog) }
                    else if let wiki = snapshot.includedWiki { WikiView(snapshot: wiki) }
                    else if let sequence = snapshot.wiki_seq {
                        WikiTab(connection: connection, sequence: sequence, cache: wikiCache)
                    }
                }
                .id(connection)
            } else if refreshes.loading {
                ProgressView("Connecting…").frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if host.isEmpty {
                VStack(spacing: 12) {
                    Text("Connect to your Mac mini").font(.title3)
                    Button("Connection Settings…") { settings = true }
                }.frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if error == nil && discoveryError == nil {
                Text("No projects on this mini.").foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                Spacer()
            }
            Divider()
            refreshControls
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
                Button { settings = true } label: { Label("Connection", systemImage: "slider.horizontal.3") }
                    .help("Connection settings")
            }
        }
        .sheet(item: $confirmation) { decision in
            DecisionConfirmation(decision: decision) {
                if decision.connection == connection {
                    refresh(discoverProjects: false)
                } else {
                    snapshots.remove(decision.connection)
                }
            }
        }
        .sheet(isPresented: $settings) {
            ConnectionForm(host: host) { newHost in
                if host != newHost {
                    projects = []
                    discoveryError = nil
                    select("")
                }
                host = newHost
                settings = false
                refresh()
            }
        }
        .onAppear {
            monitorProjectShortcuts()
            if !host.isEmpty { refresh() }
        }
        .onChange(of: connection) { chief.select(connection) }
        .onDisappear {
            chief.detach()
            if let projectKeyMonitor { NSEvent.removeMonitor(projectKeyMonitor) }
            projectKeyMonitor = nil
        }
        .task(id: nextRefresh) { [nextRefresh] in await autoRefresh(at: nextRefresh) }
        .task(id: nextBackground) { [nextBackground] in await refreshBackground(nextBackground) }
        .task(id: connection) { [connection] in
            guard !connection.host.isEmpty, !connection.instance.isEmpty else { return }
            await refreshes.pollHeartbeats {
                do {
                    let seq = try await connection.heartbeat()
                    guard !Task.isCancelled, connection == self.connection else { return }
                    heartbeatError = nil
                    if !refreshes.loading, seq != snapshot?.through_seq { refresh() }
                } catch {
                    guard !Task.isCancelled, connection == self.connection else { return }
                    heartbeatError = failure("Heartbeat", error)
                }
            }
        }
        .onReceive(NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.willSleepNotification)) { _ in
            chief.sleep()
        }
        .onReceive(NSWorkspace.shared.notificationCenter.publisher(for: NSWorkspace.didWakeNotification)) { _ in
            chief.wake()
            if !host.isEmpty { refresh() }
        }
        .task { await watchNetwork() }
    }

    private func watchNetwork() async {
        let monitor = NWPathMonitor()
        let (paths, updates) = AsyncStream<NWPath>.makeStream(bufferingPolicy: .bufferingNewest(1))
        monitor.pathUpdateHandler = { updates.yield($0) }
        monitor.start(queue: DispatchQueue(label: "sm.network-path"))
        defer { monitor.cancel() }
        var previous: NWPath?
        for await path in paths {
            if let previous, path != previous, !host.isEmpty {
                chief.wake()
                refresh()
            }
            previous = path
        }
    }

    private func failure(_ kind: String, _ error: Error) -> String {
        "\(kind) failed at \(Date().formatted(date: .omitted, time: .standard)). \(error.localizedDescription)"
    }

    private var hasReadError: Bool { error != nil || discoveryError != nil || heartbeatError != nil }

    private var nextRefresh: ContinuousClock.Instant? {
        guard !host.isEmpty else { return nil }
        return refreshes.idleSince?.advanced(by: .seconds(hasReadError ? 15 : refreshInterval.rawValue))
    }

    private func autoRefresh(at deadline: ContinuousClock.Instant?) async {
        guard let deadline else { return }
        do { try await Task.sleep(until: deadline, clock: .continuous) } catch { return }
        guard deadline == nextRefresh else { return }
        refresh()
    }

    private var nextBackground: BackgroundSnapshot? {
        snapshots.nextBackground(for: connection, projects: projects, interval: .seconds(refreshInterval.rawValue))
    }

    @MainActor
    private func refreshBackground(_ request: BackgroundSnapshot?) async {
        guard let request else { return }
        if let deadline = request.deadline {
            do { try await Task.sleep(until: deadline, clock: .continuous) } catch { return }
        }
        guard !Task.isCancelled, request == nextBackground else { return }
        let next = try? await refreshes.snapshot(for: request.connection, background: true)
        guard !Task.isCancelled, request == nextBackground else { return }
        // A failed attempt keeps the cached snapshot and uses the regular interval.
        snapshots.record(next, for: request.connection)
    }

    private var refreshControls: some View {
        HStack {
            #if SM_UPDATES
            if updates.updateAvailable {
                Button("Update available", action: updates.checkForUpdates)
                    .controlSize(.small)
                    .disabled(!updates.canCheck)
            }
            #endif
            if let start = refreshes.snapshotStarted ?? refreshes.heartbeatStarted {
                TimelineView(.periodic(from: start, by: 1)) { tick in
                    let seconds = Int(tick.date.timeIntervalSince(start))
                    if seconds >= 5 {
                        Text("Waiting for SSH · \(seconds)s").foregroundStyle(.orange)
                    } else if refreshes.loading {
                        Text(hasReadError ? "Retrying…" : "Refreshing…")
                            .foregroundStyle(.secondary)
                    }
                }
                .font(.caption).monospacedDigit()
            }
            Spacer()
            Text("Auto-refresh")
            Slider(value: refreshStep, in: 0...Double(RefreshInterval.allCases.count - 1), step: 1) {
                Text("Auto-refresh")
            }
            .labelsHidden().frame(width: 100)
            .accessibilityValue(refreshInterval.label)
            Text(refreshInterval.label).monospacedDigit().frame(minWidth: 44, alignment: .leading)
            Button { refresh() } label: { Label("Refresh", systemImage: "arrow.clockwise") }
                .keyboardShortcut("r").disabled(host.isEmpty)
        }
        .padding(.horizontal).padding(.vertical, 8)
    }

    private var refreshStep: Binding<Double> {
        let choices = RefreshInterval.allCases
        return Binding(
            get: { Double(choices.firstIndex(of: refreshInterval)!) },
            set: { refreshInterval = choices[Int($0.rounded())] }
        )
    }

    private var projectTitle: String { snapshot?.project ?? (instance.isEmpty ? "Shape Manipulator" : instance) }

    private var projectSelection: ProjectSelection {
        ProjectSelection(projects: projects, selection: Binding(get: { instance }, set: { project in
            guard project != instance else { return }
            select(project)
            refresh(discoverProjects: false)
        }))
    }

    private func monitorProjectShortcuts() {
        // Handle these before AppKit uses Control-Tab to move focus out of a list or text view.
        guard projectKeyMonitor == nil else { return }
        projectKeyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            guard event.keyCode == kVK_Tab, projects.count > 1,
                  let window = event.window, window.isMainWindow, window.isKeyWindow,
                  window.attachedSheet == nil else { return event }
            let modifiers = event.modifierFlags.intersection([.control, .shift, .option, .command, .function])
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
                    Button("Connection Settings…") { settings = true }
                } label: {
                    Text(projectTitle).font(.headline).lineLimit(1)
                }
                .menuStyle(.borderlessButton).fixedSize()
                .accessibilityLabel("Switch project, " + projectTitle)
                .help("Switch project")
                if let fetchedAt = snapshots[connection]?.fetchedAt {
                    Text("Updated " + fetchedAt.formatted(date: .omitted, time: .shortened))
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
        }
    }

    private var viewPicker: some ToolbarContent {
        ToolbarItem(placement: .principal) {
            Picker("View", selection: $tab) {
                Text("Work").tag("Work")
                Text("Backlog").tag("Backlog")
                Text("Wiki").tag("Wiki")
                Text("Chief").tag("Chief")
            }
            .labelsHidden()
            .pickerStyle(.segmented)
            .fixedSize()
        }
    }

    private func select(_ project: String) {
        selectionID = UUID()
        arrivalBaseline = nil
        error = nil
        heartbeatError = nil
        instance = project
    }

    @MainActor
    private func refresh(discoverProjects: Bool = true) {
        let discoveryHost = connection
        refreshes.run {
            if discoverProjects {
                do {
                    let names = try await discoveryHost.instances()
                    guard !Task.isCancelled else { return }
                    discoveryError = nil
                    projects = names
                    snapshots.keepProjects(names, on: discoveryHost.host)
                    if !names.contains(instance) { select(names.first ?? "") }
                } catch {
                    guard !Task.isCancelled else { return }
                    discoveryError = failure("Project discovery", error)
                }
            }
            guard !instance.isEmpty else { return }
            let selected = connection
            let cursor = UserDefaults.standard.object(forKey: selected.revisionCursorKey) as? Int
            do {
                let next = try await refreshes.snapshot(for: selected, revisionsAfter: cursor)
                guard !Task.isCancelled, selected == connection else { return }
                if let cursor, cursor <= next.through_seq {
                    let notices = next.packetNotices(since: arrivalBaseline, revisionsAfter: cursor)
                    notify(notices, connection: selected, through: next.through_seq)
                } else {
                    // First connection, or the instance's event log has been replaced.
                    selectionID = UUID()
                    UserDefaults.standard.set(next.through_seq, forKey: selected.revisionCursorKey)
                }
                error = nil
                heartbeatError = nil
                snapshots.record(next, for: selected)
                arrivalBaseline = next
            } catch {
                if !Task.isCancelled, selected == connection {
                    snapshots.record(nil, for: selected)
                    self.error = failure("Snapshot", error)
                }
            }
        }
    }

    @MainActor
    private func notify(_ notices: [PacketNotice], connection: Connection, through seq: Int) {
        // Serialize overlapping deliveries while the first permission prompt leaves SSH polling free.
        let previous = notificationDelivery
        notificationDelivery = Task { @MainActor [selectionID] in
            await previous?.value
            guard selectionID == self.selectionID else { return }
            let key = connection.revisionCursorKey
            let defaults = UserDefaults.standard
            let cursor = defaults.integer(forKey: key)
            let pending = notices.filter { $0.revisionSeq.map { $0 > cursor } ?? true }
            let center = UNUserNotificationCenter.current()
            do {
                if !pending.isEmpty, try await center.requestAuthorization(options: [.alert]) {
                    for notice in pending {
                        guard selectionID == self.selectionID else { return }
                        let content = UNMutableNotificationContent()
                        content.title = "\(connection.instance) · \(notice.reason)"
                        content.body = notice.body
                        let id = notice.revisionSeq.map { "\(key)/\($0)" } ?? UUID().uuidString
                        let request = UNNotificationRequest(identifier: id, content: content, trigger: nil)
                        if let revision = notice.revisionSeq {
                            try await center.add(request)
                            defaults.set(revision, forKey: key)
                        } else {
                            try? await center.add(request)
                        }
                    }
                }
                if selectionID == self.selectionID { defaults.set(max(cursor, seq), forKey: key) }
            } catch {
                NSLog("Couldn't post packet notification: %@", error.localizedDescription)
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
}

private struct DecisionConfirmation: View {
    let decision: PacketDecision
    let refresh: () -> Void
    @Environment(\.dismiss) private var dismiss
    @ViewState private var note = ""
    @ViewState private var submitting = false
    @ViewState private var error: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(decision.action.label).font(.title2)
            Text(verbatim: "\(decision.packet.handle ?? decision.packet.id)  \(decision.packet.title)").font(.headline)
            Text(verbatim: decision.action.confirmation(for: decision.packet))
            if decision.action.takesNote {
                let label = decision.action == .dismiss ? "Reason (required)" : "Note (optional)"
                TextField(label, text: $note, axis: .vertical).textFieldStyle(.roundedBorder)
                    .disabled(submitting || error != nil)
            }
            if let error {
                ScrollView { Text(verbatim: error).foregroundStyle(.red).textSelection(.enabled) }
                    .frame(maxHeight: 100)
            }
            HStack {
                if submitting {
                    ProgressView().controlSize(.small)
                    Button("Refresh", action: refresh).keyboardShortcut("r")
                }
                Spacer()
                Button(error == nil ? "Cancel" : "Close") { dismiss() }
                    .keyboardShortcut(.cancelAction).disabled(submitting)
                if error == nil {
                    Button(decision.action.label, action: submit)
                        .keyboardShortcut(.defaultAction)
                        .disabled(submitting || (decision.action == .dismiss && note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty))
                }
            }
        }
        .padding(24).frame(width: 420)
        .interactiveDismissDisabled(submitting)
    }

    private func submit() {
        guard !submitting else { return }
        submitting = true
        Task { @MainActor [decision, note] in
            do {
                try await decision.connection.decide(decision.action, packetID: decision.packet.id, note: note, through: decision.through)
                dismiss()
            } catch {
                self.error = error.localizedDescription
            }
            submitting = false
            refresh()
        }
    }
}

struct ConnectionForm: View {
    @ViewState var host: String
    let save: (String) -> Void
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("Connection").font(.title2)
            Form {
                TextField("SSH host", text: $host, prompt: Text("user@mini or SSH alias"))
            }
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("Connect") { save(host.trimmingCharacters(in: .whitespaces)) }
                    .keyboardShortcut(.defaultAction).disabled(host.trimmingCharacters(in: .whitespaces).isEmpty)
            }
        }.padding(24).frame(width: 390)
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
    var showsDivider = true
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
            if showsDivider { Divider() }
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
            if packet.state == "approved", packet.urgent == 1 {
                Text("Urgent").font(.caption).foregroundStyle(.secondary).fixedSize()
            }
            if packet.state == "proposed", packet.revised_seq != nil {
                Text("Revised").font(.caption).foregroundStyle(.secondary).fixedSize()
            } else if packet.revision_kept_go == 1 {
                Text("Revised after go").font(.caption).foregroundStyle(.secondary).fixedSize()
            }
            if packet.waitingOnShaper {
                Text("Waiting on shaper").font(.caption).foregroundStyle(.secondary).fixedSize()
            }
            if packet.state == "pr_open", packet.feedback_stage == nil {
                Text(["MERGED", "CLOSED"].contains(packet.pr_state ?? "") ? "Awaiting harvest" : "PR open").font(.caption).foregroundStyle(.secondary).fixedSize()
            }
            if packet.state == "merge_blocked", packet.feedback_stage == nil {
                Text("PR needs merge").font(.caption).foregroundStyle(.secondary)
            }
            if packet.state == "blocked", packet.stop_reason == "plan_ready" {
                Text("Plan ready to join").font(.caption).foregroundStyle(.secondary)
            }
            if packet.reply_queued == 1 {
                Text("Answered · waiting for lane").font(.caption).foregroundStyle(.secondary)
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
    @ViewState private var expanded = false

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
        .font(.caption)
        .padding(.leading, 18)
        .padding(.bottom, 5)
        Divider()
    }
}

private struct MergedPacketRow: View {
    let packet: Packet
    @ViewState private var expanded = false

    private var prLinks: AttributedString {
        var links = AttributedString()
        var urls = packet.completion?.prs ?? []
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

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            PacketTitle(packet: packet).fontWeight(.semibold)
            if let summary = packet.completion?.summary, !summary.isEmpty {
                Markdown.inline(summary)
                    .lineLimit(expanded ? nil : 3)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
            let links = prLinks
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                if !links.characters.isEmpty { Text(links) }
                if packet.completion != nil {
                    Spacer(minLength: 0)
                    Button {
                        expanded.toggle()
                    } label: {
                        HStack(spacing: 4) {
                            Text(expanded ? "Hide details" : "Details")
                            Image(systemName: expanded ? "chevron.up" : "chevron.down")
                        }
                    }
                    .buttonStyle(.plain).foregroundStyle(.secondary)
                    .accessibilityValue(expanded ? "Expanded" : "Collapsed")
                }
            }.font(.callout)
            if expanded, let completion = packet.completion {
                CompletionDetails(completion: completion)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.vertical, 8)
        Divider()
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
            section("Follow-ups", entries: completion.follow_ups)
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
    @AppStorage private var isExpanded: Bool

    init(_ title: String, initiallyExpanded: Bool = true, @ViewBuilder content: () -> Content) {
        self.title = title
        self.content = content()
        _isExpanded = AppStorage(wrappedValue: initiallyExpanded, "work.section.\(title).expanded")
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
    let confirm: (Packet, PacketAction) -> Void
    @ViewState private var expanded: Set<String> = []

    private func activityTime(_ timestamp: String) -> String {
        snapshotDate(timestamp)?.formatted(.dateTime.month(.abbreviated).day().hour().minute()) ?? timestamp
    }

    @ViewBuilder
    private func packetRow(_ packet: Packet) -> some View {
        if packet.state == "merged" {
            MergedPacketRow(packet: packet)
        } else {
            let started = packet.activity != nil
                ? packet.run_started_at.flatMap(snapshotDate) : nil
            Row(id: packet.id, toggled: $expanded, showsDivider: started == nil && packet.actions.isEmpty) {
                VStack(alignment: .leading, spacing: 4) {
                    PacketTitle(packet: packet)
                    if let note = packet.dependencyNote {
                        Text(verbatim: note).font(.callout).foregroundStyle(.secondary)
                    }
                    if let note = packet.restack_note {
                        Text(verbatim: note).font(.callout).foregroundStyle(.secondary)
                    }
                    if let question = packet.feedback_question, ["pr_open", "merge_blocked"].contains(packet.state) {
                        Markdown.inline(question).font(.callout)
                    }
                    if let settings = packet.handoffSettings(expanded: expanded.contains(packet.id),
                                                            routes: snapshot.implementer_routes) {
                        Text(verbatim: settings).font(.caption).foregroundStyle(.secondary)
                    }
                    if packet.waitingOnShaper || packet.state == "deferred", let note = packet.decision_note {
                        Text(verbatim: note).font(.callout).foregroundStyle(.secondary)
                            .lineLimit(expanded.contains(packet.id) ? nil : 2)
                    }
                }
            } detail: {
                VStack(alignment: .leading, spacing: 8) {
                    Text(packet.state.replacingOccurrences(of: "_", with: " ") + " · " + packet.execution)
                        .font(.caption).foregroundStyle(.secondary)
                    if let command = packet.attach_command {
                        AttachCommandButton(command: command).id(command)
                    }
                    if let message = packet.question ?? packet.failure { Markdown(message).bold() }
                    Markdown(packet.body_md)
                    if let link = packet.pr_url, let url = URL(string: link), url.scheme == "https" {
                        Link("Open pull request", destination: url)
                    }
                }
            }
            if !packet.actions.isEmpty {
                HStack(spacing: 8) {
                    ForEach(packet.actions, id: \.self) { action in
                        Button(action.label) { confirm(packet, action) }
                    }
                }
                .controlSize(.small).padding(.leading, 18).padding(.bottom, 6)
                if started == nil { Divider() }
            }
            if let started {
                RunActivityRow(started: started, entries: packet.activity ?? []).id(packet.run_id)
            }
        }
    }

    @ViewBuilder
    private func packetSection(_ name: String, units: [WorkUnit], initiallyExpanded: Bool = true) -> some View {
        let section = units.filter { $0.group == name }
        if !section.isEmpty {
            WorkSection(name, initiallyExpanded: initiallyExpanded) {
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
        let units = snapshot.workUnits
        Sheet {
            packetSection("Needs you", units: units)
            if !snapshot.tensions.isEmpty {
                WorkSection("Open questions") {
                    ForEach(snapshot.tensions) { tension in
                        Row(id: tension.id, toggled: $expanded) { Markdown.inline(tension.title) } detail: { Markdown(tension.body) }
                    }
                }
            }
            packetSection("In progress", units: units)
            packetSection("Queued", units: units)
            packetSection("Deferred", units: units, initiallyExpanded: false)
            packetSection("Recently merged", units: units)
            if snapshot.packets.isEmpty && snapshot.tensions.isEmpty {
                Text("No packets or open questions.").foregroundStyle(.secondary)
            }
            WorkSection("Recent activity", initiallyExpanded: false) {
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

    var body: some View {
        if let items, !items.isEmpty {
            List(items) { item in
                VStack(alignment: .leading, spacing: 5) {
                    HStack(alignment: .firstTextBaseline) {
                        Text(item.text)
                        Spacer()
                        Text(Date(timeIntervalSinceNow: -item.age_hours * 3600).formatted(.relative(presentation: .named)))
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
        } else {
            Text(items == nil ? "Update sm on the mini to view the backlog." : "No open or held intake items.")
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }
}

private struct WikiTab: View {
    let connection: Connection
    let sequence: Int
    @ObservedObject var cache: WikiCache
    @ViewState private var error: String?
    @ViewState private var attempt = 0

    var body: some View {
        VStack {
            if let wiki = cache.snapshot(for: connection, at: sequence) {
                WikiView(snapshot: wiki)
            } else if let error {
                Text(error).foregroundStyle(.red).textSelection(.enabled)
                Button("Retry Wiki") { attempt += 1 }
            } else {
                ProgressView("Loading wiki…")
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .task(id: [sequence, attempt]) {
            error = nil
            do {
                try await cache.load(for: connection, at: sequence) { try await connection.readWiki() }
            } catch {
                guard !Task.isCancelled else { return }
                self.error = "Wiki failed at \(Date().formatted(date: .omitted, time: .standard)). \(error.localizedDescription)"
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

/// Renders agent-written markdown as native text: headings, lists, quotes, code and inline styles.
struct Markdown: View {
    private struct Block {
        var text: AttributedString
        var font: Font = .body
        var marker = ""
        var depth = 0
        var code = false
        var quote = false
        var heading = false
    }

    private let blocks: [Block]

    /// One line of inline markdown, for titles.
    static func inline(_ source: String) -> Text {
        let options = AttributedString.MarkdownParsingOptions(interpretedSyntax: .inlineOnlyPreservingWhitespace)
        return Text((try? AttributedString(markdown: source, options: options)) ?? AttributedString(source))
    }

    init(_ source: String) {
        guard let document = try? AttributedString(markdown: source) else {
            blocks = [Block(text: AttributedString(source))]
            return
        }
        blocks = document.runs[\.presentationIntent].map { intent, range in
            var block = Block(text: AttributedString(document[range]))
            for component in intent?.components ?? [] {
                switch component.kind {
                case .header(let level):
                    block.font = level == 1 ? .title2.bold() : level == 2 ? .title3.bold() : .headline
                    block.heading = true
                case .listItem(let ordinal) where block.marker.isEmpty:
                    let ordered = intent?.components.first {
                        $0.kind == .orderedList || $0.kind == .unorderedList
                    }?.kind == .orderedList
                    block.marker = ordered ? "\(ordinal)." : "•"
                case .orderedList, .unorderedList:
                    block.depth += 1
                case .blockQuote:
                    block.quote = true
                case .codeBlock:
                    block.font = .system(.callout, design: .monospaced)
                    block.code = true
                    if block.text.characters.last == "\n" { block.text.characters.removeLast() }
                case .thematicBreak:
                    block.text = AttributedString()
                    block.marker = "—"
                default: break
                }
            }
            return block
        }
    }

    private func gap(before index: Int) -> CGFloat {
        guard index > 0 else { return 0 }
        if blocks[index].heading { return 14 }
        if !blocks[index].marker.isEmpty && !blocks[index - 1].marker.isEmpty { return 4 }
        return 8
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            ForEach(blocks.indices, id: \.self) { index in
                let block = blocks[index]
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    if !block.marker.isEmpty { Text(block.marker).foregroundStyle(.secondary) }
                    Text(block.text).font(block.font)
                        .foregroundStyle(block.quote ? .secondary : .primary)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(block.code ? 6 : 0)
                        .frame(maxWidth: block.code ? .infinity : nil, alignment: .leading)
                        .background(block.code ? Color.secondary.opacity(0.08) : .clear, in: RoundedRectangle(cornerRadius: 4))
                }
                .padding(.leading, CGFloat(block.depth) * 12)
                .overlay(alignment: .leading) {
                    if block.quote { Rectangle().fill(.quaternary).frame(width: 2).offset(x: -8) }
                }
                .padding(.leading, block.quote ? 10 : 0)
                .padding(.top, gap(before: index))
            }
        }.textSelection(.enabled)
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
