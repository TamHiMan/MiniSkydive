import AppKit
import Combine
import MiniSkydiveKit
import SwiftUI

/// Borderless, draggable, non-activating floating NSPanel hosting the MiniSkydive Companion Bar.
final class FloatingBarPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    init(contentRect: NSRect) {
        super.init(
            contentRect: contentRect,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        level = .floating
        sharingType = .readOnly
        isOpaque = false
        backgroundColor = .clear
        hasShadow = false
        isMovableByWindowBackground = true
        hidesOnDeactivate = false
        isReleasedWhenClosed = false
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
    }
}

@MainActor
final class MiniSkydiveAppDelegate: NSObject, NSApplicationDelegate {
    private let vm = MiniSkydiveViewModel()
    private var statusItem: NSStatusItem?
    private var statusMenu: NSMenu?
    private var floatingPanel: FloatingBarPanel?
    private var settingsWindow: NSWindow?
    private var historyWindow: NSWindow?
    private var editKeyMonitor: Any?
    private var cancellables = Set<AnyCancellable>()

    /// 初始化应用菜单、状态栏、悬浮栏、系统通知订阅与语音后端；会创建窗口并启动本地服务，不直接修改用户配置值。
    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        setupMainMenu()
        installEditShortcutMonitor()
        setupMenuBar()
        setupFloatingPanel()

        vm.overlay.floatingBarWindow = floatingPanel
        if let panel = floatingPanel {
            NotificationCenter.default.publisher(for: NSWindow.didMoveNotification, object: panel)
                .receive(on: RunLoop.main)
                .sink { [weak self] _ in self?.saveFloatingPanelPosition() }
                .store(in: &cancellables)
        }
        NotificationCenter.default.publisher(for: .miniskydiveFloatingBarDragEnded)
            .receive(on: RunLoop.main)
            .sink { [weak self] note in
                guard let self, let panel = self.floatingPanel,
                      let movedWindow = note.object as? NSWindow,
                      movedWindow === panel else { return }
                self.snapFloatingPanelToNearestEdge()
            }
            .store(in: &cancellables)
        NotificationCenter.default.publisher(for: NSApplication.didChangeScreenParametersNotification)
            .receive(on: RunLoop.main)
            .sink { [weak self] _ in self?.clampFloatingPanelToVisibleScreen() }
            .store(in: &cancellables)
        vm.onToggleBarRequested = { [weak self] in
            self?.toggleFloatingPanel(focus: true)
        }

        // Keep the Floating Bar clickable above the full-screen Metal ink canvas during Draw mode (⌥D)
        vm.overlay.model.$drawModeActive
            .receive(on: DispatchQueue.main)
            .sink { [weak self] drawing in
                self?.floatingPanel?.level = drawing
                    ? NSWindow.Level(rawValue: NSWindow.Level.screenSaver.rawValue + 1)
                    : .floating
            }
            .store(in: &cancellables)

        // Reflect active/idle state on menu bar accessibility label
        vm.$phase
            .receive(on: DispatchQueue.main)
            .sink { [weak self] phase in
                self?.statusItem?.button?.setAccessibilityLabel(
                    phase == .idle ? "MiniSkydive" : "MiniSkydive，\(phase.displayTitle)"
                )
            }
            .store(in: &cancellables)

        vm.startApp()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showFloatingPanel(focus: true)
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let monitor = editKeyMonitor {
            NSEvent.removeMonitor(monitor)
            editKeyMonitor = nil
        }
        vm.shutdown()
    }

    /// 配置中文应用菜单与编辑菜单，使撤销、重做、剪切、拷贝、粘贴和全选快捷键在所有窗口生效；
    /// 无输入输出，只修改 NSApp.mainMenu，不改变快捷键映射或剪贴板内容。
    private func setupMainMenu() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "设置…", action: #selector(menuOpenSettings), keyEquivalent: ",")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出 MiniSkydive", action: #selector(menuQuit), keyEquivalent: "q")
        appMenuItem.submenu = appMenu

        let editMenuItem = NSMenuItem()
        mainMenu.addItem(editMenuItem)
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = NSMenuItem(title: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(redo)
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu

        NSApp.mainMenu = mainMenu
    }

    /// Route Cmd+V/C/X/A/Z directly to the focused text field even inside a `.nonactivatingPanel`
    /// (where `NSApp.isActive` is false and menu-bar key equivalents would otherwise be ignored).
    private func installEditShortcutMonitor() {
        editKeyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            let flags = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
            guard flags.contains(.command), !flags.contains(.control), !flags.contains(.option) else {
                return event
            }
            guard let key = event.charactersIgnoringModifiers?.lowercased() else {
                return event
            }
            if flags == [.command, .shift], key == "z" {
                if NSApp.sendAction(Selector(("redo:")), to: nil, from: nil) { return nil }
                return event
            }
            guard flags == [.command] else { return event }
            let action: Selector?
            switch key {
            case "v": action = #selector(NSText.paste(_:))
            case "c": action = #selector(NSText.copy(_:))
            case "x": action = #selector(NSText.cut(_:))
            case "a": action = #selector(NSText.selectAll(_:))
            case "z": action = Selector(("undo:"))
            default: action = nil
            }
            if let action, NSApp.sendAction(action, to: nil, from: nil) {
                return nil
            }
            return event
        }
    }

    /// 创建状态栏图标与中文快捷菜单；无输入输出，只注册菜单项与点击回调，不主动触发任务。
    private func setupMenuBar() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let btn = item.button {
            if let img = loadBrandMenuIcon() {
                btn.image = img
            } else {
                btn.image = NSImage(systemSymbolName: "waveform.circle.fill", accessibilityDescription: "MiniSkydive")
            }
            btn.target = self
            btn.action = #selector(statusItemClicked(_:))
            btn.sendAction(on: [.leftMouseUp, .rightMouseUp])
            btn.setAccessibilityLabel("MiniSkydive")
        }

        let menu = NSMenu()
        let toggleBar = NSMenuItem(title: "显示 / 隐藏悬浮栏（⌥Space）", action: #selector(menuToggleBar), keyEquivalent: "")
        toggleBar.target = self
        menu.addItem(toggleBar)

        let toggleLive = NSMenuItem(title: "切换实时语音（⌃Space）", action: #selector(menuToggleLive), keyEquivalent: "")
        toggleLive.target = self
        menu.addItem(toggleLive)

        let toggleDraw = NSMenuItem(title: "在屏幕上绘制（⌥D）", action: #selector(menuToggleDraw), keyEquivalent: "")
        toggleDraw.target = self
        menu.addItem(toggleDraw)

        menu.addItem(.separator())

        let settingsItem = NSMenuItem(title: "设置与 API…", action: #selector(menuOpenSettings), keyEquivalent: ",")
        settingsItem.target = self
        menu.addItem(settingsItem)

        let historyItem = NSMenuItem(title: "任务历史…", action: #selector(menuOpenHistory), keyEquivalent: "")
        historyItem.target = self
        menu.addItem(historyItem)

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: "退出 MiniSkydive", action: #selector(menuQuit), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)

        self.statusMenu = menu
        self.statusItem = item
    }

    @objc private func statusItemClicked(_ sender: NSStatusBarButton) {
        let event = NSApp.currentEvent
        let isRightClick = (event?.type == .rightMouseUp) || (event?.modifierFlags.contains(.control) == true)
        if isRightClick, let menu = statusMenu, let item = statusItem {
            item.menu = menu
            item.button?.performClick(nil)
            item.menu = nil
        } else {
            toggleFloatingPanel(focus: true)
        }
    }

    private func loadBrandMenuIcon() -> NSImage? {
        if let url = Bundle.main.url(forResource: "BrandMark", withExtension: "png"),
           let img = NSImage(contentsOf: url) {
            img.size = NSSize(width: 18, height: 18)
            return img
        }
        return nil
    }

    /// 创建悬浮面板，按上次收起状态与位置恢复，默认放在主屏右下角的安全范围内。
    private func setupFloatingPanel() {
        let defaults = UserDefaults.standard
        let collapsed = defaults.bool(forKey: "ms.floating.collapsed")
        let width = collapsed ? FloatingBarMetrics.collapsedFrameWidth : FloatingBarMetrics.expandedFrameWidth
        let height: CGFloat = 86
        let savedXKey = "ms.floating.originX"
        let savedYKey = "ms.floating.originY"
        let hasSavedOrigin = defaults.object(forKey: savedXKey) != nil && defaults.object(forKey: savedYKey) != nil
        let savedOrigin = hasSavedOrigin
            ? NSPoint(x: defaults.double(forKey: savedXKey), y: defaults.double(forKey: savedYKey))
            : nil
        let screen = savedOrigin.flatMap { point in
            NSScreen.screens.first { $0.visibleFrame.insetBy(dx: -40, dy: -40).contains(point) }
        } ?? NSScreen.main ?? NSScreen.screens.first
        let visible = screen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let origin = savedOrigin ?? NSPoint(
            x: visible.maxX - width - FloatingBarMetrics.margin,
            y: visible.minY + FloatingBarMetrics.margin
        )
        let rect = clampedFloatingFrame(
            NSRect(origin: origin, size: NSSize(width: width, height: height)),
            on: screen
        )
        let panel = FloatingBarPanel(contentRect: rect)

        let contentView = FloatingCompanionView(
            vm: vm,
            openSettings: { [weak self] in self?.openSettingsWindow() },
            openHistory: { [weak self] in self?.openHistoryWindow() },
            onSizeChange: { [weak self] newSize in
                self?.resizeFloatingPanel(to: newSize)
            }
        )
        let hostView = NSHostingView(rootView: contentView)
        hostView.frame = NSRect(origin: .zero, size: rect.size)
        hostView.autoresizingMask = [.width, .height]
        hostView.wantsLayer = true
        hostView.layer?.backgroundColor = NSColor.clear.cgColor
        panel.contentView = hostView
        panel.setFrame(rect, display: true)
        self.floatingPanel = panel
        saveFloatingPanelPosition()
        panel.orderFrontRegardless()
    }

    /// 根据 SwiftUI 内容尺寸调整悬浮面板；贴边时锚定最近的水平边，否则保持水平中心，
    /// 底边保持稳定，并把结果限制在当前屏幕可见区域。
    private func resizeFloatingPanel(to targetSize: CGSize) {
        guard let panel = floatingPanel else { return }
        let oldFrame = panel.frame
        let width = max(FloatingBarMetrics.collapsedFrameWidth, min(FloatingBarMetrics.expandedFrameWidth, targetSize.width))
        let height = max(72, min(680, ceil(targetSize.height)))
        let screen = screenContaining(oldFrame)
        let visible = screen?.visibleFrame
        let margin = FloatingBarMetrics.margin
        let edgeTolerance: CGFloat = 12
        let x: CGFloat
        if let visible, abs(oldFrame.maxX - (visible.maxX - margin)) <= edgeTolerance {
            x = visible.maxX - margin - width
        } else if let visible, abs(oldFrame.minX - (visible.minX + margin)) <= edgeTolerance {
            x = visible.minX + margin
        } else {
            x = oldFrame.midX - width / 2
        }
        let proposed = NSRect(
            x: x,
            y: oldFrame.minY,
            width: width,
            height: height
        )
        let frame = clampedFloatingFrame(proposed, on: screen)
        guard abs(frame.width - oldFrame.width) > 0.5 || abs(frame.height - oldFrame.height) > 0.5
            || abs(frame.origin.x - oldFrame.origin.x) > 0.5 || abs(frame.origin.y - oldFrame.origin.y) > 0.5 else { return }
        panel.setFrame(frame, display: true, animate: false)
        saveFloatingPanelPosition()
    }

    /// 返回与窗口相交面积最大的可见屏幕；无交集时回退主屏，保证多屏断开后可恢复。
    private func screenContaining(_ frame: NSRect) -> NSScreen? {
        let screens = NSScreen.screens
        if let best = screens.max(by: { lhs, rhs in
            let left = lhs.visibleFrame.intersection(frame)
            let right = rhs.visibleFrame.intersection(frame)
            return left.width * left.height < right.width * right.height
        }) {
            let intersection = best.visibleFrame.intersection(frame)
            if !intersection.isNull && intersection.width > 0 && intersection.height > 0 {
                return best
            }
        }
        return NSScreen.main ?? screens.first
    }

    /// 把候选窗口框钳制到指定屏幕可见范围内，预留边距并避免 Dock/菜单栏遮挡。
    private func clampedFloatingFrame(_ candidate: NSRect, on screen: NSScreen?) -> NSRect {
        guard let screen else { return candidate }
        let visible = screen.visibleFrame
        var frame = candidate
        frame.size.width = min(frame.width, visible.width)
        frame.size.height = min(frame.height, visible.height)
        let marginX = min(FloatingBarMetrics.margin, max(0, (visible.width - frame.width) / 2))
        let marginY = min(FloatingBarMetrics.margin, max(0, (visible.height - frame.height) / 2))
        frame.origin.x = max(visible.minX + marginX, min(frame.origin.x, visible.maxX - frame.width - marginX))
        frame.origin.y = max(visible.minY + marginY, min(frame.origin.y, visible.maxY - frame.height - marginY))
        return frame
    }

    /// 保存悬浮窗左下角位置到 UserDefaults；仅记录窗口坐标，不保存内容或用户输入。
    private func saveFloatingPanelPosition() {
        guard let panel = floatingPanel else { return }
        UserDefaults.standard.set(Double(panel.frame.origin.x), forKey: "ms.floating.originX")
        UserDefaults.standard.set(Double(panel.frame.origin.y), forKey: "ms.floating.originY")
    }

    /// 拖动结束后若靠近屏幕边缘则吸附；吸附结果再经可见区域约束并持久化。
    private func snapFloatingPanelToNearestEdge() {
        guard let panel = floatingPanel, let screen = screenContaining(panel.frame) else { return }
        let visible = screen.visibleFrame
        let threshold: CGFloat = 40
        let margin = FloatingBarMetrics.margin
        var frame = panel.frame
        if abs(frame.minX - visible.minX) <= threshold {
            frame.origin.x = visible.minX + margin
        } else if abs(frame.maxX - visible.maxX) <= threshold {
            frame.origin.x = visible.maxX - frame.width - margin
        }
        if abs(frame.minY - visible.minY) <= threshold {
            frame.origin.y = visible.minY + margin
        } else if abs(frame.maxY - visible.maxY) <= threshold {
            frame.origin.y = visible.maxY - frame.height - margin
        }
        frame = clampedFloatingFrame(frame, on: screen)
        if frame != panel.frame {
            panel.setFrame(frame, display: true, animate: true)
        }
        saveFloatingPanelPosition()
    }

    /// 屏幕分辨率或外接屏变化时把悬浮窗拉回当前可见区域；只调整窗口位置。
    private func clampFloatingPanelToVisibleScreen() {
        guard let panel = floatingPanel else { return }
        let proposed = panel.frame
        let targetScreen = screenContaining(proposed) ?? NSScreen.main
        let frame = clampedFloatingFrame(proposed, on: targetScreen)
        if frame != panel.frame {
            panel.setFrame(frame, display: true, animate: false)
            saveFloatingPanelPosition()
        }
    }

    func showFloatingPanel(focus: Bool = false) {
        guard let panel = floatingPanel else { return }
        panel.orderFrontRegardless()
        if focus {
            panel.makeKey()
        }
    }

    func toggleFloatingPanel(focus: Bool = false) {
        guard let panel = floatingPanel else { return }
        if panel.isVisible {
            panel.orderOut(nil)
        } else {
            showFloatingPanel(focus: focus)
        }
    }

    /// 打开或置前设置窗口；无输入输出，会创建窗口并激活 App，不修改配置值或权限。
    func openSettingsWindow() {
        if let win = settingsWindow {
            win.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            return
        }
        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 680, height: 500),
            styleMask: [.titled, .closable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        win.title = "MiniSkydive 设置"
        win.isReleasedWhenClosed = false
        win.center()
        win.contentView = NSHostingView(rootView: SettingsWindowView(vm: vm))
        win.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        self.settingsWindow = win
    }

    /// 打开或置前任务历史窗口；无输入输出，只恢复或创建本地窗口，不请求网络数据。
    func openHistoryWindow() {
        if let win = historyWindow {
            win.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            return
        }
        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 540, height: 480),
            styleMask: [.titled, .closable, .resizable],
            backing: .buffered,
            defer: false
        )
        win.title = "MiniSkydive 任务历史"
        win.isReleasedWhenClosed = false
        win.center()
        win.contentView = NSHostingView(rootView: HistoryWindowView(vm: vm))
        win.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        self.historyWindow = win
    }

    @objc private func menuToggleBar() { toggleFloatingPanel(focus: true) }
    @objc private func menuToggleLive() { vm.toggleLive() }
    @objc private func menuToggleDraw() { vm.overlay.toggleDrawMode() }
    @objc private func menuOpenSettings() { openSettingsWindow() }
    @objc private func menuOpenHistory() { openHistoryWindow() }
    @objc private func menuQuit() { NSApp.terminate(nil) }
}

@main
struct MiniSkydiveEntrypoint {
    static func main() {
        let app = NSApplication.shared
        let delegate = MiniSkydiveAppDelegate()
        app.delegate = delegate
        app.run()
    }
}
