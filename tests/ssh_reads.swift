// From the repo root: cat macos/Snapshot.swift macos/ReadStore.swift macos/Workspace.swift macos/SnapshotRefresh.swift tests/ssh_reads.swift | xcrun swift -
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

// Local fallback warnings must not become part of a settings rejection.
let rejected = shell("echo 'session refused' >&2; echo \(SSHRead.remoteMarker) >&2; echo 'revision changed' >&2; exit 1")
do {
    _ = try await SSHRead(kind: "config").run(rejected, timeout: 5, decode: asText)
    fatalError("expected rejection")
} catch is TransportFailure { fatalError("a rejection proves contact") }
catch { precondition(error.localizedDescription == "revision changed") }

let sharedRead = SSHRead(kind: "snapshot")
do {
    _ = try await sharedRead.run(shell("exit 255"), timeout: 5, canRetry: true, decode: asText)
    fatalError("lost session returned data")
} catch is SSHRead.RetryDirect {}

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

// Path updates during a slow read coalesce with each other and leave that read alone.
var heartbeatReply = ""
refreshes.checkHeartbeat {
    heartbeatReply = try! await SSHRead(kind: "heartbeat").run(shell("printf alive"), timeout: 2, decode: asText)
}
refreshes.checkHeartbeat { fatalError("started a second heartbeat") }
try await waitFor("heartbeat stopped during the replacement read") { heartbeatReply == "alive" }
precondition(refreshes.loading && refreshes.heartbeatStarted == nil)
let polls = Task {
    await refreshes.pollHeartbeats { heartbeatReply = "scheduled" }
}
try await waitFor("timer stopped during the replacement read", seconds: 20) { heartbeatReply == "scheduled" }
polls.cancel()
finishRefresh!.resume()
try await waitFor("replacement did not release the refresh slot") { !refreshes.loading && refreshes.idleSince != nil }

// A stand-in publishes its path after startup and stays alive on the app's pipe.
let one = Connection(host: "mini", instance: "one")
let two = Connection(host: "mini", instance: "two")
var masters: [Process] = []
let sharing = SharedSSH { _, _, path in
    let child = shell("sleep 0.1; : > '\(path)'; exec /bin/cat")
    masters.append(child)
    return child
}
let opening = Task { try await sharing.socket(for: one, config: nil) }
try await waitFor("master never launched") { !masters.isEmpty }
let second = Task { try await sharing.socket(for: two, config: nil) }
opening.cancel()
do { _ = try await opening.value; fatalError("cancelled startup returned a socket") }
catch is CancellationError {}
let path = try await second.value!
let firstPath = try await sharing.socket(for: one, config: nil)
precondition(path == firstPath && masters.count == 1 && path.utf8.count <= 86)
let directory = URL(fileURLWithPath: path).deletingLastPathComponent()
let files = FileManager.default
let mode = try files.attributesOfItem(atPath: directory.path)[.posixPermissions] as? Int
precondition(mode == 0o700)
let unrelated = shell("exec sleep 30")
try sharing.launch(unrelated, on: one.host)
unlink(path)
let missing = try await sharing.socket(for: two, config: nil)
precondition(missing == nil && unrelated.isRunning && masters[0].isRunning)
unrelated.terminate()
try await waitFor("client still alive") { !unrelated.isRunning }
let replacement = try await sharing.socket(for: one, config: nil)!
precondition(replacement != path && !files.fileExists(atPath: directory.path))
masters.last!.terminate()
try await waitFor("simulated death failed") { !masters.last!.isRunning }
let recovered = try await sharing.socket(for: two, config: nil)!
precondition(recovered != replacement && !files.fileExists(atPath: replacement))
let active = shell("exec sleep 30")
try sharing.launch(active, on: one.host)
sharing.select("elsewhere")
precondition(!active.isRunning && !masters.contains(where: \.isRunning) && !files.fileExists(atPath: recovered))
do { _ = try await sharing.socket(for: one, config: nil); fatalError("reopened old host") }
catch is CancellationError {}
let unavailable = SharedSSH { _, _, _ in shell("exit 1") }
let direct = try await unavailable.socket(for: one, config: nil)
precondition(direct == nil)

// Check effective settings against conflicting per-host values without a network call.
let home = files.temporaryDirectory.appending(path: UUID().uuidString)
let bin = home.appending(path: ".local/bin")
try files.createDirectory(at: bin, withIntermediateDirectories: true)
defer { try? files.removeItem(at: home) }
let config = home.appending(path: "config")
try Data("""
Host mini
    ControlMaster auto
    ControlPersist yes
    ControlPath /tmp/another-master
    ForwardAgent yes
    ForwardX11 yes
    StrictHostKeyChecking no
    ForkAfterAuthentication yes
    StdinNull yes

""".utf8).write(to: config)
for ssh in [try one.ssh("cat", config: config, socket: path, master: true),
            try two.sshProcess("heartbeat", sshConfig: config, socket: path),
            try one.sshProcess("chief-host", sshConfig: config),
            try one.sshProcess("config", sshConfig: config)] {
    let args = ssh.arguments!
    ssh.arguments = ["-G"] + args
    let options = try await SSHRead(kind: "options").run(ssh, timeout: 5, decode: asText)
    let lines = Set(options.components(separatedBy: .newlines))
    for flag in ["batchmode", "stricthostkeychecking", "clearallforwardings"] {
        precondition(lines.contains(flag + " yes") || lines.contains(flag + " true"), flag)
    }
    for flag in ["controlpersist", "forwardagent", "forwardx11", "forkafterauthentication", "stdinnull", "updatehostkeys"] {
        precondition(lines.contains(flag + " no") || lines.contains(flag + " false"), flag)
    }
    precondition(!options.contains("another-master") && !options.contains("controlmaster auto"))
    let master = args.contains("ControlMaster=yes")
    precondition((lines.contains("controlmaster true") || lines.contains("controlmaster yes")) == master)
    precondition(lines.contains("serveraliveinterval \(master ? 3 : 15)"))
    precondition(lines.contains("controlpath " + path) == args.contains(path))
}

// Recreate an ambiguous fallback by running the generated remote command twice
// on the same input descriptor. The second shell must fail before invoking sm.
let sm = bin.appending(path: "sm")
try Data("#!/bin/sh\necho \"$3\" >> \"$HOME/writes\"\ncat >> \"$HOME/writes\"\n".utf8).write(to: sm)
try files.setAttributes([.posixPermissions: 0o700], ofItemAtPath: sm.path)
let writes = home.appending(path: "writes")
for verb in ["decide", "handin", "config"] {
    let ssh = try one.sshProcess(verb, arguments: ["test"], socket: path, write: true)
    let remote = ssh.arguments!.last!
    let repeated = shell("(\(remote)) && (\(remote))")
    repeated.environment = ["HOME": home.path, "PATH": "/usr/bin:/bin"]
    let value = verb == "handin" ? try JSONEncoder().encode("two\nlines '\" $") : Data()
    do {
        _ = try await SSHRead(kind: verb).run(repeated, timeout: 5,
            input: Data("\(verb)\n".utf8) + value, decode: asText)
        fatalError("second invocation succeeded")
    } catch is TransportFailure {}
    let sent = try Data(contentsOf: writes)
    precondition(sent == Data("\(verb)\n".utf8) + value)
    try files.removeItem(at: writes)
}
print("SSH sharing and refresh recovery checks passed")
