import SwiftUI
#if SM_UPDATES
import Sparkle

@MainActor
private final class AppUpdates: ObservableObject {
    let controller = SPUStandardUpdaterController(startingUpdater: true, updaterDelegate: nil, userDriverDelegate: nil)
    @Published private(set) var canCheck = false

    init() {
        controller.updater.publisher(for: \.canCheckForUpdates).assign(to: &$canCheck)
    }
}
#endif

// Use the property wrapper on Command Line Tools installations without SwiftUI macros.
typealias ViewState<Value> = SwiftUI.State<Value>

@main
struct ShapeMonitor: App {
    #if SM_UPDATES
    @StateObject private var updates = AppUpdates()
    #endif

    var body: some Scene {
        Window("Shape Manipulator", id: "overview") { Overview() }
            .defaultSize(width: 740, height: 580)
            #if SM_UPDATES
            .commands {
                CommandGroup(after: .appInfo) {
                    Button("Check for Updates…") { updates.controller.checkForUpdates(nil) }
                        .disabled(!updates.canCheck)
                }
            }
            #endif
    }
}

struct Overview: View {
    @AppStorage("sshHost") private var host = ""
    @AppStorage("smInstance") private var instance = "csa"
    @ViewState private var snapshot: Snapshot?
    @ViewState private var error: String?
    @ViewState private var loading = false
    @ViewState private var settings = false
    @ViewState private var tab = "Work"
    @ViewState private var lastRefresh: Date?
    @ViewState private var generation = 0

    var body: some View {
        VStack(spacing: 0) {
            if let error {
                Text(error).foregroundStyle(.red).textSelection(.enabled).padding()
            }
            if let snapshot {
                if tab == "Work" { WorkView(snapshot: snapshot) }
                else { WikiView(snapshot: snapshot) }
            } else if loading {
                ProgressView("Connecting…").frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                VStack(spacing: 12) {
                    Text("Connect to your Mac mini").font(.title3)
                    Button("Connection Settings…") { settings = true }
                }.frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .frame(minWidth: 520, minHeight: 360)
        .navigationTitle(snapshot?.project ?? "Shape Manipulator")
        .navigationSubtitle(lastRefresh.map { "Updated " + $0.formatted(date: .omitted, time: .shortened) } ?? "")
        .toolbar {
            if #available(macOS 26, *) {
                viewPicker.sharedBackgroundVisibility(.hidden)
            } else {
                viewPicker
            }
            ToolbarItem {
                Button { Task { await refresh() } } label: { Label("Refresh", systemImage: "arrow.clockwise") }
                    .keyboardShortcut("r").disabled(loading || host.isEmpty).help("Refresh")
            }
            ToolbarItem {
                Button { settings = true } label: { Label("Connection", systemImage: "slider.horizontal.3") }
                    .help("Connection settings")
            }
        }
        .sheet(isPresented: $settings) {
            ConnectionForm(host: host, instance: instance) { newHost, newInstance in
                generation += 1
                host = newHost
                instance = newInstance
                snapshot = nil
                error = nil
                lastRefresh = nil
                settings = false
                Task { await refresh() }
            }
        }
        .task { if !host.isEmpty { await refresh() } }
    }

    private var viewPicker: some ToolbarContent {
        ToolbarItem(placement: .principal) {
            Picker("View", selection: $tab) {
                Text("Work").tag("Work")
                Text("Wiki").tag("Wiki")
            }
            .labelsHidden()
            .pickerStyle(.segmented)
            .fixedSize()
        }
    }

    @MainActor
    private func refresh() async {
        generation += 1
        let request = generation
        let connection = Connection(host: host, instance: instance)
        loading = true
        error = nil
        defer { if request == generation { loading = false } }
        do {
            let next = try await Task.detached { try connection.read() }.value
            guard request == generation else { return }
            snapshot = next
            lastRefresh = Date()
        } catch {
            if request == generation { self.error = error.localizedDescription }
        }
    }
}

struct ConnectionForm: View {
    @ViewState var host: String
    @ViewState var instance: String
    let save: (String, String) -> Void
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("Connection").font(.title2)
            Form {
                TextField("SSH host", text: $host, prompt: Text("user@mini or SSH alias"))
                TextField("Project instance", text: $instance)
            }
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("Connect") { save(host.trimmingCharacters(in: .whitespaces), instance) }
                    .keyboardShortcut(.defaultAction).disabled(host.isEmpty || instance.isEmpty)
            }
        }.padding(24).frame(width: 390)
    }
}

struct WorkView: View {
    let snapshot: Snapshot
    @Environment(\.colorScheme) private var scheme
    @ViewState private var activityExpanded = false
    private let groups = ["Needs you", "In progress", "Recently merged"]
    private func heading(_ name: String) -> some View {
        let rgb: Int
        switch name {
        case "Needs you": rgb = 0xeaa450
        case "In progress": rgb = 0x558f99
        case "Recently merged": rgb = 0x93b9ad
        case "Open questions": rgb = 0xa983a2
        default: rgb = 0x395a76
        }
        // Shade the icon colors on light surfaces and tint them on dark surfaces.
        func channel(_ value: Int) -> Double {
            let component = Double(value & 255) / 255
            return scheme == .dark ? component + (1 - component) * 0.36 : component * 0.66
        }
        return Text(name).font(.system(size: 14, weight: .semibold)).foregroundStyle(Color(red: channel(rgb >> 16),
            green: channel(rgb >> 8), blue: channel(rgb)))
    }

    var body: some View {
        List {
            ForEach(groups, id: \.self) { name in
                let packets = snapshot.packets.filter { $0.group == name }
                if !packets.isEmpty {
                    Section {
                        ForEach(packets) { packet in
                            DisclosureGroup(packet.title) {
                                VStack(alignment: .leading, spacing: 8) {
                                    Text(packet.state.replacingOccurrences(of: "_", with: " ") + " · " + packet.execution)
                                        .font(.caption).foregroundStyle(.secondary)
                                    if let message = packet.question ?? packet.failure { Text(message).bold() }
                                    Text(packet.body_md).textSelection(.enabled)
                                    if let link = packet.pr_url, let url = URL(string: link), url.scheme == "https" {
                                        Link("Open pull request", destination: url)
                                    }
                                }.padding(.vertical, 6)
                            }
                        }
                    } header: {
                        heading(name)
                    }
                    .listRowInsets(EdgeInsets(top: 2, leading: 10, bottom: 2, trailing: 10))
                }
            }
            if !snapshot.tensions.isEmpty {
                Section {
                    ForEach(snapshot.tensions) { tension in
                        DisclosureGroup(tension.title) { Text(tension.body).textSelection(.enabled) }
                    }
                } header: { heading("Open questions") }
            }
            if snapshot.packets.isEmpty && snapshot.tensions.isEmpty { Text("No packets or open questions.").foregroundStyle(.secondary) }
            Section {
                if activityExpanded {
                    ForEach(snapshot.events) { event in
                        LabeledContent(event.kind.replacingOccurrences(of: "_", with: " "), value: "#\(event.seq)")
                            .help(event.subject + " · " + event.ts)
                    }
                    DisclosureGroup("Run costs") {
                        ForEach(snapshot.runs) { run in
                            LabeledContent(run.role, value: run.cost_usd.map { String(format: "$%.4f", $0) } ?? "Unreported")
                        }
                    }
                }
            } header: {
                Button { activityExpanded.toggle() } label: {
                    HStack(spacing: 5) {
                        heading("Recent activity")
                        Image(systemName: activityExpanded ? "chevron.down" : "chevron.right")
                            .font(.caption2).foregroundStyle(.secondary)
                    }
                }
                .buttonStyle(.plain)
                .accessibilityValue(activityExpanded ? "Expanded" : "Collapsed")
            }
        }
        .environment(\.defaultMinListHeaderHeight, 0)
        .listStyle(.inset)
    }
}

struct WikiView: View {
    let snapshot: Snapshot
    var body: some View {
        List {
            Section {
                if snapshot.wiki.isEmpty { Text("The wiki is empty.").foregroundStyle(.secondary) }
                ForEach(snapshot.wiki) { page in
                    DisclosureGroup(page.path) { WikiMarkdown(page.content).padding(.vertical, 6) }
                }
            } header: { Text("Pages").font(.system(size: 14, weight: .semibold)) }
            if !snapshot.diffs.isEmpty {
                Section { ForEach(snapshot.diffs) { DiffView(diff: $0) } } header: { Text("Recent compactions").font(.system(size: 14, weight: .semibold)) }
            }
            if let rebuild = snapshot.rebuild {
                Section { DiffView(diff: rebuild) } header: { Text("Weekly comparison").font(.system(size: 14, weight: .semibold)) }
            }
        }.listStyle(.inset)
    }
}

private struct WikiMarkdown: View {
    private struct Block {
        var text: AttributedString
        var font: Font = .body
        var marker = ""
        var depth = 0
        var code = false
    }

    private let blocks: [Block]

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
                case .listItem(let ordinal) where block.marker.isEmpty:
                    let ordered = intent?.components.first {
                        $0.kind == .orderedList || $0.kind == .unorderedList
                    }?.kind == .orderedList
                    block.marker = ordered ? "\(ordinal)." : "•"
                case .orderedList, .unorderedList, .blockQuote:
                    block.depth += 1
                case .codeBlock:
                    block.font = .system(.callout, design: .monospaced)
                    block.code = true
                default: break
                }
            }
            return block
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(blocks.indices, id: \.self) { index in
                let block = blocks[index]
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    if !block.marker.isEmpty { Text(block.marker).foregroundStyle(.secondary) }
                    Text(block.text).font(block.font)
                        .padding(block.code ? 6 : 0)
                        .background(block.code ? Color.secondary.opacity(0.08) : .clear)
                }
                .padding(.leading, CGFloat(block.depth) * 10)
            }
        }.textSelection(.enabled)
    }
}

struct DiffView: View {
    let diff: WikiDiff
    var body: some View {
        DisclosureGroup {
            if diff.changes.isEmpty { Text("No pages changed.").foregroundStyle(.secondary) }
            ForEach(diff.changes.keys.sorted(), id: \.self) { path in
                DisclosureGroup(path) {
                    Text(diff.changes[path] ?? "").font(.system(.callout, design: .monospaced))
                        .textSelection(.enabled).padding(.vertical, 6)
                }
            }
        } label: {
            HStack {
                let format = Date.ISO8601FormatStyle(includingFractionalSeconds: true)
                if let date = try? format.parse(diff.ts) { Text(date.formatted(date: .abbreviated, time: .shortened)) }
                else { Text(diff.ts) }
                Spacer()
                Text(diff.changes.count == 1 ? "1 page" : "\(diff.changes.count) pages").foregroundStyle(.secondary)
            }
        }
    }
}
