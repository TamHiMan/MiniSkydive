# MiniSkydive Execution Loop & Incomplete Task QA

日期：2026-12-20  
范围：regular_desktop 任务在模型格式异常、慢思考 shell 循环与反思坏 JSON 下无法完成且静默暂停  
基线：`a1a42f1e45c9e7d7b1b3d36e04d2a9cd741b705d`

## 结论

**PASS（代码与运行实例）**。这一轮“什么都没实现”不是单一模型回答差，而是三处执行层缺陷叠加：

1. fast 模型真实输出了双竖线 DSML `<｜｜DSML｜｜ invoke name="wait">`，旧解析器只认单竖线，导致动作数 0。
2. 慢思考被允许在 `regular_desktop` 中调用 `run_bash osascript/System Events/screencapture/swift CoreGraphics`，把普通 GUI 任务变成最多 12 轮 shell 诊断；命令夹带解释性文字时还多次出现 `/bin/sh` 语法错误。
3. 模型最终返回非空坏 JSON，反思器直接 `should_continue=false`；运行时以 `paused` 静默结束，没有向用户说明未完成。

另有一个独立环境事实：用户肉眼能正常看到微信；但 `CGWindowListCopyWindowInfo` 显示主窗 `Weixin`（WeChat PID 1194）的 `kCGWindowSharingState=0`（none），而其他辅助窗口为 `1`。因此 Computer Use 单窗截图为白、MiniSkydive ScreenCaptureKit 全屏帧也排除该窗。这是“人眼可见但被窗口标记为不可共享捕获”，不是微信未渲染或空白，不能用无限 shell 循环掩盖。

## 修复

- `src/skydive_agent/actions/parser.py:13-14,57-60,348-354`
  - DSML 调用/参数/关闭正则支持单竖线与双竖线 token；真实 `wait` 调用会转换为标准 `wait 800` 动作。
  - 原单竖线 DSML 与普通行命令兼容保持。
- `src/skydive_agent/actions/bash_tool.py:23-45,105-141`
  - `regular_desktop_slow_bash_reason()` 改为**强制只读诊断白名单**，不再依赖可绕过的关键字黑名单。
  - 只允许无路径的 `cat/cut/echo/file/grep/head/ls/pwd/printf/rg/stat/tail/wc` 单行命令；拒绝路径执行、变量、解释器、管道/重定向/命令替换、ripgrep `--pre` 与持续跟随。
  - 参数里的 `osascript/System Events/CoreGraphics` 仅作为搜索文字时不被误伤；作为可执行入口或解释器代码时不可能通过白名单。
- `src/skydive_agent/agent/runtime.py:170-190,235-243`
  - `regular_desktop` 路由提示明确要求 native GUI verbs，并告知慢 shell GUI 自动化会被阻断；目标是不可见窗口时应停止并说明，不得循环诊断。
- `src/skydive_agent/agent/runtime.py:2158-2245,2286-2301`
  - 慢模型在 regular_desktop 中尝试 GUI shell 命令时，在执行前构造 blocked `BashExecResult`，绝不调用 `run_safe_bash`。
  - 如模型收到 blocked 结果后仍继续 `run_bash`，运行时立即改成 native GUI directive 并跳出 shell tool loop，不再消耗至 12 轮。
- `src/skydive_agent/agent/reflector.py:210-250,330-397`
  - blocked GUI shell 结果明确回传“使用 open_app/click/hotkey/type/scroll/wait，或如实告知窗口不可用”。
  - 非空 bad JSON 保留原回复并追加一次 `[REFLECTION FORMAT CORRECTION]`，再调用一次严格 JSON；保持 append-only 与单次有界重试。
  - 原路由带验证策略时，纠正提示同时要求 `canvas_verified/save_verified/verification_note`，避免恢复后因缺字段被完成门禁再次拒绝；两次调用 usage/elapsed 合并统计。
- `src/skydive_agent/agent/runtime.py:2381-2408`
  - 真实用户任务进入 `paused` 或 `max_steps` 时，明确显示“这一轮没有完成目标，已停止继续尝试，避免继续误操作”，不再静默结束。
  - 主动看屏、early partial、instant clear 与用户主动停止不触发该通知。

## 失败证据（修复前）

- `17:40:41 FAST_ACTION`：原始输出为双竖线 DSML wait，`results=[]`。
- `17:40:43` 起多个 `LOW_THINK_REFLECT` 计划 `run_bash osascript ...`、`screencapture`、`swift CoreGraphics`。
- `17:40:43, 17:40:47, 17:41:20, 17:42:55` 等多次 shell 因解释性 prose 拼入命令出现语法错误。
- `17:42:59`：最终返回 `invalid reflection JSON`，`should_continue=false`，状态 `paused`，无未完成说明。
- Computer Use 当前 `cua.getApp("WeChat")`：AX 仅 `standard window Weixin` + 窗口 chrome；截图全白；Quartz 同时报告主窗 `sharing=0`。用户肉眼可见，二者并不矛盾。

## 验证

- 红灯：
  - 双竖线 DSML wait 解析测试在修复前 `0 commands`，失败。
  - GUI shell guard 集成回归在修复前无对应函数/不能阻断 osascript 循环。
  - 非空坏 JSON 修复前只调用模型 1 次，直接 paused。
  - 未完成任务修复前只执行 `click`，没有最终 `say` 通知。
- 绿灯：
  - `tests/test_skydive_ink_captions.py` DSML 专项：`2 passed`。
  - `tests/test_gui_shell_guard.py`：覆盖 13 类路径/引用/变量/解释器/控制符绕过、7 类只读及含触发词搜索放行、连续两次阻断后强制 native GUI、regular 策略文案。
  - `tests/test_reflector_format_recovery.py`：坏 JSON 单次重试成功、验证字段传递、usage 合并、重试仍失败时明确未完成通知。
  - 相关三组定向：`28 passed in 0.32s`。
- 全量：`194 passed, 1 deselected`（仅排除未附 Windows 打包产物用例）；`compileall`、`git diff --check` 通过。
- 最终重启：App PID `96466`、Python 后端 PID `96471`；`/health` 为屏幕录制/辅助功能双 `true`、`semantic_routing=true`、`app_memory_enabled=true`。
- 固定签名未变，未重新触发 TCC。
- 独立 QC 指出原关键字黑名单仍可绕过且误伤只读搜索、格式纠正漏验证字段、usage 漏计与三处中文函数注释；已改为只读白名单并全部修复，最终重启进程加载最新代码。

## 残余环境阻塞

- 微信主窗对用户正常显示，但其 `kCGWindowSharingState=0` 让系统截图/录屏 API 排除内容；AX 也只暴露容器。MiniSkydive 无法视觉读取或确认其中结果。无需重启微信，也不能把责任说成用户窗口损坏。
- 代码修复会阻止无意义循环并如实告知未完成；要获得可验证的视觉自动化，需目标应用提供可捕获内容、可访问控件或官方数据接口，不能靠绕过窗口的不可共享标记。
