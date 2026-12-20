import Foundation
import MiniSkydiveKit
import SwiftUI

struct HistoryWindowView: View {
    @ObservedObject var vm: MiniSkydiveViewModel

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("会话记录（\(vm.tasks.count)）")
                    .font(.system(size: 13, weight: .semibold))
                Spacer()
                if vm.tasks.contains(where: { !$0.isActive }) {
                    Button("清除已完成") {
                        vm.clearCompletedTasks()
                    }
                    .buttonStyle(MSSecondaryButtonStyle())
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 10)

            Divider()
            storageBar
            Divider()

            if vm.tasks.isEmpty {
                ContentUnavailableView(
                    "暂无会话记录",
                    systemImage: "clock.arrow.circlepath",
                    description: Text("在悬浮栏中说话或输入指令后，任务进度、记忆回忆、命令执行和执行备注会显示在这里。")
                )
            } else {
                List(vm.tasks) { task in
                    VStack(alignment: .leading, spacing: 6) {
                        HStack(spacing: 8) {
                            Text(task.title)
                                .font(.system(size: 13.5, weight: .semibold))
                                .lineLimit(2)
                            Spacer()
                            if task.isActive {
                                Button("停止") { vm.dismissTask(task) }
                                    .buttonStyle(.borderless)
                                    .foregroundStyle(MSDesign.rose)
                                    .font(.caption.weight(.semibold))
                            } else {
                                Button("再次运行") { vm.rerunTask(task) }
                                    .buttonStyle(.borderless)
                                    .foregroundStyle(MSDesign.indigo)
                                    .font(.caption.weight(.semibold))
                            }
                            Text(task.displayState)
                                .font(.system(size: 10, weight: .bold, design: .monospaced))
                                .padding(.horizontal, 8)
                                .padding(.vertical, 2)
                                .background(Capsule().fill(badgeColor(task.state).opacity(0.16)))
                                .foregroundStyle(badgeColor(task.state))
                        }

                        if !task.notes.isEmpty {
                            VStack(alignment: .leading, spacing: 3) {
                                ForEach(Array(task.notes.enumerated()), id: \.offset) { _, note in
                                    Text("• \(note)")
                                        .font(.system(size: 12))
                                        .foregroundStyle(.secondary)
                                        .textSelection(.enabled)
                                }
                            }
                        }
                    }
                    .padding(.vertical, 4)
                }
            }
        }
        .frame(minWidth: 500, minHeight: 420)
        .task { await vm.refreshStorageStats() }
    }

    /// 展示自动记忆的磁盘占用与保留上限，并提供立即轮转旧缓存的入口。
    private var storageBar: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 10) {
                Image(systemName: "internaldrive")
                    .foregroundStyle(MSDesign.indigo)
                if let stats = vm.storageStats {
                    Text("本地记忆：\(stats.frames) 张截图 · \(String(format: "%.1f", stats.totalMB)) MB")
                        .font(.system(size: 12, weight: .semibold))
                } else {
                    Text("本地记忆占用：正在读取…")
                        .font(.system(size: 12, weight: .semibold))
                }
                Spacer()
                Button(vm.isMaintainingStorage ? "正在清理…" : "立即清理旧记录") {
                    vm.maintainHistoryStorage()
                }
                .buttonStyle(MSSecondaryButtonStyle())
                .disabled(vm.isMaintainingStorage || vm.storageStats == nil)
            }
            if let stats = vm.storageStats {
                Text("自动保留：截图 ≤ \(Int(stats.screenshotMaxMB)) MB / \(Int(stats.screenshotMaxAgeHours)) 小时；文字历史 ≤ \(Int(stats.historyMaxMB)) MB / \(Int(stats.historyMaxAgeDays)) 天。超过后最旧优先轮转，持续看屏与近期记忆保持开启。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let banner = vm.storageBanner {
                Text(banner)
                    .font(.caption)
                    .foregroundStyle(banner.hasPrefix("已") ? MSDesign.emerald : MSDesign.rose)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
    }

    private func badgeColor(_ state: String) -> Color {
        switch state {
        case "active": return MSDesign.sky
        case "done": return MSDesign.emerald
        default: return MSDesign.amber
        }
    }
}
