// Two real processes use the same fake Keychain credential. No credential or
// private input is written into the test logs or passed as a process argument.
let first = readLine()! == "first"
let address = readLine()!
let device = readLine()!
let vault = TestCredentials()
let endpoint = try ServiceEndpoint(address)
let a = Connection(host: "fixture", instance: "alpha")
let b = Connection(host: a.host, instance: "beta")
await vault.save(readLine()!, host: a.host, endpoint: endpoint)
let mini = readLine()!
let files = FileManager.default
let root = URL(fileURLWithPath: files.currentDirectoryPath)
let suite = "sm-write-test.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer { defaults.removePersistentDomain(forName: suite) }
let directory = root.appending(path: "journal")
let store = ReadStore(directory: root.appending(path: "views"))
let route = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: directory, readStore: store)
ReadTransport.shared = route
SharedSSH.app.select(a.host)
var account = ServiceAccount(address: address, deviceID: device, enabled: true)

func mark(_ name: String, _ value: String = "") throws {
    try Data(value.utf8).write(to: root.appending(path: name), options: .atomic)
}

@MainActor
func refused(_ reason: String, line: Int = #line, _ call: () async throws -> Void) async {
    do {
        try await call()
        fatalError("Accepted a refused request at \(line)")
    } catch {
        precondition(error.localizedDescription.contains(reason), "Wrong refusal at \(line)")
    }
}

if first {
    try mark("legacy")
    await refused("Update sm") { _ = try await route.signIn(host: a.host, address: address, code: "unused") }
    try files.removeItem(atPath: "legacy")
    try mark("identity", String(repeating: "0", count: 32))
    await refused("same mini") { _ = try await route.signIn(host: a.host, address: address, code: "unused") }
    precondition(!files.fileExists(atPath: "paired-once") && defaults.data(forKey: "clientService/fixture") == nil)
    route.select(a.host, account: account)
    await refused("same mini") { _ = try await a.instances() }
    precondition(route.problem == .differentMini)
    precondition(route.blocked(a.instance, .packet("pkt_open"))?.contains("Check both addresses") == true)
    try mark("offline")
    route.select(a.host, account: ServiceAccount.load(a.host, defaults: defaults))
    await refused("same mini") { _ = try await a.read() }

    // A previously unverified pairing can read during an outage, including
    // after an upgrade from a pairing that didn't contain a mini ID.
    route.select(a.host, account: account)
    let service = try await route.service(on: a.host)!
    try route.baseline(try await service.get(["projects"]), from: service)
    let read = try await a.read()
    precondition(route.active && read.project == "alpha" && route.verificationIssue == .unchecked)
    await refused("verify") { try await a.decide(.go, packetID: "pkt_open", note: "", through: read.through_seq) }
    try mark("identity", mini)
    try files.removeItem(atPath: "offline")
    route.select(a.host, account: account)
    let checked = try await route.service(on: a.host)!
    account = ServiceAccount.load(a.host, defaults: defaults)
    precondition(account.verified(a.host) && account.miniID == mini && !account.verified("other"))
    var moved = account
    moved.address = "https://other.tail.ts.net"
    precondition(!moved.verified(a.host))
    try route.baseline(Data("{}".utf8), from: checked)
    precondition(route.writeProblem?.contains("Update sm") == true)
    try mark("offline")
    try mark("gateway")
    try mark("closed")
    try JSONEncoder().encode(account).write(to: root.appending(path: "account"))
} else {
    account = try JSONDecoder().decode(ServiceAccount.self, from: Data(contentsOf: root.appending(path: "account")))
}
route.select(a.host, account: account)
let inbox = InboxModel(store: NoticeStore(directory: root.appending(path: "inbox")), defaults: defaults)
let updates = ClientUpdates(host: a.host, inbox: inbox, store: store, transport: route)
let live = Task { await updates.follow() }
try await until { inbox.verified([a, b]) && route.access != nil }
let journal = ChangeJournal(root: directory, host: a.host, account: account)

func draft(_ settings: InstanceSettings, value: String?) -> SettingsDraft {
    let row = settings.groups.flatMap(\.rows).first { $0.key == "policy.handoff_lanes" }!
    var change = SettingEdit(row)
    if let value { change.value = value } else { change.clear = true }
    var result = SettingsDraft(settings)
    result.stage(change, replacing: row.key)
    precondition(result.restartKeys.isEmpty)
    return result
}

@MainActor
func decide(_ action: PacketAction, id: String = "pkt_open", note: String = "") async throws {
    let page = try await a.read()
    let original = page.packets.first { $0.id == id }
    let revision = action == .land ? original?.landing_preview?.revision : nil
    try await a.decide(action, packetID: id, note: note, through: page.through_seq,
                       history: page.history_id, revision: revision)
    let change = route.waiting(a.instance, .packet(id))!
    precondition(change.delivery?.phase == .waiting)
    func displayed() -> Packet? {
        page.displaying(route.effects(for: a)).packets.first { $0.id == id }
    }
    switch action {
    case .go: precondition(displayed()?.group == "Queued")
    case .defer: precondition(displayed()?.group == "Deferred")
    case .undefer: precondition(displayed()?.group == "Needs you")
    case .noGo, .dismiss: precondition(displayed() == nil)
    case .notUrgent: precondition(displayed()?.urgent == 0)
    case .runNext: precondition(displayed()?.state == "approved" && displayed()?.urgent == 0)
    case .land:
        precondition(original?.landing == nil && displayed()?.statusLabel == "Waiting to land")
    case .cancelLanding:
        precondition(original?.landing?.stage == "waiting" && displayed()?.landing == nil)
    }
    try await until { route.unfinished(a.instance, .packet(id)) == nil }
    if action == .defer { precondition(displayed()?.group == "Deferred") }
    if action == .go { precondition(displayed()?.group == "Queued") }
    if action == .land || action == .cancelLanding {
        let saved = try journal.results().first { $0.target == change.target }
        precondition(saved?.packet == action && saved!.confirmed! > page.through_seq)
        precondition(displayed()?.actions.isEmpty == true)
        precondition((displayed()?.landing?.stage == "waiting") == (action == .land))
    }
    precondition(route.notices.last?.id == change.id && route.notices.last?.needsReview == false)
}

if first {
    precondition(route.writeProblem?.contains("sm client grant-write " + device) == true)
    signal("reader")
    try await until { route.access?.can_chat == true && route.access?.can_write == true }
    precondition(route.writeProblem == nil, route.writeProblem ?? "")
    signal("writer")
    try await until { route.access?.can_chat == false && route.access?.can_write == false }
    precondition(inbox.verified([a, b]))
    signal("removed")
    try await until { route.writeProblem == nil }

    // Make the recovery directory unavailable after opening the session.
    // Even a confirmed change must stay local if its copy can't be saved.
    try files.removeItem(at: directory)
    try mark("journal")
    await refused("Nothing sent") { try await decide(.go) }
    precondition(route.pending.isEmpty && !files.fileExists(atPath: "deliveries"))
    try files.removeItem(atPath: "journal")

    let uncertain = Data(#"{"saved":true,"changed":true,"restart":"unknown"}"#.utf8)
    guard case .success(let message, _, _) = ChangeReply.decode(uncertain, status: 200, target: .settings),
          message.contains("Settings saved."), message.contains("outcome unknown") else { fatalError("Lost save outcome") }
    let missing = Data(#"{"error":"receipt_missing"}"#.utf8)
    guard case .unknown(let info) = ChangeReply.decode(missing, status: 409, target: .packet("pkt_open")),
          info.contains("unknown") else { fatalError("Missing receipt was treated as a rejection") }

    // The service is selected, SSH is unavailable, and the fake mini records
    // any attempt to run a CLI write. A 403 can race with commit.
    let stale = try await a.read()
    try mark("fault", "forbidden")
    try await a.decide(.go, packetID: "pkt_denied", note: "", through: stale.through_seq, history: stale.history_id)
    try await until { route.access?.can_write == false }
    let denied = route.pending.first!
    precondition(denied.delivery?.phase == .checking)
    route.cancel(denied.id)
    precondition(route.pending.first?.id == denied.id && route.deliveryProblem?.contains("grant-write") == true)
    let service = try await route.service(on: a.host)!
    try route.baseline(try await service.get(["projects"]), from: service)
    try await until { route.pending.isEmpty }
    precondition(route.notices.last?.text.contains("decision recorded") == true)
    for fault in ["gateway", "delay"] {
        try mark("fault", fault)
        try await decide(.go, id: "pkt_" + fault)
        precondition(route.notices.last?.text.contains("decision recorded") == true)
    }
    try mark("fault", "lose-reply")
    try await decide(.defer, note: "private-words")
    let deferred = try await a.read()
    precondition(deferred.packets.contains { $0.id == "pkt_open" && $0.state == "deferred" })
    try await a.decide(.go, packetID: "pkt_open", note: "", through: stale.through_seq, history: stale.history_id)
    try await until { route.pending.isEmpty }
    precondition(route.notices.last?.text.contains("packet changed") == true)
    let latest = try await a.read()
    precondition(latest.packets.contains { $0.id == "pkt_open" && $0.state == "deferred" })
    try await decide(.undefer)
    try await decide(.go)
    try await decide(.runNext)
    try await decide(.notUrgent)
    try await decide(.noGo, id: "pkt_other", note: "private-words")
    try await decide(.dismiss, id: "pkt_failed", note: "closed deliberately")
    for action: PacketAction in [.land, .cancelLanding] {
        try mark("fault", "lose-reply")
        try await decide(action, id: "pkt_land")
    }
    // A released Mac saved this confirmation before the upgrade. Recover
    // its original bytes, including after the service loses the first reply.
    let page = try await a.read()
    let deadline = Date().addingTimeInterval(PendingChange.Delivery.limit)
    let request = ChangeBody(mini_id: mini, device_id: device, history_id: page.history_id,
                             deliver_by: Int64(deadline.timeIntervalSince1970 * 1000),
                             action: "rebase", seen_through: page.through_seq)
    let savedRequest = PendingChange(id: request.request_id, project: a.instance, target: .packet("pkt_rebase"),
                                     body: try JSONEncoder().encode(request), waitsForWork: true,
                                     delivery: .init(title: "Rebase PR", deadline: deadline))
    try journal.save(savedRequest)
    try mark("fault", "slow")
    let upgraded = ReadTransport(defaults: defaults, credentials: vault, changeDirectory: directory)
    upgraded.select(a.host, account: account)
    let resumed = try await upgraded.service(on: a.host)!
    try upgraded.baseline(try await resumed.get(["projects"]), from: resumed)
    precondition(upgraded.pending.count == 1 && DecisionEffect(upgraded.pending[0]) == nil)
    try await until { upgraded.pending.isEmpty }
    precondition(upgraded.notices.last?.id == request.request_id && upgraded.notices.last?.needsReview == false)

    for connection in [a, b] {
        let row = inbox.items(for: [connection]).first { $0.notice.kind == "handin_received" }!
        let review = inbox.review(for: row)!
        await review.load()
        review.wording = "private-words"
        try mark("fault", "lose-reply")
        await review.submit(connection == a ? .accept : .dismiss, in: inbox)
        precondition(!review.canSubmit && review.outcome == nil)
        precondition(review.expected == (connection == a ? .accepted : .dismissed))
        precondition(!inbox.items(for: [connection]).contains { $0.notice.reference == review.id })
        try await until { review.outcome != nil && !inbox.canReview(connection, id: review.id) }
        precondition(review.outcome?.applied == true && review.outcome?.state == (connection == a ? .accepted : .dismissed))
        precondition(!inbox.canReview(connection, id: review.id))
        let queued = try await connection.reviewHandin(review.id, action: .dismiss, value: "", history: review.detail?.history_id)
        precondition(queued == nil)
        try await until { route.pending.isEmpty }
        precondition(route.notices.last?.text.contains("already reviewed") == true)
    }

    // A read launched before Save cannot replace the held model. A newer
    // edit on the mini wins even if this Mac never read its own revision.
    let model = #"{"revision":"r1","groups":[{"title":"Models","rows":[{"key":"implementer.model","title":"Model","note":"Next kickoff","value":"old","editable":true}]}]}"#
    let before = try JSONDecoder().decode(InstanceSettings.self, from: Data(model.utf8))
    var readModel = SettingsRead(b, store: store)
    try readModel.record(before)
    var proposal = SettingsDraft(before)
    var edit = SettingEdit(before.groups[0].rows[0])
    edit.value = "new"
    proposal.stage(edit, replacing: edit.key)
    let generation = route.settingsGeneration[b, default: 0]
    let sending = route.beginSettings(b, draft: proposal)
    precondition(sending.displayed(edit.setting) == "new" && sending.saving)
    route.settingsSaved(b, id: sending.pendingSave!)
    let staleRead = try readModel.record(before, generation: generation, transport: route)
    precondition(!staleRead && route.settingsDrafts[b]?.displayed(edit.setting) == "new")
    let newer = model.replacingOccurrences(of: "old", with: "later").replacingOccurrences(of: "r1", with: "r3")
    let successor = try JSONDecoder().decode(InstanceSettings.self, from: Data(newer.utf8))
    let accepted = try readModel.record(successor, generation: route.settingsGeneration[b]!, transport: route)
    precondition(accepted && route.settingsDrafts[b] == nil)
    precondition(SettingsRead(b, store: store).latest?.value.implementerValue("model") == "later")

    let original = try await a.settings()
    try mark("fail-restart")
    try mark("fault", "lose-reply")
    let attempt = route.beginSettings(a, draft: draft(original, value: "3"))
    let lanes = attempt.edits[0].setting
    precondition(attempt.saving && attempt.displayed(lanes).hasPrefix("3"))
    try await a.save(attempt, restart: true)
    precondition(route.settingsDrafts[a]?.saved == true && route.settingsDrafts[a]?.saving == false)
    let cold = ReadTransport(readStore: store)
    cold.restoreSettings(b)
    precondition(cold.settingsDrafts[b] == nil)
    cold.restoreSettings(a)
    precondition(cold.settingsDrafts[a]?.displayed(lanes) == attempt.displayed(lanes))
    precondition(route.notices.last?.text.contains("Settings saved. Server restart failed.") == true)
    try files.removeItem(atPath: "fail-restart")
    await refused("Settings changed") { try await a.save(draft(original, value: "5"), restart: false) }
    let saved = try await a.settings()
    precondition(SettingsDraft(saved).value("policy.handoff_lanes") == "3")
    let latestLanes = saved.groups.flatMap(\.rows).first { $0.key == lanes.key }!
    let rejected = route.settingsDrafts[a]!
    precondition(rejected.failure?.contains("Settings changed") == true)
    precondition(rejected.displayed(latestLanes) == latestLanes.displayed && rejected.edit(for: lanes.key)?.value == "5")
    try await a.save(draft(saved, value: nil), restart: false)
    precondition(!route.notices.contains { $0.id == route.settingsDrafts[a]?.pendingSave })
    let current = try await a.settings()
    var liveSettings = SettingsRead(a, store: store)
    _ = try liveSettings.record(current, generation: route.settingsGeneration[a]!, transport: route)
    precondition(route.settingsDrafts[a] == nil)
    precondition(SettingsDraft(current).value("policy.handoff_lanes") == SettingsDraft(original).value("policy.handoff_lanes"))
    let timings = route.connectionLog.text
    for row in ["action go timeout", "action go gateway", "action land badResponse", "receipt land ok",
                "action accept badResponse", "receipt accept ok", "action dismissHandin badResponse",
                "receipt dismissHandin ok", "receipt save ok", "action save refused", "action save ok"] {
        precondition(timings.components(separatedBy: row + " in ").count == 2, row)
    }
    for secret in ["private-words", "pkt_", "alpha", "beta", address, device, mini] {
        precondition(!timings.contains(secret))
    }
    try mark("fault", "quit")
    let task = Task { try await a.save(draft(current, value: "4"), restart: true) }
    try await until { files.fileExists(atPath: "committed") }
    let pending = try journal.load()
    precondition(pending.count == 1 && pending.first?.target == .settings)
    let file = journal.directory.appending(path: pending[0].id.uuidString)
    let fileMode = try files.attributesOfItem(atPath: file.path)[.posixPermissions] as? Int
    let directoryMode = try files.attributesOfItem(atPath: journal.directory.path)[.posixPermissions] as? Int
    precondition(fileMode == 0o600 && directoryMode == 0o700)
    precondition(!String(decoding: pending[0].body, as: UTF8.self).contains("sm-device."))
    signal("committed")
    _ = readLine() // Killed here by Python.
} else {
    try await until { route.notices.contains { $0.text.contains("Settings saved. Server restarted.") } }
    precondition(route.settingsDrafts[a]?.saved == true && route.settingsDrafts[a]?.value("policy.handoff_lanes") == "4")
    let remaining = try journal.load()
    precondition(remaining.isEmpty && route.pending.isEmpty)
    let current = try await a.settings()
    var liveSettings = SettingsRead(a, store: store)
    _ = try liveSettings.record(current, generation: route.settingsGeneration[a]!, transport: route)
    precondition(route.settingsDrafts[a] == nil)
    precondition(SettingsDraft(current).value("policy.handoff_lanes") == "4")
    precondition(!files.fileExists(atPath: "ssh-writes"))

    live.cancel()
    await live.value
    try files.removeItem(atPath: "offline")
    account.enabled = false
    route.select(a.host, account: account)
    try await a.decide(.go, packetID: "pkt_other", note: "", through: 1)
    var refreshed = 0
    try await a.decide(.land, packetID: "pkt_land", note: "", through: 30, revision: "v2.test",
                       refreshLanding: { refreshed += 1 })
    precondition(route.confirmingSSH("alpha", .packet("pkt_land")) && route.pending.isEmpty)
    try await until { refreshed == 1 }
    precondition(route.effects(for: a).first?.confirmed == 31)
    route.receivedSSH(a, through: 31)
    precondition(route.effects(for: a).isEmpty)
    try await a.decide(.cancelLanding, packetID: "pkt_land", note: "", through: 31,
                       refreshLanding: { refreshed += 1 })
    precondition(route.effects(for: a).first?.packet == .cancelLanding)
    try await until { refreshed == 2 }
    precondition(route.effects(for: a).isEmpty && route.notices.last?.text.contains("GitHub already received") == true)
    let review = try await a.reviewHandin("hin_test", action: .accept, value: "Test")
    precondition(review?.applied == true && review?.state == .accepted)
    try await a.save(draft(current, value: "5"), restart: true)
    precondition(route.settingsDrafts[a]?.saved == true && route.settingsDrafts[a]?.value("policy.handoff_lanes") == "5")
    signal("recovered")
}
