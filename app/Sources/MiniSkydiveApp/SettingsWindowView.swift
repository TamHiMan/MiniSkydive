import AppKit
import MiniSkydiveKit
import SwiftUI

struct SettingsWindowView: View {
    @ObservedObject var vm: MiniSkydiveViewModel

    enum SectionTab: String, CaseIterable, Identifiable {
        case api = "API 与模型"
        case general = "通用"
        case permissions = "权限"
        case shortcuts = "快捷键"

        var id: String { rawValue }
        var icon: (String, Color) {
            switch self {
            case .api: return ("key.horizontal.fill", MSDesign.sky)
            case .general: return ("gearshape.fill", .gray)
            case .permissions: return ("lock.fill", MSDesign.emerald)
            case .shortcuts: return ("command", .gray)
            }
        }
    }

    @State private var selectedTab: SectionTab? = .api

    var body: some View {
        NavigationSplitView {
            List(SectionTab.allCases, selection: $selectedTab) { tab in
                Label {
                    Text(tab.rawValue).font(.system(size: 13))
                } icon: {
                    Image(systemName: tab.icon.0)
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(.white)
                        .frame(width: 20, height: 20)
                        .background(RoundedRectangle(cornerRadius: 5).fill(tab.icon.1.opacity(0.85)))
                }
                .tag(tab)
            }
            .navigationSplitViewColumnWidth(170)
        } detail: {
            Group {
                switch selectedTab ?? .api {
                case .api: apiTab
                case .general: generalTab
                case .permissions: permissionsTab
                case .shortcuts: shortcutsTab
                }
            }
            .formStyle(.grouped)
            .toggleStyle(IndigoSwitchStyle())
        }
        .tint(MSDesign.indigo)
        .frame(width: 680, height: 500)
        .onAppear {
            vm.refreshPermissions()
            Task { await vm.syncConfigFromBackend() }
        }
    }

    private var apiTab: some View {
        Form {
            Section("视觉推理大模型（OpenAI 兼容）") {
                TextField("API 基础地址", text: $vm.llmBaseURL)
                    .font(.system(.body, design: .monospaced))
                TextField("视觉模型", text: $vm.llmModel)
                    .font(.system(.body, design: .monospaced))
                HStack {
                    SecureField(
                        vm.hasSavedLLMToken ? "已保存（输入可替换）" : "API Key（sk-…）",
                        text: $vm.llmTokenInput
                    )
                    .font(.system(.body, design: .monospaced))
                    if vm.hasSavedLLMToken {
                        Button("清除") { vm.applyConfig(clearLLMToken: true) }
                    }
                }
            }

            Section("语音识别") {
                Picker("识别引擎", selection: $vm.asrMode) {
                    Text("本地").tag("local")
                    Text("自定义 API").tag("http")
                }
                .pickerStyle(.segmented)

                if vm.asrMode == "local" {
                    Text("本机离线语音识别，无需 API Key。")
                        .font(.callout)
                        .foregroundStyle(.secondary)
                } else {
                    TextField("ASR 接口地址", text: $vm.asrEndpoint)
                        .font(.system(.body, design: .monospaced))
                    TextField("ASR 模型", text: $vm.asrModel)
                        .font(.system(.body, design: .monospaced))
                    HStack {
                        SecureField(
                            vm.hasSavedASRToken ? "已保存（输入可替换）" : "API Key",
                            text: $vm.asrTokenInput
                        )
                        .font(.system(.body, design: .monospaced))
                        if vm.hasSavedASRToken {
                            Button("清除") { vm.applyConfig(clearASRToken: true) }
                        }
                    }
                }
            }

            Section {
                HStack {
                    if let banner = vm.configBanner {
                        Text(banner)
                            .foregroundStyle(banner.hasPrefix("已保存") ? .green : .red)
                    }
                    Spacer()
                    Button(vm.isSavingConfig ? "正在应用…" : "保存并应用") {
                        vm.applyConfig()
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(vm.isSavingConfig)
                }
            }
        }
    }

    private var generalTab: some View {
        Form {
            Section("运行连接") {
                TextField("后端 WebSocket 地址", text: $vm.brainWSURL)
                    .font(.system(.body, design: .monospaced))
                HStack {
                    Text("状态：\(vm.connection.displayTitle)")
                        .foregroundStyle(.secondary)
                    Spacer()
                    Button("重新连接") { vm.bootAndConnect() }
                }
            }

            Section("控制目标（桌面与手机）") {
                Picker("目标设备", selection: Binding(
                    get: { vm.deviceTarget },
                    set: { vm.applyDeviceTarget(target: $0) }
                )) {
                    Text("macOS 桌面").tag("auto")
                    Text("Android 手机（ADB）").tag("android")
                }
                .pickerStyle(.segmented)

                if vm.deviceTarget == "android" {
                    HStack {
                        TextField("ADB 序列号（留空自动选择）", text: $vm.adbSerial)
                            .font(.system(.body, design: .monospaced))
                            .onSubmit { vm.applyDeviceTarget() }
                        Button("刷新 ADB") {
                            Task { await vm.syncDeviceFromBackend(scanADB: true) }
                        }
                        Button("打开手机实时镜像") {
                            vm.openPhoneConsole()
                        }
                        .buttonStyle(.borderedProminent)
                    }
                    if !vm.adbDevices.isEmpty {
                        Text("检测到的 ADB 设备：\(vm.adbDevices.joined(separator: "、"))")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    } else {
                        Text("请连接已开启 USB 调试的 Android 手机，或执行 `adb connect <IP>:5555`。之后可直接通过 Mac 麦克风语音控制手机。")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
            }

            Section("行为") {
                Toggle("允许桌面控制（驱动模式）", isOn: $vm.driveMode)
                Toggle("将简短回复与语音转写显示在底部字幕", isOn: $vm.routeRepliesToCaptions)
                Toggle("允许模型看到 MiniSkydive 自身窗口", isOn: $vm.letModelSeeOwnWindow)
            }
        }
    }

    private var permissionsTab: some View {
        Form {
            Section("macOS 隐私与安全性") {
                permissionRow(
                    title: "屏幕录制",
                    detail: "用于实时视觉理解和持续监测屏幕变化。",
                    granted: vm.hasScreenPermission,
                    action: { vm.requestScreenPermission() }
                )
                permissionRow(
                    title: "辅助功能",
                    detail: "用于在 macOS 上点击、输入、滚动和执行快捷键。",
                    granted: vm.hasAccessibilityPermission,
                    action: { vm.requestAccessibilityPermission() }
                )
                permissionRow(
                    title: "麦克风",
                    detail: "用于持续的实时语音输入。",
                    granted: vm.hasMicPermission,
                    action: { vm.requestMicPermission() }
                )
            }

            Section {
                HStack(spacing: 12) {
                    Button("刷新状态") {
                        vm.refreshPermissions()
                    }
                    Button("重新启动 App") {
                        vm.relaunchApp()
                    }
                }
                Text("提示：更新 MiniSkydive 后，如果“系统设置”里的开关已打开但仍未被识别，请选中 MiniSkydive，点“−”移除，再点“+”重新添加。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private func permissionRow(title: String, detail: String, granted: Bool, action: @escaping () -> Void) -> some View {
        HStack {
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.headline)
                Text(detail).font(.caption).foregroundStyle(.secondary)
            }
            Spacer()
            if granted {
                Label("已授权", systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
            } else {
                Button("授权…", action: action)
                    .buttonStyle(.borderedProminent)
            }
        }
    }

    private var shortcutsTab: some View {
        Form {
            Section("全局快捷键") {
                shortcutRow("⌃Space", "静音 / 恢复实时语音监听")
                shortcutRow("⌥Space", "显示或隐藏悬浮助手栏")
                shortcutRow("⌥D", "开启或关闭屏幕绘制模式")
                shortcutRow("Esc", "清除屏幕笔迹 / 停止当前任务")
                shortcutRow("Esc × 2", "立即暂停语音与屏幕监听")
            }
        }
    }

    private func shortcutRow(_ keys: String, _ desc: String) -> some View {
        HStack {
            Text(keys)
                .font(.system(.body, design: .monospaced).weight(.semibold))
                .frame(width: 90, alignment: .leading)
            Text(desc)
                .foregroundStyle(.secondary)
        }
    }
}
