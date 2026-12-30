# AsrDirect 工程参考与开发交接（精简版）

> 更新：2026-12-31（v1.0.6：审查问题修复 + 隐私清理 + 测试优化）。完整历史记录见文末变更记录（旧版归档文档不在仓库内）。
> 目标软件：DaVinci Resolve Studio **21.2.2**（`D:\DaVinci Resolve\Resolve.exe`，ImageBase `0x140000000`，无 PDB）。所有 RVA 相对模块基址（每次启动变化），**只适用于 21.2.2**。

## 1. 架构与数据流

```
AsrDirect.lua 面板 ──写 state\*.set 标记 / 读 state\status.lua──> daemon.py（pythonw，常驻）
                                                                    ├─ Worker：扫描时间线 → asr_engine（Qwen3-ASR+对齐，带缓存）→ transcription → direct_inject
                                                                    ├─ direct_agent.js（node.exe + Frida）：attach Resolve.exe，加载 direct_hook.js + aiassist_hook.js
                                                                    └─ subsync.Runner 线程：读 state\subsync.events.jsonl + 轮询 Resolve 脚本 API
direct_hook.js   ：读取点注入、提交点替换、WrapSegments 自然断句、sticky 持久词表 + qblock/qhold 接管、编辑窗自动关闭、进度条/复选框接管
aiassist_hook.js ：AI 助手配置修复（写三个 mcp.json + 中文结果框）、Backspace/Delete/Trim 事件 → agent → events.jsonl
```

- 守护单实例（v1.0.4 起）：`main()` 最开头 `CreateMutexW(NULL, 0, "Local\\AsrDirectDaemon")`；`GetLastError()==183 (ERROR_ALREADY_EXISTS)` 判定已有实例并直接退出，句柄持有到进程退出（故意不关），崩溃由内核自动释放。仅当 API 不可用时退回旧的 `state\hb.txt` 60 秒心跳检查。旧心跳判据失效原因：心跳首轮循环结束才写、进程死后又保留 60 秒，08:20 实测 2 秒内连起 3 个守护。
- 随 Resolve 启停：`AsrDirectWatcher.vbs` 负责拉起与看护；守护发现 Resolve 退出约 12 秒后退出（`auto_exit_with_resolve`）。
- 退出路径：面板「停止后台」/ `STOP` 文件 → 停代理、停字幕线程（2.5 秒 join）、写 `running=0`、删心跳与 pid。

## 2. 关键地址 / 偏移速查（仅 21.2.2）

| 名称 | RVA / 值 | 说明 |
| --- | --- | --- |
| `GetTranscriptionSegments` | `0x5d10dc0` | 读注入点 |
| `SetTranscriptionSegments` | `0x5d13bd0` | 提交替换点（`SetSegments`） |
| 提交 / 清空返回地址 | `0x1f736fd` / `0x1f73326` | `native_commit replaced` / `native_clear` 判定 |
| `SetTranscription` API | `0x5710340` | 解析/清旧 `0x5711687`、提交 `0x57118e0` |
| `GetTranscription` API | `0x570e020..0x570ea74` | 读点 ret `0x570e1c8` |
| blob vtable / segments 偏移 | `0x89fa488` / `+0x278`（时间线 `+0x298`） | speakers `+0x288/+0x2a8`，language `+0x2b8` |
| 转录 worker 链 | `0x1dd6c30`→`0x1dd6a70`→`0x4d9cfc0`→`0x4d9bef0`→`0x4d9c960` | Cancel `0x4d9af20`、进度 `0x4d9b210`、标签 `0x4d9d350`；v1.0.4 静态定位其调用者中 `0x1f36fd6` / `0x1f373c6` 为「转录」按钮入口 |
| 文本对话框读取链 | `0x4d9ecc0`→`0x4d8ff00`→`0x4d8b980`→`0x5c92990` | 另有 `0x4d8a040`、`0x4d911b0/0x4d913e0` |
| 文本对话框填充函数 | `0x4d9ecc0` | v1.0.4 只读探针结论：**不是「打开编辑窗」函数**，而是 `0x5710340 SetTranscription` → `0x1f72cf0 change_transcript_do` → `0x1f7346a` → `0x4d9ecc0` 的文本填充链路（另见 caller `0x571196d`）；`0x4d8b980` 读转录文本进对话框。因此不能由外部直接调它呼出编辑窗 |
| 换行整段输出 | `0x2802280` | v1.0.4：`Interceptor.attach` 在返回时对输出 `vector<line>`（元素 `0x90`）逐行去标点（行文本 `@+8`、词表 vector `@+0x28` 步长 `0x20`），兜底覆盖不经 `0x27f3240` 的整句行 |
| 字幕主函数 | `0x4d8dee0` | 条目私有文本 `+0`、词表 `+0x40`，条目步长 `0x90` |
| 字幕段构建 / 集总 | `0x4d98c40` / `0x27f3240`、`0x27f0d90` | 字节长度进 vec64（seg+64） |
| `WrapSegments` / 包装 | `0x2802350` / `0x2802280` | 断行修复入口 |
| 设置框 setupUi | `0x22adbc0` | 复选框/滑块 |
| AI 助手菜单处理 / 结果框 / 列表追加 | `0x5675f00` / `0xf7d9b0` / `0xed12d0` | 入口指纹见 `aiassist_hook.js` `FP` |
| 删除动作（波纹 / 普通） | `0x232b390` / `0x2394710` | onLeave 非 0 时发 delete 事件 |
| Trim 动作槽 | `0x1c58d50` / `0x1c58e20` | onEnter 发 trim 事件；Shift+[ / Shift+] 另由 `QAction::activate` 文本探针（`Qt5Widgets.dll`）识别 |
| hook 控制块 vtable | `0x7d22848` | `VT_RVA`（只校验落在模块范围内） |

## 3. 字幕联动（core/subsync.py v1.0.6）

- 绑定：`config.json: subsync_track`，格式 `STn=Am` / `STn=Vm`，空或 `off` = 不绑定；轨道号 1–99 白名单校验。面板按钮写 `state\subsync_track.set`，daemon `_apply_ui_toggle` 落盘（`off` 归一为空串）。
- 绑定模式（轮询 diff，锚定轨片段）：
  - 变化后需稳定 `SETTLE_TIME=0.30s` 才分类；pending 期间 0.2s/拍，连续变化超 0.6s（拖动）降为 0.35s/拍；空闲退避 0.35 → 0.6（3s）→ 1.0（15s）；有变化回 0.12s 快拍（`ACTIVE_WINDOW=3s`）。
  - 每拍先只读锚定轨 `GetItemListInTrack` + 各片段 `GetStart/GetEnd`；区间没变直接返回（不读 `GetUniqueId`）；结算时才读一次 uid。
  - 分类：平移（同 uid 等长）→ `MoveItems` 按 delta 分组批量搬旧区间内字幕（字幕已选中则跳过，交给原生）；裁剪（同 uid 变长）→ 裁掉区间走 `apply_sync`；片段消失且无平移/新增 → 普通删除走 `apply_sync`；波纹/分割/替换/新增 → 跳过。
  - `apply_sync`：完全落在区间内→`DeleteClips`；左/右段相交→`SetEnd`/`SetStart` 裁到边界；横跨整个区间→保留左段。
- 未绑定模式：保留旧行为（hook 事件 + 选中快照，仅普通删除；视频轨轮询兜底）。
- 事件通道：`aiassist_hook.js` → `direct_agent.js` 追加 `state\subsync.events.jsonl` → `Runner._drain_events` 增量读（只消费到最后一个换行，半行留到下一拍；超过 15 秒的旧事件丢弃）。
- 审查加固（2026-12-31）：
  - `GetItemListInTrack` 返回 `None`、部分片段区间读取失败 → 跳过本拍；
  - 锚定轨「突然全空」但基线非空 → 记日志并保守跳过，基线清空（防止 API 抖动按区间删光字幕）；
  - `MoveItems` 失败 → 回滚到操作前基线（含 `_clip_ranges`），下一拍重新检测重试；
  - `apply_sync` 空区间直接返回；线程通过 `stop_ev` 打断 `_sleep`/trim 等待，2.5 秒内退出。
- v1.0.5 删除前提与循环修复（2026-12-31）：
  - 原生「链接片段」可链接字幕（脚本 API：`Timeline.SetClipsLinked(items, True)`，一次调用可把 1 个片段与多个字幕链接；再次链接会替换旧链接组；`TimelineItem.GetLinkedItems()` 在视频/音频片段上返回 `['subtitle', N]`，单次约 0.33ms）。
  - 探针结论：原生普通删除不删已链接字幕（仍由本模块删）；删除后旧条目引用 `GetLinkedItems()` 返回 `None`（不抛异常），所以链接状态必须在删除前记录。
  - 删除同步前提：绑定模式基线 `clips[uid] = (start, end, linked)`，每拍用 `_linked_to_subtitle(it, sub_t)` 刷新（`_refresh_links`，不读 uid）；`pending` 结算后仅 `linked_removed` 走 `apply_sync`，否则记 `not linked to subtitle -> skip`；混合删除只处理已链接片段。未绑定模式 `_snapshot` 增加第 5 项 `links`（字幕条目记 `None`），`poll_legacy` 与 `on_event` plain delete 仅对 `lk is True` 的选中片段同步。平移与裁剪（trim）不受此前提约束。
  - 循环 bug 修复（09:32 实机：链接视频+音频+字幕后整体拖动，日志 `clip(s) moved delta=+105 -> MoveItems(16 subtitle item(s)...)` 每秒重复、内容持续后移）：根因是 `MoveItems` 默认 `moveLinkedItems=True`，搬字幕时连带搬走链接的视频/音频片段 → 下一拍再判为片段移动 → 无限循环。修复：`_shift_subs` 调用 `MoveItems(items, pos, False)`；若字幕 `GetLinkedItems()` 命中本次移动片段的 uid（`_sub_linked_to_uids`），视为原生已带走，跳过二次平移；`moved` 元组扩展为 `(old_s, old_e, delta, uid)`。
  - 探针还确认：`MoveItems([链接字幕], pos, False)` 只动字幕不动片段；`MoveItems([链接字幕], pos)` 默认会把链接视频片段一起搬（+50 帧验证）；`SetStart/SetEnd` 与 `DeleteClips([链接字幕], False)` 不会牵动链接的视频/音频片段。
  - 实机验证：沙盒 `SetPosition(a0, +30, moveLinkedItems=True)` 后所有内容恰好 +30，守护日志 `16 subtitle item(s) already moved by native link -> skip shifting them` / `nothing to shift`，0 次 `MoveItems`、无循环；e2e 新增 R5b（未链接删除字幕保留）与 R10（链接整体拖动只随动一次）3 轮 27/27 通过。

## 4. AI 助手配置修复与删除/Trim hook（core/aiassist_hook.js v1.0.6）

- 能力：`文件 → 设置 AI 助手...` 菜单处理函数 onEnter/Leave 记录线程与时间；结果框 onEnter 时执行 `configureAll()`：对 `USERPROFILE` 下已存在的 `.workbuddy-ai` / `.workbuddy` / `.minimax` 目录，合并写入 `mcpServers.davinci_resolve = {command: <appDir>\ResolveMCP.exe, args: []}`（MiniMax 带 type/enabled/timeout 等字段）；首次修改前备份 `.bak-asrdirect`，损坏 JSON 另存 `.corrupt-<ts>`，临时文件 `MoveFileExW(REPLACE_EXISTING|WRITE_THROUGH)` 原子替换；弹框标题/正文用 `QString::fromUtf8` 中文串覆盖，并向 `QStringList` 追加三个助手名。
- 指纹门禁：先比对 `setupHandler/messageBox/listAppend` 入口 24 字节；失败（含读内存异常）只记 `ERR fingerprint check failed` 并 ABORT，不安装任何 hook。
- 删除/Trim：`rippleDelete`/`plainDelete` onLeave（返回非 0）发 `delete` 事件；`trimStart/trimEnd` onEnter 发 `trim` 事件；`QAction::activate` 在 event==Trigger 时读 `QAction::text()` 匹配 Trim Start/End（含中文），复用 16 字节探针缓冲，不每次分配。
- 已知小项：`appendQStringToList` 临时 QString 未显式析构（每次菜单点击泄漏数个 QString 引用计数），因改变原生调用约定风险高，暂保持并记录。
- v1.0.6 审查修复：现有 `mcp.json` 解析失败或不是 JSON 对象时，先备份 `.corrupt-<ts>` 后**中止写入并保留原文件**（旧逻辑会用只含 `davinci_resolve` 的空对象覆盖，清掉用户其它 MCP 服务）；`direct_agent.js` 的 aiassist 分支在 `createScript` 成功但 `load()` 抛错时会 `unload()` 残留脚本。

## 5. 转录接管、再次点击「转录」与落轨去标点（v1.0.4）

### 5.1 两条接管路径（`direct_hook.js`）
- `qblock`（`startQwenBlock`）：已有 Qwen 转录被复用时走这条——挂起官方 worker、GUI 线程取消进度窗，不识别也不注入，只把状态文字改成「Qwen 转录中 · 正在写入字幕…」；结束后发 `qblock_end`。
- `qhold`（`startTakeover`）：素材没有可用 Qwen 词表时走这条——接管官方转录进度窗、由守护重跑 Qwen 识别后再注入；期间守护每 2 秒推一次进度/保活（`qwenprog`）。
- 目标识别 `qwenTargetKeyFromRun(args)` 三路：本次 `getseg` 记录的 blob → 按线程查 `lookupRec` → 兜底扫描 `allRecKeys()`。

### 5.2 再次点击「转录」B→A 结论
- 只读探针（同进程内 `Interceptor.attach`，不另开 Frida session）确认：`0x4d9ecc0` 是被 `0x5710340 SetTranscription` → `0x1f72cf0 change_transcript_do` → `0x1f7346a` 调用的**文本对话框填充函数**（调用链记录 `["1f7346a","1103767","1107e67","1f751c5","57116b3"]`；另一 caller `0x571196d`），并非呼出编辑窗的入口；vtable `0x88ba388` 的 LEA 引用只出现在对象构造/析构。因此 B（直接调编辑窗函数）不可行，改走 A。
- A 方案组成：
  1. `sticky`（hook 内存，`clearprep` 不清）与 `prepared` 共用记录结构 `{words,id,applied,ts,path,fake,sig}`；`stickyPut` 在同签名时不重复上报，最多 12 条；`lookupRec(key)` 先查 `prepared` 再查 `sticky`。
  2. agent sidecar `state\sticky_prep.json`（`{pid, ts, entries:{blob:{id,n,sig,ts,words}}}`，原子写，最多 8 条）；hook 通过 `sticky_set` / `sticky_del` 上报，agent 在 `await sc.load();` 之后、`state.attached = true` 之前校验 pid 一致后调 RPC `restoresticky(entries)` 恢复（日志 `RESTORESTICKY`），pid 不一致视为旧数据清空。
  3. `SetSegments` 钩子用 `lookupRec(key)`：`native_commit`（`0x1f736fd`）替换前确保 `prepared[key]` 并 `stickyPut`；清空分支（`0x1f73326` 或 size 0）若 `clearUiDepth<=0` 且记录词数吻合则 `keepQ` 置 `qwenKeepBlock` 并顶回，不视为清除；只有 `clearUiDepth>0`（用户菜单清除）才 `stickyDel`。
  4. `matchQwenAt` 双重校验：段数必须等于词数，且前两首词文本一致，防堆地址复用导致的误命中。
- 实机验证（2026-12-31 01:20:46 UTC）：再次点击转录日志为 `qrunvec hit=0x268456d6ad0` → `qblock` → 约 0.5 秒后 `qblock_cancel` → `qblock_end st=6`，无 `qhold`、无 Qwen 重跑，编辑窗显示既有文本（非空白）。
- 显式「清除转录」后再点转录：`stickyDel` 后 `hit` 为空，按 `qhold` 正常接管重注入（该路径回归脚本覆盖，未做额外实机点击验证）。

### 5.3 接管中止与看门狗
- 钩子看门狗：`Q_HOLD_STALE_MS` 默认 30000 ms，`qwenprog` 每次更新 `qwenPctTs`；GUI 线程 `processEvents` 钩子发现 `Date.now() - qwenPctTs > Q_HOLD_STALE_MS` 时取消对话框并 `releaseTakeover(false)`（不交回官方转录）。`settakeover` RPC 可在 5000–600000 ms 内调整。
- 守护健康检查 `_svc_health_check(proc_on, round_ok)`：Resolve 在跑、脚本连接失败累计 ≥6 秒且 `direct.state()` 里 `qholdActive` 为真时，调 `direct.abort_takeover("svc-down")`（命令 `aborttakeover` → agent → hook RPC 置 `qAbortReq`，由 GUI 线程下一拍取消并释放），最多每 8 秒一次，面板文案返回「脚本连接不可用，已中止卡住的转录」。

### 5.4 落轨去标点
- 开关只认设置框「保留标点符号」复选框对应的 `qcheckKeep`；转录编辑页与 blob 恒保留标点。
- 三层原地去标点（只缩短不扩容）：① `0x27f3240` onLeave 处理行对象 `@+8` 行文本与 `@+0x28` 词表副本（`WORDSTRIP_ON=true`，步长 0x20、MSVC std::string、UTF-8）；② `0x2802280` onLeave 处理输出 `vector<line>`（元素 0x90），覆盖不经 `0x27f3240` 的整句行；③ `0x4d8dee0` onLeave 处理字幕条目私有文本与词表。纯标点词清成空串，纯标点行保留原文不为空行；统计在 `wrapOutStat` / `punctLineStat` / `itemStripStat`。
- `0x2802280` 兜底原因：16 条字幕探针实测有 2 条整句（「大家现在好。」「员工以及。」）从未进入 `0x27f3240`，行对象直接带着原始标点进入结果向量。

## 6. 安全与资源要点

- 状态/标记文件：`state\status.lua` 仅 key=value 文本（不 dofile）；`subsync_track.set` 白名单校验；安装器对 `state\` 设 ACL。
- 注入目录 realpath 校验；模型下载 SHA-256 校验；`WORDSTRIP_ON` v1.0.4 起默认打开（探针已确认词表副本布局，历史崩溃风险关联已解除）。
- 代理日志 2 MB 轮转、高频事件 1.5 秒去重、`getseg` 内容不变不写；状态 JSON 120 ms 合并写盘。
- 钩子 `processEvents` 热路径先纯 JS 判断再取 `this.threadId`；控件轮询 150/250 ms。
- v1.0.6 审查修复：`0x2802280` onLeave 读取输出向量前补 `fastRange(ov)`；`0x27f3240` onLeave 补 `fastRange(out)` 与 `fastRange(we)`；`subsync.py` / `e2e` 的 `fusionscript.dll` 路径改为 `RESOLVE_SCRIPT_LIB` 环境变量优先、否则用 `resolve_io.LIB_CANDIDATES` 探测第一个存在的文件（不再硬编码 `D:\DaVinci Resolve`）。
- 隐私与仓库卫生（v1.0.6）：文档与注释移除本机用户目录/归档路径；测试不再硬编码仓库绝对路径；`纠正词典.txt` 清空第三方词条（仅留格式说明与默认组）；`e2e_subsync_full.py` 的临时 SRT 改放系统临时目录并在退出时自动清理；`.gitignore` 补 `tests/_tmp/`、`tests/_e2e_*.txt`；运行缓存与日志（`core/rt/cache`、`state` 任务与 ASR 缓存、`state\sticky_prep.json` 等 sidecar、`logs`）已清空（本就不入库）。

## 7. 已知限制与待办

1. 版本强绑定 21.2.2；升级 Resolve 后所有 RVA/指纹/Qt 符号必须重新定位并实机验证。
2. 后台自动转录路径仅静态定位，未动态验证。
3. 面板「开机自启」与 `auto_exit_with_resolve` 未联动（登录后 120 秒未开 Resolve 守护退出）。
4. AI 助手菜单真实点击未自动化（会写用户 `mcp.json`）；运行日志确认 hook 安装、`aiassist script loaded`、`trimprobe hooked`。
5. 「字幕+片段同时选中整体拖动」无法通过脚本 API 设置选中态，仅离线 mock T2 覆盖。
6. 每次 `buildFake` 新分配，多次注入累积少量内存；词表控制块常驻（约 6000+ 词对象）。
7. Qwen 路径状态文字已统一（v1.0.4）；非 Qwen 场景进度条接管只覆盖百分比，序号/ETA 仍由官方更新。
8. 脚本服务器启动竞态：已有 10 秒 + 进程年龄 55 秒保护，勿移除。
9. 核对项：`qscan` 扫描认回路径在真实会话中尚未产出事件（认证走旧指针/sidecar）。
10. 待补验：显式「清除转录」后再点转录的 `stickyDel`→`qhold` 回落路径、`abort_takeover` 实机中止路径尚未做专项实机点击验证。
11. 字幕联动：v1.0.5 的删除同步前提只约束「普通删除」；trim/平移不要求链接。链接片段整体移动时，旧区间内未链接的字幕仍由守护 `MoveItems(..., False)` 平移；已链接字幕由 Resolve 原生带走。链接→删除间隔短于一个轮询周期（空闲最高 1.0 秒）时可能出现链接标记尚未刷新而保守跳过删除同步（不会误删）。

## 8. 常用命令与排查

```
runtime\python.exe -B -X utf8 tests\selftest.py                 # 66 项离线自测
runtime\python.exe -X utf8 tests\test_subsync_mock.py            # 字幕联动 mock T1–T15
runtime\python.exe -X utf8 tests\e2e_subsync_full.py --rounds 3  # 沙盒端到端（需 Resolve + 守护在线）
```

- 重启守护：写 `D:\AsrDirect\STOP`（约 1 秒退出，监视器数秒内拉起新守护/代理），确认 `state\status.lua`、`state\direct.state.json`（`attached/hookReady/prepared/aiassist`）。
- 持久词表：`state\sticky_prep.json`（agent 写；pid 不匹配时自动作废）；日志见 `STICKY_SET` / `STICKY_RESTORED` / `RESTORESTICKY`。
- 日志：`logs\daemon.log`（守护/字幕联动）、`logs\direct_agent.log`（`getseg/injected/native_commit/wrapnat/qlen/qset/qrunvec/qblock/qblock_cancel/qblock_end/qwenKeepBlock/punctstrip/aiassist/delete hook/trim hook` 等）。

## 9. 变更记录（精简）

| 日期 | 版本 | 变更 |
| --- | --- | --- |
| 2026-12-29 | — | 基础注入、原生转录接管、每行字符数 3 倍修复、空转录不计失败 |
| 2026-12-30 | v0.1.x | 进度条接管、编辑窗空白修复、Qwen 后官方重跑修复、指针/内存加固、标点语义拆分与落轨去标点、卡顿修复（VirtualQueryEx）、编辑窗自动关闭、qset sidecar、合并 ResolveAIAssist（AI 助手 + 删除联动）|
| 2026-12-31 00:15 | v1.0.0 | 字幕联动并入守护 + 显式绑定 + 轮询 diff 平移/裁剪/删除 |
| 2026-12-31 00:25 | v1.0.1 | 防抖 + 选中短路 + 字幕读取减半 |
| 2026-12-31 00:37 | v1.0.2 | 空闲退避 + 每拍调用精简 + 钩子微优化 |
| 2026-12-31 01:15 | v1.0.3 | 拖动/空闲再优化；移除网盘平替；本轮审查加固（见 §3/§4/README 版本记录）；清理归档无用文件与文档精简；e2e 24 项 3 轮全过 |
| 2026-12-31 09:xx | v1.0.4 | 再次点击「转录」B→A（sticky + sidecar + 强制 qblock + 强回填 + 首词校验）；qhold 看门狗与 abort_takeover；单实例命名互斥量；落轨去标点补词表副本与 0x2802280 兜底；Qwen 文案统一；selftest 65 项；mock/e2e/UI 回归通过 |
| 2026-12-31 09:45 | v1.0.5 | 删除片段同步删字幕需片段与字幕原生「链接片段」（GetLinkedItems 每拍刷新入基线，未链接跳过）；修复链接片段整体拖动循环（MoveItems moveLinkedItems=False + 跳过原生已带走字幕）；selftest 66、mock T1–T20、e2e 27 项 3 轮全过 |
| 2026-12-31 10:05 | v1.0.6 | 代码审查修复（aiassist 解析失败中止写入不覆盖用户 mcp.json；钩子 fastRange 三处补强；aiassist 加载失败卸载；fusionscript 路径环境变量优先+探测）；隐私清理（文档/注释/测试去本机路径、纠正词典清空第三方词条、运行缓存与日志清空）；测试优化（e2e 临时 SRT 移系统临时目录并自动清理、.gitignore 补测试产物）；e2e 27/27 3 轮、selftest 66/66、mock 全过；沙盒时间线删除、项目只剩 Timeline 1 |
