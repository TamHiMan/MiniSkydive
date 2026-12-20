# MiniSkydive 后台结构化执行与桌面任务提速 QA

日期：2026-12-20  
范围：修复 `open_app` 描述性参数、缩略图坐标误差、计算器盲点步骤过多与慢反思自证  
基线：`17e69accabf0cd892c426a7ae3d910be05fa42ca`

## 结论

**CONDITIONAL。** 代码、公开入口门禁、离线全量回归与门禁证据已完成；计算器任务从“视觉模型盲点坐标、24步、约95秒且曾出现假成功”升级为后台 Accessibility 结构化执行：**1个执行步骤、冷启动首轮约3.54秒、当前显示值由控件直接校验为42、前台应用不被抢走**。唯一剩余项是最终严格化后的真机首轮复验在 19:56 设备自动锁屏后无法继续；解锁后发送一次“算8*7”即可复核。

## 根因

1. `open_app` 只认完全相等的别名；模型发出 `open_app "Open macOS Calculator app"` 时直接启动失败。
2. Swift 端 `ScreenCaptureEngine.maxEdge` 硬编码1280，逻辑屏1680×1050被缩成1280×800；模型按逻辑直觉给出坐标后又被执行器按帧比例二次缩放，点偏是系统性的。
3. `fast_burst_max_steps=12` 允许低质量点击连跑12步才反思；整道计算器任务一度24步/约95秒。
4. 即使压低步数，首次优化试验仍只到10步/约45秒，并出现“侧栏保留上一轮12+30=42，慢模型把旧历史当作当前结果”的假成功。仅靠截图验收不够。

## 实现

- `actions/executor.py`
  - `resolve_app_name()` 支持在描述性参数中按最长别名识别真实 App，例如 `Open macOS Calculator app`、`请打开系统自带的计算器应用` → `Calculator`。
  - 收紧 ASCII 边界并拒绝否定句、多应用短语、可执行文件名与“微信读书/企业微信/网页版微信/WeChat Work”误匹配；否定判断按当前分句识别，不再使用固定字数窗口。
  - `+`/`*` 符号键正确映射到 macOS 按键与 Shift flags；无论 flags 是否为0都显式写入，避免物理修饰键污染合成事件。
- `actions/parser.py`
  - `press "+"` / `press "*"` 保留为单符号键，不再被 `+` chord 分隔误拆为空。
  - `calculator_eval` 不进入通用文本 DSL/DSML，JSON `{"verb":"calculator_eval"}` 也被 `_INTERNAL_ONLY_VERBS` 拒绝；MCP `computer_action` 无法借此绕过路由门禁。运行时只通过内部 `ActionCommand` 构造该命令。
- `agent/prompts.py`
  - 明确计算器任务优先 `open_app "Calculator"` → `type "12+30"` → `press return`。
  - 明确 `open_app` 只能填真实应用名，不能填整句描述。
- `app/Sources/MiniSkydiveKit/Capture/ScreenCaptureEngine.swift`
  - 实时帧长边上限 `1280 → 1680`，与常见 MacBook 逻辑屏1:1；更高逻辑分辨率仍等比缩放。
- `agent/config.py` / `config.toml`
  - `watch_max_edge = 1680`，`fast_burst_max_steps = 6`，更早进入反思止损。
- `actions/calculator_adapter.py`
  - 新增 macOS Calculator 后台 Accessibility 适配器。
  - 用 `open -g` 必要时后台启动，不抢前台；直接对 `AllClear/数字/四则/Equals` 控件执行 `AXPress`。
  - `AXPress` 对启动瞬间的 `-25204 cannotComplete` 等瞬态错误短重试（最多4次，每次250ms）；持续失败明确返回错误并受总截止时间约束。
  - 读取 `AXDescription=Edit field` 的当前显示值；`AllClear` 后先确认显示确实回到0，再逐键输入并校验最终结果。旧显示42且按键无效时会在清屏阶段失败，不能冒充成功。
  - 小数直接从源码字面量转 `Decimal`，不经过二进制 float；非省略号显示要求与理论值完全相等；`0.33333333…`、`1.12345679…` 等省略号显示按实际末位 exponent 与 `ROUND_HALF_UP` 核对，拒绝 `0.33…`、错误末位 `1.12345678…`、非省略号近似值及 NaN/sNaN。
  - 仅支持四则运算、负数、小数；拒绝括号、幂、变量、函数和任意代码；除零/超范围/显示不符明确失败。
  - 读取树短暂为空时最多轮询12次；整体截止时间默认20秒；取消事件在每个按键/重试/轮询检查点生效，`MacOSExecutor` 另有25秒异步上限并把超时映射为非空诊断错误。
  - `_is_pure_calculator_request()` 先剥离算式与计算器专用词汇，残留“写到/备忘录/发送/截图/保存/其他 App”等词即判定复合任务并交回规划器；否定计算请求也不走直达。
  - 短追问优先使用当前轮新算式（如“那8*7呢”），只有明确“再算一次”才复用上一轮表达式；“算8*7后写到备忘录/打开微信”等复合任务不会被旧算式劫持。
- `agent/router.py`、`types.py`、`runtime.py`、`reflector.py`、`api/skydive_session.py`
  - `calculator_eval` 仅加入内部 `regular_desktop` 白名单；公开文本/JSON/DSML/MCP 均不可构造。
  - 仅目标平台解析为 `macos` 时运行时才走后台适配器；Windows/Android 执行器对该动作明确返回失败，不再出现未知命令假成功。
  - 微信/桌面 App 实际的 `_SkydiveWireExecutor` 路径接上本地适配器，返回 `ActionResult.output`。
  - 语义路由确认是 macOS 上**单一纯计算意图**后直接构造 `calculator_eval + done`，跳过通用视觉模型与截图循环；复合任务仍由通用规划器逐步执行。
  - 适配器已直接验证当前显示值，属于确定性验收；即使 `reflect_mode=always` 也跳过慢模型二次自证。
- `app/scripts/bundle.sh`
  - 本地固定签名钥匙串口令保存在登录钥匙串通用密码项中，仅 `/usr/bin/security` 可读取；不再依赖 Signing 目录明文密码文件。
  - 解锁改由 `/usr/bin/expect` 伪终端喂给 `/usr/bin/security unlock-keychain`，口令不再进入 `-p` 参数/argv；只裁掉末尾换行，保留合法空格；使用绝对路径 security，失败不输出、不落盘；临时目录 trap 提前到首个 `mktemp` 后。
  - 用同一证书重建钥匙串后指纹仍为 `3B21BB5C...`，完成签名安装后 TCC 继续为 `true`。

## 验证

### 坐标与启动

- 重启后真实 ScreenCaptureKit 帧：`1680×1050`（原 `1280×800`）。
- `resolve_app_name("Open macOS Calculator app") == "Calculator"`；描述性参数不再多耗一次纠错。

### 结构化适配器

- 2026-12-20 19:33 直接探针（真实 macOS Calculator，非 mock；终端原始输出摘录）：
  ```json
  {"front_before":"ChatGPT","front_after":"ChatGPT","elapsed_s":2.951,"expression":"12+30","result":"42","background_preserved":true}
  {"front_before":"ChatGPT","front_after":"ChatGPT","elapsed_s":1.983,"expression":"1/3","result":"0.33333333…","background_preserved":true}
  {"front_before":"ChatGPT","front_after":"ChatGPT","elapsed_s":6.900,"expression":"0.1234567890123456789+1","result":"1.12345679…","background_preserved":true}
  ```
  - 前台 `ChatGPT` 保持前后一致；`12+30` → `42`，`background_preserved = true`，耗时 `2.951s`（新进程首次 AX 调用含预热）。
  - `1/3` → `0.33333333…`，耗时 `1.983s`，前台保持 `ChatGPT`。
  - `0.1234567890123456789+1` → `1.12345679…`，耗时 `6.900s`，证明长小数与省略号显示按计算器实际精度正确核对。
- R1 收紧为精确/`ROUND_HALF_UP` 后，上述真实显示值均由专项单测验证可通过；错误末位 `1.12345678…`、非省略号近似值、放宽的相对容差与 NaN/sNaN 均被拒绝。显示一直为42且按键无效时清屏校验抛 `calculator clear verification failed`。
- 19:56 设备自动锁屏后 AX 窗口不可用，未在锁屏状态下再次执行真实按键；真实探针证据为 19:33 输出，最终严格比对逻辑由离线回归覆盖。

### App 完整链路

- 通过 MiniSkydive 桌面 App 真实后端 `POST /v1/input/text` 发送“打开计算器，计算 12+30，并把结果显示给我。”；全新重启后的**第一轮**请求即命中后台适配器。
- 2026-12-20 19:38:01–19:38:05 实测（`runs/desktop/history.txt:2714-2721`、`events.jsonl:1585`）：最终 `fast_action` 为 `calculator_eval "12+30" -> OK (875.04ms)` + `done OK`；终端响应记录 `status = completed`、外部墙钟 `3.539s`、`step_count = 1`、`front_before = ChatGPT`、`front_after = ChatGPT`，没有抢前台，没有慢反思二次调用。同轮 `history.txt:2718` 另有一条 `# interrupted by user before any action executed`，该中断行没有执行任何动作，随后 19:38:05 的正常 `fast_action` 完成。
- 修复前同场景冷启动首轮曾因 `AXPress AllClear -25204` 失败并回退成5步、14.79秒；加入瞬态重试后首轮恢复为1步、3.54秒。
- 对比基线：**24步/约95秒 → 1步/约3.54秒**，步骤减少约96%，耗时减少约96%。

### 自动回归

- Python：最终 `266 passed, 1 deselected, 1 warning`（仅排除未附 Windows 打包产物用例；warning 为既有 Starlette httpx 弃用提示；需带 `PYTHONPATH=src`）；专项计算器/桌面效率测试 `72 passed`；`compileall`、`bash -n app/scripts/bundle.sh`、`git diff --check`、`expect` 行尾裁剪探针均通过。
- Swift：`8 passed`，新增1680×1050→1680×1050一对一映射测试。
- 关键专项：计算器适配器/效率配置测试全部通过。
- 签名验证：在最终 `trimright/trap` 微调之前的版本，先把 MiniSkydiveDev 钥匙串锁上，再执行 `SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk bash app/scripts/bundle.sh`，成功自动解锁、构建、codesign、strict verify，全程无密码弹窗。最终脚本仅做 `bash -n` 与 `expect` 行尾裁剪语法验证；19:56 锁屏后未再次执行签名构建。

## 上线前五道门禁复扫

| 门禁 | 结论 | 本轮证据 | 未解决项/人工复核 |
| --- | --- | --- | --- |
| 1 前端清理与字体 | PASS | `find app -type f` 无 ttf/otf/woff/ttc；Build 与已安装 App 均 `5040 KiB`，无新增资源；Swift 8 测试通过。 | 人工确认仅系统字体/SF Symbols。 |
| 2 测试/调试路由 | PASS | `server.py` 22 条、`asr_server.py` 3 条主路由，本轮未新增；逐项人工复核无 test/debug/mock/bypass 入口；`/v1/shutdown` 保持 loopback 门禁。 | 无。 |
| 3 中文函数注释 | PASS | AST 覆盖 `git diff -U0` 命中的生产函数 + 未跟踪 `calculator_adapter.py` 的全部嵌套函数：共 **37** 个，中文 docstring 缺失 **0**；含 `_walk_ax.visit`、`visit`、`find_pid`、`executor_worker`、`MacOSExecutor.execute`、`_press_keys_sync`、Windows/Android `execute`。 | 人工抽查新增 `calculator_adapter.py` 全部函数含中文说明。 |
| 4 开源与内容许可 | PASS | `.venv` 41 个发行版许可元数据全部可识别，零 unknown；无 GPL/AGPL/SSPL；无新增 Python 依赖或 Swift 外部包。 | 分发前法务复核仍建议保留。 |
| 5 安全与漏洞 | PASS | `pip-audit 2.10.1`（离线缓存，39 个第三方依赖，排除本地 editable 自身）→ `No known vulnerabilities found`；未跟踪凭据文件；签名口令不落盘、不进 argv、不打印；`calculator_eval` 已从文本/JSON/DSML/MCP 公共解析移除，运行时仅单一纯计算意图可内部构造，非 macOS 显式拒绝；取消事件与超时错误已闭环。 | 本轮未新增或改动微信专用硬保护（历史 17:02 已按用户授权移除，普通桌面输入路径未变）；未启用全局键鼠独占。 |

## 独立 QC 与主代理接管记录

- 第一轮独立 QC：结论 `BLOCK`，指出口令进入 argv、非 macOS/MCP 假成功、Decimal 精度、清屏校验、短追问复算、别名误选、AX 总超时 7 项；已全部修复。
- 第二轮独立复核：确认 JSON/Unicode 转义/DSML/MCP 公共面、Windows/Android 拒绝、13 个复合任务 runtime mock、Decimal 严格末位、清屏/重试/取消/超时均通过；仍指出微信等价表达误选、首轮“算8*7”等短纯计算未直达、`_walk_ax.visit` 缺中文注释、QA 证据表述四类问题。
- 按全局规则已达两轮返工上限，第三轮由主代理接管：修复微信子产品/否定句冲突、扩展纯计算首轮语境并拒绝裸日期、补齐全部 37 个生产函数中文 docstring、校准本文证据与 CONDITIONAL 结论；全量 `266 passed`，专项 `72 passed`。未再派第三个独立 QC。
- 剩余复核项（非代码阻断）：设备解锁后运行一次真实“算8*7”确认最终严格版 AX 链路，并在需要重签时重跑 `bundle.sh`；在此之前继续以 `266 passed` 与真实输出字符串单测作为回归依据。

## 边界与后续

- 当前“真正后台结构化控制”已落地到 Calculator；任意 App 仍只有少数提供完整 AX 控件树，不具备通用后台操作能力。
- 通用视觉桌面任务使用1680×1050 1:1画面、6步反思与键盘优先规则，准确率和速度会改善，但仍受目标 App AX/可捕获性影响。
- 没有开启全局键鼠吞掉/独占；Calculator 后台 AX 无需接管键鼠，后续高风险全局接管应使用目标 PID 定向事件与焦点门禁，避免再次干扰其他 App。
