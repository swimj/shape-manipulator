import SwiftUI

struct ProjectSettings: View {
    let connection: Connection
    let connectionChange: Int
    let ready: Bool
    let serviceRead: ActionRead
    let serviceFailure: ReadFailure?
    let reconnect: () -> Void
    @Binding var drafts: [Connection: SettingsDraft]
    let refreshSnapshot: () -> Void
    @ViewState private var read: SettingsRead?
    private var settings: InstanceSettings? { read?.latest?.value }
    @ViewState private var selected: SettingEdit?
    @ViewState private var confirming = false
    @ViewState private var failure: ReadFailure?
    @ObservedObject private var contact = MiniContact.shared
    @ObservedObject private var transport = ReadTransport.shared
    private var blocked: String? { transport.blocked(connection.instance, .settings) }
    private var unreachable: Bool { contact.unreachable.contains(connection) }
    @ViewState private var reading = false
    @ViewState private var attempt = 0
    @ViewState private var catalog: ModelCatalog?
    @ViewState private var research: [String: ModelCatalog] = [:]
    @ViewState private var loadingCatalog = true
    @ViewState private var loadingResearch = false
    @ViewState private var catalogAttempt = 0

    private var draft: SettingsDraft? { drafts[connection] }
    private var needsResearchCatalog: Bool {
        (draft?.base ?? settings)?.groups.contains { $0.rows.contains { $0.modelEfforts == true } } == true
    }

    private var saveRead: ActionRead {
        if !ready { return serviceRead }
        return ActionRead(current: read?.live == true && !unreachable, running: reading,
                          failed: failure != nil || unreachable)
    }

    private func reload() {
        if ready { attempt += 1 } else { reconnect() }
    }

    private var stale: Bool {
        guard let draft, let settings else { return false }
        return draft.isStale(comparedTo: settings)
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text(verbatim: connection.instance).font(.headline)
                if let saved = read?.latest, !unreachable {
                    ReadStatus(updated: saved.fetchedAt, failure: serviceFailure ?? failure)
                }
                Spacer()
                if ready && (loadingCatalog || loadingResearch) {
                    ProgressView("Loading models…").controlSize(.small)
                } else if ready, catalog == nil || (needsResearchCatalog && research.isEmpty) ||
                            research.values.contains(where: { $0.error != nil }) {
                    Button("Retry catalogs") { catalogAttempt += 1 }
                        .help("Some model choices are unavailable. You can still enter values manually.")
                }
                Button("Reload settings", systemImage: "arrow.clockwise", action: reload)
                    .disabled((settings == nil && failure == nil && serviceFailure == nil) || draft?.saving == true)
            }.padding()
            if unreachable, let saved = read?.latest {
                ReadStatus(updated: saved.fetchedAt, unreachable: true, failure: serviceFailure ?? failure).padding(.bottom, 8)
            }
            if let failure = serviceFailure ?? failure {
                ReadProblem(failure: failure, saved: settings != nil).padding(.horizontal)
            }
            Divider()
            if let blocked, draft?.saving != true, !transport.awaitingAccess {
                Text(verbatim: blocked).font(.callout).foregroundStyle(.secondary).textSelection(.enabled).padding(8)
            }
            if let draft {
                HStack {
                    if draft.saving {
                        ProgressView("Saving…").controlSize(.small)
                    } else {
                        Text(transport.unfinished(connection.instance, .settings) == nil ?
                             "Unsaved changes (\(draft.edits.count))" : "Checking save…").fontWeight(.semibold)
                    }
                    Spacer()
                    if !draft.saving, !stale, blocked == nil || transport.awaitingAccess {
                        ActionReadStatus(read: saveRead, retry: reload)
                    }
                    Button("Discard") { drafts[connection] = nil }
                    Button("Save…") { confirming = true }
                        .buttonStyle(.borderedProminent).disabled(blocked != nil || !ready || unreachable || read?.canSave(draft) != true)
                }.padding().disabled(draft.saving)
                if stale {
                    Text("Settings changed on the mini. Discard this draft to review the reloaded values.")
                        .foregroundStyle(.orange).padding(.horizontal)
                }
                Divider()
            }
            if let error = draft?.failure {
                ScrollView {
                    Text(verbatim: error).foregroundStyle(.red).textSelection(.enabled).padding()
                        .help(draft?.failureDetail ?? error)
                }.frame(maxHeight: 100)
            }
            if let base = draft?.base ?? settings {
                settingsList(draft ?? SettingsDraft(base))
            } else if failure == nil && serviceFailure == nil {
                ProgressView("Reading settings…").frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .task(id: ready ? catalogAttempt : nil) {
            guard ready else { return }
            loadingCatalog = true
            let result = try? await connection.modelCatalog()
            guard !Task.isCancelled else { return }
            catalog = result?.names.isEmpty == false ? result : nil
            loadingCatalog = false
        }
        .task(id: ready && needsResearchCatalog ? catalogAttempt : nil) {
            loadingResearch = needsResearchCatalog
            guard ready, needsResearchCatalog else { return }
            let choices = try? await connection.researchCatalog()
            guard !Task.isCancelled else { return }
            research = choices ?? [:]
            loadingResearch = false
        }
        // A save can outlive this tab. Reload on completion even if Justin has
        // switched projects and returned while the restart is still waiting.
        .task(id: draft?.saving == true ? nil : [attempt, connectionChange, ready ? 1 : 0]) {
            guard draft?.saving != true else { return }
            if read == nil { read = SettingsRead(connection, store: .shared) }
            read?.invalidate()
            guard ready else { return }
            while !Task.isCancelled {
                reading = true
                do {
                    let result = try await connection.settings()
                    try Task.checkCancellation()
                    reading = false
                    try read?.record(result)
                    if failure != nil, catalog == nil, !loadingCatalog { catalogAttempt += 1 }
                    failure = nil
                    guard ReadTransport.shared.active else { return }
                    try await Task.sleep(for: .seconds(60))
                } catch {
                    guard !Task.isCancelled else { return }
                    reading = false
                    let detail = error.localizedDescription
                    if detail.contains("unrecognized arguments: --json") {
                        failure = ReadFailure(ConnectionError.message("Settings requires a newer version of sm on the mini."))
                        return
                    }
                    read?.invalidate()
                    failure = ReadFailure(error)
                    if ReadTransport.shared.problem != nil { return }
                    try? await Task.sleep(for: .seconds(15))
                }
            }
        }
    }

    private func settingsList(_ current: SettingsDraft) -> some View {
        List {
            if !current.edits.isEmpty {
                Section("Draft") {
                    ForEach(current.edits) { edit in
                        HStack {
                            ChangeSummary(edit: edit)
                            Spacer()
                            Button("Undo") {
                                var updated = current
                                updated.remove(edit.key, research: research)
                                update(updated)
                            }.disabled(edit.automatic != nil || (edit.setting.source == nil && edit.setting.modelEfforts != true &&
                                current.switchedDefault(edit.setting) == edit.value))
                            Button("Edit…") { selected = edit }
                                .disabled(current.hasNoEffort(edit.setting, research: research))
                        }.buttonStyle(.borderless).padding(.vertical, 4)
                    }
                }
            }
            ForEach(current.base.groups, id: \.title) { group in
                Section {
                    ForEach(group.visibleRows) { row in
                        let change = current.edit(for: row.key)
                        HStack {
                            VStack(alignment: .leading, spacing: 4) {
                                HStack {
                                    Text(verbatim: row.title).fontWeight(.medium)
                                    if change != nil {
                                        Text("Unsaved").font(.caption).foregroundStyle(Color.accentColor)
                                    }
                                }
                                if !row.adding {
                                    Text(verbatim: change?.proposed ?? row.displayed).monospacedDigit().textSelection(.enabled)
                                }
                                Text(verbatim: row.note).font(.caption).foregroundStyle(.secondary)
                            }.help(row.key)
                            Spacer()
                            if row.canReset && change?.clear != true {
                                Button("Reset to default") {
                                    var reset = SettingEdit(row)
                                    reset.clear = true
                                    var updated = current
                                    updated.stage(reset, replacing: row.key, research: research)
                                    update(updated)
                                }.accessibilityLabel("Reset \(row.title) to default")
                            }
                            if row.editable == true {
                                if row.isDefaultRoute {
                                    Menu("Overrides") {
                                        ForEach(row.overrideFields) { field in
                                            Button(field.title + "…") {
                                                selected = current.edit(for: field.key) ?? SettingEdit(field)
                                            }
                                        }
                                    }.fixedSize().disabled(loadingCatalog || change != nil)
                                }
                                Button(row.adding ? "Add…" : "Edit…") { selected = change ?? SettingEdit(row) }
                                    .disabled((row.modelEfforts == true ? loadingResearch : loadingCatalog && current.usesCodex(row)) ||
                                              current.hasNoEffort(row, research: research) ||
                                              row.overrideFields.contains { current.edit(for: $0.key) != nil })
                                    .accessibilityLabel("Edit \(row.title)")
                            }
                        }.padding(.vertical, 4)
                    }
                } header: {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(verbatim: group.title)
                        if let description = group.description {
                            Text(verbatim: description)
                                .font(.callout).fontWeight(.regular).foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }.textCase(nil)
                }
            }
        }
        .disabled(current.saving)
        .sheet(item: $selected) { edit in
            let models = current.modelCatalog(for: edit.setting, codex: catalog, research: research)
            EditSetting(instance: connection.instance, draft: current, catalog: models, initial: edit) { result in
                var updated = current
                updated.stage(result, replacing: edit.key, research: research)
                update(updated)
            }
        }
        .sheet(isPresented: $confirming) {
            ConfirmSettings(instance: connection.instance, draft: current, blocked: blocked,
                            read: saveRead, retry: reload,
                            canSave: ready && !unreachable && read?.canSave(current) == true) { restart in
                save(current, restart: restart)
            }
        }
    }

    private func update(_ updated: SettingsDraft) {
        drafts[connection] = updated.edits.isEmpty ? nil : updated
    }

    private func save(_ current: SettingsDraft, restart: Bool) {
        guard blocked == nil, ready, !unreachable, draft?.saving == false, read?.canSave(current) == true else { return }
        read?.invalidate()
        confirming = false
        drafts[connection]?.saving = true
        drafts[connection]?.failure = nil
        Task { @MainActor [connection] in
            do {
                try await connection.save(current, restart: restart)
            } catch {
                if let id = transport.unfinished(connection.instance, .settings) {
                    // Keep the draft until the receipt arrives. The transport
                    // reports the uncertainty and any eventual result.
                    drafts[connection]?.pendingSave = id
                    drafts[connection]?.saving = false
                    return
                }
                let message = error is TransportFailure
                    ? "The mini didn’t confirm the save. Check settings before trying again."
                    : error.localizedDescription
                drafts[connection]?.saving = false
                drafts[connection]?.failure = message
                drafts[connection]?.failureDetail = error.localizedDescription
                return
            }
            drafts[connection] = nil
            refreshSnapshot()
        }
    }
}

private struct ChangeSummary: View {
    let edit: SettingEdit
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(verbatim: edit.key).fontWeight(.medium)
            Text(verbatim: "\(edit.setting.displayed) → \(edit.proposed)").textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

private struct ConfirmSettings: View {
    let instance: String
    let draft: SettingsDraft
    let blocked: String?
    let read: ActionRead
    let retry: () -> Void
    let canSave: Bool
    let save: (Bool) -> Void
    @Environment(\.dismiss) private var dismiss
    @ViewState private var restart = false

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("Save changes to \(instance)?").font(.title2)
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    ForEach(draft.edits) { ChangeSummary(edit: $0) }
                    if !draft.restartKeys.isEmpty {
                        Divider()
                        Toggle("Restart the server after saving", isOn: $restart)
                        Text("Applies to \(draft.restartKeys.joined(separator: ", ")). Active work finishes before restart. New dispatches wait.")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }.frame(maxHeight: 320)
            if let blocked { Text(verbatim: blocked).font(.callout).textSelection(.enabled) }
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                if !canSave && blocked == nil {
                    if read == .ready {
                        Text("Review current settings before saving.").font(.caption).foregroundStyle(.secondary)
                    } else {
                        ActionReadStatus(read: read, retry: retry)
                    }
                }
                Button("Save") { save(restart) }.keyboardShortcut(.defaultAction).disabled(!canSave || blocked != nil)
            }
        }.padding(24).frame(width: 480)
    }
}

private struct EditSetting: View {
    let instance: String
    let draft: SettingsDraft
    let catalog: ModelCatalog?
    let initial: SettingEdit
    let stage: (SettingEdit) -> Void
    @Environment(\.dismiss) private var dismiss
    @ViewState private var edit: SettingEdit

    init(instance: String, draft: SettingsDraft, catalog: ModelCatalog?, initial: SettingEdit,
         stage: @escaping (SettingEdit) -> Void) {
        self.instance = instance
        self.draft = draft
        self.catalog = catalog
        self.initial = initial
        self.stage = stage
        var explicit = initial
        explicit.automatic = nil
        if initial.setting.canReset { explicit.clear = false }
        _edit = ViewState(initialValue: explicit)
    }

    private var row: Setting { edit.setting }
    private var selection: ModelSelection? {
        guard let catalog, !catalog.names.isEmpty else { return nil }
        return ModelSelection(edit: edit, draft: draft, catalog: catalog)
    }
    private var duplicate: Bool {
        row.adding && edit.key != initial.key && draft.contains(edit.key)
    }

    var body: some View {
        let selection = selection
        VStack(alignment: .leading, spacing: 14) {
            Text(verbatim: row.title).font(.title2)
            Text(verbatim: "\(instance) · \(edit.key)").foregroundStyle(.secondary)
            Form {
                if row.adding {
                    TextField("Route name", text: $edit.name)
                    if duplicate { Text("That route exists. Edit it from the list.").foregroundStyle(.red) }
                } else if row.isRunbook && row.value != nil {
                    Toggle("Clear managed service", isOn: $edit.clear)
                } else if row.isDefaultRoute && row.overrides != nil {
                    Text("Edit the saved route. Temporary overrides stay in effect until they expire.")
                } else if row.removable || row.until != nil {
                    Toggle(row.isRoute ? "Remove this route" : "Restore permanent pin", isOn: $edit.clear)
                }
                if !edit.clear {
                    if let values = selection?.values {
                        menu(row.isRoute ? "Model" : row.title, value: $edit.value, choices: values)
                    } else if row.key == "policy.max_pending_proposals" {
                        HStack {
                            TextField("Proposal limit", text: $edit.value, prompt: Text("Number or none"))
                            Button("No limit") { edit.value = "none" }
                                .disabled(edit.value == "none")
                        }
                    } else if row.isRunbook {
                        TextField("Runbook path", text: $edit.value, prompt: Text("ops/service.toml"))
                    } else if let choices = row.choices ?? (draft.usesCodex(row) ? nil : row.claudeEfforts) {
                        Picker("New value", selection: $edit.value) {
                            ForEach(choices, id: \.self) { Text(verbatim: $0).tag($0) }
                        }.pickerStyle(.segmented)
                    } else {
                        TextField(row.isRoute ? "Model" : "New value", text: $edit.value)
                        if draft.usesCodex(row) || row.modelEfforts == true {
                            Text(catalog?.error ?? "Model choices unavailable for this setting. Enter a value manually.")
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
                        TextField("Until", text: $edit.until, prompt: Text("HH:MM on mini or ISO date and time"))
                        if !draft.isRouteOverride(row) {
                            Text("Leave blank to set a permanent pin and clear any override.").font(.caption)
                        }
                    }
                    if row.modelEfforts == true, row.key.hasSuffix("_model"), let options = selection?.options {
                        if let levels = options.reasoning_effort, !levels.isEmpty {
                            Text("Efforts · \(levels.joined(separator: ", "))")
                        }
                        if let effort = options.default_effort {
                            Text("Default effort · \(effort)")
                        } else if options.reasoning_effort == [] {
                            Text("This model has no effort setting.")
                        }
                    }
                    if let conflict = selection?.conflict {
                        Text(verbatim: conflict).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            Divider()
            ChangeSummary(edit: edit)
            Text(verbatim: row.note).foregroundStyle(.secondary)
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("Update draft") {
                    stage(edit)
                    dismiss()
                }.keyboardShortcut(.defaultAction)
                    .disabled(duplicate || (row.adding && edit.name.isEmpty) || (!edit.clear && edit.value.isEmpty)
                              || (draft.isRouteOverride(row) && !edit.clear && edit.until.isEmpty)
                              || (draft.edit(for: initial.key) == nil && edit.proposed == row.displayed))
            }
        }.padding(24).frame(width: 460)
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
}
