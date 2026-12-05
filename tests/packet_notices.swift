// Run from the repo root with: cat macos/Snapshot.swift tests/packet_notices.swift | swift -
func packet(_ state: String, revised: Int? = nil) -> [String: Any] {
    var row: [String: Any] = ["id": "pkt_a", "handle": "k7", "title": "Show dates",
                              "state": state, "execution": "handoff", "body_md": "", "go_on_clear": 0]
    row["revised_seq"] = revised
    if state == "discuss" { row["discussion_owner"] = "shaper" }
    return row
}

func revision(_ seq: Int, _ kind: String) -> [String: Any] {
    ["seq": seq, "ts": "", "subject": "pkt_a", "kind": kind, "handle": "k7", "title": "Show dates"]
}

func view(_ seq: Int, _ packet: [String: Any]? = nil, revisions: [[String: Any]]? = nil,
          events: [[String: Any]] = []) throws -> Snapshot {
    var json: [String: Any] = ["version": 1, "through_seq": seq, "project": "demo",
                               "packets": packet.map { [$0] } ?? [], "events": events,
                               "tensions": [], "runs": [], "wiki": [], "diffs": []]
    json["packet_revisions"] = revisions
    return try Snapshot.decode(JSONSerialization.data(withJSONObject: json))
}

let empty = try view(0)
let proposed = try view(1, packet("proposed"))
let deferred = try view(2, packet("deferred"))
assert(deferred.workUnits.map(\.group) == ["Deferred"])
assert(deferred.packetNotices(since: proposed, revisionsAfter: 1).isEmpty)
let discussed = try view(2, packet("discuss"))
let before = revision(3, "packet_revised")
let revised = try view(3, packet("proposed", revised: 3), revisions: [before])
assert(proposed.packetNotices(since: empty, revisionsAfter: 0).map(\.reason) == ["awaiting your go"])
for previous in [proposed, discussed] {
    let notices = revised.packetNotices(since: previous, revisionsAfter: previous.through_seq)
    assert(notices.map(\.reason) == ["Revised before go"] && notices[0].body == "k7  Show dates")
}

let queued = try view(5, packet("queued", revised: 3))
let minor = revision(6, "packet_revised_after_go")
let withdrawn = revision(7, "packet_reproposed_after_go")
let minorOnly = try view(6, packet("approved", revised: 6), revisions: [minor])
assert(minorOnly.packetNotices(since: queued, revisionsAfter: 5).map(\.reason) == ["Revised after go"])
let both = try view(7, packet("proposed", revised: 7), revisions: [minor, withdrawn])
let reasons = ["Revised after go", "Revised after go · needs a fresh decision"]
assert(both.packetNotices(since: queued, revisionsAfter: 5).map(\.reason) == reasons)
assert(both.packetNotices(since: both, revisionsAfter: 7).isEmpty)
assert(both.packetNotices(since: nil, revisionsAfter: 7).isEmpty)
assert(both.packetNotices(since: nil, revisionsAfter: 6).map(\.reason) == [reasons[1]])

let failed = try view(9, packet("failed", revised: 6), revisions: [minor])
assert(Set(failed.packetNotices(since: queued, revisionsAfter: 5).map(\.reason)) == ["failed", reasons[0]])
let archived = try view(60, revisions: [minor, withdrawn])
assert(archived.packetNotices(since: nil, revisionsAfter: 5).map(\.reason) == reasons)
let legacy = try view(7, packet("proposed", revised: 7), events: [withdrawn, minor])
assert(legacy.packetNotices(since: queued, revisionsAfter: 5).map(\.reason) == reasons)
var olderRow = packet("queued", revised: 6)
olderRow["revision_kept_go"] = 1
let older = try view(60, olderRow)
assert(older.packetNotices(since: queued, revisionsAfter: 5).map(\.reason) == ["Revised after go"])
