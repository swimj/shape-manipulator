// Drive the same pipes and view model as the Chief tab without a window or a login.
let fixture = Process()
fixture.executableURL = URL(fileURLWithPath: "/bin/sh")
fixture.arguments = ["-c", #"""
set -e
echo '{"type":"ready","session":"session-one","plan":"Claude Pro"}'
read -r request
echo "$request" | grep -q 'first' || exit 1
printf '%s' '{"type":"text","text":"hel'
echo 'lo"}'
echo '{"type":"permission","id":"p1","tool":"Bash","text":"date","reason":"needs approval"}'
read -r answer
echo "$answer" | grep -q '"allow":false' || exit 2
echo "$answer" | grep -q 'p1' || exit 3
echo '{"type":"resolved","id":"p1"}'
echo '{"type":"end"}'
read -r request
echo "$request" | grep -q 'second' || exit 4
echo '{"type":"permission","id":"p2","tool":"Bash","text":"date","reason":"again"}'
read -r answer
echo "$answer" | grep -q '"allow":true' || exit 5
echo '{"type":"text","text":"approved"}'
read -r request
echo "$request" | grep -q 'interrupt' || exit 6
echo '{"type":"end"}'
read -r request || exit 0
exit 7
"""#]

@MainActor
func eventually(_ condition: () -> Bool) async throws {
    let deadline = ContinuousClock.now + .seconds(5)
    while !condition() {
        precondition(ContinuousClock.now < deadline, "Timed out waiting for chief")
        try await Task.sleep(for: .milliseconds(10))
    }
}

let chat = ChiefChat()
try chat.open(fixture)
try await eventually { chat.ready }
chat.draft = "first"
chat.submit()
try await eventually { chat.pending.first?.reason == "needs approval" }
precondition(chat.busy && chat.transcript.contains("hello"))
chat.answer(chat.pending[0], allow: false)
try await eventually { !chat.busy }
chat.draft = "second"
chat.submit()
try await eventually { chat.pending.first?.id == "p2" }
chat.answer(chat.pending[0], allow: true)
try await eventually { chat.transcript.contains("approved") }
chat.interrupt()
try await eventually { !chat.busy }
chat.reset()
try await eventually { !fixture.isRunning }
precondition(fixture.terminationStatus == 0 && !chat.running && chat.transcript.isEmpty && chat.session.isEmpty)
