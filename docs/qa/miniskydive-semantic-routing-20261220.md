# MiniSkydive Semantic Routing & App Operation Memory QA

日期：2026-12-20

## 目标

把原先依赖中英文关键词的“屏幕浮层标注 vs 绘图软件真实画笔”判断，升级为语义路由、专用工具边界、前置能力检查、视觉验收/自纠正与跨会话 App 操作记忆。关键词规则仅保留为无结构化 LLM 能力时的兼容安全网，不再是生产主路径。

## 架构

1. **`agent/router.py`**
   - `IntentRouter` 对每个新的完整用户请求调用一次已配置视觉模型。
   - 路由输入：用户目标、前台 App、截图、会话摘要、可用能力、脱敏 App 操作记忆。
   - 规范域：`overlay_annotation`、`in_app_canvas_draw`、`protected_manual`、`regular_desktop`、`ask_clarification`。
   - `RouteDecision` 携带 `allowed_verbs`、`forbidden_verbs`、`requires_canvas_verification`、`requires_save_verification`、置信度与理由。
   - 低置信度、坏 JSON、模型异常和能力缺失均 fail-closed；个人微信在进入模型前由确定性安全规则截获。
2. **`llm/client.py`**
   - 新增 `complete_json()` 非流式控制面调用，使用同一模型/凭据、图片去重与回退链路，不写入共享 KV 对话记忆。
3. **`agent/runtime.py`**
   - 新请求先路由；路由结果注入快执行器提示，但真正的执行边界由运行时白/黑名单强制。
   - 应用内绘图若尚未成功执行真实笔输入，`done` 会被 `canvas_verification_required` 拦截。
   - 慢思考视觉验收收到路由专属策略：必须看见笔迹真正进入目标 App 画布；要求保存时需确认保存/持久化结果。
   - 真实画笔任务结束后把通用成败和验证结论写入 App 操作记忆；不保存聊天正文或截图。
4. **`context/app_memory.py`**
   - `runs/app_operation_memory.json` 原子写、权限 `0600`、并发锁、损坏恢复。
   - 最多 30 个 App、每 App 20 条路由聚合、8 条最近模式；原因/证据截断并脱敏。
5. **安全规则**
   - 个人微信精确匹配 `WeChat / 微信 / Weixin / com.tencent.xinWeChat`；仅允许打开、看屏、回复与结束，禁止合成输入。
   - `in_app_canvas_draw` 不允许静默退化到透明浮层；能力不足时撤销绘制命令并要求澄清。
   - `stroke/circle/ellipse` 的真实 drive 模式不再先显示 UI `ink.draw` 回显；仅 dry-run 模拟保留视觉回显。

## 配置

`config.toml` 的 `[agent]`：

```toml
semantic_routing = true
routing_confidence_threshold = 0.72
routing_max_tokens = 512
app_memory_enabled = true
```

## 验证

- 语义路由器：17 项通过（中文画小猫、英文 pen tool、overlay、微信精确保护、低置信度、无效 JSON、异常、多模态截图、能力缺失）。
- App 操作记忆：11 项通过（原子写、权限、聚合、上限、去重、脱敏、损坏恢复、快照隔离）。
- 运行时整合：3 项通过（语义路由驱动真实绘图/浮层拦截、低置信度 fail-closed、缺少辅助功能时禁止画笔）。
- `complete_json()` 控制面调用：通过非流式 strict JSON 与统计断言。
- 相关专项合计：35 项通过。
- 全量回归：**153 passed, 1 deselected**（仅排除仓库未附 Windows 打包产物的用例）。
- Python `compileall` 与 `git diff --check` 通过。

## 已知边界

- 语义路由每个新的完整用户请求增加一次小型控制面 LLM 调用；任务内步骤复用同一路由，不逐动作重复调用。
- 语音 partial 阶段不调用语义路由器，仍使用原有 early-safe 动词与微信/绘图硬安全门禁；final utterance 才执行完整语义路由。
- App 操作记忆只存通用经验与统计，不保存可复用的精确坐标；精确 UI 位置仍须每次从当前截图重新 grounding。
- MCP 直连 `computer_action` 目前绕过 `SkyDiveRuntime` 路由层，属于独立工具入口边界。
