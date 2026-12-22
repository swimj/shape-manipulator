// test_mac_client.py supplies a private loopback server and the one-use code on stdin.
actor TestCredentials: DeviceCredentials {
    var token: String?
    var denied = false
    func deny(_ value: Bool) { denied = value }
    func read(_ host: String, _ endpoint: ServiceEndpoint) throws -> String {
        guard let token, !denied else { throw ClientError.keychain }
        return token
    }
    func save(_ token: String, host: String, endpoint: ServiceEndpoint) { self.token = token }
    func remove(_ host: String, _ endpoint: ServiceEndpoint) { token = nil }
}

func signal(_ phase: String) {
    print(phase)
    fflush(stdout)
}

@MainActor
func until(_ condition: () -> Bool, line: Int = #line) async throws {
    let end = ContinuousClock.now + .seconds(15)
    while !condition() {
        precondition(ContinuousClock.now < end, "Timeout waiting at \(line)")
        try await Task.sleep(for: .milliseconds(20))
    }
}

let address = readLine()!
let suite = "sm-read-test.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer { defaults.removePersistentDomain(forName: suite) }
let vault = TestCredentials()
let route = ReadTransport(defaults: defaults, credentials: vault)
ReadTransport.shared = route
let a = Connection(host: "fixture", instance: "alpha")
let b = Connection(host: "fixture", instance: "beta")
SharedSSH.app.select("forbidden") // Any attempted SSH read fails before launching ssh.
let directory = URL(fileURLWithPath: FileManager.default.currentDirectoryPath).appending(path: "mac")
let store = ReadStore(directory: directory.appending(path: "views"))
let archive = NoticeStore(directory: directory.appending(path: "inbox"))
let inbox = InboxModel(store: archive, defaults: defaults)
let merges = MergesModel(store: store)
var banners: [Banner] = []
inbox.deliver = { banners += $0 }

for invalid in ["http://mini.example.ts.net", "https://joe@mini.ts.net", "https://mini.ts.net/another",
                "https://mini.ts.net.evil", "https://mini.ts.net:8443", "https://mini.ts.net?code=secret"] {
    precondition((try? ServiceEndpoint(invalid)) == nil)
}
let endpoint = try ServiceEndpoint("HTTPS://MINI.EXAMPLE.TS.NET:443/")
let url = try endpoint.request(["projects", "a% ?#b", "wiki"]).url!
precondition(url.absoluteString == "https://mini.example.ts.net/v1/projects/a%25%20%3F%23b/wiki")
do {
    _ = try await route.signIn(host: a.host, address: address, code: "unused")
    fatalError("accepted unreachable address")
} catch is TransportFailure {}
signal("unreachable")
_ = readLine()
do {
    _ = try await route.signIn(host: a.host, address: address, code: "unused")
    fatalError("accepted wrong protocol")
} catch ClientError.incompatible {}
signal("incompatible")
let code = readLine()!
do {
    _ = try await route.signIn(host: a.host, address: address, code: "expired")
    fatalError("accepted invalid code")
} catch ClientError.invalidCode {}
let account = try await route.signIn(host: a.host, address: address, code: code)
account.save(a.host, defaults: defaults)
precondition(ServiceAccount.load("another", defaults: defaults).deviceID == nil)
precondition(!String(decoding: defaults.data(forKey: "clientService/fixture")!, as: UTF8.self).contains("sm-device."))
do {
    _ = try await route.signIn(host: a.host, address: "https://other.tail.ts.net", code: code)
    fatalError("rebound another mini")
} catch ClientError.differentMini {}
await vault.deny(true)
route.select(a.host, account: account)
do { _ = try await a.read(); fatalError("read while locked") } catch ClientError.keychain {}
precondition(route.enabled && !route.active)
await vault.deny(false)
route.select(a.host, account: account)
let client = try await route.service(on: a.host)!
do { _ = try await client.get(["redirect"]); fatalError("followed a redirect") } catch ClientError.redirect {}
let names = try await a.instances()
precondition(names == ["alpha", "beta", "odd %?#"])
let odd = try await Connection(host: a.host, instance: names.last!).read()
precondition(odd.project == names.last)
let snapshot = try await a.read(selectedPacket: "pkt_closed")
precondition(snapshot.selected_rejection?.id == "pkt_closed")
precondition(snapshot.override_expires_at.flatMap(snapshotDate) != nil)
let wiki = try await a.readWiki()
precondition(wiki.wiki.first?.path == "index.md")
let settings = try await a.settings()
var loaded = SettingsRead(a, store: store)
try loaded.record(settings)
precondition(loaded.canSave(SettingsDraft(settings)))
let models = try await a.modelCatalog()
let research = try await a.researchCatalog()
precondition(models.names == ["fixture"] && research["codex"]?.names == ["fixture"])
await merges.refresh(b)
precondition(merges.saved[b]?.value.entries.first?.packet_id == "pkt_done")
let older = try await b.merges(after: 0, before: 1)
precondition(older.entries.isEmpty)
let notices = try await b.notices(after: 0, waitingOnly: true)
let id = notices.needs_you!.first { $0.kind == "handin_received" }!.reference!
let handin = try await b.handin(id)
precondition(handin.body == "longer text" && handin.attachments.first?.name == "note.txt")

// Reads don't depend on SSH. A confirmed decision still uses it, once.
let blocked = directory.appending(path: "offline-ssh")
store.flush()
try Data("Host *\n  ProxyCommand /usr/bin/false\n".utf8).write(to: blocked)
SharedSSH.app.select(a.host)
do {
    try await a.decide(.go, packetID: "pkt_open", note: "", through: snapshot.through_seq, sshConfig: blocked)
    fatalError("A decision bypassed SSH")
} catch is TransportFailure {
    precondition(route.actionWarning.contains("SSH"))
}
SharedSSH.app.select("forbidden")
var cache = LiveSnapshotCache(store: store)
cache.record(snapshot, for: a)
cache.record(try await b.read(), for: b, background: true)
var changes: [UpdateCheckpoint.Batch] = []
var disconnected = 0
@MainActor
func stream() -> Task<Void, Never> {
    let updates = ClientUpdates(host: a.host, inbox: inbox, store: store, transport: route)
    updates.updated = { changes.append($0) }
    updates.disconnected = { _ in disconnected += 1 }
    return Task { await updates.follow() }
}
let live = stream()
try await until { inbox.verified([a, b]) && changes.count == 1 }
precondition(banners.isEmpty)
signal("seeded")
try await until { changes.last?.changed == ["beta"] && banners.count == 1 }
let arrival = inbox.items(for: [b]).first { $0.notice.reference == nil && $0.notice.kind == "research_finished" }!
precondition(banners.first?.target.item == arrival.id)
try await inbox.posted(banners[0])
await inbox.mark([arrival.id], dismiss: true)
let next = try await b.read()
precondition(next.through_seq > snapshot.through_seq)
signal("seen")
try await until { changes.last?.changed == ["alpha"] }
signal("config")
try await until { disconnected > 0 && inbox.verified([a, b]) &&
    inbox.items(for: [b]).contains { $0.notice.line.contains("q-2") } }
precondition(!inbox.items(for: [b]).contains { $0.id == arrival.id } && banners.count == 1)
live.cancel()
await live.value
inbox.stop()
store.flush()
var ssh = account
ssh.enabled = false
route.select(a.host, account: ssh)
let sshRoute = try await route.service(on: a.host)
precondition(sshRoute == nil)
let sshCache = try await archive.load(b)
precondition(sshCache.cleared?.contains(arrival.id.seq) == true)
signal("stopped")
_ = readLine()
route.select(a.host, account: account)
let resumed = stream()
try await until { changes.last?.resets == ["beta"] && inbox.verified([a, b]) }
precondition(store.load(.merges, for: b) as SavedRead<MergeArchive>? == nil)
precondition(store.load(.snapshot, for: a) as SavedRead<Snapshot>? != nil)
precondition(!inbox.items(for: [b]).contains { $0.notice.kind == "research_finished" } && banners.count == 1)
signal("reloaded")
try await until { changes.last?.resets == ["alpha"] && inbox.verified([a, b]) }
let reset = try await archive.load(a)
precondition(reset.through == 0 && reset.notices.isEmpty)
precondition(store.load(.snapshot, for: a) as SavedRead<Snapshot>? == nil)
signal("reset")
try await until { route.problem == .revoked }
await resumed.value
precondition(route.enabled && !route.active)
route.select(a.host, account: ServiceAccount.load(a.host, defaults: defaults))
do { _ = try await a.settings(); fatalError("retried revoked sign-in") } catch ClientError.revoked {}
let signedOut = try await route.signOut(host: a.host)
let secret = await vault.token
precondition(secret == nil && !signedOut.enabled)
store.flush()
let paths = try FileManager.default.subpathsOfDirectory(atPath: directory.path)
for path in paths {
    let file = directory.appending(path: path)
    if let data = try? Data(contentsOf: file) {
        precondition(!String(decoding: data, as: UTF8.self).contains("sm-device."))
    }
}
// Changes arriving during a read require one more page from the committed
// cursor, even when no further service events arrive.
var release: CheckedContinuation<Void, Never>?
var requests: [Int] = []
let delayed = InboxModel(store: NoticeStore(directory: directory.appending(path: "delayed")), defaults: defaults) {
    _, cursor, _ in
    requests.append(cursor)
    if cursor == 0 { await withCheckedContinuation { release = $0 } }
    return NoticePage(through_seq: cursor + 1, has_more: false, notices: [], waiting_seqs: [])
}
let first = delayed.refresh(a)
try await until { release != nil }
delayed.changed(a)
delayed.changed(a)
release?.resume()
await first.value
try await until { requests.count >= 2 }
precondition(requests == [0, 1])
signal("revoked")
