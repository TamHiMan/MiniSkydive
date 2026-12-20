import AppKit
import MiniSkydiveKit
import SwiftUI

// MARK: - MiniSkydive Adaptive Design Tokens (Light/Dark macOS Material + Indigo/Cyan/Emerald Spectrum)

enum MSDesign {
    static func adaptive(_ lightHex: UInt32, _ darkHex: UInt32, lightAlpha: CGFloat = 1, darkAlpha: CGFloat = 1) -> Color {
        Color(nsColor: NSColor(name: nil) { app in
            let isDark = app.bestMatch(from: [.darkAqua, .vibrantDark, .accessibilityHighContrastDarkAqua]) != nil
            return isDark ? NSColor(hex: darkHex, alpha: darkAlpha) : NSColor(hex: lightHex, alpha: lightAlpha)
        })
    }

    static let indigo = adaptive(0x4F46E5, 0x6366F1)
    static let indigoHi = adaptive(0x6366F1, 0x818CF8)
    static let sky = adaptive(0x06B6D4, 0x22D3EE)
    static let emerald = adaptive(0x059669, 0x10B981)
    static let amber = adaptive(0xD97706, 0xF59E0B)
    static let rose = adaptive(0xE11D48, 0xFB7185)
    static let purple = adaptive(0x7C3AED, 0xA855F7)
}

enum FloatingBarMetrics {
    static let expandedBarWidth: CGFloat = 560
    static let expandedFrameWidth: CGFloat = 596
    static let collapsedBarWidth: CGFloat = 148
    static let collapsedFrameWidth: CGFloat = 184
    static let barHeight: CGFloat = 52
    static let margin: CGFloat = 16
}

extension Notification.Name {
    static let miniskydiveFloatingBarDragEnded = Notification.Name("miniskydive.floatingBar.dragEnded")
}

/// AppKit 拖动桥：只处理把手上的左键拖动，不接管输入框、按钮或其他界面事件。
private struct WindowDragHandle: NSViewRepresentable {
    /// 创建只负责拖动的 AppKit 视图；无输入，返回独立的拖动把手视图。
    func makeNSView(context: Context) -> DragHandleView {
        DragHandleView()
    }

    /// SwiftUI 状态刷新时保持现有 AppKit 视图不变；无输入输出或副作用。
    func updateNSView(_ nsView: DragHandleView, context: Context) {}
}

private final class DragHandleView: NSView {
    // 拖动基准与累计状态只存在于当前鼠标手势内，松手后立即清空。
    private var dragStartWindowOrigin: NSPoint?
    private var dragStartScreenLocation: NSPoint?

    // 把手不参与键盘焦点，避免抢走输入框的焦点。
    override var acceptsFirstResponder: Bool { false }

    /// 允许非激活悬浮窗在第一次点击时立即开始拖动；无输入输出。
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool {
        true
    }

    /// 在把手上显示张手光标；只修改当前视图的鼠标光标区域。
    override func resetCursorRects() {
        addCursorRect(bounds, cursor: .openHand)
    }

    /// 记录左键按下时的屏幕鼠标位置与窗口原点，为后续逐帧拖动建立稳定基准；无外部副作用。
    override func mouseDown(with event: NSEvent) {
        dragStartWindowOrigin = window?.frame.origin
        dragStartScreenLocation = window?.convertPoint(toScreen: event.locationInWindow)
    }

    /// 用事件自带的鼠标坐标计算全局位移并逐帧移动窗口，避免嵌套事件跟踪丢失拖动；只修改窗口位置。
    override func mouseDragged(with event: NSEvent) {
        guard let windowStart = dragStartWindowOrigin,
              let mouseStart = dragStartScreenLocation,
              let window else { return }
        let current = window.convertPoint(toScreen: event.locationInWindow)
        window.setFrameOrigin(
            NSPoint(
                x: windowStart.x + current.x - mouseStart.x,
                y: windowStart.y + current.y - mouseStart.y
            )
        )
        NSCursor.closedHand.set()
    }

    /// 结束拖动、恢复张手光标并发布拖动结束通知，供应用层执行边缘吸附与位置持久化。
    override func mouseUp(with event: NSEvent) {
        dragStartWindowOrigin = nil
        dragStartScreenLocation = nil
        NSCursor.openHand.set()
        if let window {
            NotificationCenter.default.post(
                name: .miniskydiveFloatingBarDragEnded,
                object: window
            )
        }
    }
}

struct IndigoSwitchStyle: ToggleStyle {
    func makeBody(configuration: Configuration) -> some View {
        HStack {
            configuration.label
            Spacer(minLength: 8)
            ZStack(alignment: configuration.isOn ? .trailing : .leading) {
                Capsule()
                    .fill(configuration.isOn ? MSDesign.indigo : Color.primary.opacity(0.16))
                    .frame(width: 34, height: 19)
                Circle()
                    .fill(.white)
                    .shadow(color: .black.opacity(0.18), radius: 1, y: 1)
                    .frame(width: 15, height: 15)
                    .padding(.horizontal, 2)
            }
            .animation(.spring(response: 0.22, dampingFraction: 0.82), value: configuration.isOn)
            .onTapGesture { configuration.isOn.toggle() }
        }
    }
}

struct MSPrimaryButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 12, weight: .semibold))
            .foregroundStyle(.white)
            .padding(.horizontal, 12)
            .padding(.vertical, 6)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(LinearGradient(colors: [MSDesign.indigo, MSDesign.sky], startPoint: .topLeading, endPoint: .bottomTrailing))
                    .opacity(configuration.isPressed ? 0.82 : 1.0)
            )
    }
}

struct MSSecondaryButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 12, weight: .medium))
            .foregroundStyle(.primary)
            .padding(.horizontal, 11)
            .padding(.vertical, 5.5)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(Color.primary.opacity(configuration.isPressed ? 0.14 : 0.08))
            )
            .overlay(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .stroke(Color.primary.opacity(0.14), lineWidth: 0.8)
            )
    }
}

// MARK: - MiniSkydive Floating Companion Bar (560pt Frosted Material Capsule + Indigo/Cyan Gradient Border)

struct FloatingCompanionView: View {
    @ObservedObject var vm: MiniSkydiveViewModel
    var openSettings: () -> Void
    var openHistory: () -> Void
    var onSizeChange: (CGSize) -> Void

    @FocusState private var inputFocused: Bool
    @State private var drawer: DrawerKind = .none
    @AppStorage("ms.floating.collapsed") private var isCollapsed = false

    enum DrawerKind { case none, ink, api, activity }

    private let barWidth = FloatingBarMetrics.expandedBarWidth

    /// 根据收起状态在完整悬浮栏与小胶囊之间切换，并上报实际布局尺寸供窗口同步。
    var body: some View {
        Group {
            if isCollapsed {
                compactFloatingBar
            } else {
                expandedContent
            }
        }
        .padding(.horizontal, 18)
        .padding(.top, isCollapsed ? 10 : 14)
        .padding(.bottom, isCollapsed ? 10 : 16)
        .frame(width: isCollapsed ? FloatingBarMetrics.collapsedFrameWidth : FloatingBarMetrics.expandedFrameWidth)
        .fixedSize(horizontal: false, vertical: true)
        .background(
            GeometryReader { geo in
                Color.clear
                    .onAppear { onSizeChange(geo.size) }
                    .onChange(of: geo.size) { _, size in onSizeChange(size) }
            }
        )
        .animation(.spring(response: 0.24, dampingFraction: 0.86), value: isCollapsed)
        .animation(.spring(response: 0.24, dampingFraction: 0.86), value: drawer)
        .animation(.spring(response: 0.24, dampingFraction: 0.86), value: vm.bubble?.id)
    }

    /// 完整悬浮栏：按状态组合权限提示、回复卡、抽屉与主输入栏；不改变后端数据。
    private var expandedContent: some View {
        VStack(alignment: .center, spacing: 10) {
            if let note = vm.connectionNote, vm.connection != .connected {
                connectionStrip(note)
            } else if vm.connection == .connected,
                      !vm.permissionBannerDismissed,
                      (vm.screenCaptureBlocked || vm.micCaptureBlocked || vm.micSilentWarning || vm.accessibilityBlocked) {
                permissionWarningStrip
            }

            if let b = vm.bubble, !b.usesScreenCaption {
                liveResponseCard(b)
                    .transition(.opacity.combined(with: .move(edge: .bottom)))
            }

            switch drawer {
            case .none:
                EmptyView()
            case .ink:
                inkDrawerCard
                    .transition(.opacity.combined(with: .move(edge: .bottom)))
            case .api:
                apiDrawerCard
                    .transition(.opacity.combined(with: .move(edge: .bottom)))
            case .activity:
                activityDrawerCard
                    .transition(.opacity.combined(with: .move(edge: .bottom)))
            }

            mainFloatingBar
        }
    }

    // MARK: - Phase Badge Info

    /// 将后端阶段词转换为简洁中文标签；仅影响显示文本，不改变协议状态判断。
    private var phaseDisplay: (label: String, color: Color, busy: Bool) {
        switch vm.connection {
        case .offline: return ("离线", .secondary, false)
        case .connecting: return ("连接中", MSDesign.amber, false)
        case .unreachable: return ("重试", MSDesign.rose, false)
        case .connected:
            if vm.isSpeaking {
                return ("正在收音", MSDesign.sky, false)
            }
            let busy = vm.activeTask != nil || vm.phase == .working
            let word = vm.phaseLabel.trimmingCharacters(in: .whitespacesAndNewlines)
            if !vm.liveEnabled && !busy {
                return ("已暂停", MSDesign.amber, false)
            }
            let lower = word.lowercased()
            let localized = localizedPhaseWord(word)
            if lower.contains("plan") || lower.contains("think") {
                return (localized, MSDesign.indigo, true)
            }
            if lower.contains("search") || lower.contains("recall") {
                return (localized, MSDesign.sky, true)
            }
            if lower.contains("tool") || lower.contains("bash") {
                return (localized, MSDesign.amber, true)
            }
            if lower.contains("action") || busy {
                return ((word.isEmpty ? "执行中" : localized), MSDesign.sky, true)
            }
            if !word.isEmpty && vm.phase == .listening {
                return ("聆听中", MSDesign.emerald, false)
            }
            return vm.liveEnabled ? ("实时在线", MSDesign.emerald, false) : ("已暂停", MSDesign.amber, false)
        }
    }

    /// 输入后端阶段词，输出界面用中文短语；无匹配时原样返回，不产生副作用。
    private func localizedPhaseWord(_ word: String) -> String {
        let trimmed = word.trimmingCharacters(in: .whitespacesAndNewlines)
        let lower = trimmed.lowercased()
        if lower.contains("plan") { return "规划中" }
        if lower.contains("think") { return "思考中" }
        if lower.contains("search") { return "搜索中" }
        if lower.contains("recall") || lower.contains("memory") { return "回忆中" }
        if lower.contains("bash") || lower.contains("terminal") || lower.contains("command") { return "执行命令" }
        if lower.contains("tool") { return "调用工具" }
        if lower.contains("action") || lower.contains("acting") { return "执行中" }
        if lower.contains("work") { return "处理中" }
        if lower.contains("listen") { return "聆听中" }
        if lower.contains("idle") { return "空闲" }
        if lower.contains("pause") { return "已暂停" }
        if lower.contains("error") { return "出错" }
        return trimmed
    }

    /// 生成带 AppKit 拖动桥的 28×40pt 把手，遮住图标的命中测试但保留拖动事件。
    private var dragHandle: some View {
        ZStack {
            WindowDragHandle()
            Image(systemName: "line.3.horizontal")
                .font(.system(size: 11, weight: .semibold))
                .foregroundStyle(.secondary)
                .allowsHitTesting(false)
        }
        .frame(width: 28, height: 40)
        .contentShape(Rectangle())
        .help("按住拖动悬浮栏")
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("拖动悬浮栏")
    }

    /// 生成 148×52pt 收起胶囊，仅保留拖动、语音开关和展开入口以减少遮挡。
    private var compactFloatingBar: some View {
        let info = phaseDisplay
        return HStack(spacing: 4) {
            dragHandle

            Button {
                if vm.liveEnabled {
                    vm.stopCurrentTask()
                    vm.setLive(false)
                } else {
                    vm.setLive(true)
                }
            } label: {
                HStack(spacing: 5) {
                    ZStack {
                        Circle()
                            .fill(vm.liveEnabled ? info.color.opacity(0.18) : Color.primary.opacity(0.08))
                            .frame(width: 24, height: 24)
                        if vm.liveEnabled {
                            BarWaveform(speaking: vm.isSpeaking, level: Double(vm.micLevel), color: info.color)
                        } else {
                            Image(systemName: "mic.slash.fill")
                                .font(.system(size: 10, weight: .semibold))
                                .foregroundStyle(.secondary)
                        }
                    }
                    Text(info.label)
                        .font(.system(size: 9.5, weight: .bold, design: .monospaced))
                        .foregroundStyle(vm.liveEnabled ? info.color : .secondary)
                        .lineLimit(1)
                        .minimumScaleFactor(0.8)
                }
                .frame(minWidth: 68, alignment: .leading)
            }
            .buttonStyle(.plain)
            .help(vm.liveEnabled ? "点击暂停语音与视觉监听（⌃Space）" : "点击开启语音与视觉监听（⌃Space）")

            Button {
                expandBar()
            } label: {
                Image(systemName: "chevron.up")
                    .font(.system(size: 11, weight: .bold))
                    .foregroundStyle(MSDesign.indigo)
                    .frame(width: 26, height: 28)
                    .background(Circle().fill(MSDesign.indigo.opacity(0.10)))
            }
            .buttonStyle(.plain)
            .help("展开悬浮栏")
            .accessibilityLabel("展开悬浮栏")
        }
        .padding(.horizontal, 7)
        .frame(width: FloatingBarMetrics.collapsedBarWidth, height: FloatingBarMetrics.barHeight)
        .background(
            Capsule()
                .fill(.regularMaterial)
                .shadow(color: Color.black.opacity(0.22), radius: 10, y: 4)
        )
        .overlay(
            Capsule()
                .stroke(
                    LinearGradient(
                        colors: [
                            (vm.isSpeaking ? MSDesign.sky : MSDesign.indigo).opacity(0.76),
                            (vm.isSpeaking ? MSDesign.indigo : MSDesign.sky).opacity(0.62),
                        ],
                        startPoint: .topLeading,
                        endPoint: .bottomTrailing
                    ),
                    lineWidth: 1.5
                )
        )
    }

    /// 收起为小胶囊：关闭抽屉并释放输入焦点，然后持久化收起状态；不改变窗口位置或语音后端。
    private func collapseBar() {
        drawer = .none
        inputFocused = false
        isCollapsed = true
    }

    /// 从小胶囊恢复完整悬浮栏；只修改并持久化界面状态，不改变窗口位置或语音监听状态。
    private func expandBar() {
        isCollapsed = false
    }

    // MARK: - Main Slim 52pt Floating Bar

    private var mainFloatingBar: some View {
        let info = phaseDisplay
        let hasText = !vm.draftText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty

        return HStack(spacing: 10) {
            dragHandle

            // Left: Live Voice & Vision toggle pill with animated sine waveform
            Button {
                if vm.liveEnabled {
                    vm.stopCurrentTask()
                    vm.setLive(false)
                } else {
                    vm.setLive(true)
                }
            } label: {
                HStack(spacing: 7) {
                    ZStack {
                        Circle()
                            .fill(vm.liveEnabled ? info.color.opacity(0.18) : Color.primary.opacity(0.08))
                            .frame(width: 30, height: 30)
                        if vm.liveEnabled {
                            BarWaveform(speaking: vm.isSpeaking, level: Double(vm.micLevel), color: info.color)
                        } else {
                            Image(systemName: "mic.slash.fill")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundStyle(.secondary)
                        }
                    }
                    Text(info.label)
                        .font(.system(size: 10, weight: .bold, design: .monospaced))
                        .foregroundStyle(vm.liveEnabled ? info.color : .secondary)
                        .lineLimit(1)
                        .frame(maxWidth: 116, alignment: .leading)
                        .fixedSize(horizontal: true, vertical: false)
                        .padding(.trailing, 4)
                }
                .padding(.leading, 3)
                .padding(.trailing, 6)
                .frame(height: 36)
                .background(Capsule().fill(vm.liveEnabled ? info.color.opacity(0.15) : Color.primary.opacity(0.08)))
                .overlay(Capsule().strokeBorder(vm.liveEnabled ? info.color.opacity(0.72) : Color.primary.opacity(0.30), lineWidth: 1.2))
                .clipShape(Capsule())
            }
            .buttonStyle(.plain)
            .help(vm.liveEnabled ? "点击暂停语音与视觉监听（⌃Space）" : "点击开启语音与视觉监听（⌃Space）")

            // Center: Direct inline prompt input
            TextField(info.busy ? "正在向 MiniSkydive 提问…" : "向 MiniSkydive 提问，或直接说话…", text: $vm.draftText)
                .textFieldStyle(.plain)
                .font(.system(size: 13.5, weight: .regular))
                .foregroundStyle(.primary)
                .focused($inputFocused)
                .onSubmit {
                    if hasText { vm.submitDraft() }
                }

            // Primary action: Stop (when running) OR Send (when text entered)
            if info.busy && !hasText {
                Button { vm.stopCurrentTask() } label: {
                    HStack(spacing: 4) {
                        RoundedRectangle(cornerRadius: 1.5).fill(.white).frame(width: 7, height: 7)
                        Text("停止").font(.system(size: 11.5, weight: .semibold)).foregroundStyle(.white)
                    }
                    .padding(.horizontal, 10)
                    .frame(height: 30)
                    .background(Capsule().fill(MSDesign.rose))
                }
                .buttonStyle(.plain)
                .help("停止当前动作（Esc）")
            } else if hasText {
                Button { vm.submitDraft() } label: {
                    Image(systemName: "arrow.up")
                        .font(.system(size: 12, weight: .bold))
                        .foregroundStyle(.white)
                        .frame(width: 30, height: 30)
                        .background(
                            Circle().fill(
                                LinearGradient(colors: [MSDesign.indigo, MSDesign.sky], startPoint: .topLeading, endPoint: .bottomTrailing)
                            )
                        )
                }
                .buttonStyle(.plain)
            }

            // Subtle divider
            Rectangle()
                .fill(Color.primary.opacity(0.12))
                .frame(width: 0.8, height: 20)

            // Right: Compact drawer toggles
            HStack(spacing: 4) {
                barIconButton(
                    "paintbrush.pointed",
                    active: drawer == .ink || vm.overlay.model.drawModeActive || vm.overlay.model.hasActiveInk,
                    help: "屏幕绘制与字幕（⌥D）"
                ) {
                    drawer = (drawer == .ink) ? .none : .ink
                }
                barIconButton("key.horizontal", active: drawer == .api, help: "API 地址、模型与 Token") {
                    drawer = (drawer == .api) ? .none : .api
                    if drawer == .api {
                        Task { await vm.syncConfigFromBackend() }
                    }
                }
                barIconButton("list.bullet.rectangle", active: drawer == .activity, help: "当前与最近任务") {
                    drawer = (drawer == .activity) ? .none : .activity
                }
                barIconButton("chevron.down", active: false, help: "收起为小胶囊", action: collapseBar)
                barIconButton("gearshape", active: false, help: "设置", action: openSettings)
            }
        }
        .padding(.horizontal, 9)
        .frame(width: barWidth, height: 52)
        .background(
            Capsule()
                .fill(.regularMaterial)
                .shadow(color: Color.black.opacity(0.22), radius: 10, y: 4)
        )
        .overlay(
            Capsule()
                .stroke(
                    LinearGradient(
                        colors: [
                            (vm.isSpeaking || inputFocused ? MSDesign.sky : MSDesign.indigo).opacity(vm.isSpeaking || inputFocused ? 0.95 : 0.72),
                            (vm.isSpeaking || inputFocused ? MSDesign.indigo : MSDesign.sky).opacity(vm.isSpeaking || inputFocused ? 0.90 : 0.60),
                        ],
                        startPoint: .topLeading,
                        endPoint: .bottomTrailing
                    ),
                    lineWidth: vm.isSpeaking || inputFocused ? 1.8 : 1.5
                )
        )
    }

    /// 生成工具栏图标按钮，统一 28×28pt 命中区、激活配色、中文提示与无障碍标签；无业务副作用。
    private func barIconButton(_ icon: String, active: Bool, help: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: icon)
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(active ? MSDesign.indigo : .secondary)
                .frame(width: 28, height: 28)
                .background(Circle().fill(active ? MSDesign.indigo.opacity(0.14) : Color.clear))
        }
        .buttonStyle(.plain)
        .help(help)
        .accessibilityLabel(help)
    }

    // MARK: - Connection Alert

    private func connectionStrip(_ note: String) -> some View {
        HStack(spacing: 8) {
            Image(systemName: "wifi.exclamationmark")
                .foregroundStyle(MSDesign.amber)
            Text(note)
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(.primary)
                .lineLimit(2)
            Spacer()
            Button("重新连接") {
                vm.bootAndConnect()
            }
            .buttonStyle(MSSecondaryButtonStyle())
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .frame(width: barWidth)
        .background(drawerSurface(stroke: MSDesign.amber.opacity(0.65)))
    }

    private var permissionWarningStrip: some View {
        let micNotDetermined = vm.micCaptureBlocked && vm.micAuthStatus == .notDetermined
        let needScreen = vm.screenCaptureBlocked
        let onlySilent = !needScreen && !vm.micCaptureBlocked && vm.micSilentWarning
        let onlyAccessibility = !needScreen && !vm.micCaptureBlocked && !vm.micSilentWarning && vm.accessibilityBlocked

        let msg: String = {
            if micNotDetermined && !needScreen {
                return "实时语音控制需要麦克风权限。"
            } else if needScreen {
                return "需要屏幕录制权限——请在“系统设置”启用 MiniSkydive；如有旧条目请移除后重加，以后更新无需重授。"
            } else if onlySilent {
                return "当前麦克风没有检测到声音——请检查声音输入，或点击“重试”。"
            } else if onlyAccessibility {
                return "桌面控制需要辅助功能权限——请在“系统设置 → 辅助功能”中启用 MiniSkydive。"
            } else {
                return "麦克风权限被拒绝——请在“系统设置 → 麦克风”中启用 MiniSkydive，然后重新启动。"
            }
        }()

        return HStack(spacing: 8) {
            Image(systemName: "exclamationmark.triangle.fill")
                .font(.system(size: 13))
                .foregroundStyle(MSDesign.amber)
            Text(msg)
                .font(.system(size: 11.5, weight: .medium))
                .foregroundStyle(.primary)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 4)
            if micNotDetermined && !needScreen {
                Button("允许麦克风") {
                    vm.requestMicPermission()
                }
                .buttonStyle(MSPrimaryButtonStyle())
            } else if onlyAccessibility {
                Button("授权") {
                    vm.requestAccessibilityPermission()
                }
                .buttonStyle(MSPrimaryButtonStyle())
            } else if onlySilent {
                Button("声音设置") {
                    vm.openSoundInputSettings()
                }
                .buttonStyle(MSSecondaryButtonStyle())
                Button("重试") {
                    vm.retryMicCapture()
                }
                .buttonStyle(MSPrimaryButtonStyle())
            } else {
                Button("打开设置") {
                    if needScreen {
                        vm.requestScreenPermission()
                    } else {
                        vm.requestMicPermission()
                    }
                }
                .buttonStyle(MSSecondaryButtonStyle())
                Button("重新启动") {
                    vm.relaunchApp()
                }
                .buttonStyle(MSPrimaryButtonStyle())
            }
            Button {
                vm.dismissPermissionBanner()
            } label: {
                Image(systemName: "xmark")
                    .font(.system(size: 9.5, weight: .semibold))
                    .foregroundStyle(.secondary)
                    .frame(width: 18, height: 18)
                    .background(Circle().fill(Color.primary.opacity(0.06)))
            }
            .buttonStyle(.plain)
            .help("关闭")
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .frame(width: barWidth)
        .background(drawerSurface(stroke: MSDesign.amber.opacity(0.75)))
    }

    // MARK: - Live Transcript / Assistant Reply Card

    private func liveResponseCard(_ b: LiveBubble) -> some View {
        let accent = b.isTranscript ? MSDesign.sky : MSDesign.indigo

        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Circle().fill(accent).frame(width: 6, height: 6)
                Text(b.isTranscript ? "实时语音" : "MINISKYDIVE")
                    .font(.system(size: 9.5, weight: .bold, design: .monospaced))
                    .foregroundStyle(accent)
                Spacer()
                Button { vm.dismissBubble() } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 9.5, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .frame(width: 18, height: 18)
                        .background(Circle().fill(Color.primary.opacity(0.06)))
                }
                .buttonStyle(.plain)
            }

            let content = Text(b.text)
                .font(.system(size: 13.5, weight: .regular))
                .foregroundStyle(b.isTranscript ? .secondary : .primary)
                .lineSpacing(3)
                .frame(maxWidth: .infinity, alignment: .leading)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)

            if b.text.count > 260 {
                ScrollView { content }
                    .frame(height: 200)
            } else {
                content
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .frame(width: barWidth)
        .fixedSize(horizontal: false, vertical: true)
        .background(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .fill(.regularMaterial)
                .shadow(color: Color.black.opacity(0.20), radius: 10, y: 4)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(accent.opacity(0.72), lineWidth: 1.4)
        )
    }

    // MARK: - Screen Ink & Captions Drawer

    private var inkDrawerCard: some View {
        VStack(spacing: 10) {
            HStack(spacing: 12) {
                Toggle("在屏幕上绘制（⌥D）", isOn: Binding(
                    get: { vm.overlay.model.drawModeActive },
                    set: { vm.overlay.setDrawMode($0) }
                ))
                .frame(width: 184)
                Spacer(minLength: 0)
                Picker("绘制工具", selection: Binding(
                    get: { vm.overlay.model.inkTool },
                    set: { vm.overlay.setDrawMode(vm.overlay.model.drawModeActive, tool: $0) }
                )) {
                    Text("画笔").tag(InkToolKind.pen)
                    Text("荧光笔").tag(InkToolKind.marker)
                }
                .labelsHidden()
                .pickerStyle(.segmented)
                .tint(MSDesign.indigo)
                .frame(width: 118)
                HStack(spacing: 4) {
                    ForEach(InkPalette.names, id: \.self) { name in
                        inkSwatch(name)
                    }
                }
            }
            Divider()
            HStack(spacing: 10) {
                Toggle("在底部字幕显示回复", isOn: $vm.routeRepliesToCaptions)
                    .frame(width: 196)
                Spacer()
                Button { vm.overlay.clearInk() } label: {
                    Label("清除笔迹", systemImage: "eraser")
                }
                .buttonStyle(MSSecondaryButtonStyle())
                .help("清除屏幕笔迹、标注与字幕（Esc）")
            }
        }
        .font(.system(size: 12, weight: .medium))
        .toggleStyle(IndigoSwitchStyle())
        .padding(14)
        .frame(width: barWidth)
        .background(drawerSurface(stroke: MSDesign.indigo.opacity(0.58)))
    }

    private func inkSwatch(_ name: String) -> some View {
        let selected = vm.overlay.model.inkColor == name
        return Button {
            vm.overlay.setDrawMode(vm.overlay.model.drawModeActive, color: name)
        } label: {
            Circle()
                .fill(InkPalette.swiftUIColor(name))
                .overlay(Circle().stroke(.primary.opacity(0.2), lineWidth: 0.8))
                .frame(width: 17, height: 17)
                .frame(width: 24, height: 24)
                .overlay(Circle().stroke(selected ? MSDesign.indigo : .clear, lineWidth: 2))
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .help(localizedInkColor(name))
    }

    /// 将墨迹调色板协议名转换为中文提示；仅用于界面，不影响颜色映射或绘制行为。
    private func localizedInkColor(_ name: String) -> String {
        switch name.lowercased() {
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
        default: return name
        }
    }

    // MARK: - API & Model Quick Drawer

    private var apiDrawerCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("API 配置")
                    .font(.system(size: 10, weight: .bold, design: .monospaced))
                    .foregroundStyle(MSDesign.indigo)
                Spacer()
                if let banner = vm.configBanner {
                    Text(banner)
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(banner.hasPrefix("已保存") ? MSDesign.emerald : MSDesign.rose)
                }
                Button { drawer = .none } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .padding(.leading, 4)
            }

            Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 6) {
                GridRow {
                    Text("大模型地址").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                    TextField("https://api.example.com/v1", text: $vm.llmBaseURL)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11.5, design: .monospaced))
                }
                GridRow {
                    Text("模型").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                    TextField("your-vision-model", text: $vm.llmModel)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11.5, design: .monospaced))
                }
                GridRow {
                    Text("大模型 Key").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                    HStack(spacing: 6) {
                        SecureField(vm.hasSavedLLMToken ? "已保存（输入可替换）" : "sk-…", text: $vm.llmTokenInput)
                            .textFieldStyle(.roundedBorder)
                            .font(.system(size: 11.5, design: .monospaced))
                        if vm.hasSavedLLMToken {
                            Image(systemName: "checkmark.circle.fill")
                                .font(.system(size: 11))
                                .foregroundStyle(MSDesign.emerald)
                            Button("清除") { vm.applyConfig(clearLLMToken: true) }
                                .font(.system(size: 10.5))
                                .foregroundStyle(.secondary)
                                .buttonStyle(.plain)
                        }
                    }
                }
            }

            Divider().opacity(0.35)

            HStack {
                Text("语音识别 / ASR")
                    .font(.system(size: 9.5, weight: .bold, design: .monospaced))
                    .foregroundStyle(.secondary)
                Spacer()
                Picker("", selection: $vm.asrMode) {
                    Text("内置本地").tag("local")
                    Text("远程 API").tag("http")
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .controlSize(.small)
                .frame(width: 196)
            }

            if vm.asrMode == "local" {
                HStack(spacing: 6) {
                    Image(systemName: "waveform.circle.fill")
                        .font(.system(size: 12))
                        .foregroundStyle(MSDesign.emerald)
                    Text("本机离线语音识别")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                }
            } else {
                Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 6) {
                    GridRow {
                        Text("ASR 地址").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                        TextField("https://api.siliconflow.cn/v1/audio/transcriptions", text: $vm.asrEndpoint)
                            .textFieldStyle(.roundedBorder)
                            .font(.system(size: 11.5, design: .monospaced))
                    }
                    GridRow {
                        Text("ASR 模型").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                        TextField("FunAudioLLM/SenseVoiceSmall", text: $vm.asrModel)
                            .textFieldStyle(.roundedBorder)
                            .font(.system(size: 11.5, design: .monospaced))
                    }
                    GridRow {
                        Text("ASR Key").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                        HStack(spacing: 6) {
                            SecureField(vm.hasSavedASRToken ? "已保存（输入可替换）" : "sk-…", text: $vm.asrTokenInput)
                                .textFieldStyle(.roundedBorder)
                                .font(.system(size: 11.5, design: .monospaced))
                            if vm.hasSavedASRToken {
                                Image(systemName: "checkmark.circle.fill")
                                    .font(.system(size: 11))
                                    .foregroundStyle(MSDesign.emerald)
                                Button("清除") { vm.applyConfig(clearASRToken: true) }
                                    .font(.system(size: 10.5))
                                    .foregroundStyle(.secondary)
                                    .buttonStyle(.plain)
                            }
                        }
                    }
                }
            }

            HStack {
                Button("全部设置…") { drawer = .none; openSettings() }
                    .font(.system(size: 11.5)).foregroundStyle(.secondary).buttonStyle(.plain)
                Spacer()
                Button(vm.isSavingConfig ? "正在应用…" : "保存并应用") {
                    vm.applyConfig()
                }
                .buttonStyle(MSPrimaryButtonStyle())
                .disabled(vm.isSavingConfig)
            }
        }
        .padding(14)
        .frame(width: barWidth)
        .background(drawerSurface(stroke: MSDesign.indigo.opacity(0.58)))
    }

    // MARK: - Activity & Recent Runs Drawer

    private var activityDrawerCard: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack {
                Text(vm.activeTask != nil ? "当前任务" : "最近任务")
                    .font(.system(size: 10, weight: .bold, design: .monospaced))
                    .foregroundStyle(MSDesign.indigo)
                Spacer()
                Button("完整历史") { drawer = .none; openHistory() }
                    .font(.system(size: 11, weight: .medium)).foregroundStyle(MSDesign.indigo).buttonStyle(.plain)
                Button { NSApp.terminate(nil) } label: {
                    Text("退出").font(.system(size: 11, weight: .medium)).foregroundStyle(MSDesign.rose)
                }
                .buttonStyle(.plain)
                .padding(.leading, 8)
                Button { drawer = .none } label: {
                    Image(systemName: "xmark").font(.system(size: 10, weight: .semibold)).foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .padding(.leading, 4)
            }

            if let active = vm.activeTask {
                VStack(alignment: .leading, spacing: 5) {
                    HStack(spacing: 7) {
                        ProgressView().controlSize(.mini)
                        Text(active.title)
                            .font(.system(size: 12.5, weight: .semibold))
                            .lineLimit(1)
                        Spacer()
                        Button("停止") { vm.stopCurrentTask() }
                            .font(.system(size: 10.5, weight: .semibold))
                            .foregroundStyle(MSDesign.rose)
                            .buttonStyle(.plain)
                    }
                    ForEach(Array(active.notes.suffix(4).enumerated()), id: \.offset) { _, note in
                        HStack(spacing: 6) {
                            Circle().fill(MSDesign.sky).frame(width: 5, height: 5)
                            Text(note)
                                .font(.system(size: 11.5))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }
                    }
                }
            } else if vm.tasks.isEmpty {
                Text("暂无任务——在下方说话或输入指令即可开始。")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
            } else {
                ForEach(vm.tasks.prefix(4)) { t in
                    HStack(spacing: 8) {
                        Circle()
                            .fill(t.isActive ? MSDesign.sky : (t.state == "done" ? MSDesign.emerald : MSDesign.rose))
                            .frame(width: 6, height: 6)
                        Text(t.title).font(.system(size: 12)).lineLimit(1).truncationMode(.middle)
                        Spacer()
                        Button {
                            vm.rerunTask(t)
                        } label: {
                            Image(systemName: "arrow.clockwise")
                                .font(.system(size: 10))
                                .foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain)
                        .help("再次运行")
                        Text(relativeAge(t.updatedAt))
                            .font(.system(size: 10.5, design: .monospaced))
                            .foregroundStyle(.secondary)
                    }
                }
            }

            HStack(spacing: 12) {
                Text("⌃Space 语音 · ⌥Space 悬浮栏 · Esc×2 暂停")
                    .font(.system(size: 10, design: .monospaced))
                    .foregroundStyle(.secondary)
                Spacer()
            }
            .padding(.top, 2)
        }
        .padding(14)
        .frame(width: barWidth)
        .background(drawerSurface(stroke: MSDesign.indigo.opacity(0.58)))
    }

    private func drawerSurface(stroke: Color) -> some View {
        RoundedRectangle(cornerRadius: 16, style: .continuous)
            .fill(.regularMaterial)
            .shadow(color: Color.black.opacity(0.20), radius: 10, y: 4)
            .overlay(
                RoundedRectangle(cornerRadius: 16, style: .continuous)
                    .stroke(stroke, lineWidth: 1.4)
            )
    }

    /// 输入任务更新时间，输出紧凑的相对时间中文文本；仅用于界面显示，无副作用。
    private func relativeAge(_ date: Date) -> String {
        let s = Date().timeIntervalSince(date)
        if s < 60 { return "刚刚" }
        if s < 3600 { return "\(max(1, Int(s / 60))) 分钟" }
        if s < 86400 { return "\(Int(s / 3600)) 小时" }
        let f = DateFormatter()
        f.locale = Locale(identifier: "zh_CN")
        f.dateFormat = "EEE"
        return f.string(from: date)
    }
}

/// Compact 4-bar animated sine-wave + mic-boosted waveform inside the MiniSkydive Floating Bar.
private struct BarWaveform: View {
    let speaking: Bool
    let level: Double
    let color: Color

    var body: some View {
        TimelineView(.animation(minimumInterval: 0.08)) { ctx in
            let t = ctx.date.timeIntervalSinceReferenceDate
            HStack(spacing: 2.2) {
                ForEach(0..<4, id: \.self) { i in
                    let w: [Double] = [0.55, 1.0, 0.82, 0.50]
                    let wave = 0.28 + 0.24 * abs(sin(t * (speaking ? 10.0 : 3.2) + Double(i) * 1.1))
                    let boost = min(1.0, level * 1.7 + (speaking ? 0.42 : 0.0))
                    let h = max(4, min(16, (wave + boost * 0.72) * w[i] * 16))
                    Capsule().fill(color).frame(width: 2.4, height: h)
                }
            }
        }
    }
}
