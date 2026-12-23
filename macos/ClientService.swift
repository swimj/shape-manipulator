import CFNetwork
import Combine
import Foundation
import Security

enum ClientError: LocalizedError {
    case address, incompatible, invalidCode, revoked, keychain, store, signOut, differentMini, redirect, unavailable

    var errorDescription: String? {
        switch self {
        case .address: return "Enter the mini’s .ts.net hostname or HTTPS address without a path or query."
        case .incompatible: return "This address didn’t return a compatible sm client service. Check the address and update sm on the mini."
        case .invalidCode: return "The code is invalid, expired or already used. Run sm client pair again."
        case .revoked: return "The mini no longer accepts this Mac. Sign in again in Preferences."
        case .keychain: return "Couldn’t read the sign-in from Keychain. Retry in Preferences and allow access, or sign in again."
        case .store: return "Couldn’t save the sign-in in Keychain. Check sm client devices, revoke the unused device and pair again."
        case .signOut: return "Couldn’t remove the sign-in. Allow Keychain access and try again."
        case .differentMini: return "This SSH host is linked to another mini. Check the address or use a separate SSH host."
        case .redirect: return "The service redirected the request. Enter the mini’s exact HTTPS address."
        case .unavailable: return "The mini couldn’t load this project. Try again or check sm on the mini."
        }
    }
}

// Never accept a URL supplied by a response, including a same-origin redirect.
private final class DirectRequests: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

struct ServiceEndpoint: Sendable {
    let address: String

    init(_ input: String) throws {
        let value = input.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        #if SM_CLIENT_TESTS
        if value.range(of: #"\Ahttp://127\.0\.0\.1:[0-9]{1,5}\z"#, options: .regularExpression) != nil {
            address = value
            return
        }
        #endif
        let origin = value.hasPrefix("https://") ? value : "https://" + value
        guard origin.range(of: #"\Ahttps://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net(?::443)?/?\z"#,
                          options: .regularExpression) != nil,
              let host = URL(string: origin)?.host, host.count <= 253 else { throw ClientError.address }
        address = "https://" + host
    }

    func request(_ path: [String], query: [String: String] = [:]) throws -> URLRequest {
        var components = URLComponents(string: address)!
        let segments = try path.map { s -> String in
            guard !s.isEmpty, s != ".", s != "..", !s.contains("/"),
                  let encoded = s.addingPercentEncoding(withAllowedCharacters: .alphanumerics) else {
                throw ClientError.incompatible
            }
            return encoded
        }
        components.percentEncodedPath = "/v1/" + segments.joined(separator: "/")
        if !query.isEmpty { components.queryItems = query.map { URLQueryItem(name: $0.key, value: $0.value) } }
        guard let url = components.url else { throw ClientError.incompatible }
        return URLRequest(url: url)
    }
}

struct ServiceEvent {
    var name = ""
    var id = ""
    var data = Data()

    mutating func line(_ line: String) {
        let fields = line.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false)
        guard fields.count == 2 else { return }
        let value = fields[1].dropFirst(fields[1].first == " " ? 1 : 0)
        switch fields[0] {
        case "event": name = String(value)
        case "id": id = String(value)
        case "data":
            if !data.isEmpty { data.append(10) }
            data.append(contentsOf: value.utf8)
        default: break // Includes keepalive comments.
        }
    }
}

final class ClientService: Sendable {
    struct Pairing: Decodable {
        let device_id, token: String
        let mini_id: String?
    }

    private let endpoint: ServiceEndpoint
    private let session: URLSession
    private let token: String

    init(endpoint: ServiceEndpoint, token: String) {
        self.endpoint = endpoint
        self.token = token
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.timeoutIntervalForRequest = 30 // SSE has a comment every ten seconds.
        session = URLSession(configuration: config, delegate: DirectRequests(), delegateQueue: nil)
    }

    func stop() { session.invalidateAndCancel() }

    private enum Operation { case health, pair, projects, read, updates }

    private func check(_ response: URLResponse, for operation: Operation, body: Data = Data()) throws {
        struct ServiceError: Decodable { let error: String }
        guard let http = response as? HTTPURLResponse else { throw ClientError.incompatible }
        switch http.statusCode {
        case 200:
            guard http.mimeType == (operation == .updates ? "text/event-stream" : "application/json") else {
                throw ClientError.incompatible
            }
        case 300..<400: throw ClientError.redirect
        case 401 where operation == .health: throw ClientError.incompatible
        case 401: throw operation == .pair ? ClientError.invalidCode : ClientError.revoked
        case 502...504:
            if http.statusCode == 503, operation == .read, http.mimeType == "application/json",
               (try? JSONDecoder().decode(ServiceError.self, from: body))?.error == "project_unavailable" {
                throw ClientError.unavailable
            }
            throw ServiceFailure.gateway(http.statusCode).transport(for: endpoint.address)
        case 404 where operation == .read: throw ClientError.unavailable
        default: throw ClientError.incompatible
        }
    }

    private func data(_ request: URLRequest, for operation: Operation) async throws -> Data {
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: request)
        } catch {
            try Task.checkCancellation()
            throw ServiceFailure(error).transport(for: endpoint.address)
        }
        try Task.checkCancellation()
        try check(response, for: operation, body: data)
        return data
    }

    static func validToken(_ token: String) -> Bool {
        token.range(of: #"\Asm-device\.[A-Za-z0-9_-]{43}\z"#, options: .regularExpression) != nil
    }

    static func pair(_ endpoint: ServiceEndpoint, code: String) async throws -> Pairing {
        struct Health: Decodable { let service: String; let version: Int }
        let service = ClientService(endpoint: endpoint, token: "")
        defer { service.stop() }
        let health = try await service.data(endpoint.request(["health"]), for: .health)
        guard let api = try? JSONDecoder().decode(Health.self, from: health),
              api.service == "sm-client", api.version == 1 else { throw ClientError.incompatible }
        var request = try endpoint.request(["pair"])
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(["code": code])
        let body = try await service.data(request, for: .pair)
        guard let result = try? JSONDecoder().decode(Pairing.self, from: body),
              validToken(result.token), !result.device_id.isEmpty,
              !result.device_id.contains(result.token), result.mini_id?.contains(result.token) != true else {
            throw ClientError.incompatible
        }
        return result
    }

    private func authorized(_ path: [String], query: [String: String] = [:]) throws -> URLRequest {
        var request = try endpoint.request(path, query: query)
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        return request
    }

    func get(_ path: [String], query: [String: String] = [:]) async throws -> Data {
        let result = try await data(authorized(path, query: query), for: path == ["projects"] ? .projects : .read)
        guard result.range(of: Data(token.utf8)) == nil else { throw ClientError.incompatible }
        return result
    }

    func updates(after cursor: String, receive: @MainActor (ServiceEvent) async throws -> Void) async throws {
        var request = try authorized(["updates"])
        request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        request.setValue(cursor, forHTTPHeaderField: "Last-Event-ID")
        let (bytes, response) = try await session.bytes(for: request)
        defer { bytes.task.cancel() }
        try check(response, for: .updates)
        try Task.checkCancellation()
        var event = ServiceEvent()
        var line = Data()
        for try await byte in bytes {
            if byte == 13 { continue }
            guard line.count + event.data.count < 8 * 1024 * 1024 else { throw ClientError.incompatible }
            guard byte == 10 else { line.append(byte); continue }
            try Task.checkCancellation()
            if line.isEmpty {
                if !event.name.isEmpty {
                    guard !event.id.contains(token), event.data.range(of: Data(token.utf8)) == nil else {
                        throw ClientError.incompatible
                    }
                    try await receive(event)
                }
                event = ServiceEvent()
            } else {
                guard let value = String(data: line, encoding: .utf8) else { throw ClientError.incompatible }
                event.line(value)
                line.removeAll(keepingCapacity: true)
            }
        }
        // A revoke can close the stream cleanly. Reopen to check for 401.
        throw ServiceFailure.network(.networkConnectionLost).transport(for: endpoint.address)
    }
}

// Only the URL error code or HTTP status can reach the message. System
// descriptions, response bodies and proxy dictionaries can contain secrets.
enum ServiceFailure {
    case network(URLError.Code)
    case gateway(Int)

    init(_ error: Error) {
        let nsError = error as NSError
        self = .network(nsError.domain == NSURLErrorDomain ? URLError.Code(rawValue: nsError.code) : .unknown)
    }

    private var message: String {
        switch self {
        case .gateway(let status):
            return "A server replied (HTTP \(status)), but the client service behind it may be stopped. Run sm client status on the mini."
        case .network(.cannotFindHost), .network(.dnsLookupFailed):
            return "Couldn’t find the mini’s hostname. Check the spelling and Tailscale DNS."
        case .network(.timedOut):
            return "The client service timed out. Check that the mini is awake and connected to Tailscale."
        case .network(.cannotConnectToHost):
            return "Couldn’t open a connection to the mini. Check that Tailscale Serve is running."
        case .network(.networkConnectionLost):
            return "The connection to the client service dropped. Check the Tailscale connection and try again."
        case .network(.notConnectedToInternet):
            return "This Mac is offline. Reconnect to the network and Tailscale."
        case .network(.serverCertificateHasBadDate), .network(.serverCertificateUntrusted),
             .network(.serverCertificateHasUnknownRoot), .network(.serverCertificateNotYetValid),
             .network(.clientCertificateRejected), .network(.clientCertificateRequired):
            return "HTTPS certificate verification failed. Check the hostname, this Mac’s clock and the mini’s certificate."
        case .network(.secureConnectionFailed), .network(.appTransportSecurityRequiresSecureConnection):
            return "Couldn’t establish a secure HTTPS connection. Check the mini’s Tailscale Serve HTTPS setup."
        default:
            return "Can’t reach the client service. Check the address and Tailscale connection."
        }
    }

    private func proxyMayApply(to url: URL, settings: CFDictionary) -> Bool {
        func firstRoute(_ settings: CFDictionary) -> String? {
            let routes = CFNetworkCopyProxiesForURL(url as CFURL, settings).takeRetainedValue() as NSArray
            return (routes.firstObject as? NSDictionary)?[kCFProxyTypeKey] as? String
        }

        guard let type = firstRoute(settings), type != kCFProxyTypeNone as String else { return false }
        // CFNetwork can return a PAC script even for an excepted hostname.
        // Ask its manual HTTPS matcher about those exceptions in isolation.
        // Neither lookup executes a script or changes URLSession routing.
        if type == kCFProxyTypeAutoConfigurationURL as String || type == kCFProxyTypeAutoConfigurationJavaScript as String,
           let exceptions = (settings as NSDictionary)[kCFNetworkProxiesExceptionsList] {
            let probe: [String: Any] = [kCFNetworkProxiesHTTPSEnable as String: 1,
                                        kCFNetworkProxiesHTTPSProxy as String: "proxy.invalid",
                                        kCFNetworkProxiesHTTPSPort as String: 443,
                                        kCFNetworkProxiesExceptionsList as String: exceptions]
            return firstRoute(probe as CFDictionary) != kCFProxyTypeNone as String
        }
        return true
    }

    func transport(for address: String,
                   proxySettings: CFDictionary? = CFNetworkCopySystemProxySettings()?.takeRetainedValue()) -> TransportFailure {
        var detail = message
        if let proxySettings, let url = URL(string: address), proxyMayApply(to: url, settings: proxySettings) {
            detail += " A system proxy may interfere. Try adding *.ts.net to the proxy exceptions."
        }
        return TransportFailure(detail: detail, serviceRead: true)
    }
}

// This is the entire preferences entry. The SSH host remains the local identity
// for saved reads, navigation and writes, even when the service is selected.
struct ServiceAccount: Codable, Equatable {
    var address = ""
    var miniID: String?
    var deviceID: String?
    var enabled = false
    var revoked = false

    static func load(_ host: String, defaults: UserDefaults = .standard) -> Self {
        guard let data = defaults.data(forKey: "clientService/" + host) else { return Self() }
        return (try? JSONDecoder().decode(Self.self, from: data)) ?? Self(enabled: true, revoked: true)
    }

    func save(_ host: String, defaults: UserDefaults = .standard) {
        defaults.set(try? JSONEncoder().encode(self), forKey: "clientService/" + host)
    }
}

// The ad-hoc app uses the login Keychain's normal per-app ACL. Access may
// prompt after a rebuild. Run off the main thread and share one load per session.
protocol DeviceCredentials: Actor {
    func read(_ host: String, _ endpoint: ServiceEndpoint) throws -> String
    func save(_ token: String, host: String, endpoint: ServiceEndpoint) throws
    func remove(_ host: String, _ endpoint: ServiceEndpoint) throws
}

actor DeviceKeychain: DeviceCredentials {

    private func key(_ host: String, _ endpoint: ServiceEndpoint) -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "local.shape-manipulator.monitor.client",
         kSecAttrAccount as String: host + " " + endpoint.address]
    }

    func read(_ host: String, _ endpoint: ServiceEndpoint) throws -> String {
        var query = key(host, endpoint)
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data, let token = String(data: data, encoding: .utf8),
              ClientService.validToken(token) else { throw ClientError.keychain }
        return token
    }

    func save(_ token: String, host: String, endpoint: ServiceEndpoint) throws {
        let query = key(host, endpoint)
        let value = [kSecValueData as String: Data(token.utf8)]
        var status = SecItemAdd(query.merging(value) { _, new in new } as CFDictionary, nil)
        if status == errSecDuplicateItem {
            status = SecItemUpdate(query as CFDictionary, value as CFDictionary)
        }
        guard status == errSecSuccess else { throw ClientError.store }
    }

    func remove(_ host: String, _ endpoint: ServiceEndpoint) throws {
        let status = SecItemDelete(key(host, endpoint) as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw ClientError.signOut }
    }
}

// Reads choose their route here. A selected service with a locked Keychain
// or revoked token is a stopped service, never permission to invoke SSH.
@MainActor
final class ReadTransport: ObservableObject {
    static var shared = ReadTransport()
    private(set) var host: String?
    @Published private(set) var account = ServiceAccount()
    @Published private(set) var problem: ClientError?
    private var opening: Task<ClientService, Error>?
    private var client: ClientService?
    private var revision = 0
    private(set) var histories: [Connection: Int] = [:]
    private let defaults: UserDefaults
    private let credentials: any DeviceCredentials

    init(defaults: UserDefaults = .standard, credentials: any DeviceCredentials = DeviceKeychain()) {
        self.defaults = defaults
        self.credentials = credentials
    }

    var enabled: Bool { account.enabled }
    var active: Bool { enabled && problem == nil }
    var actionWarning: String { enabled ? "Changes still need SSH. Check the SSH host and connection. " : "" }

    func signIn(host: String, address: String, code: String) async throws -> ServiceAccount {
        guard Connection.validHost(host) else { throw ConnectionError.message("Enter the SSH host for this mini.") }
        let endpoint = try ServiceEndpoint(address)
        let previous = ServiceAccount.load(host, defaults: defaults)
        guard previous.address.isEmpty || previous.address == endpoint.address
                || (previous.deviceID == nil && previous.miniID != nil) else { throw ClientError.differentMini }
        let pairing = try await ClientService.pair(endpoint, code: code.trimmingCharacters(in: .whitespacesAndNewlines))
        guard previous.miniID == nil || previous.miniID == pairing.mini_id else { throw ClientError.differentMini }
        try await credentials.save(pairing.token, host: host, endpoint: endpoint)
        return ServiceAccount(address: endpoint.address, miniID: pairing.mini_id, deviceID: pairing.device_id, enabled: true)
    }

    func signOut(host: String) async throws -> ServiceAccount {
        let previous = ServiceAccount.load(host, defaults: defaults)
        try await credentials.remove(host, ServiceEndpoint(previous.address))
        return ServiceAccount(address: previous.address, miniID: previous.miniID)
    }

    func select(_ host: String, account: ServiceAccount) {
        revision += 1
        client?.stop()
        client = nil
        opening?.cancel()
        opening = nil
        self.host = host
        self.account = account
        problem = account.revoked && account.enabled ? .revoked : nil
        guard active else { return }
        opening = Task {
            let endpoint = try ServiceEndpoint(account.address)
            let token = try await credentials.read(host, endpoint)
            try Task.checkCancellation()
            return ClientService(endpoint: endpoint, token: token)
        }
    }

    func service(on selected: String) async throws -> ClientService? {
        if host == nil { select(selected, account: ServiceAccount.load(selected, defaults: defaults)) }
        guard host == selected else { throw CancellationError() }
        guard enabled else { return nil }
        if let problem { throw problem }
        if let client { return client }
        guard let opening else { throw ClientError.keychain }
        let result = await opening.result
        try Task.checkCancellation()
        guard self.opening == opening, problem == nil else { throw CancellationError() }
        do {
            let new = try result.get()
            client = new
            return new
        } catch {
            let reason = error as? ClientError ?? .keychain
            problem = reason
            throw reason
        }
    }

    func stop(_ reason: ClientError, for service: ClientService) {
        guard service === client, let host else { return }
        problem = reason
        if reason == .revoked {
            account.revoked = true
            account.save(host, defaults: defaults)
        }
        revision += 1
        client = nil
        opening = nil
        service.stop()
    }

    func reset(_ connection: Connection) { histories[connection, default: 0] += 1 }

    func read(_ connection: Connection, path: [String], query: [String: String],
              ssh: () async throws -> Data) async throws -> Data {
        let service = try await service(on: connection.host)
        let route = revision
        let history = histories[connection]
        do {
            let data: Data
            if let service {
                data = try await service.get(path, query: query)
            } else {
                data = try await ssh()
            }
            try Task.checkCancellation()
            guard route == revision, history == histories[connection] else { throw CancellationError() }
            if service != nil { MiniContact.shared.record(connection, reached: true) }
            return data
        } catch {
            try Task.checkCancellation()
            guard route == revision, history == histories[connection] else { throw CancellationError() }
            if let service {
                if let issue = error as? ClientError, issue == .revoked || issue == .redirect || issue == .incompatible {
                    stop(issue, for: service)
                }
                MiniContact.shared.record(connection, reached: !(error is TransportFailure))
            }
            throw error
        }
    }
}

struct ProjectPosition: Codable, Equatable {
    let project, status: String
    let through_seq: Int?
    let history_id: String?
    var reset: Bool?
}

struct ProjectList: Codable, Equatable {
    var cursor: String
    var projects: [ProjectPosition]
    var names: [String] { projects.map(\.project) }

    var valid: Bool {
        !cursor.isEmpty && cursor.utf8.count <= 1024 && cursor.utf8.allSatisfy { (33...126).contains($0) }
            && Set(names).count == projects.count
    }
}
