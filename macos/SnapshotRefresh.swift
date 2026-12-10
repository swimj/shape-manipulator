import Combine
import Foundation

@MainActor
final class SnapshotRefresh: ObservableObject {
    @Published private(set) var idleSince: ContinuousClock.Instant? = .now
    @Published private(set) var snapshotStarted: Date?
    @Published private(set) var heartbeatStarted: Date?
    var loading: Bool { snapshotStarted != nil }
    private var current: Task<Void, Never>?
    private var heartbeat: Task<Void, Never>?

    func pollHeartbeats(_ poll: @escaping @MainActor () async -> Void) async {
        while !Task.isCancelled {
            do { try await Task.sleep(for: .seconds(15)) } catch { return }
            guard !Task.isCancelled else { return }
            guard heartbeat == nil else { continue }
            heartbeatStarted = Date()
            heartbeat = Task {
                guard !Task.isCancelled else { return }
                await poll()
                guard !Task.isCancelled else { return }
                heartbeat = nil
                heartbeatStarted = nil
            }
        }
    }

    func run(_ read: @escaping @MainActor () async -> Void) {
        current?.cancel()
        heartbeat?.cancel()
        heartbeat = nil
        heartbeatStarted = nil
        snapshotStarted = Date()
        idleSince = nil
        current = Task {
            guard !Task.isCancelled else { return }
            await read()
            guard !Task.isCancelled else { return }
            current = nil
            snapshotStarted = nil
            idleSince = .now
        }
    }
}
