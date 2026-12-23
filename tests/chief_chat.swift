// Flatten only in tests to compare complete screens across resets and upgrades.
extension ChiefChat {
    var screen: String {
        transcript.blocks.map { block in
            switch block.kind {
            case .notice: return block.text
            case .user: return "You\n" + block.text
            case .chief: return "Chief\n" + block.text
            case .tools: return block.toolSummary
            }
        }.joined(separator: "\n\n")
    }
}

// Exercise the real pipes and view model without a window, network or login.
func fixture(_ script: String) -> Process {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/bin/sh")
    process.arguments = ["-c", "set -e\n" + script]
    return process
}

@MainActor
func eventually(timeout: Duration = .seconds(8), _ condition: () -> Bool) async throws {
    let deadline = ContinuousClock.now + timeout
    while !condition() {
        precondition(ContinuousClock.now < deadline, "Timed out waiting for chief")
        try await Task.sleep(for: .milliseconds(10))
    }
}

let suite = "chief-chat-tests.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer { defaults.removePersistentDomain(forName: suite) }

let sid = "636cfe17-40c7-43d1-b047-a8c966b6bbed"
let connection = Connection(host: "mini", instance: "demo")

// Measure the shared SwiftUI transcript offscreen. Only the test needs the
// macOS 15 geometry readout. The app uses macOS 14 scroll APIs.
@available(macOS 15, *)
@MainActor
func checkTranscriptScroll() async throws {
    _ = NSApplication.shared
    let chat = ChiefChat(connection, defaults: defaults) { _, _ in fatalError("Unexpected relay") }
    let transcript = chat.transcript
    transcript.append(.chief, String(repeating: "Reply ", count: 12))
    var viewport = CGRect.zero
    var height: CGFloat = 0
    let host = NSHostingView(rootView: ChiefTranscriptView(chat: chat, transcript: transcript)
        .onScrollGeometryChange(for: ScrollGeometry.self) { $0 } action: { _, geometry in
            viewport = geometry.visibleRect
            height = geometry.contentSize.height
        })
    host.setFrameSize(CGSize(width: 400, height: 220))
    func waitForLayout(_ condition: () -> Bool) async throws {
        try await eventually {
            host.layoutSubtreeIfNeeded()
            return condition()
        }
    }
    var atBottom: Bool { abs(viewport.maxY - height) <= 1 }
    try await waitForLayout { height > 0 }
    let startHeight = height
    let lines = String(repeating: "A line of code.\n", count: 4)
    transcript.append(.chief, "\n\n```\n" + lines + "```")
    try await waitForLayout { height > startHeight }
    let list = String(repeating: "\n- " + String(repeating: "wrap ", count: 18), count: 4)
    let codeHeight = height
    transcript.append(.chief, "\n" + list)
    try await waitForLayout { height > codeHeight && atBottom }
    host.setFrameSize(CGSize(width: 330, height: 150))
    try await waitForLayout { viewport.height == 150 && atBottom }

    func findScroll(_ view: NSView) -> NSScrollView? {
        if let scroll = view as? NSScrollView { return scroll }
        for child in view.subviews {
            if let scroll = findScroll(child) { return scroll }
        }
        return nil
    }
    let scroll = findScroll(host)!
    func userScroll(gap: CGFloat) {
        // Without a window AppKit leaves the document frame empty. Supply
        // SwiftUI's measured size and simulate a user scroll on this clip.
        scroll.documentView!.setFrameSize(CGSize(width: viewport.width, height: height))
        scroll.contentView.scroll(to: CGPoint(x: 0, y: height - viewport.height - gap))
        NotificationCenter.default.post(name: NSScrollView.didLiveScrollNotification, object: scroll)
    }
    userScroll(gap: 60)
    try await waitForLayout { abs(height - viewport.maxY - 60) < 1 }
    let reading = viewport
    let before = height
    transcript.append(.chief, list)
    try await waitForLayout { height > before }
    precondition(viewport == reading && !atBottom)
    userScroll(gap: 0)
    try await waitForLayout { atBottom }
    let paused = height
    transcript.append(.chief, list)
    try await waitForLayout { height > paused && atBottom }
    for kind in [ChiefBlock.Kind.tools, .notice, .user] {
        let previous = height
        transcript.append(kind, "Next")
        try await waitForLayout { height != previous && atBottom }
    }
}
if #available(macOS 15, *) { try await checkTranscriptScroll() }

let absent = #"echo '{"type":"absent","running":false}'"#
let available = #"echo '{"type":"status","running":true,"attached":false,"if_detached":true}'"#
let first = fixture(#"""
echo '{"type":"attached","protocol":3,"stream":"stream-one"}'
echo '{"type":"caught_up","through":0,"ready":false,"busy":false}'
echo '{"seq":1,"type":"ready","session":"\#(sid)","plan":"Claude Pro"}'
read -r request
printf '%s' "$request" | grep -Fq '"text":" first\n\nsecond\n\nthird\n"'
echo '{"seq":2,"type":"user","text":"first"}'
printf '%s' '{"seq":3,"type":"text","text":"hel'
echo 'lo"}'
printf '%s' '{"seq":4,"type":"text","text":"incomplete'
"""#)
let reconnect = fixture(#"""
echo '{"type":"attached","protocol":3,"stream":"stream-one"}'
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
echo '{"type":"attached","protocol":3,"stream":"stream-one"}'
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
echo '{"type":"attached","protocol":3,"stream":"stream-one"}'
echo '{"type":"reset"}'
echo '{"type":"ready","session":"\#(sid)","plan":"Claude Pro"}'
echo '{"type":"user","text":"from history"}'
echo '{"type":"text","text":"fresh answer"}'
echo '{"type":"caught_up","through":5000,"ready":true,"busy":false}'
echo '{"seq":5001,"type":"end"}'
read -r request
echo "$request" | grep -q 'stop'
echo '{"type":"ended","text":"Chief host stopped."}'
"""#)
let resume = fixture(#"""
echo '{"type":"attached","protocol":3,"stream":"stream-two"}'
echo '{"type":"caught_up","through":0,"ready":false,"busy":false}'
echo '{"seq":1,"type":"ready","session":"\#(sid)","plan":"Claude Pro"}'
echo '{"type":"taken_over","text":"Another client took over."}'
"""#)

func relayArgs(_ args: [String]) -> [String] {
    args == ["--status"] ? args : args + ["--keepalive"]
}

var attempts: [([String], Process)] = [
    (["--reattach", "--after", "0"], fixture(absent)),
    (["--status"], fixture(#"echo '{"type":"status","running":false}'"#)),
    (["--attach"], first),
    (["--status"], fixture(available)),
    (["--reattach", "--after", "3", "--stream", "stream-one", "--if-detached"], reconnect),
    (["--status"], fixture(available)),
    (["--reattach", "--after", "9", "--stream", "stream-one", "--if-detached"], wake),
    (["--reattach", "--after", "12", "--stream", "stream-one"], reset),
    (["--attach", "--resume", sid], resume)
]
let chat = ChiefChat(connection, defaults: defaults) { target, args in
    let (expected, proc) = attempts.removeFirst()
    precondition(target == connection && args == relayArgs(expected), "Unexpected relay \(args)")
    return proc
}
chat.reattach()
precondition(chat.stateLabel == "Connecting…")
try await eventually { !chat.running }
precondition(chat.noConversation && !first.isRunning && attempts.first?.0 == ["--attach"])
chat.startNewConversation()
try await eventually { chat.ready }
precondition(chat.stateLabel == "Ready")
precondition(defaults.string(forKey: connection.chiefSessionKey) == sid)

// Exercise the composer without a window or the user's clipboard.
@MainActor
func checkComposer(_ chat: ChiefChat) {
    _ = NSApplication.shared
    let host = NSHostingView(rootView: ChiefComposer(chat: chat, heightLimit: 300).frame(width: 360))
    func findEditor(_ view: NSView) -> ChiefDraftView? {
        if let editor = view as? ChiefDraftView { return editor }
        for child in view.subviews {
            if let editor = findEditor(child) { return editor }
        }
        return nil
    }
    host.setFrameSize(host.fittingSize)
    host.layoutSubtreeIfNeeded()
    let editor = findEditor(host)!
    let scroll = editor.enclosingScrollView!
    func height() -> CGFloat {
        host.layoutSubtreeIfNeeded()
        return scroll.contentSize.height
    }
    let line = height()
    func replace(_ text: String) {
        editor.selectAll(nil)
        editor.insertText(text, replacementRange: editor.selectedRange())
    }
    func pressReturn(_ flags: NSEvent.ModifierFlags = []) {
        let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags,
                                     timestamp: 0, windowNumber: 0, context: nil, characters: "\r",
                                     charactersIgnoringModifiers: "\r", isARepeat: false, keyCode: UInt16(kVK_Return))!
        editor.keyDown(with: event)
    }
    replace("  \n ")
    pressReturn()
    precondition(!chat.busy && chat.draft == "  \n ")

    replace("a")
    editor.setMarkedText("候", selectedRange: NSRange(location: 1, length: 0),
                         replacementRange: editor.selectedRange())
    precondition(editor.hasMarkedText())
    pressReturn()
    precondition(!chat.busy)
    editor.unmarkText()

    replace("ab")
    editor.setSelectedRange(NSRange(location: 1, length: 0))
    pressReturn(.shift)
    pressReturn(.option)
    precondition(chat.draft == "a\n\nb" && !chat.busy)
    precondition(height() == 3 * line)
    replace(String(repeating: "x", count: 100))
    precondition(height() > line)
    for count in [5, 6, 15, 30] {
        replace(String(repeating: "x\n", count: count - 1))
        let actual = height()
        precondition(actual == CGFloat(min(count, 15)) * line, "Expected \(count) lines up to cap, got \(actual)")
    }
    precondition(editor.frame.height > scroll.contentSize.height)
    host.rootView = ChiefComposer(chat: chat, heightLimit: 8 * line).frame(width: 360)
    precondition(height() == 8 * line)

    let paragraphs = " first\n\nsecond\n\nthird\n"
    let pasteboard = NSPasteboard.withUniqueName()
    defer { pasteboard.releaseGlobally() }
    pasteboard.declareTypes([.string], owner: nil)
    if pasteboard.setString(paragraphs, forType: .string) {
        editor.selectAll(nil)
        precondition(editor.readSelection(from: pasteboard, type: .string))
    } else {
        // Sandboxed checks may have no pasteboard service.
        print("Pasteboard unavailable. Checking multiline insertion directly.")
        replace(paragraphs)
    }
    precondition(chat.draft == paragraphs)
    pressReturn()
    precondition(height() == line && editor.string.isEmpty)
    precondition(chat.busy && chat.draft.isEmpty)
    replace("next")
    pressReturn()
    precondition(chat.draft == "next")
}
checkComposer(chat)

precondition(chat.stateLabel == "Working…")
try await eventually { chat.ready && chat.pending.first?.reason == "needs approval" }
precondition(chat.busy && chat.screen == "Connected · Claude Pro\n\nYou\nfirst\n\nChief\nhello again")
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
try await eventually { chat.screen.contains("approved") }
chat.interrupt()
try await eventually { !chat.busy }
chat.detach()
try await eventually { !wake.isRunning && !reconnect.isRunning }
precondition(wake.terminationStatus == 0 && reconnect.terminationStatus == 0 && !chat.running)
chat.reattach()
try await eventually { chat.ready }
precondition(chat.screen.contains("fresh answer") && !chat.screen.contains("approved"))
chat.requestStop()
precondition(chat.stateLabel == "Stopping…")
try await eventually { !chat.running }
precondition(chat.screen.contains("Chief host stopped.") && chat.session == sid)
precondition(chat.stateLabel.hasPrefix("Stopped"))
chat.wake()
chat.activate()
chat.reattach()
try await eventually { chat.takenOver && !chat.running }
chat.wake()
precondition(chat.screen.contains("took over") && attempts.isEmpty && chat.session == sid)
// A live handover and one discovered after sleep both start from this same screen.
let old = "4846f0ef-a35a-4f6e-9755-1a73fbcc9b5f"
let next = "a5730ef1-6c5e-431e-8721-179db00951d6"
let before = "Connected · Claude Pro\n\nYou\nfirst\n\nChief\nold answer"
let after = before + "\n\nYou\nsecond\n\nChief\nnew answer"
let oldChat = """
echo '{"type":"attached","protocol":3,"stream":"\(old)"}'
echo '{"seq":1,"type":"ready","session":"\(sid)","plan":"Claude Pro"}'
echo '{"seq":2,"type":"user","text":"first"}'
echo '{"seq":3,"type":"text","text":"old answer"}'
echo '{"seq":4,"type":"end"}'
echo '{"type":"caught_up","through":4,"ready":true,"busy":false,"session":"\(sid)"}'

"""
let nextHello = """
echo '{"type":"attached","protocol":3,"stream":"\(next)","continued_from":"\(old)","session":"\(sid)"}'

"""
let oldCursor = ["--reattach", "--after", "4", "--stream", old]
let upgradeAbsent = #"echo '{"type":"absent","reason":"upgrade","session":"\#(sid)","stream":"\#(old)"}'"#
let upgradeEnd = #"echo '{"type":"ended","reason":"upgrade","session":"\#(sid)","stream":"\#(old)"}'"#
let resumable = #"echo '{"type":"status","running":false,"deliberate_stop":false,"session":"\#(sid)","stream":"\#(old)"}'"#
let guardedResume = ["--attach", "--resume", sid, "--stream", old]
let discoverArgs = ["--reattach", "--after", "0"]

// A new model uses the ID saved by ready, even with a different end record
// and a newer terminal transcript advertised by an older mini.
let ordinaryResume = ["--attach", "--resume", sid]
let stopped = #"{"type":"status","running":false,"session":"\#(sid)","latest_session":"\#(next)"}"#
for (response, expected) in [
    (#"{"type":"status","running":false,"session":"\#(next)","latest_session":"\#(old)"}"#, ordinaryResume),
    (stopped, ordinaryResume),
    (#"{"type":"status","running":true,"session":"\#(sid)"}"#, discoverArgs)
] {
    var steps = [(discoverArgs, absent), (["--status"], "echo '\(response)'"),
                 (expected, oldChat + "read -r request || exit 0")]
    let opened = ChiefChat(connection, defaults: defaults) { _, args in
        let (expected, script) = steps.removeFirst()
        precondition(args == relayArgs(expected), "Expected \(expected), got \(args)")
        return fixture(script)
    }
    opened.reattach()
    try await eventually { opened.ready }
    precondition(steps.isEmpty && opened.session == sid && opened.screen == before)
    opened.detach()
    defaults.removeObject(forKey: connection.chiefSessionKey)
}

// An older mini's latest terminal transcript is never a hosted conversation.
var noHost = [(discoverArgs, absent),
              (["--status"], #"echo '{"type":"status","running":false,"latest_session":"\#(next)"}'"#)]
let unstarted = ChiefChat(connection, defaults: defaults) { _, args in
    let (expected, script) = noHost.removeFirst()
    precondition(args == relayArgs(expected), "Expected \(expected), got \(args)")
    return fixture(script)
}
unstarted.reattach()
try await eventually { !unstarted.running }
precondition(noHost.isEmpty && unstarted.noConversation && unstarted.session == nil)

// Resume into an empty chat view. The back cursor survives a live reply, a lost
// page, an upgrade with a larger transcript, and a reset of the new stream.
func expectHistory(_ before: Int) -> String {
    """
    read -r request
    echo "$request" | grep -q '"type":"history"'
    echo "$request" | grep -q '"before":\(before)[,}]'

    """
}
let resumedHello = """
echo '{"type":"attached","protocol":3,"stream":"\(old)","session":"\(sid)"}'

"""
let liveCursor = ["--reattach", "--after", "5", "--stream", old]
var pages = [
    (discoverArgs, absent),
    (["--status"], "echo '\(stopped)'"),
    (ordinaryResume, resumedHello + """
    echo '{"type":"caught_up","through":0,"ready":false,"busy":false}'
    echo '{"seq":1,"type":"ready","session":"\(sid)","before":900}'
    \(expectHistory(900))
    echo '{"type":"history","before":900,"next_before":800,"frames":[]}'
    \(expectHistory(800))
    echo '{"type":"history","before":800,"next_before":500,"frames":[{"type":"user","text":"old question"},{"type":"tool","tool":"Read"},{"type":"tool","tool":"Grep"},{"type":"text","text":"old answer"}]}'
    \(expectHistory(500))
    read -r request
    echo "$request" | grep -q 'live'
    echo '{"seq":2,"type":"user","text":"live"}'
    echo '{"seq":3,"type":"text","text":"still "}'
    echo '{"type":"history","before":500,"next_before":200,"frames":[{"type":"user","text":"earlier"}]}'
    echo '{"seq":4,"type":"text","text":"streaming"}'
    echo '{"seq":5,"type":"end"}'
    \(expectHistory(200))
    printf '%s' '{"type":"history","before":200,"next_before":0,"frames":[{"type":"user","text":"partial'
    read -r request || exit 0
    """),
    (["--status"], available),
    (liveCursor + ["--if-detached"], resumedHello + """
    echo '{"type":"caught_up","through":5,"ready":true,"busy":false,"session":"\(sid)"}'
    \(expectHistory(200))
    echo '{"type":"history","before":200,"next_before":100,"frames":[{"type":"text","text":"older"}]}'
    \(upgradeEnd)
    """),
    (["--status"], "echo '\(stopped)'"),
    (liveCursor, upgradeAbsent),
    (guardedResume, nextHello + """
    echo '{"seq":1,"type":"ready","session":"\(sid)","before":1500}'
    echo '{"type":"caught_up","through":1,"ready":true,"busy":false,"session":"\(sid)"}'
    \(expectHistory(100))
    echo '{"type":"history","before":100,"next_before":0,"frames":[{"type":"user","text":"oldest"}]}'
    read -r request || exit 0
    """),
    (["--status"], available),
    (["--reattach", "--after", "1", "--stream", next, "--if-detached"], nextHello + """
    echo '{"type":"reset"}'
    echo '{"type":"ready","session":"\(sid)","before":1500}'
    echo '{"type":"user","text":"after upgrade"}'
    echo '{"type":"caught_up","through":3000,"ready":true,"busy":true,"session":"\(sid)"}'
    read -r request || exit 0
    """)
]
let paged = ChiefChat(connection, defaults: defaults) { _, args in
    let (expected, script) = pages.removeFirst()
    precondition(args == relayArgs(expected), "Unexpected history relay \(args)")
    return fixture(script)
}
paged.reattach()
try await eventually { paged.ready && paged.screen.contains("old answer") }
let recent = "You\nold question\n\n2 tools · Read, Grep\n\nChief\nold answer\n\nConnected · Claude"
precondition(!paged.busy && paged.screen == recent && paged.hasEarlier && !paged.loadingHistory)
let recentBlocks = paged.transcript.blocks
paged.loadEarlier()
paged.loadEarlier() // Reaching the top twice cannot queue a second request.
paged.draft = "live"
paged.submit()
try await eventually { !paged.busy && paged.screen.contains("still streaming") }
let live = "You\nearlier\n\n" + recent + "\n\nYou\nlive\n\nChief\nstill streaming"
precondition(paged.screen == live && paged.transcript.blocks[1] === recentBlocks.first)
paged.loadEarlier()
precondition(paged.loadingHistory)
paged.sleep()
paged.wake()
try await eventually { !paged.running }
let older = "Chief\nolder\n\n" + live
precondition(paged.screen == older)
paged.reattach()
try await eventually { paged.ready && pages.count == 2 }
precondition(paged.screen == older && !paged.loadingHistory)
paged.loadEarlier()
try await eventually { !paged.hasEarlier }
let all = "You\noldest\n\n" + older
precondition(paged.screen == all)
paged.wake()
try await eventually { paged.ready }
precondition(pages.isEmpty && !paged.hasEarlier && paged.screen == all + "\n\nYou\nafter upgrade")
paged.detach()

// The Mac app waits for replay from the chief host before deciding whether to request history.
let replayed = ChiefChat(connection, defaults: defaults) { _, args in
    precondition(args == relayArgs(discoverArgs))
    return fixture(resumedHello + """
    echo '{"seq":1,"type":"ready","session":"\(sid)","before":100}'
    echo '{"seq":2,"type":"user","text":"already here"}'
    echo '{"type":"caught_up","through":2,"ready":true,"busy":true,"session":"\(sid)"}'
    read -r request || exit 0
    """)
}
replayed.reattach()
try await eventually { replayed.ready }
precondition(!replayed.loadingHistory && replayed.hasEarlier && replayed.screen == "Connected · Claude\n\nYou\nalready here")
replayed.detach()
defaults.removeObject(forKey: connection.chiefSessionKey)

// The previous chief host can exit before the Mac app receives any of its turns.
var emptyUpgrade = [
    (discoverArgs, resumedHello + """
    echo '{"seq":1,"type":"ready","session":"\(sid)"}'
    echo '{"type":"caught_up","through":1,"ready":true,"busy":false,"session":"\(sid)"}'
    echo '{"type":"ended","reason":"upgrade","session":"\(sid)","stream":"\(old)"}'
    """),
    (["--status"], "echo '\(stopped)'"),
    (["--reattach", "--after", "1", "--stream", old], upgradeAbsent),
    (guardedResume, nextHello + """
    echo '{"seq":1,"type":"ready","session":"\(sid)","before":100}'
    echo '{"type":"caught_up","through":1,"ready":true,"busy":false,"session":"\(sid)"}'
    \(expectHistory(100))
    echo '{"type":"history","before":100,"next_before":0,"frames":[{"type":"text","text":"while away"}]}'
    read -r request || exit 0
    """)
]
let empty = ChiefChat(connection, defaults: defaults) { _, args in
    let (expected, script) = emptyUpgrade.removeFirst()
    precondition(args == relayArgs(expected), "Expected \(expected), got \(args)")
    return fixture(script)
}
empty.reattach()
try await eventually { !empty.running }
empty.reattach()
try await eventually { empty.ready && empty.screen.contains("while away") }
precondition(empty.screen == "Chief\nwhile away\n\nConnected · Claude")
empty.detach()
defaults.removeObject(forKey: connection.chiefSessionKey)

// A corrupt preference is missing. Save the host's ID even when only
// attached or caught_up supplies it, including after a confirmed fresh start.
defaults.set("bad", forKey: connection.chiefSessionKey)
var freshSteps = [
    (discoverArgs, absent),
    (["--status"], "echo '\(stopped)'"),
    (ordinaryResume, """
    echo '{"type":"attached","protocol":3,"stream":"\(old)","session":"\(sid)"}'
    echo '{"type":"caught_up","through":0,"ready":true,"busy":false}'
    echo '{"type":"ended"}'
    """),
    (["--attach"], """
    echo '{"type":"attached","protocol":3,"stream":"\(next)"}'
    echo '{"type":"caught_up","through":0,"ready":true,"busy":false,"session":"\(next)"}'
    echo '{"type":"ended"}'
    """)
]
let fresh = ChiefChat(connection, defaults: defaults) { _, args in
    let (expected, script) = freshSteps.removeFirst()
    precondition(args == relayArgs(expected), "Expected \(expected), got \(args)")
    return fixture(script)
}
fresh.reattach()
try await eventually { !fresh.running }
precondition(defaults.string(forKey: connection.chiefSessionKey) == sid)
fresh.startNewConversation()
try await eventually { !fresh.running }
precondition(freshSteps.isEmpty && defaults.string(forKey: connection.chiefSessionKey) == next)
defaults.removeObject(forKey: connection.chiefSessionKey)

// Never present a different conversation as the one requested.
var mismatch = [
    (discoverArgs, absent),
    (["--status"], #"echo '{"type":"status","running":false,"session":"\#(sid)"}'"#),
    (ordinaryResume, #"echo '{"type":"attached","protocol":3,"stream":"\#(old)","session":"\#(next)"}'"#)
]
let rejected = ChiefChat(connection, defaults: defaults) { _, args in
    let (expected, script) = mismatch.removeFirst()
    precondition(args == relayArgs(expected), "Expected \(expected), got \(args)")
    return fixture(script)
}
rejected.reattach()
try await eventually { !rejected.running }
precondition(mismatch.isEmpty && rejected.screen.contains("Incompatible") && rejected.session == nil)

// Reopening after idle expiry is an open, unlike a transport retry.
var expiredSteps = [
    (discoverArgs, oldChat + "read -r request || exit 0"),
    (oldCursor, #"echo '{"type":"absent","stream":"\#(old)","session":"\#(sid)"}'"#),
    (["--status"], #"echo '{"type":"status","running":false}'"#),
    (ordinaryResume, #"echo '{"type":"error","text":"Cannot open \#(sid)."}'"#),
    (["--attach"], oldChat + "read -r request || exit 0")
]
let expired = ChiefChat(connection, defaults: defaults) { _, args in
    let (expected, script) = expiredSteps.removeFirst()
    precondition(args == relayArgs(expected), "Expected \(expected), got \(args)")
    return fixture(script)
}
expired.reattach()
try await eventually { expired.ready }
expired.detach()
expired.reattach()
try await eventually { !expired.running }
precondition(expiredSteps.count == 1 && expired.screen.contains("Cannot open") && !expired.screen.contains(sid))
expired.startNewConversation()
try await eventually { expired.ready }
precondition(expiredSteps.isEmpty)
expired.detach()

defaults.removeObject(forKey: connection.chiefSessionKey)
// Missing or malformed status is not evidence that a project has no history.
for script in ["exit 1", #"echo '{"type":"status","running":false,"session":"bad"}'"#] {
    var steps = [(discoverArgs, absent), (["--status"], script)]
    let failed = ChiefChat(connection, defaults: defaults) { _, args in
        let (expected, script) = steps.removeFirst()
        precondition(args == relayArgs(expected), "Expected \(expected), got \(args)")
        return fixture(script)
    }
    failed.reattach()
    try await eventually { steps.isEmpty }
    if script == "exit 1" {
        try await Task.sleep(for: .milliseconds(100))
        precondition(!failed.ready && !failed.noConversation)
        failed.detach()
    } else {
        try await eventually { !failed.running }
        precondition(!failed.screen.isEmpty)
    }
}

// Foreground reload and wake both resume automatically. Only a witnessed
// end allows retaining the prefix across an upgrade.
for asleep in [false, true] {
    var steps = [(discoverArgs, oldChat + (asleep ? "read -r request || exit 0" : upgradeEnd))]
    steps.append((["--status"], resumable))

    let history = asleep ? expectHistory(100) + """
    echo '{"type":"history","before":100,"next_before":0,"frames":[{"type":"user","text":"first"},{"type":"text","text":"old answer"}]}'

    """ : ""
    steps.append((guardedResume + ["--if-detached"], nextHello + """
    echo '{"type":"caught_up","through":0,"ready":false,"busy":false,"session":"\(sid)"}'
    echo '{"seq":1,"type":"ready","session":"\(sid)","plan":"Claude Pro","before":100}'
    \(history)
    read -r request
    echo "$request" | grep -q 'second'
    echo '{"seq":2,"type":"user","text":"second"}'
    echo '{"seq":3,"type":"init","apiKeySource":"none"}'
    echo '{"seq":4,"type":"text","text":"new answer"}'
    echo '{"seq":5,"type":"end"}'
    read -r request || exit 0
    """))
    steps.append((["--status"], available))
    steps.append((["--reattach", "--after", "5", "--stream", next, "--if-detached"], nextHello + """
    echo '{"type":"reset"}'
    echo '{"type":"ready","session":"\(sid)","plan":"Claude Pro","before":100}'
    echo '{"type":"user","text":"second"}'
    echo '{"type":"text","text":"new answer"}'
    echo '{"type":"end"}'
    echo '{"type":"caught_up","through":3000,"ready":true,"busy":false,"session":"\(sid)"}'
    read -r request
    echo "$request" | grep -q 'stop'
    echo '{"type":"ended","text":"Chief host stopped.","stream":"\(next)","session":"\(sid)"}'
    """))
    let upgraded = ChiefChat(connection, defaults: defaults) { _, args in
        let (expected, script) = steps.removeFirst()
        precondition(args == relayArgs(expected), "Unexpected relay \(args)")
        return fixture(script)
    }
    upgraded.reattach()
    if asleep {
        try await eventually { upgraded.ready }
        upgraded.sleep()
        upgraded.wake()
    }
    try await eventually { steps.count == 2 && upgraded.ready }
    let prefix = asleep ? "You\nfirst\n\nChief\nold answer\n\nConnected · Claude Pro" : before
    let expected = prefix + "\n\nYou\nsecond\n\nChief\nnew answer"
    precondition(upgraded.screen == prefix && upgraded.session == sid)
    upgraded.draft = "second"
    upgraded.submit()
    try await eventually { !upgraded.busy }
    precondition(upgraded.screen == expected)
    upgraded.wake()
    try await eventually { upgraded.ready }
    precondition(upgraded.screen == expected)
    upgraded.requestStop()
    try await eventually { !upgraded.running }
    precondition(steps.isEmpty && upgraded.screen == expected + "\n\nChief host stopped.")
}

// Only the upgrade marker for this exact stream and conversation permits a resume.
for response in [
    #"{"type":"absent","text":"Chief host timed out while detached.","stream":"\#(old)","session":"\#(sid)"}"#,
    #"{"type":"absent","reason":"upgrade","stream":"\#(next)","session":"\#(sid)"}"#,
    #"{"type":"absent","reason":"upgrade","stream":"\#(old)","session":"\#(next)"}"#,
    #"{"type":"error","text":"Incompatible chief host protocol."}"#
] {
    var calls = 0
    let stopped = ChiefChat(connection, defaults: defaults) { _, args in
        if args == ["--status"] { return fixture(available) }
        calls += 1
        precondition(calls <= 2 && args.first == "--reattach")
        return fixture(calls == 1 ? oldChat + "read -r request || exit 0" : "echo '\(response)'")
    }
    stopped.reattach()
    try await eventually { stopped.ready }
    stopped.wake()
    try await eventually { !stopped.running }
    precondition(stopped.screen.hasPrefix(before))
    if response.contains("error") { precondition(stopped.screen.contains("Incompatible")) }
}

// An interrupted reset and an incompatible replacement must leave the complete chat visible.
var interrupted = [
    (discoverArgs, oldChat + "read -r request || exit 0"),
    (["--status"], available),
    (oldCursor + ["--if-detached"], """
    echo '{"type":"attached","protocol":3,"stream":"\(old)"}'
    echo '{"type":"reset"}'
    echo '{"type":"user","text":"partial replay"}'
    echo '{"type":"ended","reason":"upgrade","session":"\(sid)","stream":"\(old)"}'
    """),
    (oldCursor, upgradeAbsent),
    (guardedResume, #"echo '{"type":"attached","protocol":3,"stream":"unknown"}'"#)
]
let interruptedChat = ChiefChat(connection, defaults: defaults) { _, args in
    let (expected, script) = interrupted.removeFirst()
    precondition(args == relayArgs(expected), "Expected \(expected), got \(args)")
    return fixture(script)
}
interruptedChat.reattach()
try await eventually { interruptedChat.ready }
interruptedChat.wake()
try await eventually { !interruptedChat.running }
precondition(interruptedChat.screen == before)
interruptedChat.reattach()
try await eventually { !interruptedChat.running }
precondition(interrupted.isEmpty && interruptedChat.screen.hasPrefix(before + "\n\nIncompatible"))

// When the upgrade wins a simultaneous send, the user can still edit the unsent draft.
var race = [
    (discoverArgs, oldChat + """
    read -r request
    echo "$request" | grep -q 'unsent'
    echo '{"type":"ended","reason":"upgrade","session":"\(sid)","stream":"\(old)"}'
    """),
    (["--status"], "echo '\(stopped)'"),
    (oldCursor, upgradeAbsent),
    (guardedResume, nextHello + """
    echo '{"seq":1,"type":"ready","session":"\(sid)","plan":"Claude Pro"}'
    echo '{"type":"caught_up","through":1,"ready":true,"busy":false,"session":"\(sid)"}'
    read -r request
    echo "$request" | grep -q 'stop'
    echo '{"type":"ended","text":"Chief host stopped."}'
    """)
]
let raced = ChiefChat(connection, defaults: defaults) { _, args in
    let (expected, script) = race.removeFirst()
    precondition(args == relayArgs(expected))
    return fixture(script)
}
raced.reattach()
try await eventually { raced.ready }
raced.draft = "unsent"
raced.submit()
try await eventually { !raced.running }
precondition(raced.attachmentError?.contains("uncertain") == true)
raced.reattach()
try await eventually { race.isEmpty && raced.ready }
precondition(raced.draft == "unsent" && raced.screen == before)
raced.requestStop()
try await eventually { !raced.running }

for script in [
    "exit 2",
    #"echo '{"type":"attached","stream":"unversioned"}'"#,
    #"echo '{"type":"attached","protocol":1,"stream":"old"}'"#,
    #"echo '{"type":"attached","protocol":3,"stream":"incomplete"}'"#,
    #"echo '{"type":"attached","protocol":2,"stream":"other"}'"#,
    oldChat + #"echo '{"seq":5,"type":"future_event"}'"#,
    oldChat + #"echo '{"seq":5,"type":"text"}'"#,
    oldChat + #"echo '{"seq":5,"type":"tool","tool":7}'"#,
    oldChat + #"echo '{"seq":6,"type":"text","text":"gap"}'"#,
    oldChat + #"echo '{"type":"history","before":1,"next_before":0,"frames":[]}'"#,
    oldChat + "echo 'malformed frame'"
] {
    var calls = 0
    let incompatible = ChiefChat(connection, defaults: defaults) { _, _ in
        calls += 1
        precondition(calls == 1)
        return fixture(script)
    }
    incompatible.reattach()
    try await eventually { !incompatible.running }
    incompatible.wake()
    precondition(!incompatible.running && incompatible.screen.contains("Incompatible chief host protocol"))
    if script.hasPrefix(oldChat) { precondition(incompatible.screen.hasPrefix(before)) }
}

// A project change and a tab change both destroy the view, but keep the model and cursor.
let other = Connection(host: connection.host, instance: "another")
let elsewhere = Connection(host: "second-mini", instance: connection.instance)
let tools = """
echo '{"type":"attached","protocol":3,"stream":"\(old)"}'
echo '{"seq":5,"type":"tool","tool":"mcp__sm__packet_get"}'
echo '{"seq":6,"type":"tool","tool":"mcp__sm__packet_get"}'
echo '{"type":"caught_up","through":6,"session":"\(sid)","ready":true,"busy":true}'
"""
let more = """
echo '{"type":"attached","protocol":3,"stream":"\(old)"}'
echo '{"seq":7,"type":"tool","tool":"mcp__sm__packet_get"}'
echo '{"seq":8,"type":"end"}'
echo '{"seq":9,"type":"tool","tool":"Read"}'
echo '{"seq":10,"type":"text","text":"**bold"}'
echo '{"seq":11,"type":"text","text":"** and `code`"}'
echo '{"type":"caught_up","through":11,"session":"\(sid)","ready":true,"busy":true}'
"""
let another = """
echo '{"type":"attached","protocol":3,"stream":"\(next)"}'
echo '{"seq":1,"type":"ready","session":"\(next)","plan":"Claude Pro"}'
echo '{"type":"caught_up","through":1,"session":"\(next)","ready":true,"busy":false}'
"""
var switches = [
    (connection, discoverArgs, oldChat),
    (other, discoverArgs, another),
    (connection, oldCursor, tools),
    (connection, ["--reattach", "--after", "6", "--stream", old], more),
    (connection, ["--reattach", "--after", "11", "--stream", old], #"echo '{"type":"absent","running":false}'"#),
    (connection, discoverArgs, another)
]
let chats = ChiefChats(defaults: defaults) { target, args in
    let (expectedTarget, expectedArgs, script) = switches.removeFirst()
    precondition(target == expectedTarget && args == expectedArgs + ["--keepalive"])
    return fixture(script + "\nread -r request || exit 0")
}
// Fetching the model for a hidden chat never starts a relay.
let pendingConnections = switches.count
let a = chats.chat(for: connection)
_ = chats.chat(for: other)
_ = chats.chat(for: connection)
precondition(!a.running && switches.count == pendingConnections)
a.reattach()
try await eventually { a.ready }
a.draft = "keep this"
let original = a.transcript.blocks
a.transcript.readingBlock = original[1].id
a.detach()
let b = chats.chat(for: other)
b.reattach()
try await eventually { b.ready }
precondition(b.session == next && b.draft.isEmpty && !a.running)
precondition(chats.chat(for: elsewhere).transcript.blocks.isEmpty)
precondition(defaults.string(forKey: connection.chiefSessionKey) == sid)
precondition(defaults.string(forKey: other.chiefSessionKey) == next)
precondition(defaults.string(forKey: elsewhere.chiefSessionKey) == nil)
b.detach()
let returned = chats.chat(for: connection)
precondition(returned === a && returned.screen == before && returned.session == sid && returned.draft == "keep this")
precondition(returned.transcript.readingBlock == original[1].id)
returned.reattach()
try await eventually { returned.ready }
let group = returned.transcript.blocks.last!
precondition(group.tools.count == 2)
returned.detach()
returned.reattach()
precondition(returned.transcript.blocks.last === group)
try await eventually { returned.ready }
let blocks = returned.transcript.blocks
precondition(blocks.count == 6 && zip(original, blocks).allSatisfy { $0 === $1 })
precondition(blocks[3] === group && group.toolSummary == "3 tools · packet_get ×3")
precondition(group.tools == Array(repeating: "mcp__sm__packet_get", count: 3))
precondition(blocks[4].tools == ["Read"] && blocks[5].text == "**bold** and `code`")
precondition(chats.chat(for: other).session == next && !b.running)
// A live unrelated replacement rejects the stale cursor. Discover without starting a host.
returned.detach()
returned.reattach()
try await eventually { returned.ready }
precondition(switches.isEmpty && returned.session == next && returned.transcript.blocks.count == 1)
returned.detach()

let formatted = Markdown(blocks[5].text + "\n\n- one\n- [two](https://example.org)\n\n" +
                         "```swift\nlet n = 1\n```")
precondition(formatted.blocks.count == 4)
let spans = formatted.blocks[0].text.runs
precondition(spans.contains { $0.inlinePresentationIntent?.contains(.stronglyEmphasized) == true })
precondition(spans.contains { $0.inlinePresentationIntent?.contains(.code) == true })
precondition(formatted.blocks[1].marker == "•" && formatted.blocks[2].marker == "•")
precondition(formatted.blocks[2].text.runs.first?.link?.host == "example.org")
precondition(formatted.blocks[3].code && String(formatted.blocks[3].text.characters) == "let n = 1")

// Exercise AppKit's paste/drop entry point even without a pasteboard service.
@MainActor
private func pasteIntoComposer(_ chat: ChiefChat, _ items: [NSPasteboardItem]) {
    let host = NSHostingView(rootView: ChiefComposer(chat: chat, heightLimit: 300).frame(width: 360))
    host.setFrameSize(host.fittingSize)
    host.layoutSubtreeIfNeeded()
    func find(_ view: NSView) -> ChiefDraftView? {
        if let editor = view as? ChiefDraftView { return editor }
        for child in view.subviews {
            if let editor = find(child) { return editor }
        }
        return nil
    }
    let editor = find(host)!
    guard let type = items.first!.types.first else { fatalError("No item types") }
    precondition(editor.readablePasteboardTypes.contains(type))
    precondition(editor.acceptableDragTypes.contains(type))
    let board = NSPasteboard.withUniqueName()
    defer { board.releaseGlobally() }
    if board.writeObjects(items) {
        precondition(editor.readSelection(from: board, type: type))
    } else {
        precondition(editor.readAttachments(items))
    }
}

@MainActor
func checkAttachments() async throws {
    let folder = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: folder) }
    let note = folder.appending(path: "my note.md")
    try Data("hello".utf8).write(to: note)
    let huge = folder.appending(path: "huge.txt")
    try Data(count: ChiefAttachment.fileLimit + 1).write(to: huge)
    let image = NSImage(size: NSSize(width: 16, height: 16), flipped: false) { bounds in
        NSColor.orange.drawSwatch(in: bounds)
        return true
    }
    let png = NSBitmapImageRep(data: image.tiffRepresentation!)!.representation(using: .png, properties: [:])!
    let process = fixture(oldChat + """
    read -r header
    echo "$header" | grep -q '"type":"upload"'
    echo "$header" | grep -q '"text":""'
    echo "$header" | grep -q 'my note.md'
    test "$(dd bs=1 count=5 2>/dev/null)" = hello
    echo '{"seq":5,"type":"user","text":"my note.md"}'
    echo '{"seq":6,"type":"end"}'
    read -r header
    echo "$header" | grep -q 'picture'
    echo "$header" | grep -q 'Pasted image.png'
    dd bs=1 count=\(png.count) 2>/dev/null | base64 | grep -Fq '\(png.base64EncodedString())'
    echo '{"seq":7,"type":"error","busy":false,"text":"Cannot open these attachments."}'
    read -r request || exit 0
    """)
    let chat = ChiefChat(connection, defaults: defaults) { _, _ in process }
    chat.reattach()
    try await eventually { chat.ready }
    chat.attach([.file(huge)])
    try await eventually { !chat.preparing }
    precondition(!chat.canSubmit && chat.attachmentError?.contains("10 MiB") == true)
    chat.attach(Array(repeating: .file(note), count: 11))
    precondition(chat.attachmentError?.contains("10 files") == true)
    let full = Data(count: ChiefAttachment.fileLimit)
    chat.attach([.image(full, .png), .image(full, .png), .file(note)])
    try await eventually { !chat.preparing }
    precondition(chat.attachments.isEmpty && chat.attachmentError?.contains("20 MiB") == true)

    let files = (0..<2).map { _ in
        let file = NSPasteboardItem()
        file.setString(note.absoluteString, forType: .fileURL)
        file.setString("wrong representation", forType: .string)
        return file
    }
    pasteIntoComposer(chat, files)
    try await eventually { !chat.preparing }
    precondition(chat.attachments.count == 2 && chat.draft.isEmpty && chat.attachmentError == nil)
    chat.removeAttachment(chat.attachments[0].id)
    try FileManager.default.removeItem(at: note)
    precondition(chat.attachments.count == 1 && chat.canSubmit)
    chat.submit()
    precondition(chat.uploading && !chat.canSubmit)
    chat.discuss("A question during upload")
    try await eventually { !chat.busy && chat.screen.contains("my note.md") }
    precondition(chat.attachments.isEmpty && !chat.uploading && chat.draft == "A question during upload")
    let item = NSPasteboardItem()
    item.setData(png, forType: .png)
    chat.draft = "picture"
    pasteIntoComposer(chat, [item])
    try await eventually { !chat.preparing }
    precondition(chat.attachments.first?.thumbnail != nil && chat.canSubmit)
    chat.submit()
    try await eventually { !chat.busy && chat.screen.contains("Cannot open") }
    precondition(chat.draft == "picture" && chat.attachments.first?.data == png && chat.canSubmit)
    chat.detach()
}
try await checkAttachments()

// A lost upload has no user echo. Reattach must keep it editable without resending anything.
var dropped = [
    (discoverArgs, oldChat + """
    read -r header
    echo "$header" | grep -q 'upload'
    dd bs=1 count=3 >/dev/null 2>&1
    """),
    (["--status"], available),
    (oldCursor + ["--if-detached"], """
    echo '{"type":"attached","protocol":3,"stream":"\(old)","session":"\(sid)"}'
    echo '{"type":"caught_up","through":4,"ready":true,"busy":false,"session":"\(sid)"}'
    read -r request
    echo "$request" | grep -q 'stop'
    echo '{"type":"ended","text":"Stopped."}'
    """)
]
let interruptedUpload = ChiefChat(connection, defaults: defaults) { _, args in
    let (expected, script) = dropped.removeFirst()
    precondition(args == relayArgs(expected), "Expected \(expected), got \(args)")
    return fixture(script)
}
interruptedUpload.reattach()
try await eventually { interruptedUpload.ready }
interruptedUpload.draft = "unsent"
interruptedUpload.attach([.image(Data([0, 1, 2]), .png)])
try await eventually { !interruptedUpload.preparing }
interruptedUpload.submit()
try await eventually { dropped.isEmpty && interruptedUpload.canSubmit }
precondition(interruptedUpload.draft == "unsent" && interruptedUpload.attachments.count == 1)
precondition(interruptedUpload.attachmentError != nil && interruptedUpload.screen == before)
interruptedUpload.stop()
try await eventually { !interruptedUpload.running }
precondition(interruptedUpload.screen.hasSuffix("Stopped."))

// Restore the actual archive into fresh view models. Keep both cursors and
// the active tail so a suffix can extend the last rendered message in place.
@MainActor
func checkOfflineChat() async throws {
    let folder = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
    let store = ReadStore(directory: folder)
    defer { store.flush(); try? FileManager.default.removeItem(at: folder) }
    let project = Connection(host: "some-mini", instance: "saved")
    let file = store.path(.chief, for: project)
    let running = #"echo '{"type":"status","running":true,"attached":false,"stream":"\#(old)","if_detached":true}'"#
    let firstChat = ChiefChat(project, defaults: defaults, store: store) { _, args in
        precondition(args == relayArgs(discoverArgs))
        return fixture(resumedHello + """
        echo '{"type":"ready","seq":1,"session":"\(sid)","before":900}'
        echo '{"type":"user","seq":2,"text":"Hello"}'
        echo '{"type":"text","seq":3,"text":"One"}'
        echo '{"type":"caught_up","through":3,"ready":true,"busy":true,"session":"\(sid)"}'
        \(expectHistory(900))
        echo '{"type":"history","before":900,"next_before":300,"frames":[{"type":"user","text":"Earlier"}]}'
        read -r request || exit 0
        """)
    }
    firstChat.reattach()
    try await eventually { firstChat.ready }
    firstChat.loadEarlier()
    try await eventually { firstChat.screen.hasPrefix("You\nEarlier") }
    firstChat.detach()
    let prior = firstChat.screen
    let stamp = firstChat.lastUpdated
    precondition(stamp != nil)
    let cursor3 = ["--reattach", "--after", "3", "--stream", old, "--if-detached"]
    let cursor6 = ["--reattach", "--after", "6", "--stream", old, "--if-detached"]
    var steps = [
        (["--status"], running),
        (cursor3, resumedHello + """
        echo '{"seq":3,"type":"text","text":"One"}'
        echo '{"seq":4,"type":"text","text":" more"}'
        echo '{"seq":5,"type":"tool","tool":"Read"}'
        echo '{"seq":6,"type":"end"}'
        echo '{"type":"caught_up","through":6,"ready":true,"busy":false,"session":"\(sid)"}'
        \(expectHistory(300))
        echo '{"type":"history","before":300,"next_before":0,"frames":[{"type":"text","text":"Start"}]}'
        read -r request || exit 0
        """),
        (["--status"], running),
        (cursor6, resumedHello + """
        echo '{"type":"reset"}'
        echo '{"type":"user","text":"incomplete"}'
        exit 255
        """),
        (["--status"], running),
        (cursor6, resumedHello + """
        echo '{"type":"reset"}'
        echo '{"type":"ready","session":"\(sid)","before":900}'
        echo '{"type":"user","text":"Rebuilt"}'
        echo '{"type":"text","text":"Fresh"}'
        echo '{"type":"caught_up","through":50,"ready":true,"busy":false,"session":"\(sid)"}'
        read -r request || exit 0
        """)
    ]
    let restored = ChiefChat(project, defaults: defaults, store: store) { target, args in
        let (expected, script) = steps.removeFirst()
        precondition(target == project && args == relayArgs(expected), "Unexpected automatic request \(args)")
        return fixture(script)
    }
    precondition(restored.session == sid && restored.lastUpdated == stamp && restored.screen == prior)
    restored.draft = "offline draft"
    restored.submit()
    precondition(!restored.canSubmit && restored.draft == "offline draft" && steps.count == 6)
    restored.activate()
    try await eventually { restored.ready }
    precondition(restored.screen == prior + " more\n\n1 tool · Read")
    restored.loadEarlier()
    try await eventually { !restored.hasEarlier }
    let complete = restored.screen
    precondition(complete.hasPrefix("Chief\nStart"))
    restored.sleep()
    restored.wake()
    try await eventually { steps.count == 2 && restored.connectionFailure != nil }
    precondition(!restored.canSubmit && restored.connectionFailure?.message(saved: true) == nil)
    precondition(!MiniContact.shared.unreachable.contains(project))
    func savedChat() -> ChiefChat {
        ChiefChat(project, defaults: defaults, store: store) { _, _ in fatalError("Unexpected SSH") }
    }
    precondition(savedChat().screen == complete)
    try await eventually { restored.ready && steps.isEmpty }
    precondition(restored.connectionFailure == nil)
    restored.detach()
    let rebuilt = savedChat()
    precondition(rebuilt.screen == restored.screen && rebuilt.screen.contains("Fresh"))
    precondition(!rebuilt.screen.contains("incomplete") && !rebuilt.screen.contains("One"))
    precondition(rebuilt.screen.hasPrefix("Chief\nStart\n\nYou\nEarlier"))
    let bytes = try Data(contentsOf: file)
    precondition(!String(decoding: bytes, as: UTF8.self).contains("offline draft"))
    let mode = try FileManager.default.attributesOfItem(atPath: file.path)[.posixPermissions] as! Int
    precondition(mode == 0o600)

    // An older mini without deliberate_stop always waits for explicit Resume.
    var probes = 0
    let idle = ChiefChat(project, defaults: defaults, store: store) { _, args in
        precondition(args == ["--status"])
        probes += 1
        return fixture(#"echo '{"type":"status","running":false,"reason":"upgrade","stream":"\#(old)","session":"\#(sid)"}'"#)
    }
    idle.activate()
    try await eventually { !idle.running }
    idle.wake()
    try await eventually { !idle.running }
    precondition(probes == 2 && !idle.ready && idle.screen == rebuilt.screen)
    idle.detach()
    idle.wake()
    precondition(!idle.running)

    // The host can have been replaced while offline. Start this stream at
    // zero and never combine the old transcript with another conversation.
    var replacement = [
        (["--status"], #"echo '{"type":"status","running":true,"attached":false,"if_detached":true,"stream":"\#(next)"}'"#),
        (["--reattach", "--after", "0", "--stream", next, "--if-detached"], """
        echo '{"type":"attached","protocol":3,"stream":"\(next)","session":"\(next)"}'
        echo '{"type":"user","seq":1,"text":"Other conversation"}'
        echo '{"type":"caught_up","through":1,"ready":true,"busy":false,"session":"\(next)"}'
        read -r request || exit 0
        """)
    ]
    let changed = ChiefChat(project, defaults: defaults, store: store) { _, args in
        let (expected, script) = replacement.removeFirst()
        precondition(args == relayArgs(expected), "Unexpected replacement request \(args)")
        return fixture(script)
    }
    changed.activate()
    try await eventually { changed.ready }
    changed.detach()
    precondition(changed.screen == "You\nOther conversation" && savedChat().screen == changed.screen)
    defaults.set(sid, forKey: project.chiefSessionKey)
    precondition(savedChat().screen.isEmpty && !FileManager.default.fileExists(atPath: file.path))

    // An explicit fresh start discards the previous copy before the first new frame.
    let fresh = ChiefChat(project, defaults: defaults, store: store) { _, args in
        if args == relayArgs(discoverArgs) { return fixture(oldChat + "read -r request || exit 0") }
        precondition(args == relayArgs(["--attach"]))
        return fixture("read -r request || exit 0")
    }
    fresh.reattach()
    try await eventually { fresh.ready }
    fresh.detach()
    precondition(savedChat().screen == before)
    fresh.startNewConversation()
    precondition(fresh.screen.isEmpty && fresh.session == nil && !FileManager.default.fileExists(atPath: file.path))
    fresh.detach()
}
try await checkOfflineChat()

// A transport loss while sending plain text surfaces uncertainty. Retrying the
// relay is a read, even if the host has meanwhile stopped or a peer took over.
@MainActor
func checkAutomaticOwnership() async throws {
    let project = Connection(host: "some-mini", instance: "owned")
    let active = #"echo '{"type":"status","running":true,"attached":true,"if_detached":true}'"#
    let detached = #"echo '{"type":"status","running":true,"attached":false,"if_detached":true}'"#
    var steps = [
        (discoverArgs, oldChat + """
        read -r request
        echo "$request" | grep -q 'uncertain'
        exit 255
        """),
        (["--status"], active),
        (["--status"], detached),
        (oldCursor + ["--if-detached"], #"echo '{"type":"absent","running":true,"reason":"attached"}'"#)
    ]
    let chat = ChiefChat(project, defaults: defaults) { _, args in
        let (expected, script) = steps.removeFirst()
        precondition(args == relayArgs(expected))
        return fixture(script)
    }
    chat.reattach()
    try await eventually { chat.ready }
    chat.draft = "uncertain"
    chat.submit()
    try await eventually { steps.count == 2 }
    precondition(!chat.ready && chat.draft == "uncertain" && chat.attachmentError?.contains("uncertain") == true)
    chat.wake()
    try await eventually { chat.takenOver }
    chat.activate()
    chat.wake()
    precondition(steps.isEmpty && !chat.running && !chat.canSubmit)

    var calls = 0
    let neverStarted = ChiefChat(Connection(host: "new", instance: "empty"), defaults: defaults) { _, args in
        calls += 1
        precondition(args == ["--status"])
        return fixture(#"echo '{"type":"status","running":false}'"#)
    }
    neverStarted.activate()
    try await eventually { neverStarted.noConversation }
    neverStarted.sleep()
    neverStarted.wake()
    try await eventually { !neverStarted.running }
    precondition(calls == 2 && neverStarted.noConversation)
}
try await checkAutomaticOwnership()

@MainActor
func checkAutomaticResume() async throws {
    let project = Connection(host: "mini", instance: "resume")
    let auto = guardedResume + ["--if-detached"]
    let manual = #"echo '{"type":"status","running":false,"deliberate_stop":true,"session":"\#(sid)","stream":"\#(old)"}'"#
    for _ in 0..<2 {
        let cold = ChiefChat(project, defaults: defaults) { _, args in
            precondition(args == ["--status"])
            return fixture(manual)
        }
        cold.activate()
        try await eventually { !cold.running }
        precondition(cold.stateLabel == "Stopped" && cold.composerHint.contains("Resume"))
        cold.detach()
    }

    var steps = [
        (["--status"], resumable),
        (auto, oldChat + "read -r request || exit 0"),
        (["--status"], resumable),
        (auto, """
        echo '{"type":"attached","protocol":3,"stream":"\(next)","session":"\(sid)"}'
        echo '{"type":"caught_up","through":0,"ready":false,"busy":false,"session":"\(sid)"}'
        echo '{"seq":1,"type":"ready","session":"\(sid)","before":100}'
        \(expectHistory(100))
        echo '{"type":"history","before":100,"next_before":0,"frames":[{"type":"user","text":"first"},{"type":"text","text":"old answer"}]}'
        read -r request || exit 0
        """),
        (["--status"], resumable),
        (auto, #"echo '{"type":"absent","running":true,"reason":"attached"}'"#)
    ]
    let chat = ChiefChat(project, defaults: defaults) { _, args in
        let (expected, script) = steps.removeFirst()
        precondition(args == relayArgs(expected))
        return fixture(script)
    }
    chat.activate(foreground: false)
    chat.wake()
    precondition(steps.count == 6 && !chat.running)
    chat.activate()
    try await eventually { chat.ready }
    chat.draft = "unsent"
    chat.transcript.readingBlock = chat.transcript.blocks[1].id
    chat.detach()
    chat.activate() // Back to the same pane after detached expiry.
    try await eventually { chat.ready }
    precondition(chat.draft == "unsent" && chat.transcript.readingBlock == chat.transcript.blocks.first?.id)
    chat.deactivate()
    chat.sleep()
    chat.wake()
    precondition(!chat.running && steps.count == 2)
    chat.activate()
    try await eventually { chat.takenOver }
    precondition(steps.isEmpty && chat.composerHint.contains("Take over"))

    // A handshake and caught_up alone are not a successful launch.
    var attempts = 0
    let failing = ChiefChat(project, defaults: defaults) { _, args in
        if args == ["--status"] { return fixture(resumable) }
        attempts += 1
        precondition(args == relayArgs(auto) && attempts <= 3)
        return fixture(resumedHello + """
        echo '{"type":"caught_up","through":0,"ready":false,"busy":false}'
        echo '{"type":"ended","deliberate_stop":false,"text":"Subscription unavailable."}'
        """)
    }
    failing.activate()
    try await eventually(timeout: .seconds(15)) { !failing.running }
    failing.wake()
    failing.activate()
    precondition(attempts == 3 && failing.stateLabel == "Subscription unavailable." && !failing.running)
}
try await checkAutomaticResume()

// A supervised restart needs only discovery. Keep the witnessed prefix,
// and show the mini's final reason instead of starting another retry cycle.
@MainActor
func checkSupervisedResume() async throws {
    let project = Connection(host: "mini", instance: "supervised")
    let restarting = #"echo '{"type":"status","running":false,"restarting":true,"deliberate_stop":false,"session":"\#(sid)","stream":"\#(old)"}'"#
    let restored = #"echo '{"type":"status","running":true,"attached":false,"if_detached":true,"session":"\#(sid)","stream":"\#(next)"}'"#
    let failed = #"echo '{"type":"status","running":false,"deliberate_stop":false,"reason":"failed","text":"Chief stopped after 3 restart attempts.","session":"\#(sid)","stream":"\#(next)"}'"#
    var steps = [
        (discoverArgs, oldChat + upgradeEnd),
        (["--status"], restarting),
        (["--status"], restored),
        (["--reattach", "--after", "0", "--stream", next, "--if-detached"], nextHello + """
        echo '{"seq":1,"type":"ready","session":"\(sid)","before":100}'
        echo '{"type":"caught_up","through":1,"ready":true,"busy":false}'
        read -r request || exit 0
        """),
        (["--status"], failed)
    ]
    let chat = ChiefChat(project, defaults: defaults) { _, args in
        let (expected, script) = steps.removeFirst()
        precondition(args == relayArgs(expected))
        return fixture(script)
    }
    chat.reattach()
    try await eventually { steps.count == 1 && chat.ready }
    precondition(chat.screen == before)
    chat.wake()
    try await eventually { !chat.running }
    precondition(chat.stateLabel == "Chief stopped after 3 restart attempts.")
    precondition(chat.screen == before && chat.composerHint.contains("Resume") && steps.isEmpty)
    steps = [
        (["--reattach", "--after", "1", "--stream", next],
         #"echo '{"type":"absent","running":false,"reason":"failed","session":"\#(sid)","stream":"\#(next)"}'"#),
        (["--status"], failed),
        (ordinaryResume, oldChat + "read -r request || exit 0")
    ]
    chat.reattach()
    try await eventually { chat.ready }
    precondition(steps.isEmpty && chat.screen == before)
    chat.detach()
}
try await checkSupervisedResume()

// Work and ⌘1 share the same relay and composer. No packet reference goes
// across the pipe until submitted, even if opening it resumes a stopped host.
let reviewPackets = try JSONDecoder().decode([Packet].self, from: Data(#"""
[
    {"id":"one","handle":"k7","state":"proposed","title":"First","execution":"handoff","body_md":"","go_on_clear":0},
    {"id":"two","handle":"b4","state":"deferred","title":"Second","execution":"handoff","body_md":"","go_on_clear":0}
]
"""#.utf8))
let firstLine = "Let’s discuss packet k7 · First"
let secondLine = "Let’s discuss packet b4 · Second"
let reviewProject = Connection(host: "mini", instance: "review")
let stoppedStatus = #"echo '{"type":"status","running":false}'"#
var reviewSteps = [
    (discoverArgs, absent), (["--status"], stoppedStatus),
    (["--attach"], oldChat + """
    read -r request
    echo "$request" | grep -q '"type":"stop"'
    echo '{"type":"ended","text":"Chief host stopped."}'
    """),
    (ordinaryResume, oldChat + "read -r request || exit 0")
]
let reviews = ChiefChats(defaults: defaults) { target, args in
    let (expected, script) = reviewSteps.removeFirst()
    precondition(target == reviewProject && args == relayArgs(expected))
    return fixture(script)
}
let review = reviews.chat(for: reviewProject)
review.draft = "Keep this"
review.attach([.image(Data([1, 2, 3]), .png)])
try await eventually { !review.preparing }
review.discuss(reviewPackets[0])
review.discuss(reviewPackets[0])
try await eventually { review.noConversation }
precondition(review.draft == "Keep this\n\n" + firstLine && review.attachments.count == 1)
review.startNewConversation()
try await eventually { review.ready }
let fullChat = reviews.chat(for: reviewProject)
fullChat.reattach()
fullChat.activate()
precondition(fullChat === review && fullChat.screen == before && !fullChat.busy)
review.discuss(reviewPackets[1])
let both = "Keep this\n\n" + firstLine + "\n\n" + secondLine
precondition(fullChat.draft == both && reviewSteps.count == 1 && review.attachments.count == 1)
review.stop()
try await eventually { !review.running }
review.activate()
review.wake()
precondition(reviewSteps.count == 1)
review.discuss(reviewPackets[1])
try await eventually { review.ready }
precondition(reviewSteps.isEmpty && review.draft == both && review.screen == before)
// Exercise the actual SwiftUI pane identity across resizes and view switches.
@MainActor
func reviewPanes(full: Bool, visible: Bool = true) -> some View {
    WorkspacePanes(chat: visible ? review : nil, fullChat: full, close: {}) { Text("Brief") }
}
let panes = NSHostingView(rootView: reviewPanes(full: false))
for (width, full) in [(900, false), (520, false), (520, true), (900, false)] {
    panes.setFrameSize(CGSize(width: width, height: 540))
    panes.rootView = reviewPanes(full: full)
    panes.layoutSubtreeIfNeeded()
    await Task.yield()
    precondition(review.ready && review.draft == both)
}
panes.rootView = reviewPanes(full: false, visible: false)
panes.layoutSubtreeIfNeeded()
try await eventually { !review.running }

// A confirmed fresh start waits for ended, even with an approval in flight.
// A lost relay or takeover must never be mistaken for acknowledgement.
for response in [#"echo '{"type":"ended"}'"#, #"echo '{"type":"taken_over"}'"#, "exit 255"] {
    var calls = 0
    let restart = ChiefChat(reviewProject, defaults: defaults) { _, args in
        calls += 1
        if calls == 1 {
            precondition(args == relayArgs(discoverArgs))
            return fixture(oldChat + """
            echo '{"seq":5,"type":"permission","id":"p","tool":"Bash","text":"date","reason":"check"}'
            read -r request
            echo "$request" | grep -q '"type":"stop"'
            \(response)
            """)
        }
        precondition(calls == 2 && args == relayArgs(["--attach"]))
        return fixture("""
        echo '{"type":"attached","protocol":3,"stream":"new"}'
        echo '{"type":"caught_up","through":0,"ready":true,"busy":false,"session":"\(next)"}'
        read -r request || exit 0
        """)
    }
    restart.reattach()
    try await eventually { restart.ready && !restart.pending.isEmpty }
    restart.draft = "unsent"
    restart.startNewConversation()
    precondition(restart.stopping && calls == 1 && restart.screen == before)
    try await eventually { restart.ready || !restart.running }
    if response.contains("ended") {
        precondition(calls == 2 && restart.screen.isEmpty && restart.session == next && restart.ready)
    } else {
        precondition(calls == 1 && restart.screen == before && !restart.running)
    }
    precondition(restart.pending.isEmpty && restart.draft == "unsent")
    restart.detach()
}
