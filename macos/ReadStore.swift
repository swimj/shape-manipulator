import CryptoKit
import Foundation
import SwiftUI

// Use the property wrapper on Command Line Tools installations without SwiftUI macros.
typealias ViewState<Value> = SwiftUI.State<Value>

struct SavedRead<Value: Codable>: Codable {
    let value: Value
    let fetchedAt: Date

    init(_ value: Value, at date: Date = Date()) {
        self.value = value
        fetchedAt = date
    }
}

// One replacement per view and connection. Serialize writes off the main thread.
// A cold read or deletion waits for prior writes, including a closing chat's last save.
final class ReadStore: Sendable {
    enum Kind: String { case updates, projects, snapshot, merges, wiki, settings, settingsResult, chief, handin }
    static let shared = ReadStore(directory: URL.applicationSupportDirectory
        .appending(path: "Shape Manipulator/ReadCache", directoryHint: .isDirectory))

    private let directory: URL
    private let queue = DispatchQueue(label: "sm.read-cache", qos: .utility)

    init(directory: URL) { self.directory = directory }

    func path(_ kind: Kind, for connection: Connection) -> URL {
        let key = Data("\(connection.host)/\(connection.instance)".utf8)
        let name = SHA256.hash(data: key).map { String(format: "%02x", $0) }.joined()
        return directory.appending(path: kind.rawValue + "-" + name + ".json")
    }

    func load<Value>(_ kind: Kind, for connection: Connection,
                     valid: (Value) -> Bool = { _ in true }) -> SavedRead<Value>? {
        queue.sync {
            let url = path(kind, for: connection)
            guard let data = try? Data(contentsOf: url),
                  let read = try? JSONDecoder().decode(SavedRead<Value>.self, from: data),
                  valid(read.value) else {
                unlink(url.path)
                return nil
            }
            return read
        }
    }

    func remove(_ kind: Kind, for connection: Connection) {
        queue.sync { _ = unlink(path(kind, for: connection).path) }
    }

    func flush() { queue.sync {} }

    func save<Value>(_ read: SavedRead<Value>, as kind: Kind, for connection: Connection,
                     saved: (@MainActor @Sendable () -> Void)? = nil) {
        queue.async { [self] in
            do {
                try writePrivate(JSONEncoder().encode(read), to: path(kind, for: connection))
                // Retire a confirmed display copy only after replacing its
                // old public read. The queue also orders subsequent saves.
                if kind == .settings { unlink(path(.settingsResult, for: connection).path) }
                if let saved { Task { @MainActor in saved() } }
            } catch {
                // Disk failure must not invalidate a successful live read.
                NSLog("Could not update the %@ cache.", kind.rawValue)
            }
        }
    }
}

// Recovery records must reach disk before their requests can leave this Mac.
func writePrivate(_ data: Data, to url: URL, durable: Bool = false) throws {
    let directory = url.deletingLastPathComponent()
    let files = FileManager.default
    let attributes: [FileAttributeKey: Any] = [.posixPermissions: 0o700]
    try files.createDirectory(at: directory, withIntermediateDirectories: true, attributes: attributes)
    try files.setAttributes(attributes, ofItemAtPath: directory.path)
    // mkstemp creates the file with mode 0600 before any private data is written.
    var temporary = Array(directory.appending(path: ".private.XXXXXX").path.utf8CString)
    let fd = mkstemp(&temporary)
    guard fd >= 0 else { throw CocoaError(.fileWriteUnknown) }
    defer { unlink(temporary) }
    let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    try file.write(contentsOf: data)
    if durable { try file.synchronize() }
    try file.close()
    guard rename(temporary, url.path) == 0 else {
        throw CocoaError(.fileWriteUnknown)
    }
}

struct ReadFailure {
    let detail: String
    let transport: Bool
    let connectionIssue: Bool
    let help: String?

    let needsUpdate: Bool

    init(_ error: Error, operation: String? = nil, needsUpdate: Bool = false) {
        self.needsUpdate = needsUpdate
        transport = error is TransportFailure
        let client = error as? ClientError
        connectionIssue = needsUpdate || transport || client?.stopsService == true || client == .keychain || client == .address
        let prefix = operation.map { "\($0) failed at \(Date().formatted(date: .omitted, time: .standard)). " }
        detail = (prefix ?? "") + error.localizedDescription
        // Service diagnostics use a fixed vocabulary. SSH stderr stays out of the UI.
        help = (error as? TransportFailure)?.serviceRead == false ? nil : detail
    }

    // The window owns connection failures, even before the first saved read.
    var message: String? { connectionIssue ? nil : detail }
}

struct ReadStatus: View {
    let updated: Date
    var failure: ReadFailure?
    var showSeconds = false

    static func label(_ updated: Date, showSeconds: Bool = false) -> String {
        let date = updated.formatted(date: Calendar.current.isDateInToday(updated) ? .omitted : .abbreviated,
                                     time: showSeconds ? .standard : .shortened)
        return "Updated " + date
    }

    var body: some View {
        Text(verbatim: Self.label(updated, showSeconds: showSeconds))
            .font(.caption).foregroundStyle(.secondary)
            .help(failure?.help ?? "Last successful read.")
    }
}

struct ReadProblem: View {
    let failure: ReadFailure

    var body: some View {
        if let message = failure.message {
            Text(verbatim: message).font(.callout).foregroundStyle(.secondary)
                .textSelection(.enabled).help(failure.detail)
        }
    }
}

// An explicit refusal takes precedence over a timeout. A cached grant is
// useful only in the context of the control that needs it.
enum ConnectionStatus: Hashable {
    enum Need { case write, chat }
    enum Action: Equatable {
        case preferences, retry, check, keychain, copy(String)
    }

    case differentMini, address, keychain, signIn, update, unreachable, verify
    case write(String), chat(String)

    static func choose(problem: ClientError?, verification: ClientError?, unreachable: Bool,
                       needsUpdate: Bool, need: Need?, device: String?, write: Bool?, chat: Bool?,
                       pendingWrite: Bool = false) -> Self? {
        switch problem {
        case .differentMini: return .differentMini
        case .redirect, .address: return .address
        case .keychain: return .keychain
        case .revoked: return .signIn
        case .update: return .update
        default: break
        }
        if verification == .redirect || verification == .address { return .address }
        if verification == .update || needsUpdate { return .update }
        if unreachable { return .unreachable }
        if verification != nil { return .verify }
        guard let device, device.range(of: #"\A[0-9a-f]{24}\z"#, options: .regularExpression) != nil else { return nil }
        // Pending deliveries still need permission even after leaving the packet.
        if write == false && (need == .write || pendingWrite) { return .write(device) }
        if chat == false && need == .chat { return .chat(device) }
        return nil
    }

    var inComposer: Bool {
        if case .chat = self { return true }
        return false
    }

    var message: String {
        switch self {
        case .differentMini: "The SSH host and service address point to different minis."
        case .address: "Check the mini’s service address in Preferences."
        case .signIn: "Sign in again to connect to the mini."
        case .keychain: "Allow Keychain access to use your saved sign-in."
        case .verify: "Check that SSH and the service reach the same mini."
        case .unreachable: "Can’t reach the mini. Check your connection."
        case .update: "Update sm on the mini."
        case .write: "This Mac needs write access. Run this on the mini to allow changes, including starting agents with Go."
        case .chat: "Run this on the mini to let this Mac ask Chief to run commands in every project."
        }
    }

    var action: Action {
        switch self {
        case .differentMini, .address, .signIn: .preferences
        case .keychain: .keychain
        case .verify: .check
        case .unreachable: .retry
        case .update: .copy("sm upgrade")
        case .write(let device): .copy("sm client grant-write " + device)
        case .chat(let device): .copy("sm client grant-chat " + device)
        }
    }

    var button: String {
        switch action {
        case .preferences: self == .signIn ? "Sign In…" : "Preferences…"
        case .keychain: "Retry Keychain"
        case .check: "Retry Check"
        case .retry: "Retry"
        case .copy: "Copy Command"
        }
    }
}

struct ConnectionPrompt: View {
    let status: ConnectionStatus
    let perform: (ConnectionStatus.Action) -> Void
    @ViewState private var copied = false

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Image(systemName: "exclamationmark.triangle").foregroundStyle(.orange).accessibilityHidden(true)
                Text(verbatim: status.message).fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 0)
                button
            }
            if case .copy(let command) = status.action {
                Text(verbatim: command).font(.caption.monospaced()).textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(.horizontal, 14).padding(.vertical, 10)
        .background(Color.orange.opacity(0.09))
        .accessibilityElement(children: .contain)
        .accessibilitySortPriority(1)
        .transition(.identity)
    }

    private var button: some View {
        Button(copied ? "Copied" : status.button) {
            if case .copy(let command) = status.action {
                let board = NSPasteboard.general
                board.clearContents()
                copied = board.setString(command, forType: .string)
                DispatchQueue.main.asyncAfter(deadline: .now() + 2) { copied = false }
            } else {
                perform(status.action)
            }
        }
        .fixedSize()
    }
}

// A sheet or split pane can explain its own permission only when the
// underlying connection is usable. Keep all other blocks local to the item.
private struct WindowStatusKey: EnvironmentKey {
    static let defaultValue: ConnectionStatus? = nil
}

extension EnvironmentValues {
    var windowStatus: ConnectionStatus? {
        get { self[WindowStatusKey.self] }
        set { self[WindowStatusKey.self] = newValue }
    }
}

struct WritePrompt: View {
    let blocked: String?
    @Environment(\.windowStatus) private var windowStatus
    @ObservedObject private var transport = ReadTransport.shared

    var body: some View {
        if let blocked {
            if windowStatus == nil, let status = transport.status(unreachable: false, need: .write),
               case .write = status {
                ConnectionPrompt(status: status) { _ in }
            } else if !transport.waitingForWriteAccess {
                Text(verbatim: blocked).font(.callout).textSelection(.enabled)
            }
        }
    }
}

// Legacy SSH commands report missing features in the view that requested them.
struct MiniUpdateRequired: PreferenceKey {
    static let defaultValue = false
    static func reduce(value: inout Bool, nextValue: () -> Bool) {
        value = nextValue() || value
    }
}
