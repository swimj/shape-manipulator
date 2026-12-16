// Exercise the public settings decoder and the arguments used by the confirmation sheet.
let json = #"""
{"revision":"abc","groups":[{"title":"Settings","rows":[
  {"key":"policy.sync_interval_days","title":"Sync","value":"7","note":"Next sync."},
  {"key":"routes.NAME","title":"Add route","note":"Next kickoff.","editable":true,"restart":true},
  {"key":"implementer.model","title":"Model","value":"first","until":"2027-01-02T12:00:00Z",
   "pinned":"second","note":"Next turn.","editable":true},
  {"key":"routes.light","title":"light","value":"first","effort":"low","note":"Next kickoff.","editable":true},
  {"key":"implementer.reasoning_effort","title":"Effort","value":"high","note":"Next turn.","editable":true},
  {"key":"implementer.service_tier","title":"Tier","value":"fast","note":"Next turn.","editable":true}
]}]}
"""#
let settings = try JSONDecoder().decode(InstanceSettings.self, from: Data(json.utf8))
let rows = settings.groups[0].rows
precondition(rows[0].editable == nil && rows[0].displayed == "7")
var route = SettingEdit(rows[1])
route.name = "small"
route.value = "--all-instances"
route.effort = "--offline"
route.restart = true
let arguments = route.arguments(revision: settings.revision)
precondition(arguments == ["--if-current=abc", "--restart", "--effort=--offline", "--", "routes.small", "--all-instances"])
let connection = Connection(host: "mini", instance: "demo")
let ssh = try connection.sshProcess("config", arguments: arguments)
let remote = ssh.arguments!.last!
precondition(remote.contains("_SM_CALLER=app exec") && remote.contains("'-i' 'demo' 'config' '--if-current=abc'"))
var pin = SettingEdit(rows[2])
precondition(pin.setting.displayed.contains("then second"))
pin.clear = true
precondition(pin.proposed == "second")
precondition(pin.arguments(revision: "abc") == ["--if-current=abc", "--clear-override", "--", "implementer.model"])
pin.clear = false
pin.until = "23:00"
precondition(pin.arguments(revision: "abc") == ["--if-current=abc", "--until=23:00", "--", "implementer.model", "first"])
var light = SettingEdit(rows[3])
precondition(light.setting.displayed == "first · low")
light.clear = true
precondition(light.arguments(revision: "abc") == ["--if-current=abc", "--clear", "--", "routes.light"])

let catalogJSON = #"""
{"models":{
  "first":{"reasoning_effort":["low","high"],"service_tier":["default","fast"],"default_effort":"high"},
  "second":{"reasoning_effort":["low"],"service_tier":["default"],"default_effort":"low"},
  "legacy":{"reasoning_effort":["low"]}
},"defaults":{"model":"second","service_tier":"default"}}
"""#
let catalog = try JSONDecoder().decode(ModelCatalog.self, from: Data(catalogJSON.utf8))
func selection(_ edit: SettingEdit, in view: InstanceSettings = settings) -> ModelSelection {
    ModelSelection(edit: edit, settings: view, catalog: catalog)
}
let effort = SettingEdit(rows[4]), tier = SettingEdit(rows[5])
precondition(selection(effort).values == ["low", "high"] && selection(tier).values == ["default", "fast"])
pin.value = "second"
precondition(selection(pin).conflict?.contains("high") == true)
precondition(selection(pin).options?.service_tier == ["default"])
pin.clear = true
precondition(selection(pin).conflict == nil)

light.clear = false
light.effort = "high"
precondition(selection(light).conflict == nil)
light.value = "second"
precondition(selection(light).options?.reasoning_effort == ["low"])
precondition(selection(light).conflict?.contains("high") == true)
light.effort = "low"
precondition(selection(light).conflict?.contains("fast") == true)
let unpinned = InstanceSettings(revision: "abc", groups: [])
precondition(selection(light, in: unpinned).conflict == nil)
precondition(selection(effort, in: unpinned).values == ["low"])
precondition(selection(tier, in: unpinned).values == ["default"])

var add = SettingEdit(rows[1])
add.name = "quick"
precondition(selection(add).values == ["first", "legacy", "second"])
add.value = "first"
precondition(selection(add).options?.default_effort == "high" && selection(add).conflict == nil)
precondition(add.arguments(revision: "abc") == ["--if-current=abc", "--", "routes.quick", "first"])
add.value = "legacy"
precondition(selection(add).conflict != nil)
add.effort = "low"
precondition(selection(add).conflict == nil)
precondition(add.arguments(revision: "abc") == ["--if-current=abc", "--effort=low", "--", "routes.quick", "legacy"])

let failure = Process()
failure.executableURL = URL(fileURLWithPath: "/bin/sh")
failure.arguments = ["-c", "echo \(SSHRead.remoteMarker) >&2; echo 'instance settings: example error' >&2; exit 1"]
do {
    try await SSHRead(kind: "config").run(failure, timeout: 5) { _ in () }
    fatalError("expected a failed command")
} catch {
    precondition(error.localizedDescription == "instance settings: example error")
}
