import SwiftUI

// Use the property wrapper on Command Line Tools installations without SwiftUI macros.
typealias ViewState<Value> = SwiftUI.State<Value>

/// Renders agent-written markdown as native text: headings, lists, quotes, code and inline styles.
struct Markdown: View {
    struct Block {
        var text: AttributedString
        var font: Font = .body
        var marker = ""
        var depth = 0
        var code = false
        var quote = false
        var heading = false
    }

    let blocks: [Block]

    /// One line of inline markdown, for titles.
    static func inline(_ source: String) -> Text {
        let options = AttributedString.MarkdownParsingOptions(interpretedSyntax: .inlineOnlyPreservingWhitespace)
        return Text((try? AttributedString(markdown: source, options: options)) ?? AttributedString(source))
    }

    init(_ source: String) {
        guard let document = try? AttributedString(markdown: source) else {
            blocks = [Block(text: AttributedString(source))]
            return
        }
        blocks = document.runs[\.presentationIntent].map { intent, range in
            var block = Block(text: AttributedString(document[range]))
            for component in intent?.components ?? [] {
                switch component.kind {
                case .header(let level):
                    block.font = level == 1 ? .title2.bold() : level == 2 ? .title3.bold() : .headline
                    block.heading = true
                case .listItem(let ordinal) where block.marker.isEmpty:
                    let ordered = intent?.components.first {
                        $0.kind == .orderedList || $0.kind == .unorderedList
                    }?.kind == .orderedList
                    block.marker = ordered ? "\(ordinal)." : "•"
                case .orderedList, .unorderedList:
                    block.depth += 1
                case .blockQuote:
                    block.quote = true
                case .codeBlock:
                    block.font = .system(.callout, design: .monospaced)
                    block.code = true
                    if block.text.characters.last == "\n" { block.text.characters.removeLast() }
                case .thematicBreak:
                    block.text = AttributedString()
                    block.marker = "—"
                default: break
                }
            }
            return block
        }
    }

    private func gap(before index: Int) -> CGFloat {
        guard index > 0 else { return 0 }
        if blocks[index].heading { return 14 }
        if !blocks[index].marker.isEmpty && !blocks[index - 1].marker.isEmpty { return 4 }
        return 8
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            ForEach(blocks.indices, id: \.self) { index in
                let block = blocks[index]
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    if !block.marker.isEmpty { Text(block.marker).foregroundStyle(.secondary) }
                    Text(block.text).font(block.font)
                        .foregroundStyle(block.quote ? .secondary : .primary)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(block.code ? 6 : 0)
                        .frame(maxWidth: block.code ? .infinity : nil, alignment: .leading)
                        .background(block.code ? Color.secondary.opacity(0.08) : .clear, in: RoundedRectangle(cornerRadius: 4))
                }
                .padding(.leading, CGFloat(block.depth) * 12)
                .overlay(alignment: .leading) {
                    if block.quote { Rectangle().fill(.quaternary).frame(width: 2).offset(x: -8) }
                }
                .padding(.leading, block.quote ? 10 : 0)
                .padding(.top, gap(before: index))
            }
        }.textSelection(.enabled)
    }
}
