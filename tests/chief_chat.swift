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
