// No SSH or shared application files. Reopen each cache as a new app would.
let directory = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
let store = ReadStore(directory: directory)
defer { store.flush(); try? FileManager.default.removeItem(at: directory) }
let project = Connection(host: "some-mini", instance: "work")
let second = Connection(host: "some-mini", instance: "other")
let elsewhere = Connection(host: "different-mini", instance: "work")

func snapshot(_ sequence: Int, backlog: Bool = true) throws -> Snapshot {
    let data = #"""
    {"version":1,"project":"work","through_seq":\#(sequence),"wiki_seq":2,
     "packets":[{"id":"p1","title":"Offline","state":"proposed","execution":"handoff",
                 "body_md":"Read me","go_on_clear":0,"app_actions":["go","urgent"]}],
     "backlog":\#(backlog ? #"[{"id":"i1","text":"Details","state":"held","age_hours":2,"tensions":[]}]"# : "null"),
     "runs":[],"events":[],"tensions":[]}
    """#
    return try Snapshot.decode(Data(data.utf8))
}
let initial = try snapshot(42)
let older = try snapshot(41)
let partial = try snapshot(43, backlog: false)
var warm = LiveSnapshotCache(store: store)
warm.record(initial, for: project)
warm.record(older, for: second, background: true)
precondition(warm.isLive(project, through: 42) && !warm.isLive(second, through: 41))
let stamp = warm[project]!.fetchedAt
var launch = LiveSnapshotCache(store: store)
for key in [project, second, elsewhere] { launch.restore(key) }
precondition(launch[project]?.value.workUnits.first?.packets.first?.body_md == "Read me")
let offlinePacket = launch[project]!.value.packets[0]
precondition(offlinePacket.actions == [.go, .runNext])
precondition(PacketAction.runNext.label == "Run next" && PacketAction.runNext.rawValue == "urgent")
precondition(PacketAction.runNext.confirmation(for: offlinePacket).contains("ordinary queue"))
precondition(launch[project]?.value.backlog?.first?.text == "Details")
precondition(launch[second]?.value.through_seq == 41 && launch[elsewhere] == nil)
precondition(!launch.isLive(project, through: 42))
precondition(launch.nextBackground(for: project, projects: ["work", "other"], interval: .seconds(15))?.deadline == nil)
for result in [nil, older, partial] {
    precondition(!launch.record(result, for: project))
    precondition(launch[project]?.fetchedAt == stamp && !launch.isLive(project, through: 42))
}
let retained: SavedRead<Snapshot>? = store.load(.snapshot, for: project)
precondition(retained?.value.through_seq == 42 && retained?.fetchedAt == stamp)
let refreshed = try snapshot(43)
launch.record(refreshed, for: project)
precondition(launch.isLive(project, through: 43) && !launch.isLive(project, through: 42))
launch.record(nil, for: project)
precondition(!launch.isLive(project, through: 43) && launch[project]?.value.through_seq == 43)

let wiki = WikiCache(store: store)
try await wiki.load(for: project, at: 2) {
    WikiSnapshot(wiki_seq: 3, wiki: [Page(path: "index.md", content: "Keep me")], diffs: [], rebuild: nil)
}
let restoredWiki = WikiCache(store: store)
restoredWiki.restore(project)
precondition(restoredWiki.snapshot(for: project, at: 3)?.wiki.first?.content == "Keep me")
do {
    try await restoredWiki.load(for: project, at: 4) { throw ConnectionError.message("Timeout") }
    fatalError("A stale copy blocked the update")
} catch is ConnectionError {}
precondition(restoredWiki.snapshot(for: project, at: 4) == nil)
precondition(restoredWiki.latest(project)?.value.wiki.first?.content == "Keep me")

let json = #"{"revision":"a","groups":[{"title":"Chief","rows":[{"key":"shell","title":"Shell","note":"Idle","value":"on"}]}]}"#
let settings = try JSONDecoder().decode(InstanceSettings.self, from: Data(json.utf8))
let draft = SettingsDraft(settings)
var first = SettingsRead(project, store: store)
try first.record(settings)
precondition(first.canSave(draft))
var cold = SettingsRead(project, store: store)
precondition(!cold.canSave(draft) && cold.latest?.value.groups[0].rows.first?.value == "on")
try cold.record(settings)
precondition(cold.canSave(draft))
cold.invalidate()
precondition(!cold.canSave(draft) && cold.latest?.value.revision == "a")
do {
    try cold.record(InstanceSettings(revision: "b", groups: []))
    fatalError("Empty response replaced settings")
} catch is ConnectionError {}
precondition(SettingsRead(project, store: store).latest?.value.revision == "a")
try cold.record(InstanceSettings(revision: "c", groups: settings.groups))
precondition(!cold.canSave(draft))

store.flush()
let files = FileManager.default
func mode(_ url: URL) throws -> Int {
    try files.attributesOfItem(atPath: url.path)[.posixPermissions] as! Int
}
let permissions = try mode(directory)
precondition(permissions == 0o700)
for file in try files.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil) {
    let bits = try mode(file)
    precondition(bits == 0o600 && file.pathExtension == "json" && !file.lastPathComponent.contains("some-mini"))
}
let broken = store.path(.snapshot, for: project)
try Data("bad JSON".utf8).write(to: broken)
var rebuilt = LiveSnapshotCache(store: store)
rebuilt.restore(project)
precondition(rebuilt[project] == nil && !files.fileExists(atPath: broken.path))
rebuilt.record(initial, for: project)
let reread: SavedRead<Snapshot>? = store.load(.snapshot, for: project)
precondition(reread?.value.through_seq == 42)

// A new heartbeat schedules a read while the displayed copy stays usable.
// Use a disposable command instead of contacting a mini.
func command(_ script: String) -> Process {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/bin/sh")
    process.arguments = ["-c", script]
    return process
}
let contact = MiniContact.shared
let awake = SuspendingClock.now
contact.record(project, reached: false, at: awake - .seconds(180))
precondition(contact.unreachable.isEmpty)
let heartbeat = SSHRead(kind: "heartbeat", connection: project)
do {
    _ = try await heartbeat.run(command("echo 'no route' >&2; exit 255"), timeout: 5) { _ in 0 }
    fatalError("Expected a failed heartbeat")
} catch {
    let failure = ReadFailure(error)
    precondition(failure.detail.contains("no route") && failure.message == nil)
    precondition(failure.help == nil)
}
precondition(contact.unreachable == [project])
contact.record(second, reached: true)
contact.record(elsewhere, reached: true)
precondition(contact.unreachable == [project])
let seq = try await SSHRead(kind: "heartbeat", connection: project).run(command("printf 43"), timeout: 5) {
    Int(String(decoding: $0, as: UTF8.self))!
}
rebuilt.heartbeat(seq, for: project)
precondition(!rebuilt.isLive(project, through: 42) && contact.unreachable.isEmpty)
precondition(rebuilt[project]?.value.through_seq == 42)
rebuilt.record(refreshed, for: project)
rebuilt.heartbeat(seq, for: project)
precondition(rebuilt.isLive(project, through: seq))

// Simulate a night asleep. SuspendingClock has the same instant on wake.
// Invalidation for sleep and path changes must neither start nor reset a failure.
contact.record(project, reached: false, at: awake)
let bedtime = awake + .seconds(90)
contact.record(project, reached: false, at: bedtime)
rebuilt.invalidate()
let wake = bedtime
contact.record(project, reached: false, at: wake + .seconds(89))
precondition(contact.unreachable.isEmpty && !rebuilt.isLive(project, through: seq))
contact.record(project, reached: false, at: wake + .seconds(90))
precondition(contact.unreachable == [project])

// A rejected save proves contact and leaves the rejection visible.
do {
    let rejected = command("echo \(SSHRead.remoteMarker) >&2; echo 'Revision changed' >&2; exit 1")
    try await SSHRead(kind: "config", connection: project).run(rejected, timeout: 5) { _ in () }
    fatalError("Expected a rejected save")
} catch {
    precondition(ReadFailure(error).message == "Revision changed")
}
precondition(contact.unreachable.isEmpty && !rebuilt.isLive(project, through: seq))
let today = Date()
let yesterday = Calendar.current.date(byAdding: .day, value: -1, to: today)!
precondition(ReadStatus.label(today) == "Updated " + today.formatted(date: .omitted, time: .shortened))
precondition(ReadStatus.label(yesterday) ==
             "Updated " + yesterday.formatted(date: .abbreviated, time: .shortened))

// Cross every service stop with independent verification, version, contact,
// both grants and the current interaction. Even a cached denial stays quiet
// when browsing. Every outcome has exactly one action.
func checkConnectionStatus() {
    let device = "1234567890abcdef12345678"
    let stops: [(ClientError?, ConnectionStatus?, ConnectionStatus.Action?)] = [
        (nil, nil, nil), (.revoked, .signIn, .preferences), (.differentMini, .differentMini, .preferences),
        (.redirect, .address, .preferences), (.address, .address, .preferences), (.keychain, .keychain, .keychain),
        (.update, .update, .copy("sm upgrade"))
    ]
    let grants: [Bool?] = [nil, false, true]
    for (problem, stopped, action) in stops {
        precondition(stopped?.action == action)
        for verification: ClientError? in [nil, .unchecked, .update, .redirect, .address] {
            for mask in 0..<4 {
                let offline = mask & 1 != 0, old = mask & 2 != 0
                let global: ConnectionStatus? = stopped ?? (verification == .redirect || verification == .address ? .address :
                    old || verification == .update ? .update :
                    offline ? .unreachable : verification != nil ? .verify : nil)
                for write in grants {
                    for chat in grants {
                        for need: ConnectionStatus.Need? in [nil, .write, .chat] {
                            let status = ConnectionStatus.choose(problem: problem, verification: verification,
                                unreachable: offline, needsUpdate: old, need: need, device: device, write: write, chat: chat)
                            let local: ConnectionStatus? = need == .write && write == false ? .write(device) :
                                need == .chat && chat == false ? .chat(device) : nil
                            precondition(status == (global ?? local))
                            let queued = ConnectionStatus.choose(problem: problem, verification: verification,
                                unreachable: offline, needsUpdate: old, need: need, device: device, write: write,
                                chat: chat, pendingWrite: true)
                            precondition(queued == (global ?? (write == false ? .write(device) : local)))
                        }
                    }
                }
            }
        }
    }
    precondition(ConnectionStatus.write(device).action == .copy("sm client grant-write " + device))
    precondition(ConnectionStatus.chat(device).action == .copy("sm client grant-chat " + device))
    precondition(ConnectionStatus.unreachable.action == .retry && ConnectionStatus.verify.action == .check)
    precondition(ConnectionStatus.choose(problem: nil, verification: nil, unreachable: false, needsUpdate: false,
                 need: .write, device: "sm-device.secret", write: false, chat: false) == nil)
}
checkConnectionStatus()
