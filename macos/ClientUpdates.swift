import Foundation

// A burst of clicks, path callbacks and activation can straddle a fast
// connection refusal. Collapse those hints without delaying the first one.
struct RetryThrottle {
    private var last: ContinuousClock.Instant?

    mutating func allow() -> Bool {
        if let last, last.duration(to: .now) < .seconds(1) { return false }
        last = .now
        return true
    }
}

// A checkpoint is a durable work list. Every stream open (including after a
// crash) refreshes *all* listed projects from their own archives. A stream ID
// can therefore be saved before a slow view or notice page finishes.
struct UpdateCheckpoint: Codable {
    var list: ProjectList
    // Keep identities for removed names too, in case a project is recreated.
    var histories: [String: String] = [:]

    struct Batch {
        let names: [String]
        let changed: Set<String>
        var resets: Set<String>
        let baseline: Bool
    }

    func needsReset(_ next: ProjectPosition, replacing previous: ProjectPosition?) -> Bool {
        if next.reset == true || (next.through_seq ?? Int.max) < (previous?.through_seq ?? 0) { return true }
        if let id = next.history_id, let old = histories[next.project] { return id != old }
        return false
    }

    mutating func reconcile(_ incoming: ProjectList, baseline: Bool) throws -> Batch {
        guard incoming.valid else { throw ClientError.incompatible }
        var positions = Dictionary(uniqueKeysWithValues: list.projects.map { ($0.project, $0) })
        var resets = Set<String>()
        for var next in incoming.projects {
            let name = next.project
            guard !name.isEmpty, !name.contains("/"), name != ".", name != ".." else { throw ClientError.incompatible }
            if next.status == "removed", !baseline {
                positions[name] = nil
                continue
            }
            guard next.status == "unavailable" || (next.status == "ready" && (next.through_seq ?? -1) >= 0)
            else { throw ClientError.incompatible }
            if needsReset(next, replacing: positions[name]) { resets.insert(name) }
            if let id = next.history_id { histories[name] = id }
            next.reset = nil
            positions[name] = next
        }
        let names = baseline ? incoming.names : positions.keys.sorted { $0.utf8.lexicographicallyPrecedes($1.utf8) }
        list = ProjectList(cursor: incoming.cursor, projects: names.compactMap { positions[$0] })
        return Batch(names: names, changed: Set(incoming.names).intersection(names), resets: resets, baseline: baseline)
    }
}

@MainActor
final class ClientUpdates {
    private struct Reload: Error {}
    private let root: Connection
    private let store: ReadStore
    private let inbox: InboxModel
    private let transport: ReadTransport
    private var checkpoint: UpdateCheckpoint
    // The project list can answer even when the SSE request hangs or replay
    // stalls. Only the stream may move the checkpoint or schedule other views.
    private var observed: ProjectList?
    private var resetting = Set<Connection>()
    private var readAhead: [String: String] = [:]
    private var backoff = 1
    private var retry: Task<Void, Never>?
    private var throttle = RetryThrottle()
    private let trace: StreamTrace
    var connecting: () -> Void = {}
    var delivering: () -> Void = {}
    var resetView: (Connection) -> Void = { _ in }
    var updated: (UpdateCheckpoint.Batch) -> Void = { _ in }
    var disconnected: (ReadFailure) -> Void = { _ in }

    init(host: String, inbox: InboxModel, store: ReadStore, transport: ReadTransport) {
        root = Connection(host: host, instance: "")
        self.store = store
        self.inbox = inbox
        self.transport = transport
        trace = StreamTrace(.updates, log: transport.connectionLog)
        let saved: SavedRead<UpdateCheckpoint>? = store.load(.updates, for: root, valid: { $0.list.valid })
        checkpoint = saved?.value ?? UpdateCheckpoint(list: ProjectList(cursor: "", projects: []))
    }

    private func connection(_ name: String) -> Connection { Connection(host: root.host, instance: name) }

    private func contact(_ reached: Bool) {
        MiniContact.shared.record(root, reached: reached)
        // Cold starts without a stream can still have a saved SSH project list.
        let cached: SavedRead<[String]>? = checkpoint.list.projects.isEmpty ? store.load(.projects, for: root) : nil
        for name in cached?.value ?? checkpoint.list.names {
            MiniContact.shared.record(connection(name), reached: reached)
        }
    }

    private func clear(_ project: Connection) async throws {
        transport.reset(project)
        let generation = transport.histories[project]
        resetting.insert(project)
        defer {
            if generation == transport.histories[project] { resetting.remove(project) }
        }
        try await inbox.reset(project)
        try Task.checkCancellation()
        guard transport.active, generation == transport.histories[project] else { throw CancellationError() }
        for kind: ReadStore.Kind in [.snapshot, .merges, .wiki, .settings] {
            store.remove(kind, for: project)
        }
        resetView(project)
    }

    private func loadProjects(_ service: ClientService) async throws -> ProjectList {
        let data = try await service.get(["projects"])
        guard let list = try? JSONDecoder().decode(ProjectList.self, from: data) else { throw ClientError.incompatible }
        // Validate the list without publishing it or moving the replay cursor.
        var check = checkpoint
        _ = try check.reconcile(list, baseline: true)
        try transport.baseline(data, from: service)
        observed = list
        return list
    }

    func readProjects() async throws -> ProjectList {
        guard let service = try await transport.service(on: root.host) else { throw CancellationError() }
        do {
            return try await loadProjects(service)
        } catch let reason as ClientError where reason.stopsService {
            transport.stop(reason, for: service)
            throw reason
        }
    }

    // A bound snapshot from a known history needs only one round trip. On
    // first use or a replacement, confirm the new identity with the paired
    // mini. Never infer a reset from a slow, older response alone.
    func check(_ snapshot: Snapshot, for project: Connection, previous: Snapshot?,
               generation: Int?, connected: Bool) async throws {
        let name = project.instance
        func current() throws {
            try Task.checkCancellation()
            guard transport.active, transport.host == project.host, project.host == root.host,
                  generation == transport.histories[project], !resetting.contains(project)
            else { throw CancellationError() }
        }
        try current()
        guard let id = snapshot.history_id, !id.isEmpty else {
            // A legacy mini needs the stream's full reset replay.
            guard connected, previous?.history_id == nil, readAhead[name] == nil else { throw ClientError.unavailable }
            return
        }
        var position = observed?.projects.first { $0.project == name }
        if position?.history_id != id || position?.status != "ready" {
            position = try await readProjects().projects.first { $0.project == name }
            try current()
        }
        guard transport.access != nil || connected,
              let position, position.status == "ready", position.history_id == id,
              let seq = position.through_seq, seq >= 0, snapshot.through_seq >= seq
        else { throw ClientError.unavailable }
        let last = checkpoint.list.projects.first { $0.project == name }
        let reset = checkpoint.needsReset(position, replacing: last)
        let changed = previous?.history_id.map { $0 != id } ?? false
        if readAhead[name] != id && (reset || changed || readAhead[name] != nil) {
            try await clear(project)
            readAhead[name] = id
        }
    }

    private func apply(_ incoming: ProjectList, baseline: Bool) async throws {
        try Task.checkCancellation()
        var next = checkpoint
        var batch = try next.reconcile(incoming, baseline: baseline)
        for position in incoming.projects {
            // Replay can include a reset the selected read has already applied.
            if let id = readAhead[position.project], id == position.history_id {
                batch.resets.remove(position.project)
                readAhead[position.project] = nil
            }
        }
        for name in batch.resets {
            try await clear(connection(name))
            readAhead[name] = nil
        }
        let changedList = checkpoint.list.names != batch.names
        checkpoint = next
        observed = next.list
        store.save(SavedRead(checkpoint), as: .updates, for: root)
        if baseline || changedList { store.save(SavedRead(batch.names), as: .projects, for: root) }
        contact(true)
        inbox.keep(Set(batch.names.map(connection)))
        for name in batch.changed { inbox.changed(connection(name)) }
        updated(batch)
    }

    private func connect(_ service: ClientService, reload: Bool) async throws {
        // Never publish a stale project list from disk or start paging a new
        // history with the old cursor. Replay through a known live baseline
        // first, collecting any resets (also works with v1 without history_id).
        var baseline = try await loadProjects(service)
        let start = reload ? baseline.cursor : checkpoint.list.cursor
        var replay = start != baseline.cursor
        var opened: ContinuousClock.Instant?
        defer {
            // A quiet, healthy stream may never receive a changes event.
            if let opened, opened.duration(to: .now) >= .seconds(10) { backoff = 1 }
        }
        try await service.updates(after: start, opened: {
            // A successful project list alone doesn't establish the stream.
            try Task.checkCancellation()
            opened = .now
            self.trace.connected()
            if !replay { try await self.apply(baseline, baseline: true) }
        }) { event in
            if event.name == "reload" { throw Reload() }
            if event.name == "access" {
                try self.transport.permissions(event.data, from: service)
                if !replay { self.delivering() }
                return
            }
            guard event.name == "changes",
                  let projects = try? JSONDecoder().decode([ProjectPosition].self, from: event.data)
            else { throw ClientError.incompatible }
            if replay {
                for position in projects where position.reset == true {
                    if let i = baseline.names.firstIndex(of: position.project) { baseline.projects[i].reset = true }
                }
                guard event.id == baseline.cursor else { return }
                replay = false
                try await self.apply(baseline, baseline: true)
            } else {
                try await self.apply(ProjectList(cursor: event.id, projects: projects), baseline: false)
            }
            self.delivering()
            self.backoff = 1
        }
    }

    // Cancel only a delay. Never tear down a healthy stream or interrupt a
    // baseline, reset, or reconnect already in progress.
    func retryNow() {
        guard let retry, throttle.allow() else { return }
        retry.cancel()
    }

    func sleep() { trace.close(.sleep) }

    func refreshViews() {
        let names = checkpoint.list.names
        updated(.init(names: names, changed: Set(names), resets: [], baseline: true))
    }

    func follow() async {
        defer { trace.close(.cancelled) }
        var reload = checkpoint.list.cursor.isEmpty
        while !Task.isCancelled, transport.active {
            connecting()
            do {
                guard let service = try await transport.service(on: root.host) else { return }
                do {
                    try await connect(service, reload: reload)
                } catch is Reload {
                    trace.failed(.reload)
                    reload = true
                    continue
                } catch let reason as ClientError where reason.stopsService {
                    guard !Task.isCancelled else { return }
                    transport.stop(reason, for: service)
                    throw reason
                }
            } catch {
                guard !Task.isCancelled else { return }
                reload = checkpoint.list.cursor.isEmpty
                inbox.stop()
                contact(false)
                let reason = ConnectionReason(transport.problem ?? error)
                trace.failed(reason)
                if let problem = transport.problem {
                    disconnected(ReadFailure(problem))
                } else {
                    // Opening and iterating URLSession.AsyncBytes can both fail.
                    let failure = error as? TransportFailure ?? ServiceFailure(error).transport
                    disconnected(ReadFailure(failure))
                }
                guard transport.active else { return }
                if reason == .silent {
                    // Already waited for three missed pings.
                    backoff = 1
                    continue
                }
                let wait = Task { [backoff] in
                    do { try await Task.sleep(for: .seconds(backoff)) } catch {}
                }
                retry = wait
                await withTaskCancellationHandler { await wait.value } onCancel: { wait.cancel() }
                retry = nil
                backoff = wait.isCancelled ? 1 : min(backoff * 2, 15)
            }
        }
    }
}
