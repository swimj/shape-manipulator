import SwiftUI

// Use the property wrapper on Command Line Tools installations without SwiftUI macros.
typealias ViewState<Value> = SwiftUI.State<Value>

@main
struct ShapeMonitor: App {
    var body: some Scene {
        Window("Shape Manipulator", id: "overview") { Overview() }
            .defaultSize(width: 740, height: 580)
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
            ToolbarItem(placement: .principal) {
                Picker("View", selection: $tab) {
                    Text("Work").tag("Work")
                    Text("Wiki").tag("Wiki")
                }.pickerStyle(.segmented).frame(width: 150)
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
    private let groups = ["Needs you", "In progress", "Recently merged"]
    var body: some View {
        List {
            ForEach(groups, id: \.self) { name in
                let packets = snapshot.packets.filter { $0.group == name }
                if !packets.isEmpty {
                    Section(name) {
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
                    }
                }
            }
            if !snapshot.tensions.isEmpty {
                Section("Open questions") {
                    ForEach(snapshot.tensions) { tension in
                        DisclosureGroup(tension.title) { Text(tension.body).textSelection(.enabled) }
                    }
                }
            }
            if snapshot.packets.isEmpty && snapshot.tensions.isEmpty { Text("No packets or open questions.").foregroundStyle(.secondary) }
            DisclosureGroup("Recent activity") {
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
        }.listStyle(.inset)
    }
}

struct WikiView: View {
    let snapshot: Snapshot
    var body: some View {
        List {
            Section("Pages") {
                if snapshot.wiki.isEmpty { Text("The wiki is empty.").foregroundStyle(.secondary) }
                ForEach(snapshot.wiki) { page in
                    DisclosureGroup(page.path) { Text(page.content).textSelection(.enabled).padding(.vertical, 6) }
                }
            }
            if !snapshot.diffs.isEmpty {
                Section("Recent compactions") { ForEach(snapshot.diffs) { DiffView(diff: $0) } }
            }
            if let rebuild = snapshot.rebuild {
                Section("Weekly comparison") { DiffView(diff: rebuild) }
            }
        }.listStyle(.inset)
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
