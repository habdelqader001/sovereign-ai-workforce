// Draws the app's icon (the dashboard's mark on its accent colour) as the PNG files iconutil wants.
//     icon <folder>.iconset
import AppKit

let folder = URL(fileURLWithPath: CommandLine.arguments[1])
try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)

func color(_ hex: Int) -> NSColor {
    NSColor(srgbRed: CGFloat(hex >> 16 & 255) / 255, green: CGFloat(hex >> 8 & 255) / 255, blue: CGFloat(hex & 255) / 255, alpha: 1)
}

func draw(_ pixels: Int) -> Data {
    let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels, bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true,
                                  isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
    let toPixels = NSAffineTransform()                                                // a 1024 grid with the origin at the top left
    toPixels.translateX(by: 0, yBy: CGFloat(pixels))
    toPixels.scaleX(by: CGFloat(pixels) / 1024, yBy: -CGFloat(pixels) / 1024)
    toPixels.concat()
    let plate = NSBezierPath(roundedRect: NSRect(x: 100, y: 100, width: 824, height: 824), xRadius: 185, yRadius: 185)      // Apple's icon grid
    NSGradient(starting: color(0x6673EE), ending: color(0x414CC4))!.draw(in: plate, angle: 90)
    let toMark = NSAffineTransform()                                                  // the mark, drawn on its 24 grid, centred on the plate
    toMark.translateX(by: 512, yBy: 512)
    toMark.scale(by: 40)
    toMark.translateX(by: -12, yBy: -11.8)
    toMark.concat()
    NSColor.white.set()
    let lines = NSBezierPath()
    lines.lineWidth = 1.35
    lines.lineCapStyle = .round
    for end in [NSPoint(x: 12, y: 7.6), NSPoint(x: 7.8, y: 16), NSPoint(x: 16.2, y: 16)] {
        lines.move(to: NSPoint(x: 12, y: 11.7))
        lines.line(to: end)
        NSBezierPath(ovalIn: NSRect(x: end.x - 1.9, y: end.y - 1.9, width: 3.8, height: 3.8)).fill()
    }
    lines.stroke()
    NSGraphicsContext.restoreGraphicsState()
    return bitmap.representation(using: .png, properties: [:])!
}

for size in [16, 32, 128, 256, 512] {
    try draw(size).write(to: folder.appendingPathComponent("icon_\(size)x\(size).png"))
    try draw(size * 2).write(to: folder.appendingPathComponent("icon_\(size)x\(size)@2x.png"))
}
