import CoreGraphics
import Foundation

enum Destination: String {
    case chief = "Chief", work = "Work", inbox = "Inbox"
    case merges = "Merges", backlog = "Backlog", wiki = "Wiki", activity = "Recent activity", settings = "Project Settings"

    var isPrimary: Bool { self == .chief || self == .work || self == .inbox }
    var usesSnapshot: Bool { self != .chief && self != .settings && self != .inbox && self != .merges }
}

struct ProjectViewState {
    private(set) var primary: Destination = .work
    private(set) var destination: Destination = .work
    var expanded: Set<String> = []
    var workScroll: CGFloat = 0
    var reviewOpen = false
    var showsChief: Bool { destination == .chief || (destination == .work && reviewOpen) }
    private(set) var packetID: String?

    // A hand-in may refer to a finished packet outside the snapshot. It carries no actions.
    private(set) var archivedSource: Packet?

    mutating func openPacket(_ id: String, source: Packet? = nil) {
        archivedSource = source.flatMap {
            $0.id == id && ["merged", "dismissed", "abandoned", "rejected"].contains($0.state) ? $0 : nil
        }
        show(.work)
        packetID = id
    }

    mutating func backToList() {
        packetID = nil
        archivedSource = nil
    }

    // Keep the address even if this snapshot no longer includes the packet.
    func selectedPacket(in snapshot: Snapshot) -> Packet? {
        guard let packetID else { return nil }
        if let packet = snapshot.packets.first(where: { $0.id == packetID }) { return packet }
        if let rejected = snapshot.selected_rejection, rejected.id == packetID, ["rejected", "dismissed", "abandoned"].contains(rejected.state) {
            return rejected
        }
        return archivedSource
    }

    static func scrollFraction(viewport: CGRect?, height: CGFloat) -> CGFloat {
        guard let viewport, height > viewport.height else { return 0 }
        return min(1, max(0, viewport.minY / (height - viewport.height)))
    }

    mutating func show(_ view: Destination) {
        if view.isPrimary { primary = view }
        destination = view
    }
}

// Keep packet addresses with navigation. Resolve the brief and actions from the current snapshot.
struct Workspace {
    private var views: [Connection: ProjectViewState] = [:]
    private let defaults: UserDefaults

    init(defaults: UserDefaults = .standard) { self.defaults = defaults }

    static func cycle(_ current: String, in projects: [String], by step: Int) -> String {
        guard projects.count > 1, let index = projects.firstIndex(of: current) else { return current }
        return projects[(index + step + projects.count) % projects.count]
    }

    subscript(connection: Connection) -> ProjectViewState {
        get {
            if let state = views[connection] { return state }
            var state = ProjectViewState()
            if let packet = defaults.string(forKey: key(connection) + "/packet") { state.openPacket(packet) }
            if let saved = defaults.stringArray(forKey: key(connection)) {
                for name in saved {
                    if let view = Destination(rawValue: name) { state.show(view) }
                }
            }
            return state
        }
        set {
            if views[connection]?.destination != newValue.destination {
                defaults.set([newValue.primary.rawValue, newValue.destination.rawValue], forKey: key(connection))
            }
            if self[connection].packetID != newValue.packetID {
                defaults.set(newValue.packetID, forKey: key(connection) + "/packet")
            }
            views[connection] = newValue
        }
    }

    private func key(_ connection: Connection) -> String {
        "workspace/\(connection.host)/\(connection.instance)"
    }
}
