# MiniSkydive Floating Bar & Stable Signing QA

日期：2026-12-20  
范围：macOS 原生悬浮栏可拖动/收起/位置记忆、固定本地签名与相关打包脚本  
基线：`fddb8da7a7ae79d4f21913bd70fd9418b46f4e00` + 本次工作区改动  
结论：**CONDITIONAL**（代码与构建门禁可复核；仅剩固定签名切换后的最后一次 macOS TCC 授权需用户本人完成）

## 1. 交付改动

- `app/Sources/MiniSkydiveApp/FloatingCompanionView.swift:24-99`
  - 展开尺寸 `596×52pt` 外框、收起尺寸 `184×52pt` 外框（内容胶囊 `148×52pt`）。
  - `28×40pt` AppKit 拖动把手，`acceptsFirstMouse=true`，不抢键盘焦点。
  - 按事件自带屏幕坐标逐帧更新窗口位置，松手后发布拖动结束通知。
- `app/Sources/MiniSkydiveApp/FloatingCompanionView.swift:157-390`
  - `@AppStorage("ms.floating.collapsed")` 记忆收起状态。
  - 收起时关闭抽屉并释放输入焦点；小胶囊保留拖动、语音开关、展开入口。
  - 新按钮均有中文 `.help` / 无障碍标签。
- `app/Sources/MiniSkydiveApp/MiniSkydiveMain.swift:42-93,245-392`
  - 无历史位置时默认放到主屏右下角 `visibleFrame` 内并预留边距。
  - 拖动 40pt 内吸附边缘；贴左右边收起/展开时锚定同一边，否则保持水平中心。
  - 位置写入 `ms.floating.originX/Y`，启动恢复；多屏断开或分辨率变化时夹回可见区域。
- `app/scripts/bundle.sh:1-146`
  - 自动使用独立本机钥匙串中的固定 `Skydive-Agent Dev` 身份。
  - 缺固定身份默认 `exit 2`；仅显式 `SKYDIVE_ALLOW_ADHOC=1` 才允许临时 ad-hoc。
  - 正式产物位于 `~/Library/Application Support/MiniSkydive/Build/MiniSkydive.app`，`app/build/MiniSkydive.app` 仅作符号链接，避免 iCloud 回填 `FinderInfo` 破坏严格签名。
  - 本地自签名使用 `--timestamp=none`；显式 Apple Developer ID 保留安全时间戳。
- `app/scripts/package_dmg.sh:33-52`
  - 打包前按显式模式调用 `bundle.sh`，无开发证书的干净机器不会提前失败。
  - 使用 `/usr/bin/ditto` 解引用真实 App 目录，禁止把符号链接带入 DMG 或写回正式产物。
- `README.md` / `README.zh-CN.md`：补充拖动、吸附、收起与状态恢复说明。

## 2. 上线前五道门禁

| 门禁 | 结论 | 证据 | 未解决项 | 人工复核 |
| :--- | :--- | :--- | :--- | :--- |
| 1. 前端清理与字体合规 | PASS | `app/Resources` 仅 `AppIcon.icns`、`BrandMark.png`、Info.plist、entitlements；`find app -type f \( -iname '*.ttf' -o -iname '*.otf' -o -iname '*.woff*' -o -iname '*.ttc' \)` 无结果。界面只用系统字体与 SF Symbols，不打包第三方字体。App 体积 `4752 → 5040 KiB`（+288 KiB，约 +6.1%），主二进制 `2,860,848 → 3,157,232 bytes`；增量来自新交互与签名信息，无新增资源文件。 | 无 | 已在源码/产物清点中人工确认。 |
| 2. 后端测试/调试路由 | PASS | `src/skydive_agent/api/server.py:581-607` 22 个主服务 Route/WebSocketRoute；`audio/asr_server.py:276-281` 3 个 ASR 路由，共 25 个。逐项命名均非 test/dev/debug/mock/fixture/seed/demo/bypass/__internal；`/v1/shutdown` 有 `_is_loopback_request` 403 门禁，服务绑定 `127.0.0.1:8790`。本次未新增 Python 路由。 | 无 | 人工复核 22+3 个路由清单；健康检查只读。 |
| 3. 中文函数注释 | PASS | 本次修改的两个 Swift 文件共 36 个 `func`；本轮新增/修改的拖动桥、鼠标回调、视图分支、收起/展开、窗口几何、布局与启动入口均已补中文用途/输入输出/副作用/边界说明。拖动结束通知、UserDefaults 写入等副作用已与注释对齐。 | 未重写未改动的存量函数注释 | 人工抽查 `FloatingCompanionView.swift:37-99,157-390,527-573` 与 `MiniSkydiveMain.swift:41-42,244-392`。 |
| 4. 开源与内容许可 | PASS | SwiftPM 清单无外部 package 依赖，仅链接 Apple 系统框架。Python 环境 41 个已安装发行版全部有明确许可：MIT/BSD/Apache-2.0/MPL-2.0/PSF 等；`certifi` 为 MPL-2.0 文件级义务；未见 GPL/AGPL/SSPL/未知许可证。项目自身 Apache-2.0；应用图标与品牌图来自项目自身资源。 | 发行版再分发前仍建议法务复核 | 自动读取发行版元数据 + 人工核对许可分布。 |
| 5. 安全与漏洞扫描 | PASS | `uvx pip-audit -r /tmp/miniskydive-freeze-20261220.txt`：`No known vulnerabilities found`。全仓密钥模式扫描仅命中 README 占位符 `sk-your-...` 与测试假值，无真实凭据；`git ls-files` 无 `.env`/密钥文件。签名私钥只存在 `~/Library/Application Support/MiniSkydive/Signing/MiniSkydiveDev.keychain-db`（目录 700、文件 600），无明文密码文件/私钥副本。正式产物、符号链接与已安装副本 strict verify 均通过。 | `pip check` 报 `silero-vad` 元数据要求未安装 `torch`；源码实际只读取其 ONNX 数据文件，不导入 PyTorch，当前测试与 VAD 路径不受影响。 | 自动扫描 + 人工确认签名材料权限与代码签名身份。 |

## 3. 验证记录

### 构建与签名

- 命令：`SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk ./app/scripts/bundle.sh`
- 结果：Release 构建成功；最终真实产物位于 `~/Library/Application Support/MiniSkydive/Build/MiniSkydive.app`；`app/build/MiniSkydive.app` 为指向它的符号链接。
- `codesign --verify --deep --strict`：正式产物、符号链接、`~/Applications/MiniSkydive.app` 三处 `rc=0`。
- `Authority=Skydive-Agent Dev`，`Identifier=ai.miniskydive.app`。
- 更新前、构建产物、更新后三处 designated requirement 完全一致：
  `identifier "ai.miniskydive.app" and certificate root = H"3b21bb5c5c46ce2338745247855356b8e3fe95a1"`。
- `/bin/bash -n` 对 `bundle.sh`、`package_dmg.sh` 均通过；Bash 3.2 不再展开空 `KEYCHAIN_ARGS`。
- DMG 复制阶段模拟：`/usr/bin/ditto` 将真实产物复制为独立目录（`copied_kind=real-directory`），复制件 strict verify 通过，未写回正式产物。
- 脚本门禁模拟：无固定身份且未设置 `SKYDIVE_ALLOW_ADHOC=1` 时返回状态 2。

### 测试

- `cd app && SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk swift test --disable-sandbox`：**7 passed**。
- `PYTHONPATH=$PWD/src .venv/bin/pytest -q -k 'not test_compiled_windows_exe_pe64_headers_and_zero_secrets'`：**163 passed, 1 deselected**（仅排除仓库未附 Windows 打包产物的用例）。
- `python3 -m compileall -q src`：通过。
- `git diff --check`：通过，无空白错误。

### 真机界面验收（Computer Use）

- 默认展开：`596×140pt`（含临时权限提示卡），窗口位于主屏右下安全区；主栏本身高 `52pt`，不再固定遮挡底部中央。
- 拖动：按住把手后窗口原点由 `x=817` 移至 `x=993`，`UserDefaults` 同步为 `originX=993/originY=72`。
- 贴边与收起：展开窗靠右时 `x=1023, right=1619`；收起后 `x=1435, width=184, right=1619`，右边缘保持不变，小胶囊约为展开宽度的 31%。
- 恢复：收起态退出重开仍为 `184×72pt`，位置与收起状态读取一致；从右侧小胶囊展开后恢复 `x=1023, right=1619`。
- 权限提示更新为“固定签名后更新无需重授”，并保持两行显示，不额外增加遮挡高度。

### 独立质检

- 首轮 QC：FAIL，指出 Bash 3.2 空数组、iCloud `FinderInfo`、明文钥匙串密码、缺身份静默 ad-hoc 四项；均已修复。
- 复核 QC：前四项全部 CLOSED；新发现 `package_dmg.sh` 的 `cp -R` 会把符号链接带入 DMG，已改为真实路径 + `ditto` + 禁止链接断言，并完成只读复制模拟。
- 按“最多返工 2 轮”规则，最后一处由主管接管复核；未再派第三轮代理。

## 4. 残余条件与回滚

- **唯一待用户操作**：本次从 ad-hoc 切换到固定证书，macOS 不会继承旧临时签名的 TCC 记录。需在系统设置里对 `MiniSkydive` 的屏幕录制与辅助功能重新授权一次（若列表有旧条目先移除再重加），随后重启；之后同一固定证书的更新不再需要重复授权。
- 当前 `/health`：`semantic_routing=true`、`app_memory_enabled=true`、`screen_recording=false`、`accessibility=false`。后端/界面/拖动/收起均运行；视觉捕获与桌面注入须完成上述最后一次授权后才恢复。
- `silero-vad` 的 `torch` 元数据警告为存量环境提示，本次未改 Python 依赖；若后续改用其 Python 推理入口再处理。
- 回滚：恢复 `FloatingCompanionView.swift`、`MiniSkydiveMain.swift`、`bundle.sh`、`package_dmg.sh` 与两份 README；安装旧版前先退出 App，使用 `/usr/bin/trash` 保留旧包，再 `ditto + xattr -cr + codesign --verify`。
