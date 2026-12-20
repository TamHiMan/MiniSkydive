import AppKit

private final class InkButton: NSButton {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

/// A separate hit region, even when the canvas is entirely click-through.
final class SkydiveInkToolbar: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
    private let draw = InkButton()
    private let brush = InkButton()
    private let swatch = InkButton()
    weak var controller: OverlayController?
    private let display: NSScreen

    init(screen: NSScreen) {
        display = screen
        let area = screen.visibleFrame
        let frame = CGRect(x: area.maxX - 354, y: area.maxY - 60, width: 330, height: 40)
        super.init(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        level = .screenSaver
        sharingType = .readOnly
        isOpaque = false
        backgroundColor = .clear
        hasShadow = true
        isReleasedWhenClosed = false
        hidesOnDeactivate = false
        ignoresMouseEvents = false
        animationBehavior = .none
        collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
        appearance = NSAppearance(named: .darkAqua)
        let root = NSView(frame: NSRect(origin: .zero, size: frame.size))
        contentView = root
        root.addSubview(makeGlass(frame: root.bounds, radius: 20))
        for x in [104, 190, 284] {
            let divider = NSView(frame: NSRect(x: x, y: 11, width: 1, height: 18))
            divider.wantsLayer = true
            divider.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.24).cgColor
            root.addSubview(divider)
        }
        let clear = InkButton()
        for b in [clear, draw, brush, swatch] {
            b.isBordered = false
            b.focusRingType = .none
            b.target = self
            b.font = .systemFont(ofSize: 14, weight: .medium)
            b.contentTintColor = .white
            b.imagePosition = .imageLeft
            b.imageHugsTitle = true
            root.addSubview(b)
        }
        clear.frame = NSRect(x: 3, y: 1, width: 101, height: 38)
        clear.title = "清除 · Esc"
        clear.toolTip = "清除屏幕绘制与字幕（Esc）"
        clear.action = #selector(clearPressed)
        draw.frame = NSRect(x: 105, y: 1, width: 85, height: 38)
        draw.action = #selector(drawPressed)
        brush.frame = NSRect(x: 191, y: 1, width: 94, height: 38)
        brush.action = #selector(brushPressed)
        brush.toolTip = "在画笔与荧光笔之间切换"
        swatch.frame = NSRect(x: 285, y: 1, width: 40, height: 38)
        swatch.imagePosition = .imageOnly
        swatch.action = #selector(colorPressed)
        swatch.image = NSImage(systemSymbolName: "circle.fill", accessibilityDescription: "墨迹颜色")?
            .withSymbolConfiguration(.init(pointSize: 21, weight: .medium))
    }

    /// 根据绘制开关、画笔类型、颜色名和可见性刷新工具条标题与提示；
    /// 仅更新 AppKit 控件外观与辅助说明，不改变绘制状态或捕获输入。
    func update(drawing: Bool, marker: Bool, color: String, visible: Bool) {
        draw.title = drawing ? " 完成" : " 绘制"
        draw.image = NSImage(systemSymbolName: drawing ? "checkmark" : "pencil", accessibilityDescription: nil)
        draw.contentTintColor = drawing ? .systemMint : .white
        draw.toolTip = drawing ? "恢复鼠标穿透（⌥D）" : "在屏幕上绘制（⌥D）"
        brush.title = marker ? " 荧光笔" : " 画笔"
        brush.image = NSImage(systemSymbolName: marker ? "highlighter" : "pencil.tip", accessibilityDescription: nil)
        brush.contentTintColor = marker ? .systemYellow : .white
        swatch.contentTintColor = InkPalette.color(color)
        let colorName = localizedColorName(color)
        swatch.toolTip = "\(colorName) · 切换下一个颜色"
        swatch.setAccessibilityLabel("墨迹颜色：\(colorName)。选择下一个颜色")
        if visible {
            // The floating controls also default to the upper right.
            let area = display.visibleFrame
            var rect = NSRect(x: area.maxX - frame.width - 24, y: area.maxY - frame.height - 20,
                              width: frame.width, height: frame.height)
            if let controls = NSApp.windows.first(where: {
                $0 !== self && $0.isVisible && $0.styleMask.contains(.titled) && $0.frame.intersects(rect)
            }) {
                rect.origin.x = max(area.minX + 8, controls.frame.minX - rect.width - 12)
            }
            if rect != frame { setFrame(rect, display: true) }
            if !isVisible { orderFrontRegardless() }
        }
        if !visible && isVisible { orderOut(nil) }
    }

    /// 将墨迹调色板协议名转换为中文颜色名；仅用于辅助说明，不改变颜色值或切换顺序。
    private func localizedColorName(_ rawName: String) -> String {
        switch rawName.lowercased() {
        case "coral": return "珊瑚红"
        case "amber", "yellow", "gold": return "琥珀黄"
        case "sky", "blue", "cyan", "teal": return "天空蓝"
        case "mint", "green", "emerald", "lime": return "薄荷绿"
        case "violet", "purple", "indigo": return "紫罗兰"
        case "white", "cream": return "白色"
        case "ink", "black", "navy": return "墨黑"
        case "gray", "grey", "silver": return "灰色"
        case "red", "crimson", "maroon": return "红色"
        case "pink", "rose", "magenta": return "粉色"
        case "orange", "peach": return "橙色"
        case "brown", "chocolate", "tan", "beige": return "棕色"
        default: return rawName
        }
    }

    @objc private func clearPressed() { controller?.clearInk() }
    @objc private func drawPressed() { controller?.toggleDrawMode() }
    @objc private func brushPressed() {
        guard let controller else { return }
        controller.setDrawMode(controller.model.drawModeActive, tool: controller.model.inkTool == .marker ? .pen : .marker)
    }
    @objc private func colorPressed() {
        guard let controller else { return }
        let palette = InkPalette.names
        let index = palette.firstIndex(of: controller.model.inkColor) ?? -1
        controller.setDrawMode(controller.model.drawModeActive, color: palette[(index + 1) % palette.count])
    }
}

/// Above the hosting view only while Draw is armed. No event is posted to the desktop.
final class DoodleInput: NSView {
    weak var canvas: MetalInkCanvas?
    weak var controller: OverlayController?
    override var isFlipped: Bool { true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func resetCursorRects() { addCursorRect(bounds, cursor: .crosshair) }

    override func mouseDown(with event: NSEvent) {
        guard let canvas, let controller, controller.model.drawModeActive else { return }
        let marker = controller.model.inkTool == .marker || event.modifierFlags.contains(.shift)
        canvas.beginDoodle(at: convert(event.locationInWindow, from: nil),
                           color: InkPalette.color(controller.model.inkColor),
                           width: marker ? 38 : 6, marker: marker)
    }
    override func mouseDragged(with event: NSEvent) {
        canvas?.continueDoodle(at: convert(event.locationInWindow, from: nil))
    }
    override func mouseUp(with event: NSEvent) {
        canvas?.continueDoodle(at: convert(event.locationInWindow, from: nil))
        canvas?.endDoodle()
    }
}

/// Works even before the first client session. Leave Esc available to the
/// session's kill switch and ignore MiniSkydive's own posted keystrokes.
final class InkShortcuts {
    private var monitors: [Any] = []
    private weak var controller: OverlayController?

    init(controller: OverlayController) {
        self.controller = controller
        if let local = NSEvent.addLocalMonitorForEvents(matching: .keyDown, handler: { [weak self] event in
            self?.handle(event) == true ? nil : event
        }) { monitors.append(local) }
        if let global = NSEvent.addGlobalMonitorForEvents(matching: .keyDown, handler: { [weak self] event in
            _ = self?.handle(event)
        }) { monitors.append(global) }
    }

    deinit { monitors.forEach(NSEvent.removeMonitor) }

    private func handle(_ event: NSEvent) -> Bool {
        guard event.keyCode == Keys.escapeKeyCode, !event.isARepeat,
              event.cgEvent?.getIntegerValueField(.eventSourceUserData) != MiniSkydive.eventTag,
              let controller, controller.handlesEscape else { return false }
        controller.clearInk()
        return true
    }
}
