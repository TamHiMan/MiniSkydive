# MiniSkydive Routing Follow-up Context QA

日期：2026-12-20  
范围：语义路由对澄清短答的上下文恢复，以及内部路由阻塞被误报为 macOS 权限失败  
基线：`740c0a0f9ce8e901a5b0dd586f15bb0d375be6f1`

## 结论

**PASS（代码与运行实例）**。截图中的“系统权限被限制”不是 macOS 权限故障：当前运行中 `/health` 的 `screen_recording=true`、`accessibility=true`。真实根因是澄清后的短回答被当作独立目标重新路由，缺少上一轮任务与助手问题，因而再次返回 `ask_clarification`；模型随后把内部 `route_policy_blocked` 误述为系统权限被锁。

## 证据

- 权限：同固定证书重启 App/Python 后 `/health` 仍返回屏幕录制与辅助功能均为 `true`，证明 TCC 授权已成功继承。
- 运行日志：
  - 第一轮用户请求被路由为 `ask_clarification`，助手询问目标位置。
  - 用户回答“微信里面的”后仍为 `ask_clarification`，`hotkey/type/escalate` 均被内部路由白名单阻挡。
  - 助手把 `route_policy_blocked` 解释为“被系统权限锁住”，与 `/health` 冲突。
- 原实现：`SkyDiveRuntime._route_goal()` 只向路由模型传当前 `goal`、前台 App、设备/能力与 App 记忆，没有最近用户目标或助手澄清问题。

## 修复

- `src/skydive_agent/agent/runtime.py:324-328,576-612`
  - 运行时仅在内存中保存最近 6 条用户/助手可见文本，每条最多 320 字；不落盘、不保存截图。
  - 新请求路由时，将进入当前目标之前的最近对话以 JSON 放入 `context_summary`，供模型消解“微信里面的”“这个”等澄清短答。
  - `proactive_watch`、`early_partial`、`instant_clear` 不写入该对话上下文；只有真实执行并显示的 `say` 才记录为助手回复。
- `src/skydive_agent/agent/router.py:74-77`
  - 路由系统提示要求：澄清后的短回答必须结合最近对话里的原任务与助手问题还原完整意图；信息足够时选择最终可执行领域，不得再次返回 `ask_clarification`。
- `src/skydive_agent/agent/runtime.py:154-215`
  - `ask_clarification` 策略块、命令拒绝与慢思考验收文本均明确标注：这是内部语义/澄清门禁，不是 OS 权限失败；除非能力状态显式 `false`，不得声称系统权限缺失。
  - 该权限说明只作用于 `ask_clarification`；真实 `in_app_canvas_draw + accessibility=false` 仍保留“前置能力不足”理由，不会反向否认真实权限问题。
- `SkyDiveRuntime.clear_context()` 与 `api/server.py:/v1/context/clear`
  - 清空滚动主记忆时同步清空 `_recent_dialogue` 与首帧标记，防止用户主动清空上下文后旧对话仍被下一次语义路由发送给模型。
  - `semantic_routing=false` 时不积累最近对话；`aclose()` 也清空该易失缓存。
- `tests/test_routing_followup_context.py`
  - 回归 1：首个模糊请求先澄清；用户回答“微信里面的”后，第二次路由输入必须包含“最近对话 + 原任务 + 助手问题”，路由恢复 `regular_desktop`，并实际放行 `hotkey/type`。
  - 回归 2：内部澄清门禁文案必须明确不是 OS 权限错误，避免模型再次误导用户。
  - 回归 3：真实无障碍能力不足时保留权限理由，策略文本不得笼统否认权限问题。
  - 回归 4：`clear_context()` 后下一轮路由不再包含清空前的任何对话文本。
  - 回归 5：最近对话最多 6 条、单条最多 320 字；关闭语义路由时不积累缓存。

## 验证

- 红灯（修复前）：`2 failed in 0.59s`，精确复现第二次仍为 `ask_clarification`，且策略文本没有 OS 权限区分。
- 绿灯（修复后）：新增回归 `5 passed`（含 `/v1/context/clear` 会话隔离组共 `8 passed in 1.05s`）；路由/语义整合专项通过。
- 全量：`168 passed, 1 deselected`（仅排除仓库未附 Windows 打包产物用例）；`compileall`、`git diff --check` 通过。
- 重启验证：App PID `91560`、Python 后端 PID `91566` 使用新源码启动；`/health` 为 `screen_recording=true`、`accessibility=true`、`semantic_routing=true`、`app_memory_enabled=true`。
- 固定签名未改变，strict verify 仍为同一 `Skydive-Agent Dev` designated requirement。
- 独立 QC 首轮发现两项边界（权限否定文案作用域过宽、`/v1/context/clear` 未清最近对话），均已修复并由新增回归覆盖；按返工规则由主管复核。

## 边界

- 最近对话是易失运行时状态，进程重启后清空；持久主模型记忆与历史归档仍保持原有策略。
- 该上下文只发给用户已配置的同一个视觉模型，不新增外部服务；当前目标原本已发送给路由模型，新增内容限于最近可见对话的裁剪摘要。
- 仍保留 `ask_clarification` fail-closed：真正缺目标、歧义或低置信度请求可以继续询问，但用户在回答后应能结合上下文继续执行。
