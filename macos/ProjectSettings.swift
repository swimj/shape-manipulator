import SwiftUI

struct ProjectSettings: View {
    let connection: Connection
    let refreshSnapshot: () -> Void
    @ViewState private var settings: InstanceSettings?
    @ViewState private var selected: Setting?
    @ViewState private var failure: String?
    @ViewState private var attempt = 0
    @ViewState private var catalog: ModelCatalog?
    @ViewState private var loadingCatalog = true
    @ViewState private var catalogAttempt = 0

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text(verbatim: connection.instance).font(.headline)
                Spacer()
                if loadingCatalog {
                    ProgressView("Loading Codex models…").controlSize(.small)
                } else if catalog == nil {
                    Text("Codex catalog unavailable. Enter values manually.").foregroundStyle(.secondary)
                    Button("Retry catalog") { catalogAttempt += 1 }
                }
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
                                            .disabled(loadingCatalog && (row.implementer || row.isRoute))
                                            .accessibilityLabel("Edit \(row.title)")
                                    }
                                }.padding(.vertical, 4)
                            }
                        }
                    }
                }
                .sheet(item: $selected) { row in
                    ConfirmSetting(connection: connection, settings: settings, catalog: catalog, row: row) {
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
        // Keep this request independent of Reload settings and the reload after each save.
        .task(id: catalogAttempt) {
            loadingCatalog = true
            let result = try? await connection.modelCatalog()
            guard !Task.isCancelled else { return }
            catalog = result?.names.isEmpty == false ? result : nil
            loadingCatalog = false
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
    let catalog: ModelCatalog?
    let reload: () -> Void
    @Environment(\.dismiss) private var dismiss
    @ViewState private var edit: SettingEdit
    @ViewState private var submitting = false
    @ViewState private var failure: String?

    init(connection: Connection, settings: InstanceSettings, catalog: ModelCatalog?, row: Setting,
         reload: @escaping () -> Void) {
        self.connection = connection
        self.settings = settings
        self.catalog = catalog
        self.reload = reload
        _edit = ViewState(initialValue: SettingEdit(row))
    }

    private var row: Setting { edit.setting }
    private var selection: ModelSelection? {
        guard row.isRoute || row.implementer, let catalog else { return nil }
        return ModelSelection(edit: edit, settings: settings, catalog: catalog)
    }
    private var duplicate: Bool {
        row.adding && settings.groups.contains { $0.rows.contains { $0.key == edit.key } }
    }

    var body: some View {
        let selection = selection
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
                    if let values = selection?.values {
                        menu(row.isRoute ? "Model" : row.title, value: $edit.value, choices: values)
                    } else if let choices = row.choices {
                        Picker("New value", selection: $edit.value) {
                            ForEach(choices, id: \.self) { Text(verbatim: $0).tag($0) }
                        }.pickerStyle(.segmented)
                    } else {
                        TextField(row.isRoute ? "Model" : "New value", text: $edit.value)
                        if row.implementer || row.isRoute {
                            Text("Codex choices unavailable for this setting. Enter a value manually.")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    if row.isRoute {
                        if let selection {
                            if let efforts = selection.options?.reasoning_effort {
                                menu("Effort", value: $edit.effort, choices: efforts,
                                     defaultEffort: selection.options?.default_effort)
                            }
                        } else {
                            TextField("Effort", text: $edit.effort, prompt: Text("Catalog default"))
                        }
                    } else if row.implementer {
                        if row.key == "implementer.model", let options = selection?.options {
                            if let efforts = options.reasoning_effort {
                                Text("Efforts · \(efforts.joined(separator: ", "))").font(.caption)
                            }
                            if let tiers = options.service_tier {
                                Text("Service tiers · \(tiers.joined(separator: ", "))").font(.caption)
                            }
                        }
                        TextField("Until", text: $edit.until, prompt: Text("Optional · HH:MM on mini or ISO date and time"))
                        Text("Leave blank to set a permanent pin and clear any override.").font(.caption)
                    }
                    if let conflict = selection?.conflict {
                        Text(verbatim: conflict).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true)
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
                        .disabled(submitting || duplicate || selection?.conflict != nil || (row.adding && edit.name.isEmpty)
                                  || (!edit.clear && edit.value.isEmpty) || row.displayed == edit.proposed)
                }
            }
        }
        .padding(24).frame(width: 460)
        .interactiveDismissDisabled(submitting || failure != nil)
    }

    private func menu(_ label: String, value: Binding<String>, choices: [String],
                      defaultEffort: String? = nil) -> some View {
        Picker(label, selection: value) {
            if let defaultEffort {
                Text("Catalog default (\(defaultEffort))").tag("")
            }
            if !choices.contains(value.wrappedValue) && !(value.wrappedValue.isEmpty && defaultEffort != nil) {
                Text("Choose…").tag(value.wrappedValue).disabled(true)
            }
            ForEach(choices, id: \.self) { Text(verbatim: $0).tag($0) }
        }.pickerStyle(.menu)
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
