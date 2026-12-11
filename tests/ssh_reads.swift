// From the repo root: cat macos/Snapshot.swift macos/SnapshotRefresh.swift tests/ssh_reads.swift | xcrun swift -
func shell(_ script: String) -> Process {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/bin/sh")
    process.arguments = ["-c", script]
    return process
}

@MainActor
func waitFor(_ description: String, seconds: Int = 3, _ condition: () -> Bool) async throws {
    let deadline = ContinuousClock.now + .seconds(seconds)
    while !condition() {
        precondition(ContinuousClock.now < deadline, description)
        try await Task.sleep(for: .milliseconds(10))
    }
}

func asText(_ data: Data) -> String { String(decoding: data, as: UTF8.self) }

// A helper retains the output descriptors even after the direct child exits.
let inherited = shell("sleep 5 & printf done")
let reply = try await SSHRead(kind: "instances").run(inherited, timeout: 2, decode: asText)
precondition(reply == "done")

let failure = shell("echo \(SSHRead.remoteMarker) >&2; echo 'mini unavailable' >&2; exit 17")
do {
    _ = try await SSHRead(kind: "decide").run(failure, timeout: nil, decode: asText)
    fatalError("expected exit status 17")
} catch {
    precondition(error.localizedDescription.contains("17") && error.localizedDescription.contains("mini unavailable"))
    precondition(!error.localizedDescription.contains(SSHRead.remoteMarker))
}

let stuck = shell("trap '' TERM; echo \(SSHRead.remoteMarker) >&2; sleep 8 & exec sleep 8")
let start = ContinuousClock.now
do {
    _ = try await SSHRead(kind: "snapshot").run(stuck, timeout: 0.5, decode: asText)
    fatalError("expected a timeout")
} catch {
    precondition(error.localizedDescription.contains("timed out (remote shell reached)"), error.localizedDescription)
}
precondition(ContinuousClock.now - start < .seconds(2))
precondition(!stuck.isRunning, "read returned while its SSH process was still running")
precondition(stuck.terminationReason == .uncaughtSignal && stuck.terminationStatus == SIGKILL)

// Resume setup with an already elapsed wall deadline, as can happen across sleep.
let overdue = SSHRead(kind: "heartbeat")
try await Task.sleep(for: .seconds(2))
let resumed = ContinuousClock.now
do {
    _ = try await overdue.run(shell("exec sleep 8"), timeout: 2, decode: asText)
    fatalError("overdue read returned data")
} catch {
    precondition(error.localizedDescription.contains("timed out"))
}
precondition(ContinuousClock.now - resumed < .seconds(1))

let refreshes = SnapshotRefresh()
let old = shell("trap '' TERM; exec sleep 30")
var cleanup: CheckedContinuation<Void, Never>?
refreshes.run {
    do {
        _ = try await SSHRead(kind: "snapshot").run(old, timeout: 20, decode: asText)
        fatalError("superseded SSH read returned data")
    } catch is CancellationError {
        // Model delayed cleanup even after the transport acknowledged cancellation.
        await withCheckedContinuation { cleanup = $0 }
    } catch { fatalError(error.localizedDescription) }
}
try await waitFor("first read never started") { old.isRunning }

var finishRefresh: CheckedContinuation<Void, Never>?
refreshes.run {
    let text = try! await SSHRead(kind: "snapshot").run(shell("printf fresh"), timeout: 2, decode: asText)
    precondition(text == "fresh")
    await withCheckedContinuation { finishRefresh = $0 }
}
try await waitFor("replacement waited for the abandoned read") { cleanup != nil && finishRefresh != nil }
cleanup!.resume()
try await Task.sleep(for: .milliseconds(50))
precondition(refreshes.loading && refreshes.idleSince == nil)
try await waitFor("abandoned ssh still running") { !old.isRunning }

var heartbeatReply = ""
let polls = Task {
    await refreshes.pollHeartbeats {
        heartbeatReply = try! await SSHRead(kind: "heartbeat").run(shell("printf alive"), timeout: 2, decode: asText)
    }
}
try await waitFor("heartbeat stopped during the replacement read", seconds: 20) { heartbeatReply == "alive" }
polls.cancel()
finishRefresh!.resume()
try await waitFor("replacement did not release the refresh slot") { !refreshes.loading && refreshes.idleSince != nil }
print("SSH read and refresh recovery checks passed")
