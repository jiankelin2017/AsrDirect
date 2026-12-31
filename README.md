# AsrDirect

> 用本地 **Qwen3-ASR**（0.6B / 1.7B + ForcedAligner）替换 DaVinci Resolve 原生转录：识别结果直接注入 Resolve 原生转录体系，不导出再导入、不改 Resolve 安装目录、不联网、无需 API Key。

## 使用方法与启动方法

### 启动方法（安装与开机启动）

1. **安装**：双击 `install.bat`（或运行 `runtime\python.exe -X utf8 install.py`），安装器会准备运行时、Node/Frida 与模型权重并校验。
2. **启动后台**：重启一次 Resolve，打开顶部菜单 `工作区 → 脚本 → AsrDirect`，在面板点击「启动后台」。勾选「随 DaVinci 启停」后，Resolve 启动时自动拉起守护、退出时自动停止。
3. **停止后台**：面板点击「停止后台」，或在安装目录放置 `STOP` 文件（约 1 秒退出，监视器数秒内拉起新守护）。
4. **手动启动（可选）**：运行 `run.cmd`（无窗口 pythonw）或直接执行 `runtime\python.exe -X utf8 core\daemon.py`。

常用安装参数：`--base`、`--skip-models`、`--skip-runtime`、`--no-start`、`--uninstall`（加 `--remove-models` 连模型一起删）。

### 使用方法

1. **转录**：在 Resolve 中选中音频/视频素材，点击原生「转录」按钮；实际运行的是本地 Qwen3-ASR，进度窗与对话框与官方一致。
2. **生成字幕**：转录完成后，点击「从转录生成字幕」或「从音频创建字幕」把结果落到字幕轨；落轨默认去标点，可在设置框用「保留标点符号」开关切换。
3. **字幕联动（可选）**：在面板点击「字幕联动」循环选择绑定（`off → ST1=A1 → ST1=V1`，按当前时间线轨道数生成）；绑定后片段的平移、裁剪会同步字幕，**删除片段同步删字幕须先在 Resolve 中用原生「链接片段」把片段与字幕链接**，未链接则跳过。
4. **AI 助手（可选）**：`文件 → 设置 AI 助手...` 可写入 WorkBuddy AI / WorkBuddy / MiniMax Code 的 `mcp.json` 配置。

## 当前版本

当前版本 **v1.0.6**（2026-12-31），适配 **DaVinci Resolve Studio 21.2.2（Windows）**。v1.0.6 为审查修复与仓库清理：`aiassist` 遇到无法解析的 `mcp.json` 改为备份后中止写入（不再用空对象覆盖用户其它 MCP 配置）、AI 助手脚本加载失败补卸载、钩子补三处 `fastRange` 内存校验、`fusionscript.dll` 路径改环境变量优先加自动探测；清理文档与代码注释里的本机路径、清空 `纠正词典.txt` 中的第三方词条、e2e 临时文件改系统临时目录并自动清理。v1.0.5 包含：字幕联动的「删除片段 → 同步删除/裁剪字幕」改为以 Resolve 原生「链接片段」为前提（仅当被删片段与目标字幕轨的字幕已原生链接才同步，否则跳过并记日志；平移与裁剪仍按原规则），并修复原生链接后整体拖动时 `MoveItems` 连带搬动片段导致的反复移动循环。v1.0.4 包含：已有 Qwen 转录时再次点击「转录」持久词表标记（sticky + sidecar）强制 `qblock` 与回填、接管看门狗与脚本失联中止、命名互斥量单实例、落轨去标点补全、Qwen 进度文案统一（见文末「版本记录」）。

## 功能总览

| 功能 | 说明 |
| --- | --- |
| 接管原生「转录」按钮 | 点击 Resolve 转录按钮实际运行本地 Qwen3-ASR；进度条、对话框与官方一致 |
| 直接注入转录词表 | 在 Resolve 读取/提交点替换为 Qwen 词表，后续编辑、字幕、时间线都认这份数据 |
| 原生「从转录生成字幕」 | 保留官方断行与每行字数上限（默认 9，可手改并记住）；按标点自然断句 |
| 标点语义拆分 | 转录编辑页恒保留标点；落轨字幕由设置框「保留标点符号」控制，默认去标点 |
| 自动收尾 | 「从音频创建字幕」落轨完成后自动隐藏转录编辑窗 |
| 重启健壮 | 识别结果按素材缓存；代理/守护重启后自动认回设置框复选框并持久化指针 |
| AI 助手配置修复 | `文件 → 设置 AI 助手...` 原生支持 WorkBuddy AI / WorkBuddy / MiniMax Code（写各自 `mcp.json`），弹全中文结果框 |
| 字幕全程联动 | 显式绑定 `STn↔Am/Vm`（默认空=不绑定）：平移跟随、裁剪同步删/裁区间内字幕；**删除片段同步删字幕须片段与字幕已用 Resolve 原生「链接片段」链接**，未链接则跳过；波纹删除/分割/插入保守跳过；已并入守护进程线程 |
| 面板 | **AsrDirect.lua**：启动/停止/立即检查/切换模型/字幕联动绑定/随 DaVinci 启停 |

## 环境要求

- Windows 10 / 11（64 位）
- DaVinci Resolve Studio **21.2.2**（版本强绑定，升级后需重新适配）
- 支持 CUDA 的 NVIDIA GPU（0.6B 常驻约 3–5 GB 显存，空闲 30 分钟卸载）
- 运行时、Node/Frida、模型权重由安装器准备与校验

## 配置（config.json）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| enabled | true | 总开关 |
| check_sec | 10 | 主轮询间隔（秒） |
| chars | 12 | 旧版每段最大字符数（兼容保留） |
| model / asr_model | "" / "0.6b" | 自定义模型目录 / 识别模型（0.6b 快、1.7b 准） |
| asr_batch | "auto" | 批量解码（auto：0.6B→8、1.7B→4；可设 4 或 1） |
| asr_lang / asr_prompt | "Chinese" / "" | 识别语言 / 热词提示（进缓存签名，改动=重跑识别） |
| align_device | "gpu" | 对齐器设备：gpu / cpu / auto |
| idle_unload_sec | 1800 | 空闲多久卸载模型显存 |
| strip_punct | true | 落轨字幕去标点（true=去标点；与设置框复选框双向同步） |
| dict_fix / dict_groups | true / [] | 纠正词典开关与分组（词典文件 `纠正词典.txt`） |
| srt_export | true | 同时导出 SRT（不可写时放 `output\`） |
| refresh_mode | "timeline" | 写完刷新：timeline / page / none |
| direct_inject | true | 直接注入总开关 |
| auto_exit_with_resolve | true | Resolve 退出后守护自动退出 |
| aiassist | true | 加载 `aiassist_hook.js`（AI 助手配置修复 + 删除/裁剪事件 hook） |
| subsync | true | 字幕联动总开关（守护进程内置线程执行） |
| subsync_track | "" | 绑定 `STn=Am` 或 `STn=Vm`；默认空=不绑定，面板/标记文件可切换 |

## 目录结构

| 路径 | 说明 |
| --- | --- |
| `AsrDirect.lua` | Resolve 脚本菜单面板 |
| `AsrDirectWatcher.vbs` | 「随 DaVinci 启停」监视器模板（同时看护守护存活） |
| `install.py` / `install.bat` / `uninstall.bat` | 安装、卸载 |
| `run.cmd` | 手动启动守护（pythonw 无窗口） |
| `config.json` | 配置（无 API Key） |
| `core\daemon.py` | 后台守护：扫描时间线 → Qwen 识别（带缓存）→ 直接注入；内置字幕联动线程 |
| `core\direct_agent.js` | Frida 代理：attach Resolve.exe、命令/状态通道、加载 `aiassist_hook.js`、追加字幕联动事件 |
| `core\direct_hook.js` | Frida 主钩子（21.2.2）：读取点注入、原生提交替换、WrapSegments 修复、再次点击「转录」的 sticky 持久词表与 `qblock`、编辑窗自动关闭等 |
| `core\aiassist_hook.js` | Frida 附加钩子：AI 助手配置修复、删除/Trim 事件 hook、Shift+[ / Shift+] QAction 探针 |
| `core\subsync.py` | 字幕联动模块：绑定解析、轮询 diff、字幕删/裁/平移、事件消费线程 |
| `core\direct_inject.py` | 注入客户端：代理生命周期、词表文件、RPC 命令 |
| `core\asr_engine.py` | Qwen3-ASR + 强制对齐识别引擎 |
| `core\transcription.py` / `chain_align.py` / `textfix.py` / `backends.py` | 转录结构、文本工具、纠正词典、识别后端封装 |
| `core\resolve_io.py` / `statefile.py` / `tctime.py` | Resolve 连接、状态文件、时间码 |
| `tests\selftest.py` | 离线自测（66 项） |
| `tests\test_subsync_mock.py` | 字幕联动离线 mock 测试（T1–T15） |
| `tests\e2e_subsync_full.py` | 字幕联动沙盒端到端测试（真实 Resolve + 在线守护） |
| `docs\AsrDirect_REA分析结论与开发交接.md` | 精简工程参考：地址/偏移速查、模块设计、限制与排查 |
| `models\` / `runtime\` / `node\` | 模型权重 / 独立 Python 3.12 运行时 / Node+Frida |
| `state\` / `logs\` / `output\` | 运行状态（含 `sticky_prep.json` 持久词表 sidecar）、日志、SRT 兜底（均不入库） |

## 关键行为说明

- **接管原生转录**：每个已注入素材在钩子保留持久 `prepared` 词表，并同步写入不受 `clearprep` 影响的 `sticky` 标记和磁盘 sidecar `state\sticky_prep.json`（代理或守护重启后自动恢复）。已经存在 Qwen 转录时再次点「转录」（或「从音频创建字幕」）：Resolve 先清空旧转录，钩子凭 `lookupRec` 命中后强制走 `qblock`（不识别、不注入、只接管进度文案并取消对话框），清空调用（`0x1f73326`）若把段数清零则由 `keepQ` 顶回既有词表，因此不会落入 `qhold` 重跑，编辑窗显示既有文本。只有用户在菜单显式「清除转录」（`clearUiDepth>0`）才删除 `sticky`，之后再点「转录」`hit` 为空，按 `qhold` 正常重新接管并注入。为避免堆地址复用误命中，命中判定还要求段数一致且前两首词吻合。
- **接管中止与看门狗**：`qhold` 接管期间守护每 2 秒推送一次进度/保活；钩子超过 `Q_HOLD_STALE_MS`（默认 30000 ms，可用 `settakeover` 在 5–60 秒内调整）没有收到任何进度就判定服务失联，在 GUI 线程取消官方对话框并中止接管（不交回官方转录）。守护侧另有 `_svc_health_check`：Resolve 在跑但脚本连接连续失败 ≥6 秒且 `qholdActive` 为真时，经代理 RPC `aborttakeover` 让钩子中止接管，面板文案显示「脚本连接不可用，已中止卡住的转录」（每 8 秒最多一次）。
- **等待与失败**：素材没有转录（`GetTranscription` 为空）时只缓存 Qwen 结果并显示「已预识别，等待转录句柄」，不计失败；真正出错才累计，连续 3 次退避。
- **每行字数与自然断句**：钩子把长度表临时换算为逐词字符数并还原；`WVS2` 词表携带每词标点等级（0/1/2）用于断句，兼容旧 `WVS1`。
- **Qwen 进度文案**：走 Qwen 时进度窗状态文字统一显示「Qwen 转录中 · 正在写入字幕…」（`qblock` 挂起、`qhold` 接管中、`qrun` 复用命中三种情形），中止时显示「Qwen 转录中止中…」或「Qwen 转录已中止 · 服务无响应」；只有出现识别百分比时才追加「Qwen 转录中 · <阶段> NN%」。
- **落轨去标点三层**：① `0x27f3240` 产出的行对象（行文本 `@+8` 与词表副本 `vector<std::string> @+0x28`，后者是「从音频创建字幕」条目文本的真正来源，`WORDSTRIP_ON=true` 默认打开）；② `0x2802280` 输出 vector 的兜底去标点（覆盖「单行短句直接沿用」不经过 `0x27f3240` 的整句行）；③ `0x4d8dee0` 条目私有文本与词表的最终去标点。纯标点词清成空串，纯标点行保留原文不为空行。转录编辑页与 blob 始终保留标点，是否去标点只看设置框「保留标点符号」复选框（`qcheckKeep`）。
- **字幕联动删除前提（v1.0.5）**：绑定模式（`STn=Am/Vm`）与未绑定模式的「普通删除 → 同步删/裁字幕」都只对**与目标字幕轨字幕原生链接**的片段生效；片段链接状态来自 `TimelineItem.GetLinkedItems()`（每拍刷新并记入基线，因为链接不改变片段区间，且删除后旧条目引用返回 `None`）。未链接片段被普通删除时字幕保持不动并记日志 `not linked to subtitle -> skip`；混合选中时只处理已链接的片段。平移与裁剪（trim）不受此前提约束。
- **链接片段整体拖动（v1.0.5 修复）**：平移联动调用 `MoveItems(..., moveLinkedItems=False)`，并且对已经由原生链接随片段移动的字幕（字幕 `GetLinkedItems()` 命中本次移动片段 uid）跳过二次平移。此前默认 `moveLinkedItems=True` 会把与字幕原生链接的视频/音频片段一起搬走，形成「守护搬字幕 → 片段跟着动 → 守护又检测到片段移动」的无限循环（2026-12-31 09:32 实机日志 `delta=+105` 每秒重复）。
- **字幕联动判定**：锚定轨前后片段集合（uid+区间）稳定 0.3s 后分类——同 uid 等长平移→`MoveItems(..., False)` 批量搬（跳过原生已带走的链接字幕）；同 uid 长度变化→裁掉区间内字幕；片段消失且无平移/新增→按普通删除处理，仅对已与字幕原生链接的片段删/裁该区间字幕；波纹删除/分割/替换/新增→跳过。锚定轨读取异常（返回 `None`、区间读失败、突然全空）一律保守跳过，绝不删字幕。
- **安全边界**：配置/标记文件的 `subsync_track` 只接受 `""`/`off`/`STn=Xm`（轨道号 1–99）；状态文件为纯文本 key=value（不 dofile）；`state\` 由安装器加固 ACL；注入目录做 realpath 校验；模型做 SHA-256 校验。单实例由命名互斥量 `Local\AsrDirectDaemon` 保证（内核原子、进程崩溃由系统释放，不依赖心跳写入时机）；仅当 Win32 API 不可用时退回 60 秒心跳检查。`WORDSTRIP_ON` v1.0.4 起默认打开（探针已确认词表副本布局：步长 0x20、MSVC std::string、UTF-8）。

## 测试与验收

```
runtime\python.exe -B -X utf8 tests\selftest.py            # 66 项离线自测
runtime\python.exe -X utf8 tests\test_subsync_mock.py       # 字幕联动离线 mock T1–T20
runtime\python.exe -X utf8 tests\e2e_subsync_full.py --rounds 3   # 需 Resolve 在线 + 守护运行
```

`e2e_subsync_full.py` 在独立沙盒时间线（3 段音频 + 10 条字幕）上自动验证：平移、裁剪起点/终点、跨字幕裁剪、普通删除（已链接）、普通删除（未链接则字幕保留）、波纹删除、新增片段跳过、面板绑定切换 on/off、多轮重复、链接片段整体拖动只随动一次不循环，共 27 项检查（3 轮）；结束后恢复原时间线并删除沙盒与测试素材。

2026-12-31 验收结果：selftest 66/66、mock T1–T20 全过、e2e 27/27（3 轮，v1.0.6 清理运行产物并重启守护后复测仍 27/27）；UI 轮转回归 `flow_rounds.py 1` 通过（16 项、`punct_left=0`、无 `qhold`/无 stale 中止；该轮在 v1.0.4 时执行）；实机再次点击「转录」验证 `qrunvec hit` 命中 → `qblock` → 约 0.5 秒后 `qblock_cancel` → `qblock_end st=6`，编辑窗显示既有 Qwen 文本（非空白），期间无 `qhold`、无 Qwen 重跑；代理重载后 `RESTORESTICKY n=1`；v1.0.5 实机沙盒 `SetPosition` 整体移动已链接片段 +30 后守护记录「16 subtitle item(s) already moved by native link -> skip shifting them」，无 `MoveItems` 调用、无循环。空闲占用实测（60 秒采样）：守护约 0.42% 单核 / 99 MB / 5 线程，代理约 0.49% 单核 / 108 MB / 17 线程，监视器约 0.24% / 27 MB；线程与句柄数采样前后无增长；重复启动守护 0.2 秒内因单实例保护退出。

## 已知限制

- 所有内存偏移、Qt 符号、入口指纹均绑定 Resolve Studio **21.2.2**，升级 Resolve 必须重新适配。
- 后台自动转录路径、面板「开机自启」与 `auto_exit_with_resolve` 的联动未做动态验证。
- AI 助手菜单的真实点击需写入用户 `mcp.json`，未做自动化点击测试（运行日志已确认 hook 安装与脚本加载）。
- 字幕联动中「字幕与片段同时选中后整体拖动」依赖原生带走字幕，脚本 API 无法模拟设置选中态，仅由离线 mock T2 覆盖；已链接片段的真实拖动循环修复由沙盒 `SetPosition(..., moveLinkedItems=True)` 模拟覆盖（e2e R10）。
- 字幕联动的删除同步前提（v1.0.5）只约束「普通删除」；平移与裁剪（trim）不要求原生链接。已链接片段整体移动时，落在其旧区间内且未链接的字幕仍由守护用 `MoveItems(..., False)` 平移，已链接字幕由 Resolve 原生带走。
- 原生链接一组新对象会替换原链接关系（探针实测：V1↔A1 链接后再链接 V1↔ST1，V1 的链接列表只剩 ST1）；一次链接 1 片段 + 多字幕须在同一次 `SetClipsLinked` 调用里传入。
- 详细限制与排查说明见 `docs\AsrDirect_REA分析结论与开发交接.md`。

## 版本记录

- **v1.0.6（2026-12-31）**：代码审查修复——`aiassist_hook.js` 遇到损坏或非对象的 `mcp.json` 先备份再中止写入（保留原文件，不再覆盖用户其它 MCP 条目）；`0x2802280` onLeave 补 `fastRange(ov)`、`0x27f3240` onLeave 补 `fastRange(out)`/`fastRange(we)`；aiassist 脚本 `load()` 失败时卸载残留脚本；`fusionscript.dll` 路径改为 `RESOLVE_SCRIPT_LIB` 优先 + 候选探测。隐私与测试清理——移除文档/注释里的本机路径；`纠正词典.txt` 清空第三方词条；e2e 临时 SRT 改系统临时目录并在退出时自动清理；`.gitignore` 增补测试产物；清空运行缓存与日志（`core/rt/cache`、`state` 缓存/sidecar、`logs`）；删除沙盒时间线，项目只余 `Timeline 1`。验收：selftest 66/66、mock T1–T20 全过、e2e 27/27（3 轮）。
- **v1.0.5（2026-12-31）**：字幕联动删除同步改为以 Resolve 原生「链接片段」为前提（`GetLinkedItems` 每拍刷新链接标记入基线；绑定模式/未绑定模式/事件路径的普通删除仅对已链接片段删/裁字幕，其余跳过并记日志）；修复原生链接后整体拖动的无限移动循环（`MoveItems(..., moveLinkedItems=False)` + 跳过原生已带走的链接字幕）；selftest 66 项、mock T1–T20、e2e 27 项（3 轮）；探针确认原生链接可链接字幕、普通删除不删链接字幕、删除后旧条目引用返回 `None`。
- **v1.0.4（2026-12-31）**：再次点击「转录」B→A 方案（只读探针确认 `0x4d9ecc0` 是文本对话框填充函数而非开窗函数，直接调编辑窗不可行）——`sticky` 持久词表 + `state\sticky_prep.json` sidecar + 重载自动恢复 + 命中后强制 `qblock` + 清空时 `keepQ` 顶回 + 首词双重校验；`qhold` 30 秒无进度看门狗与守护 `_svc_health_check`→`aborttakeover` 中止；守护单实例改为命名互斥量 `Local\AsrDirectDaemon`（API 不可用退回心跳）；落轨去标点补齐词表私有副本（`WORDSTRIP_ON=true` 默认开）与 `0x2802280` 输出向量兜底；Qwen 进度文案统一为「Qwen 转录中 · 正在写入字幕…」；selftest 扩到 65 项。
- **v1.0.3（2026-12-31）**：字幕联动并入守护进程；显式绑定 `STn↔Am/Vm`；拖动/空闲退避优化（pending 0.2s、拖慢 0.35s、空闲 0.35/0.6/1.0s）；移除网盘平替；本轮审查加固——字幕联动线程半行事件读取修复、锚定轨异常/空读保护、`MoveItems` 失败回滚重试、线程退出可打断、daemon 校验兜底、aiassist 指纹校验容错与 QAction 探针缓冲复用、agent 重读功能开关。
- **v1.0.2**：空闲退避 + 每拍调用 14→10 次 + `processEvents` 钩子微优化。
- **v1.0.1**：变化稳定化防抖 + 选中字幕短路 + 字幕读取减半。
- **v1.0.0**：字幕联动并入守护进程。
- **v0.1.x**：合并 `ResolveAIAssist` v0.1.5（AI 助手配置修复、删除片段字幕联动），后续并入 Trim 联动与网盘平替（v1.0.3 已移除网盘平替）。

## 许可

[GPL-2.0](LICENSE) © jiankelin2017
