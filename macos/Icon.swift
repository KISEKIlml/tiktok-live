import AppKit

let size = NSSize(width: 1024, height: 1024)
let image = NSImage(size: size)
image.lockFocus()
let bounds = NSRect(origin: .zero, size: size)
let background = NSBezierPath(roundedRect: bounds.insetBy(dx: 28, dy: 28), xRadius: 220, yRadius: 220)
NSGradient(starting: NSColor(calibratedRed: 0.13, green: 0.17, blue: 0.23, alpha: 1),
           ending: NSColor(calibratedRed: 0.035, green: 0.045, blue: 0.07, alpha: 1))!.draw(in: background, angle: -60)
func ring(_ x: CGFloat, _ y: CGFloat, _ color: NSColor) {
    color.setStroke()
    let path = NSBezierPath(ovalIn: NSRect(x: x, y: y, width: 510, height: 510))
    path.lineWidth = 63
    path.stroke()
}
ring(237, 287, NSColor(calibratedRed: 0.12, green: 0.89, blue: 0.92, alpha: 1))
ring(277, 259, NSColor(calibratedRed: 1, green: 0.19, blue: 0.43, alpha: 1))
ring(257, 273, .white)
NSColor(calibratedRed: 1, green: 0.22, blue: 0.39, alpha: 1).setFill()
NSBezierPath(ovalIn: NSRect(x: 395, y: 411, width: 234, height: 234)).fill()
let text = "LIVE" as NSString
let style: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 83, weight: .heavy),
                                          .foregroundColor: NSColor.white, .kern: 15]
let measured = text.size(withAttributes: style)
text.draw(at: NSPoint(x: (1024 - measured.width) / 2 + 7, y: 130), withAttributes: style)
image.unlockFocus()
let bitmap = NSBitmapImageRep(data: image.tiffRepresentation!)!
try bitmap.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: CommandLine.arguments[1]))
