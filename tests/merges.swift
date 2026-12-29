let directory = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
let suite = "merges-tests.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer {
    try? FileManager.default.removeItem(at: directory)
    defaults.removePersistentDomain(forName: suite)
}
let store = ReadStore(directory: directory)
let a = Connection(host: "mini", instance: "a")
let b = Connection(host: "mini", instance: "b")
let all = InboxModel.connections(selected: a, projects: ["a", "b"], currentOnly: false)
let current = InboxModel.connections(selected: a, projects: ["a", "b"], currentOnly: true)
let first = try JSONDecoder().decode(MergePage.self, from: Data(#"""
{"through_seq":11,"has_more":true,"entries":[
 {"seq":9,"ts":"2026-12-11T10:00:00.000000Z","kind":"packet_merged",
 "packet_id":"pkt_aa","handle":"aa","title":"Slice","summary":"Old summary.",
 "concerns":[{"summary":"Missing export","handin_id":"hin_export","state":"pending"}],
 "hand_checks":["Switch projects and confirm the list updates."],
 "idea":{"text":"Try both filters together.","related":[{"handle":"cc","pr_url":"https://example.org/2"}]}}]}
"""#.utf8))
let long = String(repeating: "Read it all. ", count: 40)
func entry(_ seq: Int, _ time: String) -> MergeEntry {
    MergeEntry(seq: seq, ts: "2026-12-12T" + time + ":00Z", kind: "packet_merged",
               title: "Packet", summary: "Short", packet_id: "pkt_\(seq)", handle: "hi",
               blurb: long, attention_reason: "Export failed.", pr_url: "https://example.org/1")
}
let start = MergesModel(store: store) { connection, after, before in
    precondition(after == 0)
    if connection == b {
        return MergePage(through_seq: 9, has_more: false, entries: [entry(9, "13:00")])
    }
    if let before {
        precondition(before == 9)
        return MergePage(through_seq: 15, has_more: false, entries: [
            MergeEntry(seq: 5, ts: "2026-12-10T10:00:00Z", kind: "packet_merged", title: "Earlier",
                       summary: "Original", packet_id: "pkt_cc", handle: "cc", blurb: "  ", attention_reason: "", pr_url: nil)])
    }
    return first
}
await start.refresh(a)
await start.refresh(b)
await start.refresh(a, older: true)
let prior = start.days(all).flatMap(\.items)
precondition(prior.count == 3 && !prior.contains(where: \.isNew))
precondition(prior[1].entry.text == "Old summary." && prior[1].entry.attention_reason == nil)
precondition(prior[1].entry.concerns?.first?.outcome == "Pending")
precondition(prior[1].entry.idea?.text == "Try both filters together.")
precondition(start.days(current).first?.items.first?.entry.idea?.related.first?.handle == "cc")
let checks = ["Switch projects and confirm the list updates."]
precondition(prior[1].entry.hand_checks == checks && prior[0].entry.hand_checks == nil)
precondition(start.days(current).first?.items.first?.entry.hand_checks == checks)
precondition(prior[0].entry.idea == nil)
precondition(prior[2].entry.text == "Original" && start.saved[a]?.value.through == 11)
precondition(Set(prior.map(\.id)).count == 3)
var interrupted = true
let visit = MergesModel(store: store) { connection, after, before in
    if connection == b { throw ConnectionError.message("Offline") }
    if after == 16 {
        return MergePage(through_seq: 17, has_more: false, entries: [entry(17, "15:00")])
    }
    precondition(after == 11)
    if before == nil { return MergePage(through_seq: 16, has_more: true, entries: [entry(16, "14:00")],
                                      handin_reviews: ["hin_export": .reference]) }
    precondition(before == 16)
    if interrupted { throw ConnectionError.message("Offline") }
    return MergePage(through_seq: 17, has_more: false, entries: [entry(12, "12:00")])
}
await visit.refresh(a)
precondition(visit.errors[a] != nil && visit.saved[a]?.value.through == 11)
interrupted = false
await visit.refresh(a)
await visit.refresh(b)
precondition(visit.live == [a] && visit.errors[b] != nil && visit.saved[b] != nil)
var calendar = Calendar(identifier: .gregorian)
calendar.timeZone = TimeZone(secondsFromGMT: 0)!
let days = visit.days(all, calendar: calendar)
precondition(days.count == 3 && days[0].items.map(\.entry.seq) == [16, 9, 12])
precondition(days[0].items.map(\.isNew) == [true, false, true])
precondition(days[0].items[0].entry.text == long && days[0].items[0].entry.attention_reason == "Export failed.")
await visit.refresh(a)
precondition(visit.days(current).flatMap(\.items).filter(\.isNew).map(\.entry.seq) == [17, 16, 12])
var workspace = Workspace(defaults: defaults)
workspace[a].show(.merges)
precondition(!workspace[a].destination.usesSnapshot)
days[0].items[1].open(in: &workspace)
precondition(workspace[b].destination == .work && workspace[b].packetID == "pkt_9")
precondition(workspace[a].destination == .merges)
let relaunch = MergesModel(store: store) { _, _, _ in throw ConnectionError.message("Offline") }
await relaunch.refresh(a)
await relaunch.refresh(b)
let offline = relaunch.days(all).flatMap(\.items)
precondition(offline.count == 6 && !offline.contains(where: \.isNew))
precondition(relaunch.live.isEmpty && relaunch.errors.count == 2)
precondition(offline.compactMap(\.entry.hand_checks) == [checks])
precondition(relaunch.days(current).flatMap(\.items).compactMap(\.entry.hand_checks) == [checks])
precondition(MergeItem.saved(packet: "pkt_aa", for: a, store: store)?.entry.hand_checks == checks)
let savedIdea = MergeItem.saved(packet: "pkt_aa", for: a, store: store)?.entry.idea
precondition(MergeItem.saved(packet: "pkt_aa", for: a, store: store)?.entry.concerns?.first?.outcome == "Filed as a reference")
precondition(savedIdea?.related.first?.pr_url == "https://example.org/2")
precondition(offline.compactMap(\.entry.idea?.text) == ["Try both filters together."])
precondition(MergeItem.saved(packet: "pkt_cc", for: a, store: store)?.entry.text == "Original")
precondition(MergeItem.saved(packet: "pkt_cc", for: b, store: store) == nil)
let other = Connection(host: "another", instance: "a")
precondition(MergeItem.saved(packet: "pkt_cc", for: other, store: store) == nil)
let legacy = MergesModel(store: store) { _, _, _ in throw ConnectionError.message("invalid choice: 'merges'") }
await legacy.refresh(other)
precondition(legacy.errors[other]?.detail.contains("Work") == true)
precondition(legacy.errors[other]?.needsUpdate == true && legacy.errors[other]?.message == nil)

// A review alone can resolve an already cached concern.
let reviewOnly = MergesModel(store: store) { _, after, _ in
    if after == 0 { return first }
    precondition(after == 11)
    return MergePage(through_seq: 12, has_more: false, entries: [], handin_reviews: ["hin_export": .dismissed])
}
let reviewProject = Connection(host: "mini", instance: "reviews")
await reviewOnly.refresh(reviewProject)
await reviewOnly.refresh(reviewProject)
let reviewed = reviewOnly.days([reviewProject]).flatMap(\.items)
precondition(reviewed.count == 1 && !reviewed[0].isNew)
precondition(reviewed[0].entry.concerns?.first?.outcome == "Dismissed")

// An older banner can be the first visit to merge history.
let deepLink = MergesModel(store: store) { _, after, before in
    precondition(after == 0)
    if before == nil { return first }
    precondition(before == 9)
    return MergePage(through_seq: 11, has_more: true, entries: [entry(6, "10:00")])
}
await deepLink.refresh(other, reveal: 6)
precondition(deepLink.days([other]).flatMap(\.items).map(\.entry.seq) == [6, 9])
let details = try JSONDecoder().decode([Completion].self, from: Data(#"""
[{"summary":"Old","harvested_at":"then","changes":[],"decisions":[],"follow_ups":["Consider export."],
  "prs":[],"wiki_delta":[],"wiki_pending":false},
 {"summary":"New","harvested_at":"now","changes":[],"decisions":[],"follow_ups":["Missing export."],
  "prs":[],"wiki_delta":[],"wiki_pending":false,"hand_checks":[]}]
"""#.utf8))
precondition(details[0].followUpTitle == "Follow-ups" && details[0].hand_checks == nil)
precondition(details[1].followUpTitle == "Missed requirements" && details[1].hand_checks == [])
store.flush()

// A summary replaces the pending entry, even after a restart and with no newer merges.
let pendingProject = Connection(host: "mini", instance: "pending")
let pendingModel = MergesModel(store: store) { _, _, _ in
    try JSONDecoder().decode(MergePage.self, from: Data(#"""
    {"through_seq":10,"has_more":false,"entries":[
     {"seq":9,"ts":"2026-12-11T10:00:00.000000Z","kind":"packet_merged",
      "packet_id":"pkt_aa","handle":"aa","title":"Slice","summary":"Summary pending","completion_pending":true}]}
    """#.utf8))
}
await pendingModel.refresh(pendingProject)
precondition(pendingModel.days([pendingProject])[0].items[0].entry.text == "Summary pending")
store.flush()
let updatedModel = MergesModel(store: store) { _, after, _ in
    precondition(after == 10)
    return MergePage(through_seq: 12, has_more: false, entries: [],
                     handin_reviews: ["hin_export": .accepted], completion_updates: first.entries)
}
await updatedModel.refresh(pendingProject)
let updated = updatedModel.days([pendingProject]).flatMap(\.items)
precondition(updated.count == 1 && updated[0].entry.seq == 9 && !updated[0].isNew)
precondition(updated[0].entry.text == "Old summary." && updated[0].entry.hand_checks == checks)
precondition(updated[0].entry.concerns?.first?.state == .accepted)
store.flush()
precondition(MergeItem.saved(packet: "pkt_aa", for: pendingProject, store: store)?.entry.text == "Old summary.")
