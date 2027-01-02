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

// On launch refresh every listed project from its own archive. A stream ID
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

    mutating func reconcile(_ incoming: ProjectList, baseline: Bool, replayed: Set<String>? = nil) throws -> Batch {
        guard incoming.valid else { throw ClientError.incompatible }
        var positions = Dictionary(uniqueKeysWithValues: list.projects.map { ($0.project, $0) })
        var resets = Set<String>()
        var changed = Set<String>()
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
            if replayed?.contains(name) != false || positions[name] != next || resets.contains(name) {
                changed.insert(name)
            }
            positions[name] = next
        }
        let names = baseline ? incoming.names : positions.keys.sorted { $0.utf8.lexicographicallyPrecedes($1.utf8) }
        list = ProjectList(cursor: incoming.cursor, projects: names.compactMap { positions[$0] })
        return Batch(names: names, changed: changed, resets: resets, baseline: baseline)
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
    // A partial replay can resume in this process. On relaunch use the
    // durable checkpoint, which never advances past an unapplied reset.
    private var replayCursor: String?
    private var replayResets = Set<String>()
    // nil requires a full refresh. On warm resumes keep even equal-sequence
    // changes (e.g. settings edits) across interrupted replay attempts.
    private var replayChanges: Set<String>?
    private var inlineBaseline = false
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
        try baseline(try await service.get(["projects"]), from: service)
    }

    private func baseline(_ data: Data, from service: ClientService) throws -> ProjectList {
        guard let list = try? JSONDecoder().decode(ProjectList.self, from: data) else { throw ClientError.incompatible }
        // Validate the list without publishing it or moving the replay cursor.
        var check = checkpoint
        _ = try check.reconcile(list, baseline: true)
        try transport.baseline(data, from: service, list: list)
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
        var batch = try next.reconcile(incoming, baseline: baseline, replayed: baseline ? replayChanges : nil)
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
        transport.observe(next.list.projects)
        store.save(SavedRead(checkpoint), as: .updates, for: root)
        if baseline || changedList { store.save(SavedRead(batch.names), as: .projects, for: root) }
        contact(true)
        inbox.keep(Set(batch.names.map(connection)))
        for name in batch.changed { inbox.changed(connection(name), catchingUp: baseline) }
        updated(batch)
    }

    private func finishReplay(_ target: ProjectList) async throws {
        var list = target
        for i in list.projects.indices where replayResets.contains(list.projects[i].project) {
            list.projects[i].reset = true
        }
        try await apply(list, baseline: true)
        replayCursor = nil
        replayResets.removeAll()
        replayChanges = []
    }

    private func connect(_ service: ClientService, reload: Bool) async throws {
        // Bootstrap independently so Work and Chief can start even if the
        // first stream never delivers. On a warm reconnect the mini can
        // include that same verified list ahead of replay.
        var start = replayCursor ?? checkpoint.list.cursor
        var target: ProjectList?
        if reload || !inlineBaseline {
            let list = try await loadProjects(service)
            inlineBaseline = list.stream_baseline == true
            target = list
            if reload { start = list.cursor }
        }
        var replay = true
        try await service.updates(after: start, baseline: target == nil, trace: trace, opened: {
            try Task.checkCancellation()
            if let target, target.cursor == start {
                try await self.finishReplay(target)
                replay = false
            }
        }) { event in
            if event.name == "reload" { throw Reload() }
            if target == nil {
                // A downgrade or a stripped opt-in header needs a separate
                // list. Never publish a frame before checking the mini.
                self.inlineBaseline = false
                guard event.name == "baseline" else { throw ClientError.incompatible }
                let list = try self.baseline(event.data, from: service)
                self.inlineBaseline = list.stream_baseline == true
                target = list
                if list.cursor == start {
                    try await self.finishReplay(list)
                    replay = false
                    self.delivering()
                }
                return
            }
            if event.name == "access" {
                try self.transport.permissions(event.data, from: service)
                if !replay { self.delivering() }
                return
            }
            guard event.name == "changes",
                  let projects = try? JSONDecoder().decode([ProjectPosition].self, from: event.data)
            else { throw ClientError.incompatible }
            let changes = ProjectList(cursor: event.id, projects: projects)
            if replay, let target {
                guard changes.valid else { throw ClientError.incompatible }
                self.replayChanges?.formUnion(changes.names)
                for position in projects where position.reset == true {
                    self.replayResets.insert(position.project)
                }
                self.replayCursor = event.id
                self.trace.advancedReplay()
                guard event.id == target.cursor else { return }
                try await self.finishReplay(target)
                replay = false
            } else {
                try await self.apply(changes, baseline: false)
            }
            self.delivering()
            self.backoff = 1
        }
    }

    // Cancel only a delay. Never tear down a healthy stream or interrupt a
    // baseline, reset, or reconnect already in progress.
    func retryNow() {
        guard let retry, trace.retryFloor == 0, throttle.allow() else { return }
        retry.cancel()
    }

    func sleep() { trace.close(.sleep) }

    func refreshViews(connected: Bool) {
        guard connected else {
            // The window missed batches while closed. Catch up on the next open.
            replayChanges = nil
            retryNow()
            return
        }
        let names = checkpoint.list.names
        updated(.init(names: names, changed: Set(names), resets: [], baseline: true))
    }

    func follow() async {
        defer { trace.close(.cancelled) }
        inlineBaseline = false
        replayChanges = nil
        var reload = checkpoint.list.cursor.isEmpty
        while !Task.isCancelled, transport.active {
            connecting()
            do {
                guard let service = try await transport.service(on: root.host) else { return }
                do {
                    try await connect(service, reload: reload)
                } catch is Reload {
                    trace.failed(.reload)
                    replayCursor = nil
                    replayChanges = nil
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
                if !transport.active { inbox.stop() }
                contact(false)
                let reason = ConnectionReason(transport.problem ?? error)
                if trace.madeProgress { backoff = 1 }
                trace.failed(reason)
                if let problem = transport.problem {
                    disconnected(ReadFailure(problem))
                } else {
                    // Opening and iterating URLSession.AsyncBytes can both fail.
                    let failure = error as? TransportFailure ?? ServiceFailure(error).transport
                    disconnected(ReadFailure(failure))
                }
                guard transport.active else { return }
                if reason == .silent && trace.retryFloor == 0 { continue }
                let delay = max(backoff, trace.retryFloor)
                let wait = Task {
                    do { try await Task.sleep(for: .seconds(delay)) } catch {}
                }
                retry = wait
                await withTaskCancellationHandler { await wait.value } onCancel: { wait.cancel() }
                retry = nil
                backoff = wait.isCancelled ? 1 : min(backoff * 2, 15)
            }
        }
    }
}
