let suite = "workspace-tests.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer { defaults.removePersistentDomain(forName: suite) }
let a = Connection(host: "mini", instance: "a")
let b = Connection(host: "mini", instance: "b")
let other = Connection(host: "other", instance: "a")

var workspace = Workspace(defaults: defaults)
precondition(workspace[a].destination == .work)
workspace[a].expanded = ["question1", "section:Deferred", "section:Queued"]
let viewport = CGRect(x: 0, y: 300, width: 520, height: 360)
workspace[a].workScroll = ProjectViewState.scrollFraction(viewport: viewport, height: 860)
precondition(ProjectViewState.scrollFraction(viewport: viewport, height: 300) == 0)
precondition(ProjectViewState.scrollFraction(viewport: viewport, height: 400) == 1)
workspace[a].show(.chief)
workspace[a].show(.backlog)
workspace[a].show(.settings)
workspace[b].show(.wiki)
workspace[b].expanded.insert("question2")
precondition(workspace[other].destination == .work && workspace[other].expanded.isEmpty)
precondition(workspace[b].primary == .work && workspace[b].workScroll == 0)
precondition(workspace[a].destination == .settings && workspace[a].primary == .chief)
precondition(!workspace[a].destination.usesSnapshot && !Destination.chief.usesSnapshot)

let restored = Workspace(defaults: defaults)
precondition(restored[a].destination == .settings && restored[a].primary == .chief)
precondition(restored[b].destination == .wiki && restored[b].primary == .work)
precondition(restored[other].destination == .work && restored[a].expanded.isEmpty)
let back = workspace[a].primary
workspace[a].show(back)
precondition(workspace[a].destination == .chief)
workspace[a].show(.work)
precondition(workspace[a].workScroll == 0.6)
precondition(workspace[a].expanded == ["question1", "section:Deferred", "section:Queued"])
precondition(workspace[b].expanded == ["question2"])

let projects = ["a", "b", "c"]
precondition(Workspace.cycle("c", in: projects, by: 1) == "a")
precondition(Workspace.cycle("a", in: projects, by: -1) == "c")
precondition(Workspace.cycle("b", in: projects, by: -1) == "a")
precondition(Workspace.cycle("a", in: [], by: 1) == "a")
precondition(Workspace.cycle("a", in: ["a"], by: 1) == "a")

// A packet address survives navigation, but never holds on to an old brief or actions.
func workSnapshot(_ packets: [[String: Any]], seq: Int, rejection: [String: Any]? = nil) throws -> Snapshot {
    var view: [String: Any] = ["version": 1, "project": "a", "through_seq": seq, "wiki_seq": 0,
                              "packets": packets, "events": [], "runs": [], "tensions": []]
    view["selected_rejection"] = rejection
    return try Snapshot.decode(JSONSerialization.data(withJSONObject: view))
}
let list: [[String: Any]] = (0..<200).map { index in
    ["id": "p\(index)", "title": "Packet \(index)", "handle": "h\(index)", "state": "proposed",
     "execution": "handoff", "body_md": "Brief", "go_on_clear": 0]
}
var child = list[120]
var shelf = list[0]
shelf["state"] = "deferred"
shelf["shelved_at"] = "2026-12-23T10:30:00.000000Z"
shelf["shelve_reason"] = "Finish the release first"
shelf["app_actions"] = []
let parked = try workSnapshot([shelf], seq: 1)
precondition(parked.workUnits.first?.group == "Shelved" && !parked.hasActiveRun)
precondition(parked.packets[0].shelvedLabel != nil && parked.packets[0].shelve_reason == "Finish the release first")
precondition(!parked.packets[0].canDiscuss && parked.packets[0].actions.isEmpty)
child["builds_on"] = "p5"
child["app_actions"] = ["defer", "future-action"]
var packets = list
packets[120] = child
let initial = try workSnapshot(packets, seq: 1)
let visible = CGRect(x: 0, y: 5260, width: 520, height: 360)
let listHeight = CGFloat(list.count * 45)
workspace[a].workScroll = ProjectViewState.scrollFraction(viewport: visible, height: listHeight)
workspace[a].openPacket("p120")
workspace[a].backToList()
precondition(workspace[a].selectedPacket(in: initial) == nil)
precondition(abs(workspace[a].workScroll * (listHeight - visible.height) - visible.minY) < 0.01)
precondition(workspace[a].expanded == ["question1", "section:Deferred", "section:Queued"])

workspace[a].show(.activity)
workspace[a].openPacket("p120")
precondition(workspace[a].destination == .work && workspace[a].primary == .work)
let selected = workspace[a].selectedPacket(in: initial)!
precondition(selected.id == "p120" && selected.actions == [.defer])
precondition(selected.parentLabel(in: initial) == "h5 · proposed")

workspace[a].show(.chief)
workspace[b].openPacket("p2")
precondition(workspace[other].packetID == nil)
workspace[a].show(.work)
precondition(workspace[a].packetID == "p120" && workspace[b].packetID == "p2")
precondition(Workspace(defaults: defaults)[a].packetID == "p120")

child["state"] = "running"
child["body_md"] = "Revised brief"
child["app_actions"] = nil
child["parent_handle"] = "h5"
child["parent_state"] = "merged"
child["route"] = "complex"
child["model"] = "test"
let update = try workSnapshot([child], seq: 2)
let current = workspace[a].selectedPacket(in: update)!
precondition(current.body_md == "Revised brief" && current.actions.isEmpty)
precondition(current.parentLabel(in: update) == "h5 · merged")
precondition(current.packetSettings(routes: nil) == "Route: complex · test")

let routes = ["complex": RouteSettings(model: "configured", reasoning_effort: "high")]
var attached = list[0]
attached["execution"] = "attached"
attached["route"] = "complex"
let waiting = try workSnapshot([attached], seq: 1).packets[0]
precondition(waiting.routeSummary == "Complex route")
precondition(waiting.packetSettings(routes: routes) == "Route: complex → currently configured · high")
attached["route"] = "pinned"
attached["reasoning_effort"] = "low"
let pinned = try workSnapshot([attached], seq: 2).packets[0]
precondition(pinned.routeSummary == "Pinned settings")
precondition(pinned.packetSettings(routes: routes) == "Pinned · low")
attached["state"] = "blocked"
attached["route"] = "complex"
attached["model"] = "effective"
attached["service_tier"] = "priority"
let planned = try workSnapshot([attached], seq: 3).packets[0]
precondition(planned.routeSummary == "Complex route · Planning · effective · low · priority")
precondition(planned.packetSettings(routes: routes) == "Route: complex · Planning · effective · low · priority")
var legacy = list[1]
legacy["execution"] = "attached"
legacy["state"] = "running"
let older = try workSnapshot([legacy], seq: 4).packets[0]
precondition(older.routeSummary == nil && older.packetSettings(routes: routes) == nil)

let empty = try workSnapshot([], seq: 3)
precondition(workspace[a].selectedPacket(in: empty) == nil && workspace[a].packetID == "p120")
workspace[a].backToList()
precondition(workspace[a].destination == .work && workspace[a].packetID == nil)
precondition(abs(workspace[a].workScroll * (listHeight - visible.height) - visible.minY) < 0.01)
precondition(workspace[a].expanded == ["question1", "section:Deferred", "section:Queued"])
precondition(workspace[b].packetID == "p2")
precondition(Workspace(defaults: defaults)[a].packetID == nil)

// The review belongs to this project's Work view, independent of live packet state.
workspace[a].openPacket("p120")
precondition(!workspace[a].showsChief && selected.canDiscuss)
workspace[a].reviewOpen = true
precondition(workspace[a].showsChief && !workspace[b].showsChief)
precondition(workspace[a].selectedPacket(in: update)?.canDiscuss == false)
precondition(workspace[a].showsChief && workspace[a].packetID == "p120")
workspace[a].show(.chief)
precondition(workspace[a].showsChief)
workspace[a].show(.work)
workspace[a].backToList()
precondition(workspace[a].showsChief)
workspace[a].openPacket("p121")
precondition(workspace[a].showsChief && workspace[a].packetID == "p121")
workspace[a].show(.activity)
precondition(!workspace[a].showsChief)
workspace[a].show(.work)
precondition(workspace[a].showsChief && !Workspace(defaults: defaults)[a].showsChief)
workspace[a].reviewOpen = false
precondition(!workspace[a].showsChief)

for state in ["proposed", "discuss", "deferred", "approved", "running", "pr_open", "merged"] {
    child["state"] = state
    let packet = try workSnapshot([child], seq: 4).packets[0]
    precondition(packet.canDiscuss == ["proposed", "discuss", "deferred"].contains(state))
}

child["state"] = "rejected"
child["decision_note"] = "Out of scope"
let rejected = try workSnapshot([], seq: 5, rejection: child)
precondition(rejected.workUnits.isEmpty && workspace[a].selectedPacket(in: rejected) == nil)
workspace[a].openPacket("p120")
precondition(workspace[a].selectedPacket(in: rejected)?.decision_note == "Out of scope")
let readSelected = try a.sshProcess("snapshot", selectedPacket: "pkt_later")
precondition(readSelected.arguments!.last!.contains("SM_SNAPSHOT_PACKET=pkt_later "))
for invalid in ["pkt_x; date", "pkt_a\n", "pkt_$(date)"] {
    let read = try a.sshProcess("snapshot", selectedPacket: invalid)
    precondition(!read.arguments!.last!.contains("SM_SNAPSHOT_PACKET"))
}

// A landing owns the Work status until it stops, including while checks are red.
var landingPacket = list[1]
landingPacket["state"] = "pr_open"
landingPacket["app_actions"] = ["cancel-landing"]
for (stage, label) in [("waiting", "Waiting to land"), ("landing", "Landing"),
                       ("fixing", "Fixing required checks"),
                       ("resolving", "Resolving a conflict"), ("needs_you", "Needs you")] {
    landingPacket["landing"] = ["stage": stage, "reason": "unit", "prs": ["https://example.org/pull/1"]]
    let view = try workSnapshot([landingPacket], seq: 10)
    let packet = view.packets[0]
    precondition(packet.actions == [.cancelLanding])
    precondition(packet.statusLabel == label + " · unit")
    precondition(packet.group == (stage == "needs_you" ? "Needs you" : "In progress"))
}
