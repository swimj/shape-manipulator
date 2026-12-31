let endpoint = try ServiceEndpoint(readLine()!)
let mini = readLine()!
let device = readLine()!
let token = readLine()!
let directory = URL(fileURLWithPath: FileManager.default.currentDirectoryPath).appending(path: "Connections")
let offline = ConnectionLog(directory: directory)
let first = ClientService(endpoint: endpoint, token: token, log: offline)
offline.connect(first, mini: mini, device: device, interval: .milliseconds(100), capacity: 2)
for _ in 0..<129 {
    let start = ContinuousClock.now
    offline.request(.read, .snapshot, .offline, start: start, end: start + .milliseconds(123),
                    ticket: RequestTicket(), mini: nil, waiting: false)
}
offline.flush()
try await until { FileManager.default.fileExists(atPath: "unsupported") }
offline.disconnect()
first.stop()
let restored = ConnectionLog(directory: directory)
precondition(restored.text == offline.text)
let client = ClientService(endpoint: endpoint, token: token, log: restored)
restored.connect(client, mini: mini, device: device, interval: .milliseconds(100))
try await until { FileManager.default.fileExists(atPath: "uploading") }
_ = try await client.get(["projects"])
try await until { restored.text.contains("read projects ok") }
signal("read")
_ = readLine()
restored.flush()
precondition(restored.text.split(separator: "\n").count == 130)
restored.disconnect()
client.stop()
