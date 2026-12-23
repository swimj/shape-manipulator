// test_mac_client.py supplies a private loopback server and the one-use code on stdin.
actor TestCredentials: DeviceCredentials {
    var token: String?
    var denied = false
    func deny(_ value: Bool) { denied = value }
    func read(_ host: String, _ endpoint: ServiceEndpoint) throws -> String {
        guard let token, !denied else { throw ClientError.keychain }
        return token
    }
    func save(_ token: String, host: String, endpoint: ServiceEndpoint) { self.token = token }
    func remove(_ host: String, _ endpoint: ServiceEndpoint) { token = nil }
}

func signal(_ phase: String) {
    print(phase)
    fflush(stdout)
}

@MainActor
func until(_ condition: () -> Bool, line: Int = #line) async throws {
    let end = ContinuousClock.now + .seconds(15)
    while !condition() {
        precondition(ContinuousClock.now < end, "Timeout waiting at \(line)")
        try await Task.sleep(for: .milliseconds(20))
    }
}
