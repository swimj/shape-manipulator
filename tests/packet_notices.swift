// Executed by macos/check.sh with the app's snapshot types.
func packet(_ state: String, revised: Int? = nil) -> [String: Any] {
    var row: [String: Any] = ["id": "pkt_a", "handle": "k7", "title": "Show dates",
                              "state": state, "execution": "handoff", "body_md": "", "go_on_clear": 0]
    row["revised_seq"] = revised
    if state == "discuss" { row["discussion_owner"] = "shaper" }
    return row
}

func view(_ seq: Int, _ packet: [String: Any]) throws -> Snapshot {
    let json: [String: Any] = ["version": 1, "through_seq": seq, "project": "demo",
                               "packets": [packet], "events": [], "tensions": [], "runs": [], "wiki": [], "diffs": []]
    return try Snapshot.decode(JSONSerialization.data(withJSONObject: json))
}

for state in ["proposed", "discuss", "failed", "merge_blocked", "deferred"] {
    let snapshot = try view(2, packet(state))
    assert(snapshot.workProblems.isEmpty)
    if state == "deferred" { assert(snapshot.workUnits.map(\.group) == ["Deferred"]) }
}
var review = packet("blocked")
review["stop_reason"] = "check_in"
review["thread_id"] = "01a2c228-b59a-7c11-8125-ad7623e7b316"
let checkIn = try view(4, review).packets[0]
assert(checkIn.checkInLink != nil && checkIn.group == "Needs you" && checkIn.attentionReason == "Check-in in Codex")
review["stop_reason"] = "handback"
let returning = try view(5, review).packets[0]
assert(returning.checkInLink == nil && returning.group == "Queued")
var child = packet("approved")
child["dependency_issue"] = "failed"
child["builds_on"] = "pkt_parent"
let waiting = try view(5, child)
assert(waiting.workProblems.map(\.key) == ["pkt_parent"])
var restack = packet("pr_open")
restack["restack_attention"] = 1
restack["restack_note"] = "The agent needs your decision. Land again or ask Chief for a rebase."
restack["app_actions"] = ["rebase", "land"]  // A cached snapshot from a released mini.
let conflict = try view(6, restack)
assert(conflict.workProblems.map(\.kind) == ["restack"])
assert(conflict.packets[0].actions == [.land])
assert(conflict.packets[0].attentionReason.contains("agent needs your decision"))
restack["feedback_question"] = "Which target?"
let feedback = try view(7, restack)
assert(feedback.workProblems.isEmpty)

var stop = packet("blocked")
stop["blocked_seq"] = 10
stop["question"] = "Which date?"
let question = try view(10, stop)
assert(question.workUnits.map(\.group) == ["Needs you"])
var answer = stop
answer["reply_queued"] = 1
answer["reply_label"] = "Answered · being passed on"
let passing = try view(11, answer)
assert(passing.workUnits.map(\.group) == ["Queued"])
assert(passing.packets[0].statusLabel == "Answered · being passed on")
assert(passing.workProblems.isEmpty && question.workProblems.isEmpty)
answer["reply_label"] = "Answered · waiting for lane"
let lane = try view(12, answer)
assert(lane.workUnits.map(\.group) == ["Queued"])
assert(lane.packets[0].statusLabel == "Answered · waiting for lane")
answer["reply_label"] = nil  // older server
let oldLane = try view(12, answer)
assert(oldLane.packets[0].statusLabel == lane.packets[0].statusLabel)
var problem = stop
problem["reply_issue"] = "The answer changes the goal."
let needsHelp = try view(12, problem)
assert(needsHelp.workUnits.map(\.group) == ["Needs you"])
assert(needsHelp.workProblems.map(\.kind) == ["reply"])
stop["execution"] = "attached"
stop["stop_reason"] = "plan_ready"
let plan = try view(15, stop)
assert(plan.workUnits.map(\.group) == ["Needs you"])
assert(plan.packets[0].attentionReason == "attached plan ready")
assert(plan.workProblems.isEmpty)
stop["stop_reason"] = "parent_closed"
let parent = try view(16, stop)
assert(parent.workProblems.map(\.kind) == ["stop"])
