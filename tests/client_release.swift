// Run once with the released app sources and again with the candidate.
// Keep the defaults domain and fake Keychain inside the fixture directory.
let seed = readLine()! == "release"
let address = readLine()!
let miniID = readLine()!
let project = Connection(host: "fixture", instance: "demo")
let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
let cache = ReadStore(directory: root.appending(path: "cache"))
let suite = "sm-release.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer { defaults.removePersistentDomain(forName: suite) }
let preferences = root.appending(path: "preferences.plist")
let secret = root.appending(path: "credential")
let vault = TestCredentials()
let route = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: root.appending(path: "journal")) { _ in
    precondition(seed, "Lost verification across upgrade")
    return miniID
}
ReadTransport.shared = route
if seed {
    let account = try await route.signIn(host: project.host, address: address, code: readLine()!)
    account.save(project.host, defaults: defaults)
    let token = try await vault.read(project.host, ServiceEndpoint(address))
    try writePrivate(Data(token.utf8), to: secret)
    let domain = defaults.persistentDomain(forName: suite)!
    try PropertyListSerialization.data(fromPropertyList: domain, format: .binary, options: 0).write(to: preferences)
    signal("paired")
    _ = readLine()
} else {
    let domain = try PropertyListSerialization.propertyList(from: Data(contentsOf: preferences), format: nil)
    defaults.setPersistentDomain(domain as! [String: Any], forName: suite)
    let token = try String(contentsOf: secret, encoding: .utf8)
    await vault.save(token, host: project.host, endpoint: try ServiceEndpoint(address))
}
let account = ServiceAccount.load(project.host, defaults: defaults)
precondition(account.enabled && account.verified(project.host) && account.miniID == miniID && account.address == address)
route.select(project.host, account: account)
let inbox = InboxModel(store: NoticeStore(directory: root.appending(path: "inbox")), defaults: defaults)
let updates = ClientUpdates(host: project.host, inbox: inbox, store: cache, transport: route)
var baseline = false
var changed = false
updates.updated = { batch in
    precondition(batch.names == [project.instance] && batch.resets.isEmpty)
    if batch.baseline { baseline = true }
    else if batch.changed.contains(project.instance) { changed = true }
}
let live = Task { await updates.follow() }
try await until { baseline && inbox.verified([project]) }
precondition(route.active && route.access?.device_id == account.deviceID)
precondition(route.access?.can_write == true && route.access?.can_chat == true)
precondition(route.writeProblem == nil && route.chatProblem == nil)
let snapshot = try await project.read()
precondition(snapshot.project == project.instance && snapshot.through_seq > 0)
if !seed {
    // The first notice arrived while both processes were down.
    precondition(inbox.items(for: [project]).contains { $0.notice.seq == snapshot.through_seq })
    signal("restored")
    try await until {
        changed && inbox.items(for: [project]).contains {
            $0.notice.kind == "research_finished" && $0.notice.seq > snapshot.through_seq
        }
    }
}
live.cancel()
await live.value
cache.flush()
signal("done")
