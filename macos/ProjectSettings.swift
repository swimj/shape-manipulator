import SwiftUI

struct ProjectSettings: View {
    let connection: Connection
    let refreshSnapshot: () -> Void
    @ViewState private var settings: InstanceSettings?
    @ViewState private var selected: Setting?
    @ViewState private var failure: String?
    @ViewState private var attempt = 0

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text(verbatim: connection.instance).font(.headline)
                Spacer()
                Button("Reload settings", systemImage: "arrow.clockwise") { attempt += 1 }
                    .disabled(settings == nil && failure == nil)
            }.padding()
            Divider()
            if let settings {
                List {
                    ForEach(settings.groups, id: \.title) { group in
                        Section(group.title) {
                            ForEach(group.rows) { row in
                                HStack {
                                    VStack(alignment: .leading, spacing: 4) {
                                        Text(verbatim: row.title).fontWeight(.medium)
                                        if !row.adding {
                                            Text(verbatim: row.displayed).monospacedDigit().textSelection(.enabled)
                                        }
                                        Text(verbatim: row.note).font(.caption).foregroundStyle(.secondary)
                                    }.help(row.key)
                                    Spacer()
                                    if row.editable == true {
                                        Button(row.adding ? "Add…" : "Edit…") { selected = row }
                                            .accessibilityLabel("Edit \(row.title)")
                                    }
                                }.padding(.vertical, 4)
                            }
                        }
                    }
                }
                .sheet(item: $selected) { row in
                    ConfirmSetting(connection: connection, settings: settings, row: row) {
                        attempt += 1
                        refreshSnapshot()
                    }
                }
            } else if let failure {
                ScrollView {
                    Text(verbatim: failure).foregroundStyle(.red).textSelection(.enabled).padding()
                }
            } else {
                ProgressView("Reading settings…").frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .task(id: attempt) {
            settings = nil
            failure = nil
            do {
                settings = try await connection.settings()
            } catch {
                guard !Task.isCancelled else { return }
                let detail = error.localizedDescription
                failure = detail.contains("unrecognized arguments: --json")
                    ? "Settings requires a newer version of sm on the mini." : detail
            }
        }
    }
}

private struct ConfirmSetting: View {
    let connection: Connection
    let settings: InstanceSettings
    let reload: () -> Void
    @Environment(\.dismiss) private var dismiss
    @ViewState private var edit: SettingEdit
    @ViewState private var submitting = false
    @ViewState private var failure: String?

    init(connection: Connection, settings: InstanceSettings, row: Setting, reload: @escaping () -> Void) {
        self.connection = connection
        self.settings = settings
        self.reload = reload
        _edit = ViewState(initialValue: SettingEdit(row))
    }

    private var row: Setting { edit.setting }
    private var duplicate: Bool {
        row.adding && settings.groups.contains { $0.rows.contains { $0.key == edit.key } }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(verbatim: row.title).font(.title2)
            Text(verbatim: "\(connection.instance) · \(edit.key)").foregroundStyle(.secondary)
            Form {
                if row.adding {
                    TextField("Route name", text: $edit.name)
                    if duplicate { Text("That route exists. Edit it from the list.").foregroundStyle(.red) }
                } else if row.isRoute || row.until != nil {
                    Toggle(row.isRoute ? "Remove this route" : "Restore permanent pin", isOn: $edit.clear)
                }
                if !edit.clear {
                    if let choices = row.choices {
                        Picker("New value", selection: $edit.value) {
                            ForEach(choices, id: \.self) { Text(verbatim: $0).tag($0) }
                        }.pickerStyle(.segmented)
                    } else {
                        TextField(row.isRoute ? "Model" : "New value", text: $edit.value)
                    }
                    if row.isRoute {
                        TextField("Effort", text: $edit.effort, prompt: Text("Catalog default"))
                    } else if row.implementer {
                        TextField("Until", text: $edit.until, prompt: Text("Optional · HH:MM on mini or ISO date and time"))
                        Text("Leave blank to set a permanent pin and clear any override.").font(.caption)
                    }
                }
                if row.restart == true {
                    Toggle("Apply now", isOn: $edit.restart)
                    Text("Also restart the server after active work finishes. New dispatches wait.")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }.disabled(submitting || failure != nil)
            Divider()
            Text(verbatim: "\(row.displayed) → \(edit.proposed)").fontWeight(.medium).textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
            Text(verbatim: row.note).foregroundStyle(.secondary)
            if let failure {
                ScrollView { Text(verbatim: failure).foregroundStyle(.red).textSelection(.enabled) }
                    .frame(maxHeight: 100)
            }
            HStack {
                if submitting {
                    ProgressView().controlSize(.small)
                    Text(edit.restart ? "Saving and waiting for restart…" : "Saving…")
                }
                Spacer()
                Button(failure == nil ? "Cancel" : "Close") {
                    dismiss()
                    if failure != nil { reload() }
                }.keyboardShortcut(.cancelAction).disabled(submitting)
                if failure == nil {
                    Button("Confirm", action: submit).keyboardShortcut(.defaultAction)
                        .disabled(submitting || duplicate || (row.adding && edit.name.isEmpty)
                                  || (!edit.clear && edit.value.isEmpty) || row.displayed == edit.proposed)
                }
            }
        }
        .padding(24).frame(width: 460)
        .interactiveDismissDisabled(submitting || failure != nil)
    }

    private func submit() {
        guard !submitting, failure == nil else { return }
        submitting = true
        Task { @MainActor [connection, edit] in
            do {
                try await connection.save(edit, revision: settings.revision)
                dismiss()
                reload()
            } catch {
                failure = error.localizedDescription
                submitting = false
            }
        }
    }
}
