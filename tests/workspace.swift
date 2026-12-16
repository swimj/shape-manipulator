let suite = "workspace-tests.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer { defaults.removePersistentDomain(forName: suite) }
let a = Connection(host: "mini", instance: "a")
let b = Connection(host: "mini", instance: "b")
let other = Connection(host: "other", instance: "a")

var workspace = Workspace(defaults: defaults)
precondition(workspace[a].destination == .work)
workspace[a].expanded = ["pkt1", "section:Deferred", "run:abc", "merged:pkt2"]
let viewport = CGRect(x: 0, y: 300, width: 520, height: 360)
workspace[a].workScroll = ProjectViewState.scrollFraction(viewport: viewport, height: 860)
precondition(ProjectViewState.scrollFraction(viewport: viewport, height: 300) == 0)
precondition(ProjectViewState.scrollFraction(viewport: viewport, height: 400) == 1)
workspace[a].show(.chief)
workspace[a].show(.backlog)
workspace[a].show(.settings)
workspace[b].show(.wiki)
workspace[b].expanded.insert("pkt2")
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
precondition(workspace[a].expanded == ["pkt1", "section:Deferred", "run:abc", "merged:pkt2"])
precondition(workspace[b].expanded == ["pkt2"])

let projects = ["a", "b", "c"]
precondition(Workspace.cycle("c", in: projects, by: 1) == "a")
precondition(Workspace.cycle("a", in: projects, by: -1) == "c")
precondition(Workspace.cycle("b", in: projects, by: -1) == "a")
precondition(Workspace.cycle("a", in: [], by: 1) == "a")
precondition(Workspace.cycle("a", in: ["a"], by: 1) == "a")
