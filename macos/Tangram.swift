// Draw the seven tans in a four-unit square, then export the icon master.
import AppKit

let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 1024, pixelsHigh: 1024,
    bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
    bytesPerRow: 0, bitsPerPixel: 0)!
let context = NSGraphicsContext(bitmapImageRep: bitmap)!.cgContext
context.translateBy(x: 100, y: 924)
context.scaleBy(x: 206, y: -206)
context.addPath(CGPath(roundedRect: CGRect(x: 0, y: 0, width: 4, height: 4),
    cornerWidth: 0.67, cornerHeight: 0.67, transform: nil))
context.clip()
context.setLineWidth(0.022)
context.setLineJoin(.round)
context.setStrokeColor(CGColor(red: 0.15, green: 0.23, blue: 0.29, alpha: 1))

func piece(_ rgb: Int, _ vertices: [(Int, Int)]) {
    context.setFillColor(CGColor(red: CGFloat(rgb >> 16) / 255,
        green: CGFloat((rgb >> 8) & 255) / 255, blue: CGFloat(rgb & 255) / 255, alpha: 1))
    context.addLines(between: vertices.map { CGPoint(x: $0.0, y: $0.1) })
    context.closePath()
    context.drawPath(using: .fillStroke)
}

piece(0x558f99, [(0,0), (4,0), (2,2)])
piece(0x395a76, [(0,0), (0,4), (2,2)])
piece(0xeaa450, [(4,0), (4,2), (3,3), (3,1)])
piece(0xe37963, [(1,3), (2,2), (3,3), (2,4)])
piece(0x93b9ad, [(2,2), (3,1), (3,3)])
piece(0xedc770, [(4,2), (4,4), (2,4)])
piece(0xa983a2, [(0,4), (1,3), (2,4)])

try bitmap.representation(using: .png, properties: [:])!.write(to:
    URL(fileURLWithPath: CommandLine.arguments[1]))
