// Exercise the real pipes and view model without a window, network or login.
func fixture(_ script: String) -> Process {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/bin/sh")
    process.arguments = ["-c", "set -e\n" + script]
    return process
}

@MainActor
func eventually(_ condition: () -> Bool) async throws {
    let deadline = ContinuousClock.now + .seconds(8)
    while !condition() {
        precondition(ContinuousClock.now < deadline, "Timed out waiting for chief")
        try await Task.sleep(for: .milliseconds(10))
    }
}

let connection = Connection(host: "mini", instance: "demo")
let discover = fixture(#"echo '{"type":"absent","running":false}'"#)
let first = fixture(#"""
echo '{"type":"attached","stream":"stream-one"}'
echo '{"type":"caught_up","through":0,"ready":false,"busy":false}'
echo '{"seq":1,"type":"ready","session":"session-one","plan":"Claude Pro"}'
read -r request
echo "$request" | grep -q 'first'
echo '{"seq":2,"type":"user","text":"first"}'
printf '%s' '{"seq":3,"type":"text","text":"hel'
echo 'lo"}'
printf '%s' '{"seq":4,"type":"text","text":"incomplete'
"""#)
let reconnect = fixture(#"""
echo '{"type":"attached","stream":"stream-one"}'
echo '{"seq":3,"type":"text","text":"hello"}'
echo '{"seq":4,"type":"text","text":" again"}'
echo '{"seq":5,"type":"permission","id":"p1","tool":"Bash","text":"date","reason":"needs approval"}'
echo '{"type":"caught_up","through":5,"ready":true,"busy":true}'
read -r answer
echo "$answer" | grep -q '"allow":false'
echo "$answer" | grep -q 'p1'
echo '{"seq":6,"type":"resolved","id":"p1"}'
echo '{"seq":7,"type":"end"}'
read -r request
echo "$request" | grep -q 'second'
echo '{"seq":8,"type":"user","text":"second"}'
echo '{"seq":9,"type":"permission","id":"p2","tool":"Bash","text":"date","reason":"again"}'
read -r request && exit 1 || exit 0
"""#)
let wake = fixture(#"""
echo '{"type":"attached","stream":"stream-one"}'
echo '{"type":"permission","id":"p2","tool":"Bash","text":"date","reason":"again"}'
echo '{"type":"caught_up","through":9,"ready":true,"busy":true}'
read -r answer
echo "$answer" | grep -q '"allow":true'
echo '{"seq":10,"type":"resolved","id":"p2"}'
echo '{"seq":11,"type":"text","text":"approved"}'
read -r request
echo "$request" | grep -q 'interrupt'
echo '{"seq":12,"type":"end"}'
read -r request && exit 1 || exit 0
"""#)
let reset = fixture(#"""
echo '{"type":"attached","stream":"stream-one"}'
echo '{"type":"reset"}'
echo '{"type":"ready","session":"session-one","plan":"Claude Pro"}'
echo '{"type":"user","text":"from history"}'
echo '{"type":"text","text":"fresh answer"}'
echo '{"type":"caught_up","through":5000,"ready":true,"busy":false}'
echo '{"seq":5001,"type":"end"}'
read -r request
echo "$request" | grep -q 'stop'
echo '{"type":"ended","text":"Chief stopped."}'
"""#)
let resume = fixture(#"""
echo '{"type":"attached","stream":"stream-two"}'
echo '{"type":"caught_up","through":0,"ready":false,"busy":false}'
echo '{"seq":1,"type":"ready","session":"session-one","plan":"Claude Pro"}'
echo '{"type":"taken_over","text":"Another client took over."}'
"""#)

var attempts: [([String], Process)] = [
    (["--reattach", "--after", "0"], discover),
    (["--attach"], first),
    (["--reattach", "--after", "3", "--stream", "stream-one"], reconnect),
    (["--reattach", "--after", "9", "--stream", "stream-one"], wake),
    (["--reattach", "--after", "12", "--stream", "stream-one"], reset),
    (["--attach", "--resume", "session-one"], resume)
]
let chat = ChiefChat { target, args in
    let (expected, proc) = attempts.removeFirst()
    precondition(target == connection && args == expected + ["--keepalive"], "Unexpected relay \(args)")
    return proc
}
chat.reattach(connection)
try await eventually { !chat.running }
chat.start(connection, resume: false)
try await eventually { chat.ready }
chat.draft = "first"
chat.submit()
try await eventually { chat.ready && chat.pending.first?.reason == "needs approval" }
precondition(chat.busy && chat.transcript == "Connected · Claude Pro\n\nYou\nfirst\n\nChief\nhello again")
chat.answer(chat.pending[0], allow: false)
try await eventually { !chat.busy }
chat.draft = "second"
chat.submit()
try await eventually { chat.pending.first?.id == "p2" }
chat.requestStop()
precondition(chat.confirmStop && !chat.stopping)
chat.confirmStop = false
chat.sleep()
precondition(chat.running && !chat.ready && chat.pending.isEmpty)
chat.wake()
try await eventually { chat.ready && chat.pending.count == 1 }
chat.answer(chat.pending[0], allow: true)
try await eventually { chat.transcript.contains("approved") }
chat.interrupt()
try await eventually { !chat.busy }
chat.detach()
try await eventually { !wake.isRunning && !reconnect.isRunning }
precondition(wake.terminationStatus == 0 && reconnect.terminationStatus == 0 && !chat.running)
chat.reattach(connection)
try await eventually { chat.ready }
precondition(chat.transcript.contains("fresh answer") && !chat.transcript.contains("approved"))
chat.requestStop()
try await eventually { !chat.running }
precondition(chat.transcript.contains("Chief stopped.") && chat.session == "session-one")
chat.start(connection, resume: true)
try await eventually { chat.takenOver && !chat.running }
chat.wake()
precondition(chat.transcript.contains("took over") && attempts.isEmpty)
chat.select(Connection(host: "mini", instance: "another"))
precondition(chat.transcript.isEmpty && chat.session.isEmpty)

// A live handover and one discovered after sleep both start from this same screen.
let sid = "636cfe17-40c7-43d1-b047-a8c966b6bbed"
let old = "4846f0ef-a35a-4f6e-9755-1a73fbcc9b5f"
let next = "a5730ef1-6c5e-431e-8721-179db00951d6"
let before = "Connected · Claude Pro\n\nYou\nfirst\n\nChief\nold answer"
let after = before + "\n\nYou\nsecond\n\nChief\nnew answer"
let oldChat = """
echo '{"type":"attached","protocol":1,"stream":"\(old)"}'
echo '{"seq":1,"type":"ready","session":"\(sid)","plan":"Claude Pro"}'
echo '{"seq":2,"type":"user","text":"first"}'
echo '{"seq":3,"type":"text","text":"old answer"}'
echo '{"seq":4,"type":"end"}'
echo '{"type":"caught_up","through":4,"ready":true,"busy":false,"session":"\(sid)"}'

"""
let nextHello = """
echo '{"type":"attached","protocol":1,"stream":"\(next)","continued_from":"\(old)","session":"\(sid)"}'

"""
let oldCursor = ["--reattach", "--after", "4", "--stream", old]
let autoResume = ["--attach", "--resume", sid, "--stream", old]
let discoverArgs = ["--reattach", "--after", "0"]

for asleep in [false, true] {
    let end = """
    echo '{"type":"\(asleep ? "absent" : "ended")","reason":"upgrade","session":"\(sid)","stream":"\(old)"}'
    """
    var steps = [(discoverArgs, oldChat + (asleep ? "read -r request || exit 0" : end))]
    if asleep { steps.append((oldCursor, end)) }
    steps.append((autoResume, nextHello + """
    echo '{"type":"caught_up","through":0,"ready":false,"busy":false,"session":"\(sid)"}'
    echo '{"seq":1,"type":"ready","session":"\(sid)","plan":"Claude Pro"}'
    read -r request
    echo "$request" | grep -q 'second'
    echo '{"seq":2,"type":"user","text":"second"}'
    echo '{"seq":3,"type":"init","apiKeySource":"none"}'
    echo '{"seq":4,"type":"text","text":"new answer"}'
    echo '{"seq":5,"type":"end"}'
    read -r request || exit 0
    """))
    steps.append((["--reattach", "--after", "5", "--stream", next], nextHello + """
    echo '{"type":"reset"}'
    echo '{"type":"ready","session":"\(sid)","plan":"Claude Pro"}'
    echo '{"type":"user","text":"second"}'
    echo '{"type":"text","text":"new answer"}'
    echo '{"type":"end"}'
    echo '{"type":"caught_up","through":3000,"ready":true,"busy":false,"session":"\(sid)"}'
    read -r request
    echo "$request" | grep -q 'stop'
    echo '{"type":"ended","text":"Chief stopped.","stream":"\(next)","session":"\(sid)"}'
    """))
    let upgraded = ChiefChat { _, args in
        let (expected, script) = steps.removeFirst()
        precondition(args == expected + ["--keepalive"], "Unexpected relay \(args)")
        return fixture(script)
    }
    upgraded.reattach(connection)
    if asleep {
        try await eventually { upgraded.ready }
        precondition(upgraded.transcript == before)
        upgraded.sleep()
        upgraded.wake()
    }
    try await eventually { steps.count == 1 && upgraded.ready }
    precondition(upgraded.transcript == before && upgraded.session == sid)
    upgraded.draft = "second"
    upgraded.submit()
    try await eventually { !upgraded.busy }
    precondition(upgraded.transcript == after)
    upgraded.wake()
    try await eventually { upgraded.ready }
    precondition(upgraded.transcript == after)
    upgraded.requestStop()
    try await eventually { !upgraded.running }
    precondition(steps.isEmpty && upgraded.transcript == after + "\n\nChief stopped.")
}

// Only the upgrade marker for this exact stream and conversation permits a resume.
for response in [
    #"{"type":"absent","text":"Chief timed out while detached.","stream":"\#(old)","session":"\#(sid)"}"#,
    #"{"type":"absent","reason":"upgrade","stream":"\#(next)","session":"\#(sid)"}"#,
    #"{"type":"absent","reason":"upgrade","stream":"\#(old)","session":"\#(next)"}"#,
    #"{"type":"error","text":"Incompatible Chief tab protocol."}"#
] {
    var calls = 0
    let stopped = ChiefChat { _, args in
        calls += 1
        precondition(calls <= 2 && args.first == "--reattach")
        return fixture(calls == 1 ? oldChat + "read -r request || exit 0" : "echo '\(response)'")
    }
    stopped.reattach(connection)
    try await eventually { stopped.ready }
    stopped.wake()
    try await eventually { !stopped.running }
    precondition(stopped.transcript.hasPrefix(before))
    if response.contains("error") { precondition(stopped.transcript.contains("Incompatible")) }
}

// An interrupted reset and an incompatible replacement must leave the complete chat visible.
var interrupted = [
    (discoverArgs, oldChat + "read -r request || exit 0"),
    (oldCursor, """
    echo '{"type":"attached","protocol":1,"stream":"\(old)"}'
    echo '{"type":"reset"}'
    echo '{"type":"user","text":"partial replay"}'
    echo '{"type":"ended","reason":"upgrade","session":"\(sid)","stream":"\(old)"}'
    """),
    (autoResume, #"echo '{"type":"attached","protocol":2,"stream":"unknown"}'"#)
]
let interruptedChat = ChiefChat { _, args in
    let (expected, script) = interrupted.removeFirst()
    precondition(args == expected + ["--keepalive"])
    return fixture(script)
}
interruptedChat.reattach(connection)
try await eventually { interruptedChat.ready }
interruptedChat.wake()
try await eventually { !interruptedChat.running }
precondition(interrupted.isEmpty && interruptedChat.transcript.hasPrefix(before + "\n\nIncompatible"))

// When the upgrade wins a simultaneous send, the user can still edit the unsent draft.
var race = [
    (discoverArgs, oldChat + """
    read -r request
    echo "$request" | grep -q 'unsent'
    echo '{"type":"ended","reason":"upgrade","session":"\(sid)","stream":"\(old)"}'
    """),
    (autoResume, nextHello + """
    echo '{"seq":1,"type":"ready","session":"\(sid)","plan":"Claude Pro"}'
    echo '{"type":"caught_up","through":1,"ready":true,"busy":false,"session":"\(sid)"}'
    read -r request
    echo "$request" | grep -q 'stop'
    echo '{"type":"ended","text":"Chief stopped."}'
    """)
]
let raced = ChiefChat { _, args in
    let (expected, script) = race.removeFirst()
    precondition(args == expected + ["--keepalive"])
    return fixture(script)
}
raced.reattach(connection)
try await eventually { raced.ready }
raced.draft = "unsent"
raced.submit()
try await eventually { race.isEmpty && raced.ready }
precondition(raced.draft == "unsent" && raced.transcript == before)
raced.requestStop()
try await eventually { !raced.running }

for script in [
    "exit 2",
    #"echo '{"type":"attached","protocol":1,"stream":"incomplete"}'"#,
    #"echo '{"type":"attached","protocol":2,"stream":"other"}'"#,
    oldChat + #"echo '{"seq":5,"type":"future_event"}'"#,
    oldChat + "echo 'malformed frame'"
] {
    var calls = 0
    let incompatible = ChiefChat { _, _ in
        calls += 1
        precondition(calls == 1)
        return fixture(script)
    }
    incompatible.reattach(connection)
    try await eventually { !incompatible.running }
    incompatible.wake()
    precondition(!incompatible.running && incompatible.transcript.contains("Incompatible Chief tab protocol"))
    if script.hasPrefix(oldChat) { precondition(incompatible.transcript.hasPrefix(before)) }
}
