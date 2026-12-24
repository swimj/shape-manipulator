// Exercise the public settings decoder and the arguments used by the confirmation sheet.
let json = #"""
{"revision":"abc","groups":[{"title":"Settings","rows":[
  {"key":"policy.sync_interval_days","title":"Sync","value":"7","note":"Next sync."},
  {"key":"routes.complex","title":"Complex","note":"Next kickoff.","editable":true,"restart":true},
  {"key":"implementer.model","title":"Model","value":"first","until":"2027-01-02T12:00:00Z",
   "pinned":"second","note":"Next turn.","editable":true},
  {"key":"routes.light","title":"light","value":"first","effort":"low","note":"Next kickoff.","editable":true},
  {"key":"implementer.reasoning_effort","title":"Effort","value":"high","note":"Next turn.","editable":true},
  {"key":"implementer.service_tier","title":"Tier","value":"fast","note":"Next turn.","editable":true},
  {"key":"routes.default","title":"Default route","value":"first","effort":"high","note":"Uses defaults."}
]}]}
"""#
let settings = try JSONDecoder().decode(InstanceSettings.self, from: Data(json.utf8))
let rows = settings.groups[0].visibleRows
precondition(rows.count == 6 && rows[2].editable == true && !rows.contains { $0.isDefaultRoute })
precondition(rows[0].editable == nil && rows[0].displayed == "7")
var route = SettingEdit(rows[1])
route.value = "--all-instances"
route.effort = "--offline"
var draft = SettingsDraft(settings)
draft.stage(route, replacing: rows[1].key)
let arguments = try draft.arguments(restart: true)
precondition(arguments.count == 3 && arguments[0] == "--if-current=abc" && arguments[2] == "--restart")
func changes(_ args: [String]) throws -> [String: [String: String]] {
    precondition(args[1].hasPrefix("--batch="))
    return try JSONDecoder().decode([String: [String: String]].self, from: Data(args[1].dropFirst(8).utf8))
}
let payload = try changes(arguments)
precondition(payload == ["routes.complex": ["value": "--all-instances", "effort": "--offline"]])
let connection = Connection(host: "mini", instance: "demo")
let ssh = try connection.sshProcess("config", arguments: arguments)
let remote = ssh.arguments!.last!
precondition(remote.contains("_SM_CALLER=app exec") && remote.contains("'-i' 'demo' 'config' '--if-current=abc'"))
var pin = SettingEdit(rows[2])
precondition(pin.setting.displayed.contains("then second") && pin.proposed == pin.setting.displayed)
pin.clear = true
precondition(pin.proposed == "second")
precondition(pin.payload.clear == true && pin.payload.value == nil)
draft.stage(pin, replacing: pin.key)
precondition(draft.implementerValue("model") == "second" && draft.edits.count == 2)
pin.clear = false
pin.until = "23:00"
draft.stage(pin, replacing: pin.key)
let combined = try draft.arguments(restart: false)
let values = try changes(combined)
precondition(values.count == 2 && values["implementer.model"] == ["value": "first", "until": "23:00"])
precondition(combined.count == 2 && draft.restartKeys == ["routes.complex"])
draft.remove(route.key)
let withoutRestart = try draft.arguments(restart: true)
precondition(withoutRestart.count == 2 && draft.restartKeys.isEmpty)
var light = SettingEdit(rows[3])
precondition(light.setting.displayed == "first · low")
light.clear = true
precondition(light.payload.clear == true && light.payload.effort == nil)

let catalogJSON = #"""
{"models":{
  "first":{"reasoning_effort":["low","high"],"service_tier":["default","fast"],"default_effort":"high"},
  "second":{"reasoning_effort":["low"],"service_tier":["default"],"default_effort":"low"},
  "legacy":{"reasoning_effort":["low"]}
},"defaults":{"model":"second","service_tier":"default"}}
"""#
let catalog = try JSONDecoder().decode(ModelCatalog.self, from: Data(catalogJSON.utf8))
func selection(_ edit: SettingEdit, in view: InstanceSettings = settings) -> ModelSelection {
    ModelSelection(edit: edit, draft: SettingsDraft(view), catalog: catalog)
}
let effort = SettingEdit(rows[4]), tier = SettingEdit(rows[5])
precondition(selection(effort).values == ["low", "high"] && selection(tier).values == ["default", "fast"])
pin.value = "second"
precondition(selection(pin).conflict?.contains("high") == true)
precondition(selection(pin).options?.service_tier == ["default"])
draft.stage(pin, replacing: pin.key)
precondition(ModelSelection(edit: effort, draft: draft, catalog: catalog).values == ["low"])
precondition(ModelSelection(edit: tier, draft: draft, catalog: catalog).values == ["default"])
var newEffort = effort, newTier = tier
newEffort.value = "low"
newTier.value = "default"
draft.stage(newEffort, replacing: effort.key)
draft.stage(newTier, replacing: tier.key)
precondition(ModelSelection(edit: pin, draft: draft, catalog: catalog).conflict == nil)
var drafts = [connection: draft]
let other = Connection(host: "other", instance: "demo")
precondition(drafts[other] == nil && drafts[Connection(host: "mini", instance: "other")] == nil)
drafts[connection]?.failure = "Settings changed. Reload and review the new values."
precondition(drafts[connection]?.edits.count == 3 && drafts[connection]?.base.revision == "abc")
let reloaded = InstanceSettings(revision: "new", groups: settings.groups)
precondition(draft.isStale(comparedTo: reloaded) && !draft.isStale(comparedTo: settings))
let staleArguments = try draft.arguments(restart: false)
precondition(staleArguments.first == "--if-current=abc")
drafts[connection]?.stage(effort, replacing: effort.key)
precondition(drafts[connection]?.edits.count == 2 && drafts[connection]?.failure == nil)
drafts[connection] = nil
precondition(drafts.isEmpty && settings.implementerValue("model") == "first")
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
precondition(selection(add).values == ["first", "legacy", "second"])
add.value = "first"
precondition(selection(add).options?.default_effort == "high" && selection(add).conflict == nil)
precondition(add.payload.effort == nil && add.payload.value == "first")
add.value = "legacy"
precondition(selection(add).conflict != nil)
add.effort = "low"
precondition(selection(add).conflict == nil)
precondition(add.payload.effort == "low" && add.payload.value == "legacy")
draft.stage(add, replacing: rows[1].key)
precondition(draft.edit(for: "routes.complex")?.value == "legacy" && draft.contains("routes.light"))

let failure = Process()
failure.executableURL = URL(fileURLWithPath: "/bin/sh")
failure.arguments = ["-c", "echo \(SSHRead.remoteMarker) >&2; echo 'instance settings: example error' >&2; exit 1"]
do {
    try await SSHRead(kind: "config").run(failure, timeout: 5) { _ in () }
    fatalError("expected a failed command")
} catch {
    precondition(error.localizedDescription == "instance settings: example error")
}

let rolesJSON = #"""
{"revision":"roles","groups":[{"title":"Research","rows":[
  {"key":"policy.research_agent","title":"Agent","value":"claude","note":"Next question.","role":"research",
   "editable":true,"choices":["claude","codex"],"defaults":{"codex":{"model":"first","effort":"high"}}},
  {"key":"policy.research_model","title":"Model","value":"sonnet","note":"Next run.","role":"research","editable":true},
  {"key":"policy.research_effort","title":"Effort","value":"medium","note":"Next run.","role":"research",
   "editable":true,"claudeEfforts":["low","medium","high"]},
  {"key":"policy.shaper_model","title":"Shaper model","value":"opus","note":"Next run.","role":"shaper","editable":true}
]}]}
"""#
let roleView = try JSONDecoder().decode(InstanceSettings.self, from: Data(rolesJSON.utf8))
let roles = roleView.groups[0].rows
var roleDraft = SettingsDraft(roleView)
var agent = SettingEdit(roles[0]), model = SettingEdit(roles[1])
precondition(!roleDraft.usesCodex(roles[1]) && roles[2].claudeEfforts?.contains("medium") == true)
model.value = "haiku"
roleDraft.stage(model, replacing: model.key)
agent.value = "codex"
roleDraft.stage(agent, replacing: agent.key)
precondition(roleDraft.usesCodex(roles[1]) && !roleDraft.usesCodex(roles[3]))
let switched = try changes(roleDraft.arguments(restart: false))
precondition(switched[model.key]?["value"] == "first" && switched[roles[2].key]?["value"] == "high")
model.value = "second"
roleDraft.stage(model, replacing: model.key)
precondition(ModelSelection(edit: SettingEdit(roles[2]), draft: roleDraft, catalog: catalog).values == ["low"])
roleDraft.remove(model.key)
precondition(roleDraft.value(model.key) == "first")
roleDraft.remove(agent.key)
precondition(roleDraft.edits.isEmpty && roleDraft.value(model.key) == "sonnet")

let routesJSON = #"""
{"revision":"routes","groups":[{"title":"Hand-offs and implementers","rows":[
  {"key":"routes.default","title":"Route · default","value":"second","effort":"low","note":"Next kickoff.",
   "editable":true,"routeSource":"saved","builtIn":{"model":"astra","reasoning_effort":"high"},"overrides":{"model":{"until":"2030-01-02T12:00:00Z","pinned":"first"},
   "reasoning_effort":{"until":"2030-01-02T13:00:00Z","pinned":"high"}}},
  {"key":"routes.light","title":"Route · light","routeSource":"saved","builtIn":{"model":"sol","reasoning_effort":"high"},"value":"second","effort":"low","note":"Next kickoff.","editable":true},
  {"key":"routes.complex","title":"Route · complex","routeSource":"built-in","builtIn":{"model":"first","reasoning_effort":"high"},"value":"first","effort":"high","note":"Next kickoff.","editable":true},
  {"key":"routes.NAME","title":"Add route","note":"Next kickoff.","editable":true},
  {"key":"implementer.service_tier","title":"Service tier (all routes)","value":"default","note":"Next kickoff.","editable":true}
]}]}
"""#
let routeSettings = try JSONDecoder().decode(InstanceSettings.self, from: Data(routesJSON.utf8))
let routeRows = routeSettings.groups[0].visibleRows
precondition(routeRows.map(\.key) == ["routes.default", "routes.light", "routes.complex", "implementer.service_tier"])
let standard = routeRows[0]
precondition(standard.canReset && routeRows[1].canReset && !routeRows[2].canReset && routeRows[1].overrideFields.isEmpty)
precondition(standard.displayed == "second (until 2030-01-02T12:00:00Z, then first) · low (until 2030-01-02T13:00:00Z, then high) (saved)")
var routeDraft = SettingsDraft(routeSettings)
var savedPair = SettingEdit(standard)
precondition(savedPair.value == "first" && savedPair.effort == "high" && savedPair.proposed == standard.displayed)
savedPair.clear = true
routeDraft.stage(savedPair, replacing: standard.key)
precondition(routeDraft.changes["routes.default"]?.clear == true)
precondition(routeDraft.implementerValue("model") == "second")
precondition(savedPair.proposed.contains("then astra") && savedPair.proposed.contains("built-in"))
var resetLight = SettingEdit(routeRows[1])
resetLight.clear = true
routeDraft.stage(resetLight, replacing: resetLight.key)
precondition(routeDraft.changes[resetLight.key]?.clear == true)
routeDraft.remove(resetLight.key)
routeDraft.remove(standard.key)
savedPair.clear = false
savedPair.effort = "low"
routeDraft.stage(savedPair, replacing: standard.key)
let savedChanges = try changes(routeDraft.arguments(restart: false))
precondition(savedChanges == ["routes.default": ["value":"first", "effort":"low"]])
precondition(routeDraft.implementerValue("model") == "second")
precondition(ModelSelection(edit: SettingEdit(routeRows[3]), draft: routeDraft, catalog: catalog).values == ["default"])
routeDraft.remove(standard.key)
var temporary = SettingEdit(standard.overrideFields[0])
temporary.clear = true
routeDraft.stage(temporary, replacing: temporary.key)
precondition(routeDraft.implementerValue("model") == "first")
precondition(temporary.payload.clear == true)
temporary.clear = false
temporary.until = "19:00"
routeDraft.stage(temporary, replacing: temporary.key)
let timedChanges = try changes(routeDraft.arguments(restart: false))
precondition(timedChanges == ["implementer.model": ["value":"second", "until":"19:00"]])

// Research previews follow the draft model. Only intentional effort edits reach the mini.
let workerJSON = #"""
{"revision":"workers","groups":[{"title":"Research","rows":[
  {"key":"policy.research_agent","title":"Agent","value":"claude","note":"Next question.","role":"research",
   "modelEfforts":true,"editable":true,"choices":["claude","codex"],"defaults":{"codex":{"model":"first","effort":"high"}}},
  {"key":"policy.research_model","title":"Model","value":"opus","note":"Next run.","role":"research",
   "modelEfforts":true,"editable":true},
  {"key":"policy.research_effort","title":"Effort","value":"medium","note":"Next run.","role":"research",
   "modelEfforts":true,"editable":true}
]}]}
"""#
let workerCatalogJSON = #"""
{"claude":{"models":{
  "opus":{"reasoning_effort":["medium","high"],"default_effort":"medium"},
  "alternate":{"reasoning_effort":["low","medium"],"default_effort":"low"},
  "fixed":{"reasoning_effort":[],"default_effort":null}
}}}
"""#
let workerSettings = try JSONDecoder().decode(InstanceSettings.self, from: Data(workerJSON.utf8))
let workerRows = workerSettings.groups[0].rows
var workerModels = try JSONDecoder().decode([String: ModelCatalog].self, from: Data(workerCatalogJSON.utf8))
workerModels["codex"] = catalog
var workerDraft = SettingsDraft(workerSettings)
var workerAgent = SettingEdit(workerRows[0]), workerModel = SettingEdit(workerRows[1])
let workerEffort = SettingEdit(workerRows[2])
func workerSelection(_ edit: SettingEdit) -> ModelSelection {
    let models = workerDraft.modelCatalog(for: edit.setting, codex: nil, research: workerModels)!
    return ModelSelection(edit: edit, draft: workerDraft, catalog: models)
}
func stagedWorkerKeys() throws -> [String: [String: String]] {
    try changes(workerDraft.arguments(restart: false))
}
precondition(workerSelection(workerModel).values == ["alternate", "fixed", "opus"])
workerModel.value = "alternate"
workerDraft.stage(workerModel, replacing: workerModel.key, research: workerModels)
precondition(workerDraft.value(workerEffort.key) == "low" && workerSelection(workerEffort).values == ["low", "medium"])
let modelOnly = try stagedWorkerKeys()
precondition(modelOnly == [workerModel.key: ["value":"alternate"]])
workerDraft.stage(workerEffort, replacing: workerEffort.key, research: workerModels)
let explicitWorker = try stagedWorkerKeys()
precondition(explicitWorker[workerEffort.key] == ["value":"medium"])
workerModel.value = "fixed"
precondition(workerSelection(workerModel).conflict?.contains("no effort") == true)
workerDraft.stage(workerModel, replacing: workerModel.key, research: workerModels)
precondition(workerDraft.value(workerEffort.key) == "medium")
workerDraft.remove(workerEffort.key, research: workerModels)
precondition(workerDraft.hasNoEffort(workerRows[2], research: workerModels))
precondition(workerDraft.edit(for: workerEffort.key)?.proposed == "No effort setting")
let fixedWorker = try stagedWorkerKeys()
precondition(fixedWorker == [workerModel.key: ["value":"fixed"]])
workerDraft.remove(workerModel.key, research: workerModels)
precondition(workerDraft.edits.isEmpty)
workerAgent.value = "codex"
workerDraft.stage(workerAgent, replacing: workerAgent.key, research: workerModels)
precondition(workerDraft.value(workerModel.key) == "first" && workerDraft.value(workerEffort.key) == "high")
let switchedWorker = try stagedWorkerKeys()
precondition(switchedWorker == [workerAgent.key: ["value":"codex"]])
workerModel.value = "second"
workerDraft.stage(workerModel, replacing: workerModel.key, research: workerModels)
precondition(workerSelection(workerEffort).values == ["low"] && workerDraft.value(workerEffort.key) == "low")
workerDraft.remove(workerModel.key, research: workerModels)
precondition(workerDraft.value(workerEffort.key) == "high")
workerDraft.remove(workerAgent.key, research: workerModels)
precondition(workerDraft.edits.isEmpty)

// Interactive threads always use the research adapter's Codex catalog, even without an agent picker.
let threadJSON = #"""
{"revision":"threads","groups":[{"title":"Research","rows":[
  {"key":"policy.research_thread_model","title":"Model","note":"New threads.","role":"research_thread",
   "catalogDefault":true,"modelEfforts":true,"editable":true},
  {"key":"policy.research_thread_effort","title":"Effort","note":"New threads.","role":"research_thread",
   "catalogDefault":true,"modelEfforts":true,"editable":true}
]}]}
"""#
let threadSettings = try JSONDecoder().decode(InstanceSettings.self, from: Data(threadJSON.utf8))
var threadDraft = SettingsDraft(threadSettings)
var threadModel = SettingEdit(threadSettings.groups[0].rows[0])
var threadEffort = SettingEdit(threadSettings.groups[0].rows[1])
let threadCatalog = threadDraft.modelCatalog(for: threadModel.setting, codex: nil, research: workerModels)!
precondition(threadDraft.usesCodex(threadModel.setting) && threadEffort.setting.displayed == "Catalog default")
precondition(!threadDraft.hasNoEffort(threadEffort.setting, research: workerModels))
precondition(ModelSelection(edit: threadEffort, draft: threadDraft, catalog: threadCatalog).values == ["low"])
threadModel.value = "first"
threadDraft.stage(threadModel, replacing: threadModel.key, research: workerModels)
precondition(ModelSelection(edit: threadEffort, draft: threadDraft, catalog: threadCatalog).values == ["low", "high"])
precondition(threadDraft.value(threadEffort.key) == "high")
let defaultThread = try changes(threadDraft.arguments(restart: false))
precondition(defaultThread == [threadModel.key: ["value":"first"]])
threadEffort.value = "low"
threadDraft.stage(threadEffort, replacing: threadEffort.key, research: workerModels)
let explicitThread = try changes(threadDraft.arguments(restart: false))
precondition(explicitThread == [threadModel.key: ["value":"first"], threadEffort.key: ["value":"low"]])

// Source metadata gates resets on the mini and makes equal-value choices visible.
let policyJSON = #"""
{"revision":"policy","groups":[{"title":"Shaper","rows":[
  {"key":"policy.max_pending_proposals","title":"Limit","value":"5","note":"","editable":true,"source":"saved","defaultValue":"5"},
  {"key":"policy.shaper_quiet_minutes","title":"Age","value":"60","note":"","editable":true,"source":"default","defaultValue":"60"},
  {"key":"policy.shaper_custodial_interval_hours","title":"Timer","value":"24","note":"","source":"saved"}
]}]}
"""#
let policies = try JSONDecoder().decode(InstanceSettings.self, from: Data(policyJSON.utf8))
var policyDraft = SettingsDraft(policies)
let policyRows = policies.groups[0].rows
precondition(policyRows.map(\.canReset) == [true, false, false] && !roles[0].canReset)
var resetLimit = SettingEdit(policyRows[0])
resetLimit.clear = true
policyDraft.stage(resetLimit, replacing: resetLimit.key)
precondition(policyDraft.edits.first?.proposed == "5 (default)" && policyDraft.edits.first?.payload.clear == true)
let saveAge = SettingEdit(policyRows[1])
policyDraft.stage(saveAge, replacing: saveAge.key)
precondition(policyDraft.edits.count == 2 && policyDraft.edits.last?.proposed == "60 (saved)")

let resetRoleJSON = #"""
{"revision":"role","groups":[{"title":"Wiki","rows":[
  {"key":"policy.compactor_agent","title":"Agent","value":"codex","note":"","role":"compactor","editable":true,
   "source":"saved","defaultValue":"claude","defaults":{"claude":{"model":"opus","effort":"medium"},"codex":{"model":"first","effort":"high"}}},
  {"key":"policy.compactor_model","title":"Model","value":"second","note":"","role":"compactor","editable":true,
   "source":"saved","defaultValue":"first"},
  {"key":"policy.compactor_effort","title":"Effort","value":"low","note":"","role":"compactor","editable":true,
   "source":"saved","defaultValue":"high"}
]}]}
"""#
let resetRole = try JSONDecoder().decode(InstanceSettings.self, from: Data(resetRoleJSON.utf8))
for order in [[0, 1], [1, 0]] {
    var resets = SettingsDraft(resetRole)
    for index in order {
        var reset = SettingEdit(resetRole.groups[0].rows[index])
        reset.clear = true
        resets.stage(reset, replacing: reset.key)
    }
    precondition(resets.edits.count == 2 && resets.edits.allSatisfy { $0.payload.clear == true })
    precondition(resets.value("policy.compactor_model") == "opus" && resets.value("policy.compactor_effort") == "low")
}
