import SwiftUI
import UniformTypeIdentifiers
import ImageIO

// Capture the bytes once. The chip, the size check and the eventual SSH write
// must describe the same file even if the original changes or disappears.
struct ChiefAttachment: Identifiable {
    struct Header: Encodable {
        let name: String
        let size: Int
    }

    enum Source {
        case file(URL)
        case image(Data, UTType)
    }

    static let maxFiles = 10
    static let fileLimit = 10 * 1024 * 1024
    static let totalLimit = 20 * 1024 * 1024

    let id = UUID()
    let name: String
    let data: Data
    let thumbnail: CGImage?
    var header: Header { Header(name: name, size: data.count) }

    private struct Problem: LocalizedError {
        let errorDescription: String?
        init(_ message: String) { errorDescription = message }
    }

    init(_ source: Source, remaining: Int) throws {
        let bytes: Data
        switch source {
        case .file(let url):
            name = url.lastPathComponent
            let fd = url.withUnsafeFileSystemRepresentation { path in
                path.map { open($0, O_RDONLY | O_NONBLOCK | O_NOFOLLOW) } ?? -1
            }
            guard fd >= 0 else { throw Problem("Couldn’t open \(name). Choose a readable file.") }
            let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
            defer { try? file.close() }
            var info = stat()
            guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG else {
                throw Problem("Choose a regular file. Folders and links can’t be attached.")
            }
            try Self.checkSize(Int(info.st_size), remaining: remaining, name: name)
            bytes = try file.read(upToCount: Int(info.st_size) + 1) ?? Data()
            guard bytes.count == info.st_size else { throw Problem("\(name) changed. Attach it again.") }
        case let .image(raw, type):
            if type == .tiff, let png = NSBitmapImageRep(data: raw)?.representation(using: .png, properties: [:]) {
                name = "Pasted image.png"
                bytes = png
            } else {
                name = "Pasted image." + (type.preferredFilenameExtension ?? "img")
                bytes = raw
            }
            try Self.checkSize(bytes.count, remaining: remaining, name: name)
        }
        data = bytes
        let options: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: 80
        ]
        thumbnail = CGImageSourceCreateWithData(bytes as CFData, nil).flatMap {
            CGImageSourceCreateThumbnailAtIndex($0, 0, options as CFDictionary)
        }
    }

    private static func checkSize(_ size: Int, remaining: Int, name: String) throws {
        if size > fileLimit { throw Problem("\(name) exceeds the 10 MiB limit per file.") }
        if size > remaining { throw Problem("Attachments can total up to 20 MiB per message.") }
    }

    private static let imageTypes: [NSPasteboard.PasteboardType] = [
        .png, .init(UTType.jpeg.identifier), .init(UTType.gif.identifier), .init(UTType.webP.identifier), .tiff
    ]
    static let pasteTypes: [NSPasteboard.PasteboardType] = [.fileURL] + imageTypes + [.init(UTType.image.identifier)]

    @MainActor
    static func sources(from items: [NSPasteboardItem]) -> [Source] {
        // A Finder item may also advertise an icon or a text representation.
        items.compactMap { item in
            if let value = item.string(forType: .fileURL), let url = URL(string: value), url.isFileURL {
                return .file(url)
            }
            let preferred = imageTypes.first(where: item.types.contains)
            guard let format = preferred ?? item.types.first(where: { UTType($0.rawValue)?.conforms(to: .image) == true }),
                  let type = UTType(format.rawValue), let bytes = item.data(forType: format) else { return nil }
            return .image(bytes, type)
        }
    }
}

struct ChiefAttachmentStrip: View {
    @ObservedObject var chat: ChiefChat

    var body: some View {
        ScrollView(.horizontal) {
            HStack(spacing: 8) {
                ForEach(chat.attachments) { file in
                    HStack(spacing: 7) {
                        if let image = file.thumbnail {
                            Image(decorative: image, scale: 2)
                                .resizable().scaledToFill().frame(width: 36, height: 36)
                                .clipShape(RoundedRectangle(cornerRadius: 5))
                        } else {
                            Image(systemName: "doc").font(.title2).foregroundStyle(.secondary)
                        }
                        VStack(alignment: .leading, spacing: 2) {
                            Text(verbatim: file.name)
                                .lineLimit(1).truncationMode(.middle).frame(maxWidth: 170, alignment: .leading)
                            Text(ByteCountFormatter.string(fromByteCount: Int64(file.data.count), countStyle: .file))
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        Button { chat.removeAttachment(file.id) } label: {
                            Image(systemName: "xmark.circle.fill").foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain).help("Remove \(file.name)")
                        .accessibilityLabel("Remove \(file.name)")
                    }
                    .padding(6).background(.quaternary, in: RoundedRectangle(cornerRadius: 8))
                }
            }
        }
        .fixedSize(horizontal: false, vertical: true)
    }
}
