let address = readLine()!
let miniID = readLine()!
let suite = "sm-read-test.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer { defaults.removePersistentDomain(forName: suite) }
let vault = TestCredentials()
let directory = URL(fileURLWithPath: FileManager.default.currentDirectoryPath).appending(path: "mac")
let route = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: directory.appending(path: "journal"),
                          sshIdentity: { _ in miniID })
ReadTransport.shared = route
let a = Connection(host: "fixture", instance: "alpha")
let b = Connection(host: "fixture", instance: "beta")
SharedSSH.app.select("forbidden") // Any attempted SSH read fails before launching ssh.
let store = ReadStore(directory: directory.appending(path: "views"))
let archive = NoticeStore(directory: directory.appending(path: "inbox"))
let inbox = InboxModel(store: archive, defaults: defaults)
let merges = MergesModel(store: store)
var banners: [Banner] = []
inbox.deliver = { banners += $0 }

for scheme in ["", "https://"] {
    for suffix in ["", "/", ":443", ":443/"] {
        let parsed = try ServiceEndpoint("  \(scheme)SM.Example.TS.NET\(suffix) \n")
        precondition(parsed.address == "https://sm.example.ts.net")
    }
    for invalid in ["joe@mini.ts.net", "joe:pass@mini.ts.net", "mini.ts.net/another", "mini.ts.net//",
                    "mini.ts.net.evil", "mini.ts.net:8443", "mini.ts.net?code=secret", "mini.ts.net#fragment",
                    "ts.net", "example.com", "-mini.ts.net", "mini..ts.net", "mini.ts.net:", "//mini.ts.net"] {
        precondition((try? ServiceEndpoint(scheme + invalid)) == nil)
    }
}
for invalid in ["http://mini.example.ts.net", "ftp://mini.ts.net", "ssh:mini.ts.net", "https:/mini.ts.net"] {
    precondition((try? ServiceEndpoint(invalid)) == nil)
}

func testFailures() {
    let secret = "one-use-secret sm-device.secret proxy-user:proxy-password"
    let cases: [(URLError.Code, String)] = [
        (.cannotFindHost, "DNS"), (.dnsLookupFailed, "DNS"), (.timedOut, "timed out"),
        (.cannotConnectToHost, "open a connection"), (.networkConnectionLost, "dropped"),
        (.notConnectedToInternet, "offline"), (.serverCertificateHasBadDate, "certificate"),
        (.serverCertificateUntrusted, "certificate"), (.serverCertificateHasUnknownRoot, "certificate"),
        (.serverCertificateNotYetValid, "certificate"), (.clientCertificateRequired, "certificate"),
        (.clientCertificateRejected, "certificate"), (.secureConnectionFailed, "secure HTTPS"),
        (.appTransportSecurityRequiresSecureConnection, "secure HTTPS"), (.unknown, "Can’t reach")
    ]
    for (code, reason) in cases {
        let error = NSError(domain: NSURLErrorDomain, code: code.rawValue, userInfo: [NSLocalizedDescriptionKey: secret])
        let failure = ServiceFailure(error).transport
        let read = ReadFailure(failure)
        precondition(read.transport && read.message == nil && read.help == read.detail)
        precondition(read.detail.contains(reason) && !read.detail.contains("secret") && !read.detail.contains("proxy"), "Expected \(reason) for \(code.rawValue)")
    }

    for status in 502...504 {
        let message = ServiceFailure.gateway(status).transport.detail
        precondition(message.contains("HTTP \(status)") && message.contains("sm client status"))
        precondition(!message.contains("proxy") && !message.contains("*.ts.net"))
    }
    let other = NSError(domain: "fixture", code: URLError.timedOut.rawValue, userInfo: [NSLocalizedDescriptionKey: secret])
    let fallback = ServiceFailure(other).transport
    precondition(fallback.detail.contains("Can’t reach") && !fallback.detail.contains("secret"))
}
testFailures()

// A first-byte wait includes server time. Don't count it twice or blame
// the network for an unobserved gap, a missing header or an old change.
let fast = MiniTiming("mini;dur=100, sm;dur=0, git;dur=0, processing;dur=100")!
let busy = MiniTiming("mini;dur=2700, sm;dur=2400, git;dur=220, processing;dur=80")!
let reused = LinkTiming(reused: true, proxy: true, connect: nil, firstByte: 2900, transfer: 50)
let fresh = LinkTiming(reused: false, proxy: false, connect: 2600, firstByte: 220, transfer: 40)
precondition(RequestTiming(link: reused, mini: busy).hint(total: 3000) == "Slow on the mini")
precondition(RequestTiming(link: fresh, mini: fast).hint(total: 3000) == "Slow connection")
precondition(RequestTiming(link: reused, mini: fast).hint(total: 3000) == "Slow connection")
precondition(RequestTiming(link: reused, mini: nil).hint(total: 3000) == nil)
precondition(RequestTiming(link: nil, mini: fast).hint(total: 3000) == nil)
precondition(RequestTiming(link: reused, mini: busy).hint(total: 5000) == nil)
precondition(RequestTiming(link: reused, mini: busy).hint(total: 2500) == nil)
precondition(MiniTiming("mini;dur=0, sm;dur=1, git;dur=0, processing;dur=0") == nil)
precondition(MiniTiming("mini;dur=0, sm;dur=0, git;dur=0, processing;dur=0, private-name;dur=0") == nil)
let old = directory.appending(path: "legacy")
try writePrivate(Data(#"[{"time":1,"stream":"read","event":"other","reason":"ok","milliseconds":3}]"#.utf8),
                 to: old.appending(path: "history.json"))
let history = ConnectionLog(directory: old)
precondition(history.text.contains("read other ok in 3 ms"))
let ticket = RequestTicket()
ticket.collect(reused)
let began = ContinuousClock.now
history.request(.read, .snapshot, .ok, start: began, end: began + .seconds(3), ticket: ticket,
                mini: busy, waiting: false)
precondition(history.slowHint == nil)
history.request(.action, .go, .ok, start: began, end: began + .seconds(3), ticket: ticket,
                mini: busy, waiting: true)
precondition(history.slowHint == "Slow on the mini")
precondition(history.text.contains("reused, proxy yes") && history.text.contains("network ~300 ms"))
history.clearHint()
history.request(.action, .go, .ok, start: began, end: began + .seconds(3), ticket: ticket,
                mini: busy, waiting: true)
precondition(history.slowHint == nil)
let endpoint = try ServiceEndpoint("HTTPS://MINI.EXAMPLE.TS.NET:443/")
let url = try endpoint.request(["projects", "a% ?#b", "wiki"]).url!
precondition(url.absoluteString == "https://mini.example.ts.net/v1/projects/a%25%20%3F%23b/wiki")
do {
    _ = try await route.signIn(host: a.host, address: address, code: "unused")
    fatalError("accepted unreachable address")
} catch let failure as TransportFailure {
    precondition(failure.serviceRead && failure.localizedDescription.contains("open a connection"))
}
signal("unreachable")
_ = readLine()
do {
    _ = try await route.signIn(host: a.host, address: address, code: "unused")
    fatalError("accepted wrong protocol")
} catch ClientError.incompatible {}
signal("incompatible")
let code = readLine()!
do {
    _ = try await route.signIn(host: a.host, address: address, code: "gateway-test")
    fatalError("accepted gateway response")
} catch let failure as TransportFailure {
    precondition(failure.localizedDescription.contains("HTTP 502") && !failure.detail.contains("gateway-test"))
}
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
// An updated build opens the same defaults and Keychain item.
route.select(a.host, account: ServiceAccount.load(a.host, defaults: defaults))
do { _ = try await a.read(); fatalError("read while locked") } catch ClientError.keychain {}
precondition(route.enabled && !route.active)
precondition(route.status(unreachable: true) == .keychain)
precondition(ServiceAccount.load(a.host, defaults: defaults) == account)
await vault.deny(false)
route.select(a.host, account: route.account)
precondition(route.status(unreachable: false) == nil)
let client = try await route.service(on: a.host)!
precondition(route.awaitingAccess && route.writeProblem != nil)
do { _ = try await client.get(["redirect"]); fatalError("followed a redirect") } catch ClientError.redirect {}
do {
    _ = try await client.get(["unavailable"])
    fatalError("accepted unavailable project")
} catch ClientError.unavailable {}
do {
    _ = try await client.get(["gateway"])
    fatalError("accepted JSON gateway response")
} catch let failure as TransportFailure {
    precondition(failure.serviceRead && failure.detail.contains("HTTP 503") && failure.detail.contains("sm client status"))
}
let names = try await a.instances()
precondition(names == ["alpha", "beta", "odd %?#"])
let odd = try await Connection(host: a.host, instance: names.last!).read()
precondition(odd.project == names.last)
precondition(odd.backlog?.isEmpty == true)
let snapshot = try await a.read(selectedPacket: "pkt_closed")
precondition(snapshot.selected_rejection?.id == "pkt_closed")
precondition(snapshot.override_expires_at.flatMap(snapshotDate) != nil)
let refreshed = try await a.read()
precondition(refreshed.selected_rejection == nil && refreshed.packets.map(\.id) == snapshot.packets.map(\.id))
let unchanged = try await a.read()
let canonical = JSONEncoder()
canonical.outputFormatting = [.sortedKeys]
let refreshedData = try canonical.encode(refreshed)
let unchangedData = try canonical.encode(unchanged)
precondition(refreshedData == unchangedData)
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

var cache = LiveSnapshotCache(store: store)
cache.record(snapshot, for: a)
cache.record(try await b.read(), for: b, background: true)
// Relaunch with a saved snapshot and a denied request from an ad-hoc build.
// The existing sign-in must work after approval without pairing or SSH.
do {
    let updated = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: directory.appending(path: "journal")) { _ in
        fatalError("Unexpected SSH verification on update")
    }
    await vault.deny(true)
    updated.select(a.host, account: ServiceAccount.load(a.host, defaults: defaults))
    do { _ = try await updated.service(on: a.host); fatalError("Opened without approval") }
    catch ClientError.keychain {}
    var restored = LiveSnapshotCache(store: store)
    restored.restore(a)
    precondition(restored[a]?.value.project == snapshot.project && updated.status(unreachable: false) == .keychain)
    await vault.deny(false)
    updated.select(a.host, account: updated.account)
    let resumed = try await updated.service(on: a.host)!
    try updated.baseline(try await resumed.get(["projects"]), from: resumed)
    precondition(updated.access?.device_id == account.deviceID && updated.status(unreachable: false) == nil)
    resumed.stop()
}
// Discussing a hand-in can switch to a saved project without another
// event. Schedule its selected read even when there are no active runs.
precondition(!cache.needsSelectedRead(a, discovered: names))
cache.invalidate()
precondition(!cache.needsSelectedRead(b, discovered: nil))
precondition(!cache.needsSelectedRead(b, discovered: ["alpha"]))
precondition(cache.needsSelectedRead(b, discovered: names))
precondition(!cache.isLive(b, through: cache[b]!.value.through_seq))
precondition(route.status(unreachable: false) == nil)
cache.record(try await b.read(), for: b)
precondition(!cache.needsSelectedRead(b, discovered: names))
precondition(cache.isLive(b, through: cache[b]!.value.through_seq))
precondition(route.status(unreachable: false) == nil)

var changes: [UpdateCheckpoint.Batch] = []
var disconnected: [ReadFailure] = []
var connecting = false
@MainActor
func stream() -> Task<Void, Never> {
    let updates = ClientUpdates(host: a.host, inbox: inbox, store: store, transport: route)
    updates.connecting = { connecting = true }
    updates.updated = { batch in
        if batch.baseline { precondition(connecting) }
        connecting = false
        changes.append(batch)
    }
    updates.disconnected = { connecting = false; disconnected.append($0) }
    return Task { await updates.follow() }
}
// The fixture first returns a gateway reply, then ends a valid stream cleanly.
let discovery = Connection(host: a.host, instance: "")
MiniContact.shared.record(discovery, reached: false, at: .now - .seconds(180))
for expected in ["HTTP 504", "dropped"] {
    let attempt = stream()
    try await until { !disconnected.isEmpty }
    attempt.cancel()
    await attempt.value
    let failure = disconnected.removeFirst()
    let status = route.status(unreachable: MiniContact.shared.unreachable.contains(discovery), need: .chat)
    if expected == "HTTP 504" {
        precondition(changes.isEmpty && status == .unreachable)
    } else {
        // Opening the stream cleared the outage. A fresh short drop stays quiet.
        precondition(!MiniContact.shared.unreachable.contains(discovery))
        precondition(status == .chat(account.deviceID!))
        precondition(route.status(unreachable: false) == nil)
    }
    precondition(route.active && failure.transport && failure.detail.contains(expected))
    precondition(failure.message == nil && failure.help == failure.detail)
    changes.removeAll()
}
let live = stream()
try await until { inbox.verified([a, b]) && changes.count == 1 }
// Only the valid stream saved this cursor before disconnecting.
precondition(changes[0].baseline && changes[0].changed == Set(names))
precondition(!route.awaitingAccess)
precondition(route.status(unreachable: false) == nil)
precondition(route.status(unreachable: false, need: .write) == .write(account.deviceID!))
precondition(route.status(unreachable: false, need: .chat) == .chat(account.deviceID!))
precondition(route.writeProblem?.contains("sm client grant-write " + account.deviceID!) == true)
precondition(route.writeProblem?.contains("Go can start agents") == true)
do {
    try await a.decide(.go, packetID: "pkt_open", note: "", through: snapshot.through_seq)
    fatalError("A read-only device submitted a decision")
} catch let error as ConnectionError {
    precondition(error.localizedDescription == route.writeProblem)
}
precondition(banners.isEmpty)
signal("seeded")
try await until { changes.last?.changed == ["beta"] && banners.count == 1 }
let arrival = inbox.items(for: [b]).first { $0.notice.reference == nil && $0.notice.kind == "research_finished" }!
precondition(banners.first?.target.item == arrival.id)
try await inbox.posted(banners[0])
await inbox.mark([arrival.id], dismiss: true)
let observation = WorkObservation(manual: false)
let next = try await WorkObservation.$current.withValue(observation) { try await b.read() }
precondition(next.through_seq > snapshot.through_seq && observation.age() != nil)
let log = route.connectionLog
log.displayed(observation, previous: cache[b]?.value, next: next)
log.displayed(observation, previous: next, next: next)
log.displayed(observation, previous: nil, next: next)
precondition(log.text.components(separatedBy: "work change ok age ~").count == 2)
let simulated = WorkObservation(manual: false)
simulated.received(age: 420_000, transfer: 170, at: began)
precondition(simulated.age(at: began + .milliseconds(30)) == 420_200)
precondition(log.slowHint == nil)
try await until { log.text.contains("read snapshot ok") }
precondition(log.text.contains("reused, proxy") && log.text.contains("first byte") && log.text.contains("transfer"))
precondition(log.text.contains("sm wait") && log.text.contains("GitHub/Git") && log.text.contains("mini unknown"))
signal("seen")
try await until { changes.last?.changed == ["alpha"] }
signal("config")
try await until { !disconnected.isEmpty && inbox.verified([a, b]) &&
    inbox.items(for: [b]).contains { $0.notice.line.contains("q-2") } }
precondition(changes.last?.baseline == true && changes.last?.changed == ["alpha", "beta"])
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
precondition(route.blocked(a.instance, .packet("pkt_open"))?.contains("Sign in again") == true)
precondition(route.blocked(b.instance, .handin(id))?.contains("Sign in again") == true)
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
precondition(delayed.refreshing(a) && !delayed.refreshing(b))
delayed.changed(a)
delayed.changed(a)
release?.resume()
await first.value
try await until { requests.count >= 2 && !delayed.refreshing(a) }
precondition(requests == [0, 1])
signal("revoked")
