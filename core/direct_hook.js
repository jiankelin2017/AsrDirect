'use strict';
// AsrDirect direct-injection hook (Resolve 21.2.2)
//
// 两种工作方式共用同一份“已准备词表”(prepared[blob])：
//   1) 自动注入：宿主 RPC injectfile 登记准备词表 + autoPending 标记；
//      下一次 GetTranscriptionSegments(0x5d10dc0) 读取（flag=0）时，先调用内部
//      SetSegments(0x5d13bd0) 把 Qwen 词表换入 blob，再让 Resolve 正常读取。
//   2) 接管原生「转录」按钮：prepared 持久保留；当 Resolve 原生转录把结果提交到
//      SetSegments（返回地址 RVA 0x1f736fd，flag=0，size>0）时，把传入词表替换为
//      prepared 里的 Qwen 词表（Qwen 词表含 '\n' 分段标记与 '(...)' 静音标记）。
//      用户清空转录（ret=0x1f73326 或 size=0）只重置 applied，不自动回注。
//
// 内存治理（2026-12-29）：
//   · SetSegments(0x1f70cb0) 会把源链表克隆进 Resolve 自己的节点，共享词对象
//     shared_ptr；所以源节点区/容器头只在调用期间需要，调用返回后立即 VirtualFree。
//   · 长生命周期的是词对象/文本块/控制块：合并为一次 VirtualAlloc 并挂在 rec.fake；
//     同一 blob 词表内容相同则直接复用已安装块，不重复分配、不释放旧块。
//   · 控制块 use_count 基线设为 1（我方持有），Resolve 每个引用 +1、释放 -1；
//     被替换下来的旧块进入 retired，当且仅当所有控制块 use_count 回到 1 时才释放。
//   · 读 WVS1/WVS2 的临时缓冲在解析后立即 VirtualFree。
//
// 其他：
//  - Host->script 命令走 rpc.exports（Frida 17 的 recv(type) 回调只触发一次）。
//  - 大词表通过二进制文件 WVS1/WVS2 传入（RPC 只传路径），由 hook 用 Win32 API 读取。
//    WVS2 每词多 1 字节标点等级（0=无/1=分句/2=句末），供自然断句使用；WVS1 兼容读。
//  - flag=1（时间线副本）写入记录事件/来源映射，并在写后回读目标链表。
var base = null;
var modSize = 0;
var healedStub = null;   // 上次会话遗留在 0x4d9c960 入口的代码桩地址（自愈时记下，供复用不重复分配）
var mods = Process.enumerateModules();
for (var i = 0; i < mods.length; i++) { if (mods[i].name.toLowerCase() === 'resolve.exe') { base = mods[i].base; modSize = mods[i].size || 0; break; } }
if (!base) {
  send({t:'err', m:'resolve.exe module not found'});
} else {
  // ── 2026-12-30 17:16：快速内存范围校验 fastRange()，替代 Frida 的 Process.findRangeByAddress ──
  //   实测（本机 Resolve 进程，5495 个 rw 内存区域）：Process.findRangeByAddress 对高地址堆指针
  //   每次 20–43 ms（线性枚举全部内存区域），而 kernel32!VirtualQueryEx 单次 0–2 µs。
  //   去标点/认回扫描等热路径校验收益约 1 万倍；返回与 findRangeByAddress 兼容的
  //   {base, size, protection}（可读时 protection 含 'r'），未提交/不可读/查询失败返回 null。
  //   仅在取不到 VirtualQueryEx 时退回 Process.findRangeByAddress。
  var fastRange = (function () {
    var st = null;
    try {
      var k32 = Process.getModuleByName('kernel32.dll');
      var fnGCP = new NativeFunction(k32.getExportByName('GetCurrentProcess'), 'pointer', []);
      var fnVQE = new NativeFunction(k32.getExportByName('VirtualQueryEx'), 'int',
                                     ['pointer', 'pointer', 'pointer', 'size_t']);
      var hp = fnGCP();
      var buf = Memory.alloc(64);
      st = {vqe: fnVQE, hp: hp, buf: buf};
    } catch (e) { st = null; }
    return function (addr) {
      try {
        if (!addr || addr.isNull()) return null;
        if (!st) return Process.findRangeByAddress(addr);
        var r = st.vqe(st.hp, addr, st.buf, 48);
        if (r !== 48) return null;      // 返回 0：地址未映射/查询失败
        var state = st.buf.add(32).readU32();
        if (state !== 0x1000) return null;   // MEM_COMMIT
        var prot = st.buf.add(36).readU32();
        var low = prot & 0xff;
        if ((prot & 0x100) !== 0) return null;                          // PAGE_GUARD
        if (low === 0x00 || low === 0x01 || low === 0x10) return null;  // 无权限 / NOACCESS / 仅执行
        var protS = ((low === 0x02 || low === 0x04 || low === 0x08 || low === 0x20 || low === 0x40 || low === 0x80) ? 'r' : '-') +
                    ((low === 0x04 || low === 0x08 || low === 0x40 || low === 0x80) ? 'w' : '-') +
                    ((low === 0x10 || low === 0x20 || low === 0x40 || low === 0x80) ? 'x' : '-');
        return {base: st.buf.readPointer(), size: st.buf.add(24).readU64(), protection: protS};
      } catch (e) { return null; }
    };
  })();
  // ── 构建门禁：只允许 DaVinci Resolve Studio 21.2.2 ──────────────────────
  // 钩子依赖的 RVA 是 21.2.2 专用；版本不符时绝不能挂钩，否则会写坏内存。
  function __hexAt(rva, n) {
    var ab = base.add(rva).readByteArray(n);
    if (!ab) return '';
    var u8 = new Uint8Array(ab);
    var s = '';
    for (var i = 0; i < u8.length; i++) {
      var h = u8[i].toString(16);
      s += (h.length < 2 ? '0' : '') + h;
    }
    return s;
  }
  // 自愈：若上次 agent 异常退出留下了 0x4d9c960 入口 E9 跳转补丁（指向我们的 99 字节桩），
  // 先还原入口 5 字节再校验指纹并重新安装，避免新 agent 被自己的补丁挡住。
  try {
    var ptEntry = base.add(0x4d9c960);
    if (ptEntry.readU8() === 0xe9) {
      var relJ = ptEntry.add(1).readS32();
      var tgtJ = ptEntry.add(5).add(relJ);
      var sigOk = (tgtJ.readU8() === 0x53 && tgtJ.add(1).readU8() === 0x51 && tgtJ.add(2).readU8() === 0x52 &&
                   tgtJ.add(3).readU8() === 0x41 && tgtJ.add(4).readU8() === 0x50 && tgtJ.add(5).readU8() === 0x41 &&
                   tgtJ.add(6).readU8() === 0x51 && tgtJ.add(7).readU8() === 0x48 && tgtJ.add(8).readU8() === 0x83 &&
                   tgtJ.add(9).readU8() === 0xec && tgtJ.add(10).readU8() === 0x20 && tgtJ.add(11).readU8() === 0x48);
      if (sigOk) {
        Memory.patchCode(ptEntry, 5, function (code) { code.writeByteArray([0x48, 0x89, 0x5c, 0x24, 0x18]); });
        healedStub = tgtJ;
        send({t: 'qhold_heal', stub: tgtJ.toString()});
      }
    }
  } catch (eHeal) {}
  var BUILD_FP = [
    [0x5d10dc0, '48895c24084889742410574883ec30410fb6f8488bf2488bd9e8b2b4bcff48c1'],
    [0x5d13bd0, '48895c24084889742410574883ec20410fb6d8488bf2488bf9e8a286bcff488d'],
    [0x2802350, '48895c24105556574154415541564157488dac2410ffffff4881ecf00100000f'],
    [0x1f72cf0, '488954241048894c2408555356574154415541564157488d6c24e14881eca800'],
    [0x1f73500, '48895c241055565741564157488bec4883ec504c8bfa488bf1488b8190000000'],
    [0x1f736ed, 'a8000000488b014533c0ff9080020000807b2000498bce7503488b0b488d96b8'],
    [0x1f73316, '8b01440fb607488d55a7ff9080020000418b0683f801740583f8027521807e20'],
    // 官方转录进度条接管：Run(0x4d9cfc0) 与进度条设置辅助（clamp+QProgressBar::setValue）
    [0x4d9cfc0, '48895c2420555657415641574883ec70488b0529662f16'],
    [0xff8b30, '48895c24084889742410574883ec208bfa488bf1ff152e29'],
    // 官方转录 worker core（0x4d9c960）：点击「转录」时挂起官方推理，改由 Qwen 接管
    [0x4d9c960, '48895c24185556574154415541564157488dac24d0feffff'],
    // 官方转录进度对话框状态标签设置（0x4d9d350）：Qwen 接管时改上方文案
    [0x4d9d350, '48895c24084889742410574883ec60'],
    // 「从音频创建字幕」设置对话框 UI 构建（UiTiSpeechAnalyzerSettingsDialog::setupUi）
    [0x22adbc0, '48895c24105556574154415541564157488bec4883ec50488bf2488bf9']
  ];
  var buildMismatch = '';
  for (var bi = 0; bi < BUILD_FP.length; bi++) {
    var brva = BUILD_FP[bi][0], bexp = BUILD_FP[bi][1];
    try {
      var bgot = __hexAt(brva, bexp.length / 2);
      if (bgot.toLowerCase() !== bexp.toLowerCase()) {
        buildMismatch = '0x' + brva.toString(16) + ' got=' + bgot.slice(0, 16) + ' want=' + bexp.slice(0, 16);
        break;
      }
    } catch (be) {
      buildMismatch = '0x' + brva.toString(16) + ' read error ' + be;
      break;
    }
  }
  // VT_RVA 指向的是数据表，文件里是第一项代码指针（带重定位），
  // 运行时地址会随 ASLR 变化，不能拿文件字节直接比；只校验它落在模块范围内。
  if (!buildMismatch) {
    try {
      var vtEntry = base.add(0x7d22848).readPointer();
      if (vtEntry.isNull() || vtEntry.compare(base) < 0 ||
          (modSize > 0 && vtEntry.compare(base.add(modSize)) >= 0)) {
        buildMismatch = '0x7d22848 vtable pointer out of module range ' + vtEntry;
      }
    } catch (ve) {
      buildMismatch = '0x7d22848 vtable read error ' + ve;
    }
  }
  if (buildMismatch) {
    send({t:'err', m:'unsupported Resolve build (need 21.2.2): ' + buildMismatch});
  } else {
  var VirtualAlloc = new NativeFunction(Module.findGlobalExportByName('VirtualAlloc'), 'pointer', ['pointer', 'ulong', 'ulong', 'ulong']);
  var VirtualFree = new NativeFunction(Module.findGlobalExportByName('VirtualFree'), 'int', ['pointer', 'ulong', 'ulong']);
  var CreateFileW = new NativeFunction(Module.findGlobalExportByName('CreateFileW'), 'pointer', ['pointer', 'ulong', 'ulong', 'pointer', 'ulong', 'ulong', 'pointer']);
  var GetFileSize = new NativeFunction(Module.findGlobalExportByName('GetFileSize'), 'ulong', ['pointer', 'pointer']);
  var ReadFile = new NativeFunction(Module.findGlobalExportByName('ReadFile'), 'int', ['pointer', 'pointer', 'ulong', 'pointer', 'pointer']);
  var CloseHandle = new NativeFunction(Module.findGlobalExportByName('CloseHandle'), 'int', ['pointer']);
  var SetSegmentsFn = new NativeFunction(base.add(0x5d13bd0), 'int', ['pointer', 'pointer', 'int']);
  var ProgressSetFn = new NativeFunction(base.add(0xff8b30), 'void', ['pointer', 'int']);
  var LabelSetFn = new NativeFunction(base.add(0x4d9d350), 'void', ['pointer', 'pointer']);
  var CancelTransFn = new NativeFunction(base.add(0x4d9af20), 'void', ['pointer']);
  var VT_RVA = 0x7d22848;

  var prepared = {};      // blobKey -> {words, id, applied, ts, path, fake, sig}
  var sticky = {};        // blobKey -> 与 prepared 共用的词表记录；clearprep 不清，供跨重载/清空间隙强识别与回填
  var stickySent = {};    // blobKey -> 已上报 agent sidecar 的签名，避免重复发大包
  var autoPending = {};   // blobKey -> {id}  (只需要在“立即注入”时消费一次)
  var installed = {};     // blobKey -> 当前安装在 blob 链表里的持久块
  var retired = [];       // 已从 blob 替换掉、等待所有引用释放的持久块
  var inInject = false;
  var injectTid = 0;
  var seq = 0;
  var lastGetByTid = {};  // tid -> {blob, flag, size, ts}
  var tlMap = {};         // timelineBlobKey -> {src: mediaBlobKey, ts, size}
  var tlLog = [];
  var bgStat = {counts: {}, last: null, log: []};
  // 官方转录进度条接管：daemon Qwen 进度 → 官方转录对话框里的 QProgressBar
  var qwenPct = -1;            // 0..100；-1 = 不接管
  var qwenPctTs = 0;
  var qwenLabel = '';
  var transDlg = null;         // 官方转录进度对话框（0x4d9cfc0 的 this）
  var transBar = null;         // transDlg+0x98 → +0x88 = QProgressBar*
  var transTid = 0;            // Run 所在线程（GUI 线程）
  var qbarApplied = -1;
  var qbarKeys = '';
  var qbarStat = {calls: 0, over: 0, flush: 0, last: null, log: [], term: 0, lastRun: null, lastChk: 0};
  var qtFlushInstalled = false;
  // 「从音频创建字幕」设置对话框上的「保留标点符号」复选框：true=保留标点（config strip_punct=false）
  // 2026-12-30 16:40：默认改为「去标点」（strip_punct=true → qcheckKeep=false）。
  var qcheckKeep = false;       // 期望状态（由 agent 的 punctsync 同步配置；默认去标点）
  var qset = null;
  var qsetDlg = null;
  var qsetLast = false;
  var qsetClickPending = false;
  var qsetTid = 0;
  var guiTid = 0;               // Resolve GUI/主线程 id（候选复选框轮询只在该线程做）
  var qcheckFns = null;
  var qcheckHookInstalled = false;
  var qsetSeenVisible = false;
  var qsetCandidate = null;     // 上次进程记录、agent 重启后交回的复选框指针；只在点击命中时采用
  var qsetCandidateDlg = null;  // 对应的设置对话框指针（仅用于事件记录）
  var qsizeScratch = null;      // QSize 临时缓冲（建复选框时传 setMinimumSize，复用不重复分配）
  var qsetStat = {created: 0, adopted: 0, polls: 0, user: 0, sync: 0, len: null, last: null, lastUser: null, log: [], err: '', lastPoll: 0, lastCandPoll: 0};
  // 「从音频创建字幕」每行字符最大值滑块（BmdDavUI::UiInvisibleLabelSlider）：打开时设为 9
  // 注意：helper+0xd8 是 UiInvisibleLabelSlider 本体；GetValue/SetValue 定义在次基类
  // UiAbstractInvisibleSlider 上，该子对象位于本体 +0x30（对象 +0x58 才是 value 字段）。
  // 以前直接把本体当 this 传，[this+0x28] 读到的是指针位模式，SetValue 还会钳制坏字段。
  var QSLIDER_BASE_OFF = 0x30;
  var qsliderFns = null;
  var qslider = null;
  var qsliderDone = false;
  var qsliderTs = 0;
  // 「每行字符最大值」：默认 9（竖屏上限）；用户在设置框里手动改过就记住，下次打开写回该值
  var qSliderTarget = 9;
  var qSliderWritten = null;
  var qSliderLastPoll = 0;
  // 官方转录接管：首次点击「转录」→ 挂起官方模型 → Qwen 识别 → 写回 Qwen 词表
  var qHoldMem = null;          // dword0=mode(0 官方/1 接管) dword4=runOrig dword8=released
  var qHoldCode = null;
  var qwenTake = {active: false, released: false, runOrig: false, holdStart: 0, ts: 0, reason: ''};
  var qCancelReq = false;       // Qwen 已完成：请 GUI 线程取消官方对话框并放行 worker
  var qAbortReq = '';           // 非空：GUI 线程取消官方对话框并以该原因中止接管（不交回官方）
  var Q_HOLD_STALE_MS = 30000;  // 接管期间超过这么久没收到进度/保活 → 判定服务失联，自动中止
  var qApplyReq = null;         // 空转录首次接管：{blob, id} 由 GUI 线程直接对 blob 执行注入
  var qHoldStat = {intercepts: 0, releases: 0, last: null, log: []};
  // 已有 Qwen 转录时再次点「转录」：拦下清空旧转录，跳过官方推理并立即取消进度窗
  var qwenKeepBlock = null;     // 刚被拦下的清空：{key, ts, count}
  var qwenBlock = {active: false, dlg: '', key: '', fired: false, ts: 0};
  var transcribeUiTs = 0;       // 最近一次「转录」UI 入口(transcribe_ui)进入时刻
  var qwenBlockStat = {blocks: 0, cancels: 0, log: []};
  var clearUiDepth = 0;         // 正在执行「清除转录」菜单处理器时 > 0（此时允许真正清空）
  var qwenText = '';
  var qLabelApplied = '';
  var qLabelInternal = false;
  var qLabelStat = {sets: 0, last: null, log: []};
  var mem = {allocBytes: 0, liveBytes: 0, peakBytes: 0, frees: 0, allocs: 0};
  var PAGE_RW = 0x04, MEM_COMMIT_RESERVE = 0x3000, MEM_RELEASE = 0x8000;

  function vAlloc(size) {
    var p = VirtualAlloc(ptr(0), size, MEM_COMMIT_RESERVE, PAGE_RW);
    if (p.isNull()) throw new Error('VirtualAlloc failed ' + size);
    mem.allocs++; mem.allocBytes += size; mem.liveBytes += size;
    if (mem.liveBytes > mem.peakBytes) mem.peakBytes = mem.liveBytes;
    return p;
  }
  function vFree(p, size) {
    if (!p || p.isNull()) return;
    try {
      if (VirtualFree(p, 0, MEM_RELEASE)) { mem.frees++; mem.liveBytes -= (size || 0); }
    } catch (e) {}
  }
  function memSnap() {
    return {allocs: mem.allocs, frees: mem.frees, allocBytes: mem.allocBytes, liveBytes: mem.liveBytes,
            peakBytes: mem.peakBytes, installed: Object.keys(installed).length, retired: retired.length,
            prepared: Object.keys(prepared).length};
  }
  function sendMem(why) {
    try { var s = memSnap(); s.why = why; send({t: 'mem', m: s}); } catch (e) {}
  }

  function align8(x){ return (x + 7) & ~7; }
  function utf8Len(s){
    var n = 0;
    for (var i = 0; i < s.length; i++) {
      var c = s.charCodeAt(i);
      if (c < 0x80) n += 1;
      else if (c < 0x800) n += 2;
      else if (c >= 0xD800 && c <= 0xDBFF) { n += 4; i++; }
      else n += 3;
    }
    return n;
  }
  function wordsSig(words) {
    var h = 2166136261;
    for (var i = 0; i < words.length; i++) {
      var w = words[i], t = w.t || '';
      h = Math.imul(h ^ (t.length & 0xffff), 16777619);
      for (var j = 0; j < t.length; j++) h = Math.imul(h ^ t.charCodeAt(j), 16777619);
      h = Math.imul(h ^ Math.floor((w.s || 0) * 1000), 16777619);
      h = Math.imul(h ^ Math.floor((w.e || 0) * 1000), 16777619);
      h = Math.imul(h ^ i, 16777619);
    }
    return (h >>> 0).toString(16) + '-' + words.length;
  }
  // 读词表用的固定缓冲（原先每次调用都新建 UTF-16 路径串与 4 字节读计数且不回收，
  // 每次转录都会累积）。改为按需增长、重复使用：路径缓冲与 4 字节读计数各一份。
  var wfScratch = {path: null, cap: 0, read: null};
  function readWordsFile(path){
    var pstr = String(path);
    if (!wfScratch.read) wfScratch.read = Memory.alloc(4);
    if (!wfScratch.path || pstr.length + 1 > wfScratch.cap) {
      var nc = Math.max(260, pstr.length + 16);
      wfScratch.path = Memory.alloc(nc * 2 + 2);
      wfScratch.cap = nc;
    }
    wfScratch.path.writeUtf16String(pstr);
    var h = CreateFileW(wfScratch.path, 0x80000000, 1, ptr(0), 3, 0x80, ptr(0));
    if (h.equals(ptr(-1))) throw new Error('CreateFileW failed for ' + path);
    var buf = null, bufSize = 0;
    try {
      var size = GetFileSize(h, ptr(0));
      if (size && size.toNumber) size = size.toNumber();
      if (size < 8 || size > 32 * 1024 * 1024) throw new Error('bad file size ' + size);
      bufSize = size + 16;
      buf = vAlloc(bufSize);
      var read = wfScratch.read;
      read.writeU32(0);
      var ok = ReadFile(h, buf, size, read, ptr(0));
      if (!ok) throw new Error('ReadFile failed');
      var got = read.readU32();
      if (got !== size) throw new Error('short read ' + got + '/' + size);
      var ab = buf.readByteArray(size);
      var dv = new DataView(ab);
      var magic = String.fromCharCode(dv.getUint8(0), dv.getUint8(1), dv.getUint8(2), dv.getUint8(3));
      var isV2 = (magic === 'WVS2');
      if (magic !== 'WVS1' && magic !== 'WVS2') throw new Error('bad magic ' + magic);
      var count = dv.getUint32(4, true);
      var off = 8;
      var hdr = isV2 ? 21 : 20;
      var words = [];
      for (var i = 0; i < count; i++) {
        if (off + hdr > size) throw new Error('truncated header at word ' + i);
        var s = dv.getFloat64(off, true);
        var e = dv.getFloat64(off + 8, true);
        var n = dv.getUint32(off + 16, true);
        // WVS2 每词多 1 字节标点等级（0/1/2，自然断句用）；WVS1 旧格式视为 0
        var p = isV2 ? dv.getUint8(off + 20) : 0;
        off += hdr;
        if (off + n * 2 > size) throw new Error('truncated text at word ' + i);
        var parts = [];
        for (var j = 0; j < n; j++) parts.push(String.fromCharCode(dv.getUint16(off + j * 2, true)));
        off += n * 2;
        words.push({t: parts.join(''), s: s, e: e, p: p});
      }
      return words;
    } finally {
      if (buf) vFree(buf, bufSize);
      CloseHandle(h);
    }
  }
  function readText(wp){
    try {
      var tb = ptr(wp.add(0x10).readU64());
      if (tb.isNull()) return '';
      var len = tb.add(4).readU32();
      if (!len || len > 200) return '';
      return tb.add(0x18).readUtf16String(len);
    } catch(e) { return ''; }
  }
  function listInfo(blob, flag){
    try {
      var off = flag ? 0x298 : 0x278;
      var contHead = ptr(blob.add(off).readU64());
      var count = blob.add(off).add(8).readU32();
      var first = [];
      var real = [];
      if (!contHead.isNull()) {
        var node = ptr(contHead.readU64());
        var g = 0;
        while (node && !node.equals(contHead) && g < 24 && (first.length < 3 || real.length < 3)) {
          try {
            var nodeNext = ptr(node.readU64());
            if (!nodeNext || nodeNext.isNull()) break;
            var wp = ptr(node.add(16).readU64());
            if (!wp.isNull()) {
              var tx = readText(wp);
              if (tx) {
                if (first.length < 3) first.push(tx);
                if (real.length < 3 && tx !== '(...)' && tx !== '\n' && tx !== '\r') real.push(tx);
              }
            }
            node = nodeNext; g++;
          } catch(e) { break; }
        }
      }
      return {count: count, first: first, real: real};
    } catch(e) { return {count: -1, err: String(e)}; }
  }
  // 持久块：文本块 + 词对象 + 控制块（Resolve 的 blob 链表通过 shared_ptr 引用它们）
  function buildPersistent(words, vt, id, sig){
    var n = words.length;
    if (!n) throw new Error('empty words');
    var tbTotal = 0;
    for (var i = 0; i < n; i++) tbTotal += align8(0x18 + words[i].t.length * 2 + 2);
    var tbSize = tbTotal + 0x40;
    var size = tbSize + n * 0x20 + n * 0x20;
    var baseMem = vAlloc(size);
    var tbBase = baseMem;
    var wordBase = baseMem.add(tbSize);
    var cbBase = baseMem.add(tbSize + n * 0x20);
    var off = 0;
    for (var i = 0; i < n; i++) {
      var w = words[i];
      var tb = tbBase.add(off);
      tb.writeU32(1);
      tb.add(4).writeU32(w.t.length);
      tb.add(8).writeU32(utf8Len(w.t) + 1);
      tb.add(12).writeU32(0);
      tb.add(16).writeU64(0x18);
      for (var j = 0; j < w.t.length; j++) tb.add(0x18 + j * 2).writeU16(w.t.charCodeAt(j));
      tb.add(0x18 + w.t.length * 2).writeU16(0);
      off += align8(0x18 + w.t.length * 2 + 2);
      var wp = wordBase.add(i * 0x20);
      wp.writeDouble(w.s); wp.add(8).writeDouble(w.e); wp.add(16).writePointer(tb);
      var cb = cbBase.add(i * 0x20);
      // use_count 基线 1 = 我方持有；外部全部释放后回到 1，此时可安全 VirtualFree。
      cb.writePointer(vt); cb.add(8).writeU32(1); cb.add(12).writeU32(1); cb.add(16).writePointer(wp);
    }
    return {id: String(id || ''), n: n, base: baseMem, size: size, tbBase: tbBase, wordBase: wordBase,
            cbBase: cbBase, cbStride: 0x20, sig: String(sig || ''), freed: false, retired: false, ts: Date.now()};
  }
  // 临时块：std::list 源节点 + 容器头（仅在 SetSegments 调用期间有效）
  function buildTransient(fake){
    var n = fake.n;
    var transSize = (n + 1) * 0x20 + 16;
    var nodeBase = vAlloc(transSize);
    var head = nodeBase, first = nodeBase.add(0x20), last = nodeBase.add(0x20 * n);
    head.writePointer(first); head.add(8).writePointer(last);
    for (var i = 0; i < n; i++) {
      var node = nodeBase.add(0x20 * (i + 1));
      node.writePointer(i === n - 1 ? head : nodeBase.add(0x20 * (i + 2)));
      node.add(8).writePointer(i === 0 ? head : nodeBase.add(0x20 * i));
      node.add(16).writePointer(fake.wordBase.add(i * 0x20));
      node.add(24).writePointer(fake.cbBase.add(i * 0x20));
    }
    var cont = nodeBase.add((n + 1) * 0x20);
    cont.writePointer(head); cont.add(8).writeU64(n);
    return {transBase: nodeBase, transSize: transSize, cont: cont};
  }
  function fakeRefs(f) {
    try {
      var bad = 0;
      for (var i = 0; i < f.n; i++) {
        if (f.cbBase.add(i * f.cbStride).add(8).readU32() !== 1) bad++;
      }
      return bad;
    } catch (e) { return -1; }
  }
  function retireFake(f) {
    if (!f || f.freed || f.retired) return;
    f.retired = true;
    retired.push(f);
  }
  function sweepRetired(all) {
    // 2026-12-30：会话内不再自动释放 retire 的旧 fake 块。
    // 实测 Resolve 21.2.2 在原生转录提交替换后，Qt/UI 仍可能通过残留指针访问旧块
    // （Qt5Core.dll+0x208b0d 读旧块 → 0xc0000005 崩溃）。这些块很小，留到进程退出；
    // 只有显式 gcmem() 才回收。
    if (!all) return;
    for (var i = retired.length - 1; i >= 0; i--) {
      var f = retired[i];
      if (!f || f.freed) { retired.splice(i, 1); continue; }
      try {
        vFree(f.base, f.size);
        f.freed = true;
        retired.splice(i, 1);
      } catch (e) {}
    }
  }
  function retireInstalled(key, exceptFake) {
    var prev = installed[key];
    if (prev && prev !== exceptFake) {
      retireFake(prev);
      delete installed[key];
    }
  }
  function installDone(key, fake) {
    var prev = installed[key];
    if (prev && prev !== fake) retireFake(prev);
    installed[key] = fake;
    sweepRetired(false);
    sendMem('install');
  }
  function dropPrepared(key) {
    var rec = prepared[key];
    if (!rec) return;
    if (rec.fake) {
      var used = false;
      var ks = Object.keys(installed);
      for (var i = 0; i < ks.length; i++) { if (installed[ks[i]] === rec.fake) { used = true; break; } }
      if (!used) retireFake(rec.fake);
    }
    delete prepared[key];
    delete autoPending[key];
  }
  // ── 持久词表标记（2026-12-31，再次点击转录 A 方案）────────────────────────
  // prepared 会被 daemon 的 clearprep（官方提交前清空再登记）或 agent 重载清掉；
  // 中间间隙内点击「转录」会因命中不了目标而落入接管重跑，文本对话框刷新时也会因
  // 词表缺失而放行清空，表现为「再次转录跑官方/进编辑区空白」。sticky 保留同一份
  // 词表记录（对象复用，fake/sig 不丢），并同步给 agent 写 sidecar，重载后立刻恢复。
  function stickyPut(key, rec) {
    if (!rec || !rec.words || !rec.words.length) return;
    var k = String(key).toLowerCase();
    sticky[k] = rec;
    var ks = Object.keys(sticky);
    if (ks.length > 12) {
      ks.sort(function(a, b) { return (sticky[a].ts || 0) - (sticky[b].ts || 0); });
      while (ks.length > 12) { var k0 = ks.shift(); if (k0 !== k) { delete sticky[k0]; delete stickySent[k0]; } }
    }
    var sig = String(rec.id || '') + '|' + String(rec.sig || rec.words.length);
    if (stickySent[k] === sig) return;
    stickySent[k] = sig;
    try { send({t: 'sticky_set', blob: k, id: rec.id || '', n: rec.words.length, sig: rec.sig || '',
                words: rec.words, ts: Date.now()}); } catch (eSp) {}
  }
  function stickyDel(key) {
    var k = String(key).toLowerCase();
    if (!sticky[k] && !stickySent[k]) return;
    delete sticky[k];
    delete stickySent[k];
    try { send({t: 'sticky_del', blob: k}); } catch (eSd) {}
  }
  function lookupRec(key) {
    var k = String(key).toLowerCase();
    return prepared[k] || sticky[k] || null;
  }
  function allRecKeys() {
    var out = [], seen = {};
    var i, ks = Object.keys(sticky);
    for (i = 0; i < ks.length; i++) { if (!seen[ks[i]]) { seen[ks[i]] = 1; out.push(ks[i]); } }
    ks = Object.keys(prepared);
    for (i = 0; i < ks.length; i++) { if (!seen[ks[i]]) { seen[ks[i]] = 1; out.push(ks[i]); } }
    return out;
  }
  function getFakeFor(rec, vt, key) {
    // 同一 blob 内容完全相同时直接复用已安装块（不新分配、不释放旧块）
    var inst = key ? installed[key] : null;
    if (inst && !inst.freed && !inst.retired && inst.sig && inst.sig === rec.sig && inst.n === rec.words.length) {
      if (rec.fake && rec.fake !== inst && !rec.fake.freed) retireFake(rec.fake);
      rec.fake = inst;
      return inst;
    }
    if (rec.fake && !rec.fake.freed && !rec.fake.retired && rec.fake.sig === rec.sig && rec.fake.n === rec.words.length) return rec.fake;
    if (rec.fake && !rec.fake.freed) retireFake(rec.fake);
    rec.fake = buildPersistent(rec.words, vt, rec.id, rec.sig);
    rec.sig = rec.fake.sig;
    return rec.fake;
  }
  function contSize(p){
    try { return p.add(8).readU32(); } catch(e) { return -1; }
  }
  function pruneTlMap() {
    var ks = Object.keys(tlMap);
    if (ks.length <= 32) return;
    ks.sort(function(a, b) { return (tlMap[a].ts || 0) - (tlMap[b].ts || 0); });
    while (ks.length > 32) { var k0 = ks.shift(); delete tlMap[k0]; }
  }
  function tlHeadInfo(af) {
    return (af && af.real && af.real[0]) || (af && af.first && af.first[0]) || '';
  }
  // 把已存在的时间线副本（flag=1）同步替换为同一份 Qwen 词表，
  // 这样注入后界面无需重启/重开工程即可显示 Qwen 字幕。
  function syncTimelines(srcKey, fake, tr) {
    var out = [];
    var ks = Object.keys(tlMap);
    for (var i = 0; i < ks.length; i++) {
      var tk = ks[i];
      var e = tlMap[tk];
      if (!e || !e.src) continue;
      if (String(e.src).toLowerCase() !== srcKey) continue;
      if (tk === srcKey) continue;
      var item = {blob: tk, rv: 0};
      try {
        var tb = ptr(tk);
        var ti = listInfo(tb, 1);
        item.beforeSize = ti ? ti.count : -1;
        var okTarget = (ti && ti.count === e.size);
        if (okTarget && e.head) okTarget = (tlHeadInfo(ti) === e.head);
        if (!okTarget) { item.rv = -1; item.skip = 'target-changed'; out.push(item); continue; }
        var rv2 = SetSegmentsFn(tb, tr.cont, 1);
        item.rv = rv2 ? 1 : 0;
        if (rv2) {
          var af = listInfo(tb, 1);
          item.afterSize = af.count;
          item.afterFirst = af.first;
          e.ts = Date.now();
          e.size = af.count;
          e.head = tlHeadInfo(af);
        }
      } catch (te) { item.rv = -1; item.err = String(te); }
      out.push(item);
    }
    return out;
  }
  function doInject(blob, key, rec, id) {
    var fake = getFakeFor(rec, base.add(VT_RVA), key);
    var tr = buildTransient(fake);
    inInject = true;
    injectTid = Process.getCurrentThreadId();
    var rv;
    var tlSync = [];
    try {
      rv = SetSegmentsFn(blob, tr.cont, 0);
      if (rv) {
        try { tlSync = syncTimelines(key, fake, tr); }
        catch (e2) { tlSync = [{rv: -1, err: String(e2)}]; }
      }
    }
    finally { inInject = false; injectTid = 0; vFree(tr.transBase, tr.transSize); }
    if (rv) { rec.applied = true; installDone(key, fake); }
    return {rv: rv, fake: fake, tlSync: tlSync};
  }

  // 后台转录（BgTranscribeManager / Worker）被动探针：只计数，不改行为
  function bgProbe(rva, name) {
    try {
      Interceptor.attach(base.add(rva), {
        onEnter: function(args) {
          try {
            bgStat.counts[name] = (bgStat.counts[name] || 0) + 1;
            var ev = {name: name, ts: Date.now(), tid: Process.getCurrentThreadId()};
            bgStat.last = ev;
            if (bgStat.log.length < 60) bgStat.log.push(ev);
            if (bgStat.counts[name] <= 3) send({t: 'bg', name: name, n: bgStat.counts[name]});
          } catch (e) {}
        }
      });
    } catch (e) { send({t: 'err', m: 'bgProbe ' + name + ': ' + e}); }
  }
  bgProbe(0x4383850, 'mgr_process');
  bgProbe(0x43853c0, 'sig_transdata');
  bgProbe(0x4385330, 'sig_classdata');
  bgProbe(0x43851b0, 'sig_worker');
  bgProbe(0x4385d40, 'worker_main');
  bgProbe(0x4385740, 'worker_dispatch');

  rpc.exports = {
    ping: function(){
      return {ok: true, base: base.toString(), prepared: Object.keys(prepared).length,
              auto: Object.keys(autoPending).length, mem: memSnap()};
    },
    injectfile: function(blob, path, id){
      var words = readWordsFile(String(path));
      var key = String(blob).toLowerCase();
      dropPrepared(key);
      var rec = {words: words, id: String(id), applied: false, ts: Date.now(), path: String(path), fake: null, sig: wordsSig(words)};
      prepared[key] = rec;
      stickyPut(key, rec);
      autoPending[key] = {id: String(id)};
      send({t:'pending_set', blob: key, n: words.length, id: String(id), mode: 'inject'});
      sendMem('injectfile');
      return {ok: true, n: words.length};
    },
    applyblob: function(blob){
      // 空转录首次接管：GetTranscription 不会调用 GetTranscriptionSegments，
      // 由 Resolve GUI 线程在 processEvents 钩子里直接对 blob 执行注入。
      var key = String(blob).toLowerCase();
      var rec = prepared[key];
      var ap = autoPending[key];
      if (!rec || !rec.words || !rec.words.length) return {ok: false, err: 'no prepared'};
      if (!ap) return {ok: !!rec.applied, already: true, id: rec.id || ''};
      qApplyReq = {blob: key, id: ap.id || rec.id || ''};
      return {ok: true, queued: true, id: qApplyReq.id};
    },
    register: function(blob, path, id){
      var key = String(blob).toLowerCase();
      var idv = String(id);
      var p = String(path);
      var rec = prepared[key];
      if (rec && rec.id === idv && rec.path === p && rec.words) {
        send({t:'pending_set', blob: key, n: rec.words.length, id: idv, mode: 'register', cached: true});
        return {ok: true, n: rec.words.length, cached: true};
      }
      var words = readWordsFile(p);
      dropPrepared(key);
      var rec2 = {words: words, id: idv, applied: true, ts: Date.now(), path: p, fake: null, sig: wordsSig(words)};
      prepared[key] = rec2;
      stickyPut(key, rec2);
      send({t:'pending_set', blob: key, n: words.length, id: idv, mode: 'register'});
      sendMem('register');
      return {ok: true, n: words.length};
    },
    cancelauto: function(blob){
      var key = String(blob).toLowerCase();
      var had = !!autoPending[key];
      delete autoPending[key];
      return {ok: true, cleared: had};
    },
    clearprep: function(blob){
      if (!blob || blob === '*') {
        var n = Object.keys(prepared).length;
        var ks = Object.keys(prepared);
        for (var i = 0; i < ks.length; i++) dropPrepared(ks[i]);
        autoPending = {};
        sendMem('clearprep');
        return {ok: true, cleared: n, all: true};
      }
      var key = String(blob).toLowerCase();
      var had = !!prepared[key];
      dropPrepared(key);
      sendMem('clearprep');
      return {ok: true, cleared: had ? 1 : 0};
    },
    getprep: function(){
      var out = [];
      var ks = Object.keys(prepared);
      for (var i = 0; i < ks.length; i++) {
        var r = prepared[ks[i]];
        out.push({blob: ks[i], id: r.id, n: r.words ? r.words.length : 0, applied: !!r.applied, sig: r.sig || ''});
      }
      return {base: base.toString(), prepared: out, auto: Object.keys(autoPending).length};
    },
    // agent 重载后立即恢复上次会话的 Qwen 词表（sidecar 传入，含词表本体）。
    restoresticky: function(entries){
      var n = 0, skipped = 0, bad = 0;
      try {
        if (!entries || typeof entries !== 'object') return {ok: true, n: 0, bad: 0};
        var ks = Object.keys(entries);
        for (var i = 0; i < ks.length; i++) {
          try {
            var k = String(ks[i]).toLowerCase();
            var e = entries[ks[i]] || {};
            if (prepared[k] && prepared[k].words && prepared[k].words.length) { skipped++; continue; }
            var ws = e.words;
            if (!ws || !ws.length || ws.length > 200000) { bad++; continue; }
            var words = [];
            for (var j = 0; j < ws.length; j++) {
              var w = ws[j];
              if (!w || typeof w.t !== 'string') { words = null; break; }
              words.push({t: w.t, s: Number(w.s) || 0, e: Number(w.e) || 0, p: Number(w.p) || 0});
            }
            if (!words || !words.length) { bad++; continue; }
            var rec = {words: words, id: String(e.id || 'sticky'), applied: true, ts: Date.now(),
                       path: '', fake: null, sig: wordsSig(words)};
            sticky[k] = rec;
            if (!prepared[k]) prepared[k] = rec;
            stickySent[k] = rec.id + '|' + rec.sig;
            n++;
          } catch (eRestore) { bad++; }
        }
      } catch (eAll) { bad++; }
      sendMem('stickyrestore');
      try { send({t: 'sticky_restored', n: n, skipped: skipped, bad: bad, keys: Object.keys(sticky).length}); } catch (eS) {}
      return {ok: true, n: n, skipped: skipped, bad: bad};
    },
    stickyinfo: function(){
      var out = [];
      var ks = Object.keys(sticky);
      for (var i = 0; i < ks.length; i++) {
        var r = sticky[ks[i]] || {};
        out.push({blob: ks[i], id: r.id || '', n: (r.words && r.words.length) || 0, sig: r.sig || '',
                  inPrep: !!prepared[ks[i]], applied: !!r.applied});
      }
      return {sticky: out, prepared: Object.keys(prepared).length};
    },
    memstat: function(){
      return {mem: memSnap(), tlMap: tlMap, tlLog: tlLog.slice(-20), wrap: {calls: wrapStat.calls, fixed: wrapStat.fixed, skip: wrapStat.skip, log: wrapStat.log},
              bg: {counts: bgStat.counts, last: bgStat.last, log: bgStat.log.slice(-20)}};
    },
    qwenprog: function(pct, label){
      var p = Number(pct);
      if (!isFinite(p)) return {ok: false, err: 'bad pct'};
      p = Math.round(p);
      if (p < 0) p = -1;
      if (p < 0 && qCancelReq) p = 100;   // 已请求取消收尾：忽略迟到的 -1，避免误回退官方
      if (p > 100) p = 100;
      // 非接管状态（普通后台识别）绝不能改写官方对话框文案/进度条
      if (!qwenTake.active) return {ok: false, ignored: true, qhold: false};
      qwenPct = p; qwenPctTs = Date.now();
      if (label) qwenLabel = String(label);   // 进度推送不带文案时保留当前阶段文案
      if (p < 0) { qbarApplied = -1; qbarKeys = ''; }
      var rel = false;
      if (qwenTake.active && !qwenTake.released) {
        if (p >= 100) {
          // 不能直接跳过 worker core 收尾（worker 循环会卡住）→ 由 GUI 线程调官方取消函数
          if (transDlg && !transDlg.isNull()) qCancelReq = true;
          else rel = releaseTakeover(false, 'qwen-done');
        } else if (p < 0) { qCancelReq = false; rel = releaseTakeover(true, 'qwen-fail'); }
      }
      return {ok: true, pct: p, active: !!(transDlg && !transDlg.isNull()),
              bar: (transBar && !transBar.isNull()) ? transBar.toString() : '',
              qhold: qwenTake.active, released: qwenTake.released, rel: rel, cancelReq: qCancelReq};
    },
    // 服务失联时由外部（代理收到守护的 aborttakeover 命令）调用：不立即跨线程动 Qt 对象，
    // 只置标记，由 GUI 线程的 processEvents 钩子下一拍取消对话框并 releaseTakeover(false)。
    aborttakeover: function(reason){
      var rs = String(reason || 'svc-down').slice(0, 32);
      if (!qwenTake.active || qwenTake.released) {
        return {ok: false, active: qwenTake.active, released: qwenTake.released, reason: qwenTake.reason};
      }
      qAbortReq = rs;
      send({t: 'qabort', reason: rs, ts: Date.now()});
      return {ok: true, pending: true, active: true};
    },
    settakeover: function(opts){
      try {
        if (opts && Number(opts.stale_ms) > 0) {
          var v = Number(opts.stale_ms);
          if (v >= 5000 && v <= 600000) Q_HOLD_STALE_MS = Math.round(v);
        }
      } catch (e) {}
      return {ok: true, stale_ms: Q_HOLD_STALE_MS};
    },
    qbarstat: function(){
      return {qwenPct: qwenPct, pctTs: qwenPctTs, label: qwenLabel,
              active: !!(transDlg && !transDlg.isNull()),
              dlg: transDlg ? transDlg.toString() : '',
              bar: transBar ? transBar.toString() : '',
              status: transStatus(), qtFlush: qtFlushInstalled,
              calls: qbarStat.calls, over: qbarStat.over, flush: qbarStat.flush,
              term: qbarStat.term, lastRun: qbarStat.lastRun,
              last: qbarStat.last, log: qbarStat.log.slice(-10),
              punctKeep: qcheckKeep,
              punctSet: {chk: (qset && !qset.isNull()) ? qset.toString() : '',
                         dlg: (qsetDlg && !qsetDlg.isNull()) ? qsetDlg.toString() : '',
                         created: qsetStat.created, adopted: qsetStat.adopted, polls: qsetStat.polls, user: qsetStat.user, sync: qsetStat.sync, len: qsetStat.len,
                         last: qsetStat.last, lastUser: qsetStat.lastUser, log: qsetStat.log.slice(-6), err: qsetStat.err},
              qhold: {active: qwenTake.active, released: qwenTake.released, runOrig: qwenTake.runOrig,
                      holdStart: qwenTake.holdStart, reason: qwenTake.reason,
                      progTs: qwenPctTs, abortReq: qAbortReq, staleMs: Q_HOLD_STALE_MS,
                      intercepts: qHoldStat.intercepts, releases: qHoldStat.releases,
                      last: qHoldStat.last, log: qHoldStat.log.slice(-8),
                      patched: !!qHoldCode, mem: qHoldMem ? qHoldMem.toString() : '',
                      code: qHoldCode ? qHoldCode.toString() : ''},
              qblock: {active: qwenBlock.active, dlg: qwenBlock.dlg, key: qwenBlock.key, fired: qwenBlock.fired,
                       blocks: qwenBlockStat.blocks, cancels: qwenBlockStat.cancels,
                       log: qwenBlockStat.log.slice(-6), keep: qwenKeepBlock, clearUiDepth: clearUiDepth},
              qtext: qwenText,
              qlabel: {sets: qLabelStat.sets, last: qLabelStat.last, log: qLabelStat.log.slice(-6)}};
    },
    restoreqset: function(chk, dlg){
      var c = String(chk || '');
      if (!/^0x[0-9a-fA-F]+$/.test(c)) return {ok: false, err: 'bad ptr'};
      if (qset && !qset.isNull()) return {ok: true, skipped: true};
      // 旧指针可能来自已重启的 Resolve：先验对象是否仍是可读的 Qt 控件（vtable 落在 Qt5Widgets/Resolve）
      if (!looksLikeQtWidget(ptr(c))) return {ok: false, err: 'stale ptr'};
      var ds = String(dlg || '');
      qsetCandidate = ptr(c);
      // 对话框指针同样要验活：失效的旧指针只用于事件记录，绝不能交给 isVisible / toString
      qsetCandidateDlg = (/^0x[0-9a-fA-F]+$/.test(ds) && looksLikeQtWidget(ptr(ds))) ? ptr(ds) : null;
      return {ok: true, chk: c, dlg: qsetCandidateDlg ? ds : '', dlgDropped: !!(ds && !qsetCandidateDlg)};
    },
    punctsync: function(keep){
      var k = !!keep;
      var changed = (k !== qcheckKeep);
      qcheckKeep = k;
      // 配置变化（含启动同步）时把当前已认回的复选框勾选态写回，保证界面与配置一致
      try {
        if (qset && !qset.isNull() && qcheckFns) {
          qcheckFns.setChecked(qset, k ? 1 : 0);
          qsetLast = k;
        }
      } catch (eSync) {}
      if (!changed) return {ok: true, keep: k, changed: false};
      send({t: 'punctsync', keep: k, dlg: (transDlg && !transDlg.isNull()) ? transDlg.toString() : ''});
      return {ok: true, keep: k, changed: true};
    },
    punctclick: function(target){
      var t = String(target || 'auto').toLowerCase();
      if (qset && !qset.isNull()) {
        qsetClickPending = true;
        return {ok: true, target: 'settings'};
      }
      return {ok: false, target: t};
    },
    gcmem: function(){
      sweepRetired(true);
      sendMem('gc');
      return {ok: true, mem: memSnap()};
    },
    restorecore: function(){
      // agent 正常/异常退出前还原 worker core 入口 5 字节；保留桩内存（极小），不 free 防并发执行
      if (!qHoldCode) return {ok: true, was: false};
      try {
        if (qHoldMem) {
          qHoldMem.add(0).writeS32(0); qHoldMem.add(4).writeS32(1); qHoldMem.add(8).writeS32(1);
        }
        Memory.patchCode(base.add(0x4d9c960), 5, function(code){
          code.writeByteArray([0x48, 0x89, 0x5c, 0x24, 0x18]);
        });
      } catch (e) {}
      qHoldCode = null;
      send({t: 'qhold_restore'});
      return {ok: true, was: true};
    },
    dump: function(blob, flag){
      var bp = ptr(blob);
      var fl = flag ? 1 : 0;
      var off0 = fl ? 0x298 : 0x278;
      var blobq = [];
      for (var k = 0; k < 12; k++) { try { blobq.push(bp.add(0x270 + k*8).readU64().toString()); } catch(e) { blobq.push('ERR'); } }
      var items = [];
      var contHead = ptr(bp.add(off0).readU64());
      var node = ptr(contHead.readU64());
      var i = 0;
      while (node && !node.equals(contHead) && i < 40) {
        var wp = ptr(node.add(16).readU64());
        var q = [];
        for (var k2 = 0; k2 < 8; k2++) { try { q.push(wp.add(k2*8).readU64().toString()); } catch(e) { q.push('ERR'); } }
        var tb = ptr(wp.add(0x10).readU64());
        var len = 0, raw = '';
        try { len = tb.add(4).readU32(); raw = tb.add(0x18).readUtf16String(Math.min(len, 20)); } catch(e) {}
        items.push({i:i, w:wp.toString(), q:q, tb:tb.toString(), len:len, text:raw});
        node = ptr(node.readU64()); i++;
      }
      return {blob: bp.toString(), flag: fl, size: bp.add(off0).add(8).readU32(), n:i, blobq:blobq, items:items};
    }
  };

  // ── 读取点：GetTranscriptionSegments(blob, flag, outSegments) ──────────────
  Interceptor.attach(base.add(0x5d10dc0), {
    onEnter: function(args){
      try {
        var blob = args[0];
        var flag = args[1].toInt32() & 1;
        var key = blob.toString().toLowerCase();
        var tid = Process.getCurrentThreadId();
        if (!guiTid) guiTid = tid;
        // 调用者返回地址 RVA：用于区分「面板/编辑器读取」与「API 轮询」，给刷新入口定位留证据
        var getRet = '?';
        try { getRet = ptr(this.context.rsp).readPointer().sub(base).toString(16); } catch (eGR) {}
        var info = listInfo(blob, flag);
        lastGetByTid[tid] = {blob: key, flag: flag, size: info.count, ts: Date.now()};
        var evSeq = ++seq;
        var evt = {t:'getseg', seq: evSeq, blob: key, flag: flag, size: info.count, first: info.first, real: info.real, tid: tid, ret: getRet};
        if (!flag) {
          var rec = prepared[key];
          var ap = autoPending[key];
          if (rec && rec.words && rec.words.length && ap) {
            delete autoPending[key];
            try {
              var out = doInject(blob, key, rec, ap.id || rec.id || '');
              var after = listInfo(blob, 0);
              evt = {t:'injected', seq: evSeq, id: ap.id || rec.id || '', blob: key, n: rec.words.length, rv: out.rv,
                     ret: getRet, afterSize: after.count, afterFirst: after.first, afterReal: after.real, cont: out.fake.base.toString(),
                     liveBytes: mem.liveBytes, tlSync: out.tlSync || []};
            } catch(e) {
              inInject = false; injectTid = 0;
              evt = {t:'err', m:'inject ' + (e && e.stack ? e.stack : e), id: ap.id || '', blob: key};
            }
          }
        }
        send(evt);
      } catch(e) { send({t:'err', m:'getseg ' + e}); }
    }
  });

  // ── 写入点：SetSegments(this=blob, std::list<shared_ptr<Word>>* src, flag) ──
  Interceptor.attach(base.add(0x5d13bd0), {
    onEnter: function(args){
      try {
        var tid = Process.getCurrentThreadId();
        this._asr = null;
        this._asr1 = null;
        if (inInject && tid === injectTid) return;
        var self = args[0], src = args[1];
        var flag = args[2].toInt32() & 0xff;
        var key = self.toString().toLowerCase();
        var ret = ptr(this.context.rsp).readPointer();
        var retOff = ret.sub(base).toString(16);
        var size = contSize(src);
        if (flag !== 0) {
          var srcInfo = lastGetByTid[tid];
          var info1 = listInfo(self, flag);
          var srcBlob = (srcInfo && Date.now() - srcInfo.ts < 5000 && srcInfo.blob !== key) ? srcInfo.blob : '';
          var tlRec = srcBlob ? lookupRec(srcBlob) : null;
          var ev1 = {t:'tlset', flag: flag, blob: key, size: size, retOff: retOff,
                     srcBlob: srcBlob, srcFlag: srcInfo ? srcInfo.flag : null,
                     curSize: info1.count, curFirst: info1.first, tid: tid};
          var tr1 = null, fake1 = null, replaced1 = false;
          if (tlRec && tlRec.words && tlRec.words.length) {
            try {
              fake1 = getFakeFor(tlRec, base.add(VT_RVA), srcBlob);
              tr1 = buildTransient(fake1);
              args[1] = tr1.cont;
              replaced1 = true;
              ev1.replaced = true;
              ev1.qwenSize = tlRec.words.length;
            } catch (e1) {
              if (tr1) { try { vFree(tr1.transBase, tr1.transSize); } catch (e2) {} tr1 = null; fake1 = null; }
              send({t:'err', m:'tlset replace ' + e1});
            }
          }
          var tlSize = replaced1 ? tlRec.words.length : size;
          if (srcBlob) { tlMap[key] = {src: srcBlob, ts: Date.now(), size: tlSize, head: ''}; pruneTlMap(); }
          if (tlLog.length < 60) tlLog.push(ev1);
          this._asr1 = {blob: self, key: key, flag: flag, size: tlSize, srcBlob: srcBlob,
                        trans: tr1, fake: fake1, replaced: replaced1};
          send(ev1);
          return;
        }
        var rec = lookupRec(key);
        // 结果应用点（Set Transcript and Speakers::Do）：即使官方结果为空（size=0，被接管跳过官方推理），
        // 只要 prepared[blob]（含 sticky 持久副本）里有 Qwen 词表也替换成 Qwen 词表。
        if (retOff === '1f736fd' && (size > 0 || (rec && rec.words && rec.words.length))) {
          if (rec && rec.words && rec.words.length) {
            try {
              if (!prepared[key]) prepared[key] = rec;
              stickyPut(key, rec);
              var fake = getFakeFor(rec, base.add(VT_RVA), key);
              var tr = buildTransient(fake);
              args[1] = tr.cont;
              rec.applied = true;
              this._asr = {key: key, rec: rec, fake: fake, trans: tr};
              send({t:'native_commit', blob: key, origSize: size, qwenSize: rec.words.length, id: rec.id || '', replaced: true, cont: fake.base.toString()});
            } catch(e) {
              send({t:'err', m:'native_commit ' + (e && e.stack ? e.stack : e)});
            }
          } else {
            send({t:'native_commit', blob: key, origSize: size, replaced: false});
          }
        } else if (retOff === '1f73326' || size === 0) {
          var curKeep = listInfo(self, 0);
          // 强回填：SetTranscription 内部先清旧（ret 1f73326）再写新。curKeep 为 0 时宁可先用
          // Qwen 词表顶上，也不让对话窗读到空表；非用户清空（clearUiDepth≤0）才生效。
          var keepQ = (size === 0 && retOff === '1f73326' && clearUiDepth <= 0 &&
                       rec && rec.words && rec.words.length &&
                       (curKeep.count === 0 || curKeep.count === rec.words.length));
          if (keepQ) {
            try {
              if (!prepared[key]) prepared[key] = rec;
              var kfake = getFakeFor(rec, base.add(VT_RVA), key);
              var ktr = buildTransient(kfake);
              args[1] = ktr.cont;
              this._asrKeep = ktr;
              qwenKeepBlock = {key: key, ts: Date.now(), count: rec.words.length};
              send({t:'qwen_keep', blob: key, size: curKeep.count, retOff: retOff, id: rec.id || ''});
              send({t:'native_clear', blob: key, size: 0, retOff: retOff, blocked: true});
            } catch (eKeep) {
              send({t:'err', m:'qwen_keep ' + eKeep});
              if (rec) rec.applied = false;
              retireInstalled(key, null);
              send({t:'native_clear', blob: key, size: size, retOff: retOff});
            }
          } else {
            if (rec) rec.applied = false;
            retireInstalled(key, null);
            // 用户在菜单里「清除转录」（clear_one/clear_many 深度>0）才是真清除，此时撤掉持久标记；
            // 其他路径的空写不清 sticky，避免一次内部清空就让后续再次转录丢失词表。
            if (clearUiDepth > 0) stickyDel(key);
            send({t:'native_clear', blob: key, size: size, retOff: retOff, clearUi: clearUiDepth});
          }
        }
      } catch(e) { send({t:'err', m:'seg ' + e}); }
    },
    onLeave: function(retval){
      var kp = this._asrKeep;
      if (kp) {
        this._asrKeep = null;
        try { vFree(kp.transBase, kp.transSize); } catch (e) {}
        return;
      }
      var a1 = this._asr1;
      if (a1) {
        this._asr1 = null;
        try {
          var af = listInfo(a1.blob, a1.flag);
          send({t:'tlset_after', blob: a1.key, flag: a1.flag, reqSize: a1.size, size: af.count, first: af.first});
          var ent = tlMap[a1.key];
          if (ent && (!ent.src || !a1.srcBlob || ent.src === a1.srcBlob)) {
            ent.size = af.count;
            ent.head = tlHeadInfo(af);
          }
        } catch(e) {}
        try { if (a1.trans) vFree(a1.trans.transBase, a1.trans.transSize); } catch(e) {}
        return;
      }
      var a = this._asr;
      if (!a) return;
      this._asr = null;
      try {
        var rv = retval.toInt32();
        if (rv) {
          installDone(a.key, a.fake);
          if (a.trans) {
            var tlS = [];
            try { tlS = syncTimelines(a.key, a.fake, a.trans); } catch (e3) { tlS = [{rv: -1, err: String(e3)}]; }
            if (tlS.length) send({t:'tlsync', blob: a.key, items: tlS});
          }
        }
      } catch(e) {}
      try { if (a.trans) vFree(a.trans.transBase, a.trans.transSize); } catch(e) {}
    }
  });

  // ── 官方转录进度条接管：把 daemon 的 Qwen 进度写入官方转录对话框的 QProgressBar ──
  // 点击原生「转录」时 0x1dd19a0 创建 0x4d99d80 对话框并挂到 UiMpAIController+0x30；
  // Run(0x4d9cfc0, this=对话框) 进入 QEventLoop；对话框 +0x98→+0x88 是 QProgressBar，
  // +0xc4=状态(1 初始化/2 分析中/4 完成/5 取消中/6 已取消/7 失败)。
  // 官方进度经 UpdateProgress(0x4d9b210) → 0xff8b30(bar, val) 写 QProgressBar；
  // GetTranscribeAudioStatus(0x5684d70→0x4d9add0) 的 CompletionPercentage 直接读该 QProgressBar::value()。
  function resolveTransBar() {
    transBar = null;
    try {
      if (!transDlg || transDlg.isNull()) return null;
      var ui = transDlg.add(0x98).readPointer();
      if (ui.isNull()) return null;
      var bp = ui.add(0x88).readPointer();
      if (bp.isNull()) return null;
      transBar = bp;
      return bp;
    } catch (e) { return null; }
  }
  function transStatus() {
    try { return (transDlg && !transDlg.isNull()) ? transDlg.add(0xc4).readS32() : -1; } catch (e) { return -1; }
  }
  function dropTransDlg(reason, st) {
    var oldDlg = (transDlg && !transDlg.isNull()) ? transDlg.toString() : '';
    var oldBar = (transBar && !transBar.isNull()) ? transBar.toString() : '';
    if (qwenTake.active && !qwenTake.released) releaseTakeover(false, 'drop:' + reason);
    qCancelReq = false;
    transDlg = null; transBar = null; transTid = 0;
    qbarApplied = -1; qbarKeys = '';
    qwenPct = -1; qwenPctTs = 0; qwenLabel = '';
    if (qwenBlock.active) {
      send({t: 'qblock_end', dlg: oldDlg, key: qwenBlock.key, st: st, reason: reason, ts: Date.now()});
      qwenBlock.active = false; qwenBlock.fired = false; qwenBlock.dlg = ''; qwenBlock.key = '';
    }
    resetTakeover();
    qbarStat.term++;
    if (oldDlg) send({t: 'qidle', dlg: oldDlg, bar: oldBar, reason: reason, st: st});
  }
  function applyQwenBar() {
    if (!transDlg || transDlg.isNull() || qwenPct < 0) return false;
    if (Date.now() - qwenPctTs > 600000) { qwenPct = -1; return false; }
    var st = transStatus();
    if (st === 4 || st === 6 || st === 7) { dropTransDlg('terminal', st); return false; }
    if (st !== 0 && st !== 1 && st !== 2) return false;
    var bar = transBar;
    if (!bar || bar.isNull()) bar = resolveTransBar();
    if (!bar || bar.isNull()) return false;
    var key = transDlg.toString() + '|' + bar.toString() + '|' + qwenPct;
    if (qbarApplied === qwenPct && qbarKeys === key) return true;
    try {
      ProgressSetFn(bar, qwenPct);
      qbarApplied = qwenPct; qbarKeys = key; qbarStat.flush++;
      var ev = {pct: qwenPct, st: st, dlg: transDlg.toString(), bar: bar.toString(), ts: Date.now()};
      qbarStat.last = ev;
      if (qbarStat.log.length < 40) qbarStat.log.push(ev);
      send({t: 'qbar', pct: qwenPct, status: st, dlg: ev.dlg, bar: ev.bar, flush: qbarStat.flush});
      return true;
    } catch (e) {
      send({t: 'err', m: 'qbar apply ' + e});
      return false;
    }
  }
  // ── 「从音频创建字幕」设置对话框「保留标点符号」复选框 ──────────────────────
  // 只保留设置对话框里的复选框（进度对话框不再加复选框）；默认勾选=保留标点。
  // Qt5Widgets/Qt5Core 导出在运行时按名称解析，避免写死 Qt 偏移。
  // 勾选状态只在 GUI 线程读写（UI 构建 onLeave / processEvents）；RPC 只改期望值。
  function resolveQtFn(modName, sym) {
    try {
      if (Module.findExportByName) {
        var f = Module.findExportByName(modName, sym);
        if (f && !f.isNull()) return f;
      }
    } catch (e) {}
    try {
      var g = Module.findGlobalExportByName(sym);
      if (g && !g.isNull()) return g;
    } catch (e2) {}
    return null;
  }
  var QCHECK_LABEL = '保留标点符号';
  var QCHECK_TIP = '控制 Qwen 转录结果是否保留标点符号';
  function initQCheckFns() {
    if (qcheckFns) return qcheckFns;
    var names = {
      ctor: ['Qt5Widgets.dll', '??0QCheckBox@@QEAA@PEAVQWidget@@@Z'],
      setText: ['Qt5Widgets.dll', '?setText@QAbstractButton@@QEAAXAEBVQString@@@Z'],
      setChecked: ['Qt5Widgets.dll', '?setChecked@QAbstractButton@@QEAAX_N@Z'],
      isChecked: ['Qt5Widgets.dll', '?isChecked@QAbstractButton@@QEBA_NXZ'],
      click: ['Qt5Widgets.dll', '?click@QAbstractButton@@QEAAXXZ'],
      show: ['Qt5Widgets.dll', '?show@QWidget@@QEAAXXZ'],
      setToolTip: ['Qt5Widgets.dll', '?setToolTip@QWidget@@QEAAXAEBVQString@@@Z'],
      qstrCtor: ['Qt5Core.dll', '??0QString@@QEAA@PEBVQChar@@H@Z'],
      qstrDtor: ['Qt5Core.dll', '??1QString@@QEAA@XZ'],
      setObjectName: ['Qt5Core.dll', '?setObjectName@QObject@@QEAAXAEBVQString@@@Z'],
      objectName: ['Qt5Core.dll', '?objectName@QObject@@QEBA?AVQString@@XZ'],
      children: ['Qt5Core.dll', '?children@QObject@@QEBAAEBV?$QList@PEAVQObject@@@@XZ'],
      isVisible: ['Qt5Widgets.dll', '?isVisible@QWidget@@QEBA_NXZ'],
      gridAddWidget: ['Qt5Widgets.dll', '?addWidget@QGridLayout@@QEAAXPEAVQWidget@@HHHHV?$QFlags@W4AlignmentFlag@Qt@@@@@Z'],
      resize: ['Qt5Widgets.dll', '?resize@QWidget@@QEAAXHH@Z'],
      minSize: ['Qt5Widgets.dll', '?setMinimumSize@QWidget@@QEAAXAEBVQSize@@@Z'],
      qsizeCtor: ['Qt5Core.dll', '??0QSize@@QEAA@HH@Z']
    };
    var f = {}, missing = [];
    for (var k in names) {
      var p = resolveQtFn(names[k][0], names[k][1]);
      if (p) f[k] = p; else missing.push(k);
    }
    if (missing.length) {
      qsetStat.err = 'missing exports: ' + missing.join(',');
      send({t: 'err', m: 'qcheck ' + qsetStat.err});
      return null;
    }
    qcheckFns = {
      alloc: new NativeFunction(base.add(0xecec50), 'pointer', ['int']),
      ctor: new NativeFunction(f.ctor, 'void', ['pointer', 'pointer']),
      setText: new NativeFunction(f.setText, 'void', ['pointer', 'pointer']),
      setChecked: new NativeFunction(f.setChecked, 'void', ['pointer', 'int']),
      isChecked: new NativeFunction(f.isChecked, 'int', ['pointer']),
      click: new NativeFunction(f.click, 'void', ['pointer']),
      show: new NativeFunction(f.show, 'void', ['pointer']),
      setToolTip: new NativeFunction(f.setToolTip, 'void', ['pointer', 'pointer']),
      qstrCtor: new NativeFunction(f.qstrCtor, 'void', ['pointer', 'pointer', 'int']),
      qstrDtor: new NativeFunction(f.qstrDtor, 'void', ['pointer']),
      setObjectName: new NativeFunction(f.setObjectName, 'void', ['pointer', 'pointer']),
      objectName: new NativeFunction(f.objectName, 'void', ['pointer', 'pointer']),
      children: new NativeFunction(f.children, 'pointer', ['pointer']),
      isVisible: new NativeFunction(f.isVisible, 'int', ['pointer']),
      gridAddWidget: new NativeFunction(f.gridAddWidget, 'void', ['pointer', 'pointer', 'int', 'int', 'int', 'int', 'int']),
      resize: new NativeFunction(f.resize, 'void', ['pointer', 'int', 'int']),
      minSize: new NativeFunction(f.minSize, 'void', ['pointer', 'pointer']),
      qsizeCtor: new NativeFunction(f.qsizeCtor, 'void', ['pointer', 'int', 'int']),
      // QAbstractButton::text() const → QString（x64 MSVC 非平凡返回值走隐藏返回指针：buf, this）。
      // 导出缺失不影响其它功能：仅文本兜底认回不可用。
      text: (function(){
        var ta = resolveQtFn('Qt5Widgets.dll', '?text@QAbstractButton@@QEBA?AVQString@@XZ');
        return ta ? new NativeFunction(ta, 'void', ['pointer', 'pointer']) : null;
      })()
    };
    send({t: 'qcheck_ready', ok: true, text: !!qcheckFns.text});
    installQCheckHook();
    installShowAdoptHook();
    return qcheckFns;
  }
  // 读取按钮文本（只读、有边界校验）。QString 布局已实测（2026-12-30）：
  // d_ptr 在 +0，size(int32) 在 +4，数据偏移(int64) 在 +16，字符 = d + offset；用完必须析构返回值。
  var qcheckTextBuf = null;
  function readBtnText(btn) {
    var f = qcheckFns;
    if (!f || !f.text) return '';
    try {
      if (!qcheckTextBuf) qcheckTextBuf = Memory.alloc(16);
      qcheckTextBuf.writePointer(ptr(0));
      f.text(qcheckTextBuf, btn);
      var d = qcheckTextBuf.readPointer();
      if (!d || d.isNull()) return '';
      var size = d.add(4).readS32();
      if (!(size > 0 && size <= 64)) { try { f.qstrDtor(qcheckTextBuf); } catch (e0) {} return ''; }
      var off = d.add(16).readS64();
      var data = d.add(Number(off));
      if (!fastRange(data)) { try { f.qstrDtor(qcheckTextBuf); } catch (e1) {} return ''; }
      var arr = new Uint16Array(data.readByteArray(2 * size));
      var out = '';
      for (var i = 0; i < arr.length; i++) out += String.fromCharCode(arr[i]);
      try { f.qstrDtor(qcheckTextBuf); } catch (e2) {}
      return out;
    } catch (e) { return ''; }
  }
  function applyQCheckState(checked, src) {
    var f = qcheckFns;
    if (!f || !qset || qset.isNull()) return;
    var now = Date.now();
    if (checked !== qsetLast) {
      qsetLast = checked;
      if (checked !== qcheckKeep) {
        qcheckKeep = checked;
        qsetStat.user++;
        var ev = {keep: checked, src: src || 'settings',
                  dlg: (qsetDlg && !qsetDlg.isNull()) ? qsetDlg.toString() : '',
                  chk: qset.toString(), ts: now};
        qsetStat.lastUser = ev;
        send({t: 'punct', keep: checked, dlg: ev.dlg, chk: ev.chk, src: ev.src, ts: now});
      }
    } else if (checked !== qcheckKeep) {
      try {
        f.setChecked(qset, qcheckKeep ? 1 : 0);
        qsetLast = qcheckKeep;
        qsetStat.sync++;
      } catch (e) {}
    }
  }
  // ── 重启后主动认回：代理/钩子重载后 qset 为空时，设置对话框再次显示时
  //    用 QObject::children() 递归（只读 const QList 引用，无需释放）按 objectName
  //    找回复选框，并记录当时真实勾选态（qscan）；与配置不一致时以配置为准回写，
  //    上报 qcheck/qcheck_adopt，使界面、配置、落轨行为三者一致（2026-12-30 16:40）。
  var qscanStat = {scans: 0, found: 0, log: [], err: ''};
  var qObjNameBuf = null;
  function readQStrBuf16(buf) {
    try {
      var d = buf.readPointer();
      if (!d || d.isNull()) return '';
      var size = d.add(4).readS32();
      if (!(size > 0 && size <= 128)) return '';
      var off = d.add(16).readS64();
      var data = d.add(Number(off));
      if (!fastRange(data)) return '';
      var arr = new Uint16Array(data.readByteArray(2 * size));
      var out = '';
      for (var i = 0; i < arr.length; i++) out += String.fromCharCode(arr[i]);
      return out;
    } catch (e) { return ''; }
  }
  function readObjName(obj) {
    var f = qcheckFns;
    if (!f || !f.objectName) return '';
    try {
      if (!qObjNameBuf) qObjNameBuf = Memory.alloc(16);
      qObjNameBuf.writePointer(ptr(0));
      f.objectName(qObjNameBuf, obj);
      var s = readQStrBuf16(qObjNameBuf);
      try { f.qstrDtor(qObjNameBuf); } catch (e0) {}
      return s;
    } catch (e) { return ''; }
  }
  function readQListObjs(listRef) {
    var out = [];
    try {
      if (!listRef || listRef.isNull()) return out;
      var d = listRef.readPointer();
      if (!d || d.isNull()) return out;
      var begin = d.add(8).readS32();
      var end = d.add(12).readS32();
      if (!(begin >= 0 && end >= begin && end - begin <= 2000)) return out;
      var base = d.add(16);
      for (var i = begin; i < end; i++) out.push(base.add(i * 8).readPointer());
    } catch (e) {}
    return out;
  }
  function findOurCheckIn(root, maxDepth) {
    var f = qcheckFns;
    if (!f || !root || root.isNull()) return null;
    var queue = [{p: root, d: 0}];
    var seen = 0;
    var seenMax = 1500;
    while (queue.length) {
      var it = queue.shift();
      if (it.d > 0) {
        var nm = readObjName(it.p);
        if (nm === 'asrKeepPunctuationSettings') return it.p;
      }
      if (it.d >= maxDepth) continue;
      var kids = readQListObjs(f.children(it.p));
      for (var i = 0; i < kids.length && seen < seenMax; i++) {
        seen++;
        queue.push({p: kids[i], d: it.d + 1});
      }
    }
    return null;
  }
  var inAdoptScan = false;
  var scannedOwners = {};      // owner 指针字符串 -> 上次扫描时间（同窗口 30s 内不重复扫）
  var scannedCount = 0;
  function adoptFromShownWidget(owner) {
    if (inAdoptScan) return;
    try {
      var f = qcheckFns;
      if (!f || !owner || owner.isNull()) return;
      if (qset && !qset.isNull()) return;
      // 快速剪枝：没有子控件的窗口（提示框/弹出菜单等）不必遍历
      var top = readQListObjs(f.children(owner));
      if (!top.length) return;
      // 同对象 30 秒内只扫一次；扫描表超 256 项时清空
      var okey = owner.toString();
      var nowMs = Date.now();
      if (scannedOwners[okey] && (nowMs - scannedOwners[okey]) < 30000) return;
      if (scannedCount > 256) { scannedOwners = {}; scannedCount = 0; }
      scannedOwners[okey] = nowMs; scannedCount++;
      inAdoptScan = true;
      qscanStat.scans++;
      var found = findOurCheckIn(owner, 8);
      if (!found) return;
      qset = found; qsetDlg = owner; qsetTid = Process.getCurrentThreadId();
      qsetCandidate = null; qsetCandidateDlg = null; qsetSeenVisible = true;
      var was = ((f.isChecked(found) & 0xff) !== 0);
      var synced = false;
      if (was !== qcheckKeep) {
        try { f.setChecked(found, qcheckKeep ? 1 : 0); synced = true; qsetStat.sync++; } catch (eSet) {}
      }
      qsetLast = qcheckKeep;
      qsetStat.adopted++; qsetStat.created++;
      qscanStat.found++;
      var ev = {chk: found.toString(), dlg: owner.toString(), was: was, keep: qcheckKeep,
                synced: synced, ts: Date.now()};
      qsetStat.last = ev;
      if (qsetStat.log.length < 10) qsetStat.log.push(ev);
      if (qscanStat.log.length < 10) qscanStat.log.push(ev);
      send({t: 'qscan', dlg: ev.dlg, chk: ev.chk, was: was, keep: qcheckKeep, synced: synced, ts: ev.ts});
      send({t: 'qcheck', kind: 'settings', dlg: ev.dlg, chk: ev.chk, keep: qcheckKeep,
            reused: true, adopted: true, byName: true, was: was, synced: synced});
      send({t: 'qcheck_adopt', chk: ev.chk, dlg: ev.dlg, byName: true, ts: ev.ts});
    } catch (e) {
      qscanStat.err = String(e && e.message || e);
    } finally {
      inAdoptScan = false;
    }
  }
  // ── 转录编辑窗（UiMpAutoCaptionTextDialogImp）自动关闭（2026-12-30 17:30）─────
  // 实测（RTTI 解析）：该窗 vptr RVA=0x88ba388；点击「从音频创建字幕」→ 转录/qblock →
  // 结果就绪时被 Resolve 以 setVisible(true) 重新显示（ret 0x172f2b2←0x1dd9118←0x1dd5018），
  // 落轨（0x4d8dee0）完成后官方不主动关它，只有主窗口事件（0xf388aa→0xf36a63，隐藏悬浮顶层窗）
  // 才会把它藏起来（17:25 复现：49.775 显示、54.118 落轨结束仍可见、57.623 才被藏）。
  // 修复：在 show/setVisible(true) 钩子里按 vptr 认出该窗；0x4d8dee0 进入时若它可见则记标记，
  // onLeave 只置 pendingTxtHide，由 GUI 线程事件泵（QEventDispatcherWin32::processEvents）在
  // 安全点调用 QWidget::hide —— 不在被钩函数栈内直接调 Qt，避免重入。
  var TXTDLG_VT_RVA = 0x88ba388;
  var txtDlgRef = null;
  var pendingTxtHide = false;
  var txtDlgHideStat = {captured: 0, hidden: 0, errors: 0, err: ''};
  var qtHideCache = null;
  function isTxtDlgWidget(w) {
    try {
      if (!w || w.isNull() || !fastRange(w)) return false;
      return w.readPointer().equals(base.add(TXTDLG_VT_RVA));
    } catch (e) { return false; }
  }
  function captureTxtDlg(w) {
    if (!isTxtDlgWidget(w)) return;
    if (!txtDlgRef || txtDlgRef.isNull() || !txtDlgRef.equals(w)) txtDlgHideStat.captured++;
    txtDlgRef = w;
  }
  function qtHideFns() {
    if (qtHideCache) return qtHideCache;
    try {
      var h = resolveQtFn('Qt5Widgets.dll', '?hide@QWidget@@QEAAXXZ');
      var v = resolveQtFn('Qt5Widgets.dll', '?isVisible@QWidget@@QEBA_NXZ');
      if (!h || !v) return null;
      qtHideCache = {hide: new NativeFunction(h, 'void', ['pointer']),
                     isVisible: new NativeFunction(v, 'uint8', ['pointer'])};
      return qtHideCache;
    } catch (e) { txtDlgHideStat.err = String(e && e.message || e); return null; }
  }
  function txtDlgVisibleNow() {
    try {
      var f = qtHideFns();
      if (!f || !txtDlgRef || txtDlgRef.isNull() || !fastRange(txtDlgRef)) return false;
      if (!txtDlgRef.readPointer().equals(base.add(TXTDLG_VT_RVA))) { txtDlgRef = null; return false; }
      return (f.isVisible(txtDlgRef) & 0xff) !== 0;
    } catch (e) { return false; }
  }
  function flushPendingTxtHide(tidNow) {
    if (!pendingTxtHide) return;
    if (!guiTid) guiTid = tidNow;
    if (tidNow !== guiTid) return;
    pendingTxtHide = false;
    try {
      var f = qtHideFns();
      if (!f || !txtDlgRef || txtDlgRef.isNull() || !fastRange(txtDlgRef)) return;
      if (!txtDlgRef.readPointer().equals(base.add(TXTDLG_VT_RVA))) { txtDlgRef = null; return; }
      if ((f.isVisible(txtDlgRef) & 0xff) === 0) return;
      f.hide(txtDlgRef);
      txtDlgHideStat.hidden++;
      send({t: 'txtdlghide', ok: true, dlg: txtDlgRef.toString(), ts: Date.now()});
    } catch (e) {
      txtDlgHideStat.errors++; txtDlgHideStat.err = String(e && e.message || e);
    }
  }
  var showAdoptInstalled = false;
  function installShowAdoptHook() {
    if (showAdoptInstalled) return;
    try {
      var showFn = resolveQtFn('Qt5Widgets.dll', '?show@QWidget@@QEAAXXZ');
      if (showFn) {
        Interceptor.attach(showFn, {
          onEnter: function(args) {
            this._w = args[0];
            try { captureTxtDlg(args[0]); } catch (eCap1) {}
          },
          onLeave: function() { try { adoptFromShownWidget(this._w); } catch (e) {} }
        });
      }
      var visFn = resolveQtFn('Qt5Widgets.dll', '?setVisible@QWidget@@UEAAX_N@Z');
      if (visFn) {
        Interceptor.attach(visFn, {
          onEnter: function(args) {
            this._w = args[0];
            this._v = (args[1].toInt32() & 0xff) !== 0;
            try { if (this._v) captureTxtDlg(args[0]); } catch (eCap2) {}
          },
          onLeave: function() {
            try { if (this._v) adoptFromShownWidget(this._w); } catch (e) {}
            try { if (pendingTxtHide) flushPendingTxtHide(Process.getCurrentThreadId()); } catch (eFl) {}
          }
        });
      }
      showAdoptInstalled = true;
    } catch (e) { qscanStat.err = 'show hook ' + (e && e.message || e); }
  }
  // 用户点击由 QAbstractButton::nextCheckState 触发（鼠标/键盘/click() 都走这里）。
  // 即使 agent 重启后原对话框还在、qset 指针已丢，也能用 qsetCandidate 指针比对认回并立即上报。
  function installQCheckHook() {
    if (qcheckHookInstalled) return;
    var addr = resolveQtFn('Qt5Widgets.dll', '?nextCheckState@QAbstractButton@@MEAAXXZ');
    if (!addr) {
      qsetStat.err = (qsetStat.err ? qsetStat.err + '; ' : '') + 'nextCheckState missing';
      return;
    }
    try {
      Interceptor.attach(addr, {
        onEnter: function(args) {
          this._q = false;
          try {
            var b = args[0];
            if (!b || b.isNull() || !qcheckFns) return;
            var mine = false;
            if (qset && !qset.isNull() && b.equals(qset)) mine = true;
            else if ((!qset || qset.isNull()) && qsetCandidate && b.equals(qsetCandidate)) {
              mine = true;
              qset = b;
              qsetCandidate = null;
              if (qsetCandidateDlg && !qsetCandidateDlg.isNull()) qsetDlg = qsetCandidateDlg;
              qsetCandidateDlg = null;
              qsetLast = ((qcheckFns.isChecked(b) & 0xff) !== 0);
              qsetSeenVisible = true;
              qsetStat.adopted++;
              qsetStat.created++;
              var aev = {dlg: (qsetDlg && !qsetDlg.isNull()) ? qsetDlg.toString() : '',
                         chk: b.toString(), helper: '', layout: '', keep: qcheckKeep,
                         reused: true, adopted: true, ts: Date.now()};
              qsetStat.last = aev;
              if (qsetStat.log.length < 10) qsetStat.log.push(aev);
              send({t: 'qcheck', kind: 'settings', dlg: aev.dlg, chk: aev.chk,
                    keep: qcheckKeep, reused: true, adopted: true});
              send({t: 'qcheck_adopt', chk: b.toString(), ts: Date.now()});
            } else if (!mine && (!qset || qset.isNull()) && qcheckFns.text) {
              // 文本兜底（2026-12-30 16:2x）：agent 重启且候选指针丢失/失效时，按按钮文字
              // 「保留标点符号」认回复选框。只在当前没有已知 qset 时做一次轻量文本读取。
              var lbl = readBtnText(b);
              if (lbl === QCHECK_LABEL) {
                mine = true;
                qset = b;
                qsetCandidate = null;
                qsetCandidateDlg = null;
                if (qsetDlg && !looksLikeQtWidget(qsetDlg)) qsetDlg = null;
                qsetLast = ((qcheckFns.isChecked(b) & 0xff) !== 0);
                qsetSeenVisible = true;
                qsetStat.adopted++;
                qsetStat.created++;
                var aevT = {dlg: (qsetDlg && !qsetDlg.isNull()) ? qsetDlg.toString() : '',
                            chk: b.toString(), helper: '', layout: '', keep: qcheckKeep,
                            reused: true, adopted: true, byText: true, ts: Date.now()};
                qsetStat.last = aevT;
                if (qsetStat.log.length < 10) qsetStat.log.push(aevT);
                send({t: 'qcheck', kind: 'settings', dlg: aevT.dlg, chk: aevT.chk,
                      keep: qcheckKeep, reused: true, adopted: true, byText: true});
                send({t: 'qcheck_adopt', chk: b.toString(), dlg: aevT.dlg, byText: true, ts: Date.now()});
              }
            }
            if (mine) {
              qsetTid = Process.getCurrentThreadId();
              this._q = true;
            }
          } catch (e) {}
        },
        onLeave: function() {
          if (!this._q) return;
          try {
            var checked = ((qcheckFns.isChecked(qset) & 0xff) !== 0);
            applyQCheckState(checked, 'click');
          } catch (e) {}
        }
      });
      qcheckHookInstalled = true;
      send({t: 'qcheck_hook', fn: addr.toString()});
    } catch (e) {
      send({t: 'err', m: 'qcheck hook ' + e});
    }
  }
  // Qt QString 构造用的可复用缓冲池：原先每次新建 16 字节对象与 UTF-16 文本串都不回收，
  // 进度刷新 / 标签设置每次都漏几十~几百字节。QString 构造会拷贝文本，源缓冲只在构造期间有效，
  // 用完归还槽位复用；长度不够时扩容并把旧块 vFree 回收。
  var qstrSlots = [];
  var qstrStat = {calls: 0, grows: 0};
  function qtStrFromText(text) {
    var f = getQstrFns();
    if (!f) throw new Error('QString exports missing');
    var s = String(text);
    var slot = null;
    for (var i = 0; i < qstrSlots.length; i++) {
      if (!qstrSlots[i].busy) { slot = qstrSlots[i]; break; }
    }
    if (!slot) {
      slot = {obj: Memory.alloc(16), wbuf: null, cap: 0, busy: false};
      qstrSlots.push(slot);
    }
    slot.busy = true;
    if (!slot.wbuf) {
      slot.cap = Math.max(256, s.length + 16);
      slot.wbuf = vAlloc(slot.cap * 2 + 2);
      qstrStat.grows++;
    } else if (s.length + 1 > slot.cap) {
      var nc = Math.max(s.length + 64, slot.cap * 2);
      try { vFree(slot.wbuf, slot.cap * 2 + 2); } catch (e) {}
      slot.wbuf = vAlloc(nc * 2 + 2);
      slot.cap = nc;
      qstrStat.grows++;
    }
    slot.wbuf.writeUtf16String(s);
    slot.obj.writePointer(ptr(0));
    f.ctor(slot.obj, slot.wbuf, s.length);
    qstrStat.calls++;
    return slot;
  }
  function qtStrRelease(slot) {
    if (!slot || !slot.obj) return;
    try { getQstrFns().dtor(slot.obj); } catch (e) {}
    slot.busy = false;
  }
  function qsFromText(text) {
    return qtStrFromText(text);
  }
  function qsFree(obj) {
    qtStrRelease(obj);
  }
  function initSliderFns() {
    if (qsliderFns) return qsliderFns === true ? null : qsliderFns;
    var g = resolveQtFn('BMDDavUI.dll', '?GetValue@UiAbstractInvisibleSlider@BmdDavUI@@QEBANXZ');
    var s = resolveQtFn('BMDDavUI.dll', '?SetValue@UiAbstractInvisibleSlider@BmdDavUI@@QEAAXN@Z');
    if (!g || !s) {
      qsliderFns = true;
      send({t: 'err', m: 'slider fns missing (BMDDavUI)'});
      return null;
    }
    qsliderFns = {
      get: new NativeFunction(g, 'double', ['pointer']),
      set: new NativeFunction(s, 'void', ['pointer', 'double'])
    };
    return qsliderFns;
  }
  // 候选复选框指针是否仍像一个活着的 Qt 控件：地址可读、vtable 落在 Qt5Widgets/Resolve/BMDDavUI。
  // 跨 Resolve 重启遗留的旧堆地址在这里被拒绝，避免对已释放内存调 isVisible/nextCheckState 崩溃。
  function looksLikeQtWidget(p) {
    try {
      if (!p || p.isNull()) return false;
      var rng = fastRange(p);
      if (!rng) return false;
      var prot = String(rng.protection || '');
      if (prot.indexOf('r') < 0) return false;
      var vt = p.readPointer();
      if (!vt || vt.isNull()) return false;
      var m = Process.findModuleByAddress(vt);
      if (!m) return false;
      var mn = String(m.name || '').toLowerCase();
      return mn === 'qt5widgets.dll' || mn === 'resolve.exe' || mn === 'bmdavui.dll';
    } catch (e) { return false; }
  }
  function adoptCandidateIfVisible() {
    var f = qcheckFns;
    if (!f || (qset && !qset.isNull())) return false;
    if (!qsetCandidate || qsetCandidate.isNull()) return false;
    var nowC = Date.now();
    if (nowC - (qsetStat.lastCandPoll || 0) < 250) return false;
    qsetStat.lastCandPoll = nowC;
    if (!looksLikeQtWidget(qsetCandidate)) {
      // 指针已失效（对话框销毁或 Resolve 重启）：丢弃候选，别再去碰旧对象
      send({t: 'qcheck_cand_drop', chk: qsetCandidate.toString(), why: 'stale', ts: nowC});
      qsetCandidate = null; qsetCandidateDlg = null;
      return false;
    }
    var vis = false;
    try { vis = ((f.isVisible(qsetCandidate) & 0xff) !== 0); } catch (eCand) { return false; }
    if (!vis) return false;
    qset = qsetCandidate; qsetCandidate = null;
    if (qsetCandidateDlg && !qsetCandidateDlg.isNull()) qsetDlg = qsetCandidateDlg;
    qsetCandidateDlg = null;
    qsetTid = Process.getCurrentThreadId();
    qsetSeenVisible = true;
    // 每次重新打开设置框都重新把滑块设回 9（Resolve 可能在显示时恢复上次/默认值）
    if (qslider && !qslider.isNull()) { qsliderDone = false; qsliderTs = Date.now(); }
    qsetStat.adopted++; qsetStat.created++;
    try { f.setChecked(qset, qcheckKeep ? 1 : 0); } catch (eSet) {}
    qsetLast = qcheckKeep;
    var aev = {dlg: (qsetDlg && !qsetDlg.isNull()) ? qsetDlg.toString() : '',
               chk: qset.toString(), helper: '', layout: '', keep: qcheckKeep,
               reused: true, adopted: true, ts: Date.now()};
    qsetStat.last = aev;
    if (qsetStat.log.length < 10) qsetStat.log.push(aev);
    send({t: 'qcheck', kind: 'settings', dlg: aev.dlg, chk: aev.chk,
          keep: qcheckKeep, reused: true, adopted: true});
    send({t: 'qcheck_adopt', chk: aev.chk, dlg: aev.dlg, ts: aev.ts});
    return true;
  }
  function pollPunctWidget() {
    var f = qcheckFns;
    if (!f) return;
    if (!qset || qset.isNull()) {
      if (!adoptCandidateIfVisible()) return;
    }
    if (qsetDlg && qsetDlg.isNull()) { qset = null; qsetDlg = null; return; }
    if (Process.getCurrentThreadId() !== qsetTid) return;
    // 对话框/复选框隐藏后不再轮询旧指针，避免控件销毁后访问已释放内存
    try {
      var vis = ((f.isVisible(qset) & 0xff) !== 0);
      if (vis) qsetSeenVisible = true;
      else if (qsetSeenVisible) {
        var oldChk = qset.toString();
        var oldDlg = (qsetDlg && !qsetDlg.isNull()) ? qsetDlg.toString() : '';
        // 设置对话框是长生命周期对象：隐藏后把指针留作候选，下次打开可重新认回；
        // 只保留仍通过 vtable 校验的指针，失效对象直接丢弃。
        if (looksLikeQtWidget(qset)) { qsetCandidate = qset; qsetCandidateDlg = qsetDlg; }
        else { qsetCandidate = null; qsetCandidateDlg = null; }
        qset = null; qsetDlg = null; qsetSeenVisible = false;
        send({t: 'qcheck_gone', ts: Date.now(), chk: oldChk, dlg: oldDlg});
        return;
      }
    } catch (eVis) {}
    var now = Date.now();
    if (now - qsetStat.lastPoll < 150) return;   // 节流：~6.7 次/秒，减少 GUI 线程热路径上的 isChecked 调用
    qsetStat.lastPoll = now;
    qsetStat.polls++;
    var checked = ((f.isChecked(qset) & 0xff) !== 0);
    applyQCheckState(checked, 'settings');
    // 对话框构造完成后再改滑块值（避免被 ctor 里后续初始化覆盖）
    if (!qsliderDone && qslider && !qslider.isNull() && now - qsliderTs >= 150) {
      var sf = initSliderFns();
      if (sf) {
        qsliderDone = true;
        try {
          var slBase = qslider.add(QSLIDER_BASE_OFF);
          // 2026-12-30 15:20（方案 B）：默认「每行字符最大值」= 9（竖屏 1080 下 18 字太挤），
          // 写成 qSliderTarget；用户在设置框里手动改过则记住该值，下次打开写回。
          var before = sf.get(slBase);
          var tgt = qSliderTarget;
          if (!(Math.abs(before - tgt) <= 1e-6)) sf.set(slBase, tgt);
          var after = sf.get(slBase);
          qSliderWritten = after;
          qsetStat.len = {before: before, after: after, slider: qslider.toString(),
                          base: slBase.toString(), ts: now};
          send({t: 'qlen', before: before, after: after, slider: qslider.toString(),
                base: slBase.toString(), dlg: qsetDlg ? qsetDlg.toString() : '', ts: now});
        } catch (eLen) { send({t: 'err', m: 'qlen ' + eLen}); }
      }
    }
    // 设置框打开期间监视滑块：用户手动改了上限（值不再等于我们写入的值）就记住，下次沿用，
    // 不再每次打开都强行写回 9。只在可见且距写入 ≥500ms 后判定，避免被构造期残留值误触。
    if (qsliderDone && qslider && !qslider.isNull() && now - qsliderTs >= 500 &&
        now - qSliderLastPoll >= 250) {
      qSliderLastPoll = now;
      var sf2 = initSliderFns();
      if (sf2) {
        try {
          var slb2 = qslider.add(QSLIDER_BASE_OFF);
          var curv = sf2.get(slb2);
          if (isFinite(curv) && Math.abs(curv - qSliderWritten) > 1e-6 &&
              Math.abs(curv - qSliderTarget) > 1e-6) {
            var oldTarget = qSliderTarget;
            qSliderTarget = Math.round(curv * 1000) / 1000;
            qSliderWritten = curv;
            send({t: 'qlen_user', before: oldTarget, after: qSliderTarget, ts: now});
          }
        } catch (eLenU) {}
      }
    }
  }
  function ensureSettingsPunctCheckbox(helper, dialog) {
    var f = initQCheckFns();
    if (!f || !helper || helper.isNull() || !dialog || dialog.isNull()) return null;
    try {
      var sl = helper.add(0xd8).readPointer();
      if (sl && !sl.isNull()) {
        qslider = sl; qsliderDone = false; qsliderTs = Date.now();
      }
    } catch (eSl) {}
    if (qset && !qset.isNull()) {
      // 已从显示钩子认回（或上次创建）的复选框：不再新建第二个，只把配置态写回并补记对话框
      try { if ((!qsetDlg || qsetDlg.isNull()) && dialog && !dialog.isNull()) qsetDlg = dialog; } catch (eD) {}
      try { f.setChecked(qset, qcheckKeep ? 1 : 0); qsetLast = qcheckKeep; } catch (e) {}
      return qset;
    }
    try {
      var layout = helper.add(0x48).readPointer();   // gridLayout
      var parent = helper.add(0x40).readPointer();   // frameControlsContainer
      if (!layout || layout.isNull() || !parent || parent.isNull()) return null;
      var chk = f.alloc(0x40);
      if (!chk || chk.isNull()) throw new Error('alloc QCheckBox failed');
      f.ctor(chk, parent);
      var qs = qsFromText(QCHECK_LABEL);
      var qt = qsFromText(QCHECK_TIP);
      var qn = qsFromText('asrKeepPunctuationSettings');
      try {
        f.setText(chk, qs.obj);
        f.setToolTip(chk, qt.obj);
        f.setObjectName(chk, qn.obj);
      } finally {
        qsFree(qs); qsFree(qt); qsFree(qn);
      }
      f.setChecked(chk, qcheckKeep ? 1 : 0);
      // 原表格行 0..6；第 8 行（row=7）第 2 列（col=1），与其他复选框列对齐
      f.gridAddWidget(layout, chk, 7, 1, 1, 1, 0);
      try { f.show(chk); } catch (eShow) {}
      // 空对话框原尺寸 350x268（resize + setMinimumSize），新增一行加高 36px
      try {
        var nw = 350, nh = 304;
        f.resize(dialog, nw, nh);
        if (!qsizeScratch) qsizeScratch = Memory.alloc(8);
        f.qsizeCtor(qsizeScratch, nw, nh);
        f.minSize(dialog, qsizeScratch);
      } catch (eSz) {}
      qset = chk; qsetDlg = dialog; qsetLast = qcheckKeep;
      qsetCandidate = null; qsetCandidateDlg = null;
      qsetTid = Process.getCurrentThreadId();
      qsetStat.created++;
      qsetSeenVisible = false;
      var ev = {dlg: dialog.toString(), chk: chk.toString(), helper: helper.toString(),
                layout: layout.toString(), keep: qcheckKeep, reused: false, ts: Date.now()};
      qsetStat.last = ev;
      if (qsetStat.log.length < 10) qsetStat.log.push(ev);
      send({t: 'qcheck', kind: 'settings', dlg: ev.dlg, chk: ev.chk, keep: qcheckKeep, reused: false});
      ensureQtFlushHook();
      return chk;
    } catch (e) {
      qsetStat.err = String(e && e.stack ? e.stack : e);
      send({t: 'err', m: 'qset ensure ' + qsetStat.err});
      return null;
    }
  }
  // ── 官方转录文案 / 首次点击「转录」接管 ────────────────────────────────────
  var qstrFns = null;
  function getQstrFns() {
    if (qstrFns) return qstrFns;
    var c = resolveQtFn('Qt5Core.dll', '??0QString@@QEAA@PEBVQChar@@H@Z');
    var d = resolveQtFn('Qt5Core.dll', '??1QString@@QEAA@XZ');
    if (!c || !d) return null;
    qstrFns = {ctor: new NativeFunction(c, 'void', ['pointer', 'pointer', 'int']),
               dtor: new NativeFunction(d, 'void', ['pointer'])};
    return qstrFns;
  }
  function makeQString(text) {
    return qtStrFromText(text);
  }
  function freeQString(slot) {
    qtStrRelease(slot);
  }
  function qwenStageText() {
    // 已有 Qwen 转录被复用（再次点「转录」/「从音频创建字幕」命中已有词表）：进度窗
    // 在取消前同样统一显示 Qwen 文案，不出现官方转录字样。
    if (qwenBlock.active) return 'Qwen 转录中 · 正在写入字幕…';
    if (!qwenTake.active) return '';
    if (qwenTake.released) {
      if (qwenTake.runOrig) return 'Qwen 接管失败 · 转回官方转录…';
      if (qwenTake.reason === 'stale' || qwenTake.reason === 'svc-down' || qwenTake.reason === 'timeout')
        return 'Qwen 转录已中止 · 服务无响应';
      return 'Qwen 转录中 · 正在写入字幕…';
    }
    if (qAbortReq) return 'Qwen 转录中止中…';
    var pct = qwenPct >= 0 ? (' ' + qwenPct + '%') : '';
    var lab = qwenLabel || (qwenPct > 0 ? '正在识别音频…' : '正在准备…');
    return 'Qwen 转录中 · ' + lab + pct;
  }
  function applyQwenLabel() {
    if (!transDlg || transDlg.isNull()) return false;
    var txt = qwenStageText();
    if (!txt) return false;
    if (txt === qwenText && qLabelApplied === transDlg.toString()) return true;
    try {
      var qs = makeQString(txt);
      qLabelInternal = true;
      try { LabelSetFn(transDlg, qs.obj); } finally { qLabelInternal = false; freeQString(qs); }
      qwenText = txt; qLabelApplied = transDlg.toString();
      qLabelStat.sets++;
      var ev = {text: txt, dlg: transDlg.toString(), ts: Date.now(), src: 'flush'};
      qLabelStat.last = ev;
      if (qLabelStat.log.length < 20) qLabelStat.log.push(ev);
      send({t: 'qlabel', mode: 'flush', text: txt});
      return true;
    } catch (e) { return false; }
  }
  function startTakeover(dlg) {
    if (!qHoldMem) return false;
    qwenTake.active = true; qwenTake.released = false; qwenTake.runOrig = false;
    qwenTake.holdStart = Date.now(); qwenTake.ts = Date.now(); qwenTake.reason = '';
    qAbortReq = '';
    try {
      qHoldMem.add(0).writeS32(1);
      qHoldMem.add(4).writeS32(0);
      qHoldMem.add(8).writeS32(0);
    } catch (e) {}
    qwenText = ''; qLabelApplied = ''; qApplyReq = null;
    qwenPct = 0; qwenPctTs = Date.now(); qwenLabel = '';
    qbarApplied = -1; qbarKeys = '';
    qHoldStat.intercepts++;
    var ev = {dlg: dlg ? dlg.toString() : '', ts: qwenTake.ts};
    qHoldStat.last = ev;
    if (qHoldStat.log.length < 20) qHoldStat.log.push(ev);
    send({t: 'qhold', dlg: ev.dlg, ts: ev.ts});
    return true;
  }
  function matchQwenAt(p) {
    try {
      if (!p || p.isNull()) return '';
      var k = p.toString().toLowerCase();
      var rec = lookupRec(k);
      if (!rec || !rec.words || !rec.words.length) return '';
      var inf = listInfo(p, 0);
      if (!inf || inf.count <= 0 || inf.count !== rec.words.length) return '';
      // 段数 + 首词双重校验，避免 sticky 命中堆地址复用后的别的素材
      var fl = (inf.real && inf.real.length) ? inf.real : (inf.first || []);
      var m = Math.min(2, fl.length, rec.words.length);
      for (var j = 0; j < m; j++) {
        var wt = rec.words[j] && rec.words[j].t;
        if (wt && fl[j] && fl[j] !== wt) return '';
      }
      return k;
    } catch (e) {}
    return '';
  }
  function qwenTargetKeyFromRun(args) {
    var i, ks = allRecKeys();
    // 优先用 Resolve 自己刚读过的目标转录 blob：点击「转录」后 transcribe_ui 会先调用
    // GetTranscriptionSegments 读取目标素材的 blob，再进入 Run。只认本次 transcribe_ui
    // 之后（3 秒内）同一线程的 getseg；空素材不会产生 getseg，因此不会误匹配别的素材。
    try {
      var nowT = Date.now();
      var tidR = Process.getCurrentThreadId();
      var lg = lastGetByTid[tidR];
      if (transcribeUiTs > 0 && nowT - transcribeUiTs <= 3000 && lg && !lg.flag &&
          lg.blob && lg.size > 0 && lg.ts >= transcribeUiTs - 50 && (nowT - lg.ts) <= 3000) {
        var rget = lookupRec(lg.blob);
        // ★ 用户「清除转录」后再点「转录」：blob 句柄还在但段数已为 0。
        //   以前这里不看 size，命中后走 qblock 只关对话框、不识别也不注入（14:44:36 实机）。
        //   段数为 0 时不算命中，交给调用方回落 qhold 重新接管注入。
        if (rget && rget.words && rget.words.length && lg.size === rget.words.length) return lg.blob;
      }
    } catch (eGet) {}
    try {
      var vec = args[1];
      if (vec && !vec.isNull()) {
        var b = vec.readPointer(), e = vec.add(8).readPointer();
        var n = e.sub(b).toInt32() / 8;
        if (n > 0 && n <= 512) {
          for (i = 0; i < n; i++) {
            var el = ptr(b.add(i * 8).readU64());
            if (el.isNull()) continue;
            var k0 = matchQwenAt(el);
            if (k0) return k0;
            try {
              var dp = el.readPointer();
              if (dp && !dp.isNull()) {
                var k1 = matchQwenAt(dp);
                if (k1) return k1;
              }
            } catch (e2) {}
          }
          return '';   // 目标列表解析成功但都不含 Qwen 转录：按新素材正常接管
        }
      }
    } catch (e) {}
    // 兜底：列表解析失败时，只要当前确实装着已登记且词数吻合的 Qwen 转录就拦截
    for (i = 0; i < ks.length; i++) {
      try {
        var rec = lookupRec(ks[i]);
        if (!rec || !rec.words || !rec.words.length) continue;
        if (matchQwenAt(ptr(ks[i]))) return ks[i];
      } catch (e3) {}
    }
    return '';
  }
  function startQwenBlock(dlg) {
    qwenBlock.active = true; qwenBlock.dlg = dlg ? dlg.toString() : '';
    qwenBlock.key = (qwenKeepBlock && qwenKeepBlock.key) || '';
    qwenBlock.fired = false; qwenBlock.ts = Date.now();
    qwenBlockStat.blocks++;
    var ev = {dlg: qwenBlock.dlg, key: qwenBlock.key, ts: qwenBlock.ts};
    if (qwenBlockStat.log.length < 20) qwenBlockStat.log.push(ev);
    // B1：worker core 先挂起在入口桩（mode=1, runOrig=0, released=0），由 GUI 线程
    // processEvents 先取消对话框再放行，复刻已实测成功的 qwen-done 关闭时序。
    // 旧写法直接写 released=1 会让 worker 抢在取消前返回，无人把状态 5 推到 6，
    // 对话框永久停在 Cancelling（2026-12-30 13:23:39 实机日志）。
    try {
      if (qHoldMem) {
        qHoldMem.add(0).writeS32(1);
        qHoldMem.add(4).writeS32(0);
        qHoldMem.add(8).writeS32(0);
      }
    } catch (e) {}
    qwenTake.active = false; qwenTake.released = false;
    qCancelReq = false; qAbortReq = '';
    qwenPct = -1; qwenText = ''; qLabelApplied = '';
    send({t: 'qblock', dlg: qwenBlock.dlg, key: qwenBlock.key, ts: qwenBlock.ts});
    return true;
  }
  function releaseTakeover(runOrig, reason) {
    if (!qwenTake.active || qwenTake.released) return false;
    try {
      if (qHoldMem) {
        qHoldMem.add(4).writeS32(runOrig ? 1 : 0);
        qHoldMem.add(8).writeS32(1);
      }
    } catch (e) {}
    qwenTake.released = true;
    qwenTake.runOrig = !!runOrig;
    qwenTake.reason = String(reason || '');
    qAbortReq = '';
    qHoldStat.releases++;
    var ev = {runOrig: !!runOrig, reason: qwenTake.reason, ts: Date.now()};
    qHoldStat.last = ev;
    if (qHoldStat.log.length < 20) qHoldStat.log.push(ev);
    send({t: 'qrelease', runOrig: !!runOrig, reason: qwenTake.reason, ts: Date.now()});
    return true;
  }
  function resetTakeover() {
    qwenTake.active = false; qwenTake.released = false; qwenTake.runOrig = false; qwenTake.holdStart = 0;
    qCancelReq = false; qApplyReq = null; qAbortReq = '';
    qLabelApplied = ''; qwenText = '';
    try {
      if (qHoldMem) {
        qHoldMem.add(0).writeS32(0);
        qHoldMem.add(4).writeS32(0);
        qHoldMem.add(8).writeS32(0);
      }
    } catch (e) {}
  }
  // 官方转录 worker core(0x4d9c960) 入口补丁：接管时线程在此等待（原生 Sleep 循环，
  // 不占用 Frida JS 线程），Qwen 完成或失败后放行；成功则直接返回跳过官方 DNN 推理。
  function installCoreTakeover() {
    if (qHoldCode) return true;
    try {
      var sleepFn = Module.findGlobalExportByName('Sleep');
      if (!sleepFn || sleepFn.isNull()) throw new Error('Sleep export missing');
      qHoldMem = Memory.alloc(64);
      qHoldMem.add(0).writeS32(0); qHoldMem.add(4).writeS32(0); qHoldMem.add(8).writeS32(0);
      var entry = base.add(0x4d9c960);
      var stub = null;
      // 复用上次会话遗留的代码桩（自愈时确认过签名且在 ±2GB 内），避免每次重载漏 4KB 可执行页；
      // 桩内的绝对地址随后会被整段重写为新会话的 qHoldMem/Sleep/core+5，旧内容不留存。
      if (healedStub && !healedStub.isNull()) {
        try {
          var dOld = healedStub.compare(entry) >= 0 ? healedStub.sub(entry) : entry.sub(healedStub);
          if (dOld.compare(ptr(0x7fff0000)) < 0) stub = healedStub;
        } catch (eOld) {}
      }
      // 跳转用 rel32：代码桩必须在 target ±2GB 内，不能用默认远离模块的 VirtualAlloc
      var offs = [0x08000000, 0x10000000, 0x18000000, 0x20000000, 0x28000000, 0x30000000, 0x38000000, 0x40000000, 0x50000000, 0x60000000, 0x70000000];
      for (var oi = 0; oi < offs.length && !stub; oi++) {
        var cands = [entry.add(offs[oi]), entry.sub(offs[oi])];
        for (var ci = 0; ci < cands.length && !stub; ci++) {
          var cand = cands[ci].and(ptr('0xffffffffffff0000'));
          try {
            var pa = VirtualAlloc(cand, 0x1000, MEM_COMMIT_RESERVE, 0x40);
            if (pa && !pa.isNull()) {
              var d = pa.compare(entry) >= 0 ? pa.sub(entry) : entry.sub(pa);
              if (d.compare(ptr(0x7fff0000)) < 0) stub = pa; else { try { VirtualFree(pa, 0, MEM_RELEASE); } catch (ef) {} }
            }
          } catch (ea) {}
        }
      }
      if (!stub || stub.isNull()) throw new Error('VirtualAlloc exec near failed');
      var arr = [];
      function u8(x) { arr.push(x & 0xff); }
      function u32(x) { u8(x); u8(x >>> 8); u8(x >>> 16); u8(x >>> 24); }
      function u64(p) {
        var b = BigInt(p.toString());
        for (var i = 0; i < 8; i++) u8(Number((b >> BigInt(i * 8)) & BigInt(0xff)));
      }
      // pre: push rbx, rcx, rdx, r8, r9; sub rsp, 0x20   (11 字节)
      u8(0x53); u8(0x51); u8(0x52); u8(0x41); u8(0x50); u8(0x41); u8(0x51);
      u8(0x48); u8(0x83); u8(0xec); u8(0x20);
      // 11: mov rbx, flags
      u8(0x48); u8(0xbb); u64(qHoldMem);
      // 21: cmp dword [rbx], 0 ; je normal(@82)
      u8(0x83); u8(0x3b); u8(0x00);
      u8(0x74); u8(56);
      // hold loop @26: cmp dword [rbx+8], 0 ; jne after(@51)
      u8(0x83); u8(0x7b); u8(0x08); u8(0x00);
      u8(0x75); u8(19);
      u8(0xb9); u32(30);
      u8(0x48); u8(0xba); u64(sleepFn);
      u8(0xff); u8(0xd2);
      u8(0xeb); u8(0xe7);
      // after @51: cmp dword [rbx+4], 0 ; jne normal(@82)
      u8(0x83); u8(0x7b); u8(0x04); u8(0x00);
      u8(0x75); u8(25);
      // 跳过官方 core 时必须把 worker 的“已消费结果数”(worker+0x4c) 对齐到“已产出数”(+0x48)，
      // 否则 worker 收尾(0x4d9c853)会卡在等待消费计数，对话框停在 Cancelling(5) 不关闭。
      // 进入函数时 rcx(worker 基址) 保存在 [rsp+0x38]
      u8(0x48); u8(0x8b); u8(0x4c); u8(0x24); u8(0x38);   // mov rcx, [rsp+0x38]
      u8(0x8b); u8(0x41); u8(0x48);                        // mov eax, [rcx+0x48]
      u8(0x89); u8(0x41); u8(0x4c);                        // mov [rcx+0x4c], eax
      u8(0x48); u8(0x83); u8(0xc4); u8(0x20);
      u8(0x41); u8(0x59); u8(0x41); u8(0x58); u8(0x5a); u8(0x59); u8(0x5b);
      u8(0x31); u8(0xc0);
      u8(0xc3);
      // normal @82
      u8(0x48); u8(0x83); u8(0xc4); u8(0x20);
      u8(0x41); u8(0x59); u8(0x41); u8(0x58); u8(0x5a); u8(0x59); u8(0x5b);
      u8(0x48); u8(0x89); u8(0x5c); u8(0x24); u8(0x18);   // mov [rsp+0x18], rbx
      u8(0x48); u8(0xb8); u64(base.add(0x4d9c965));       // mov rax, core+5
      u8(0xff); u8(0xe0);
      if (arr.length !== 110) throw new Error('stub length ' + arr.length + ' != 110');
      stub.writeByteArray(arr);
      var rel = stub.sub(entry.add(5)).toInt32();
      Memory.patchCode(entry, 5, function(code) {
        code.writeByteArray([0xe9, rel & 0xff, (rel >> 8) & 0xff, (rel >> 16) & 0xff, (rel >> 24) & 0xff]);
      });
      qHoldCode = stub;
      send({t: 'qhold_ready', stub: stub.toString(), flags: qHoldMem.toString(), sleep: sleepFn.toString(), len: arr.length});
      return true;
    } catch (e) {
      send({t: 'err', m: 'core takeover install ' + (e && e.stack ? e.stack : e)});
      qHoldMem = null; qHoldCode = null;
      return false;
    }
  }
  function ensureQtFlushHook() {
    if (qtFlushInstalled) return;
    try {
      var exp = '?processEvents@QEventDispatcherWin32@@UEAA_NV?$QFlags@W4ProcessEventsFlag@QEventLoop@@@@@Z';
      var fn = Module.findGlobalExportByName(exp);
      if (!fn || fn.isNull()) return;
      Interceptor.attach(fn, {
        onEnter: function() {
          try {
            // 热路径快速返回：processEvents 每次调用都会进来，绝大多数时候无事可做
            // （先做纯 JS 判断再取线程号：this.threadId 是 InvocationContext 自带属性，省一次 native 调用）
            if (!pendingTxtHide && !qApplyReq && !qwenTake.active && !qwenBlock.active && !transDlg &&
                !(qset && !qset.isNull()) && !(qsetCandidate && !qsetCandidate.isNull())) return;
            var tidNow = this.threadId;
            // 落轨完成后的转录编辑窗关闭：只在 GUI 线程事件泵的安全点执行
            if (pendingTxtHide) { try { flushPendingTxtHide(tidNow); } catch (ePh) {} }
            if (qApplyReq && tidNow === transTid) {
              var ar = qApplyReq; qApplyReq = null;
              var arec = prepared[ar.blob];
              var aap = autoPending[ar.blob];
              if (arec && arec.words && arec.words.length && aap) {
                delete autoPending[ar.blob];
                try {
                  var ablobp = ptr(ar.blob);
                  var aout = doInject(ablobp, ar.blob, arec, aap.id || arec.id || '');
                  var aafter = listInfo(ablobp, 0);
                  send({t:'injected', seq: ++seq, id: aap.id || arec.id || '', blob: ar.blob,
                        n: arec.words.length, rv: aout.rv, afterSize: aafter.count, afterFirst: aafter.first,
                        afterReal: aafter.real, cont: aout.fake ? aout.fake.base.toString() : '',
                        liveBytes: mem.liveBytes, tlSync: aout.tlSync || [], src: 'apply'});
                } catch (eApply) {
                  inInject = false; injectTid = 0;
                  send({t:'err', m:'apply ' + (eApply && eApply.stack ? eApply.stack : eApply), id: aap.id || arec.id || '', blob: ar.blob});
                }
              }
            }
            var qsetReady = (qset && !qset.isNull() && (!qsetDlg || !qsetDlg.isNull()) && tidNow === qsetTid);
            var qsetCandReady = (!qset || qset.isNull()) && qsetCandidate && !qsetCandidate.isNull() &&
                                (!guiTid || tidNow === guiTid);
            if (qsetReady || qsetCandReady) {
              if (qsetReady && qsetClickPending) {
                qsetClickPending = false;
                try { if (qcheckFns) qcheckFns.click(qset); } catch (eclickSet) {}
              }
              pollPunctWidget();
            }
            if (!transDlg || transDlg.isNull()) return;
            if (tidNow !== transTid) return;
            if (qwenBlock.active && !qwenBlock.fired && transDlg && !transDlg.isNull()) {
              qwenBlock.fired = true; qwenBlockStat.cancels++;
              var qbd = transDlg.toString();
              // 统一 UI 文案：取消前把进度窗状态标签改成 Qwen 文案（窗口仅存活约 0.1~0.2 秒）
              try { applyQwenLabel(); } catch (eQl) {}
              // B1：先取消（对话框置 5 Cancelling），再放行仍挂在入口桩 Sleep 循环里的 worker
              // （runOrig=0 → 跳过官方推理、对齐计数后返回）；与 qwen-done 路径同构。
              try { CancelTransFn(transDlg); } catch (eQb) {}
              try {
                if (qHoldMem) {
                  qHoldMem.add(4).writeS32(0);
                  qHoldMem.add(8).writeS32(1);
                }
              } catch (eQbr) {}
              send({t: 'qblock_cancel', dlg: qbd, key: qwenBlock.key, released: true, ts: Date.now()});
            }
            var st = transStatus();
            if (st === 4 || st === 6 || st === 7) {
              if (qwenTake.active && !qwenTake.released) releaseTakeover(false, 'terminal');
              dropTransDlg('terminal', st);
              return;
            }
            if (qwenTake.active && !qwenTake.released) {
              if (qAbortReq && transDlg && !transDlg.isNull()) {
                // 服务失联（脚本连接断开/守护挂了）或收到显式中止：取消对话框并放行 worker，
                // 且 runOrig=false，绝不把任务交回官方转录。
                var abR = qAbortReq; qAbortReq = ''; qCancelReq = false;
                try { CancelTransFn(transDlg); } catch (eAb) {}
                releaseTakeover(false, abR);
              } else if (qCancelReq && transDlg && !transDlg.isNull()) {
                qCancelReq = false;
                try { CancelTransFn(transDlg); } catch (eCancel) {}
                releaseTakeover(false, 'qwen-done');
              } else if (st === 5) releaseTakeover(false, 'cancel');
              else if (Date.now() - qwenPctTs > Q_HOLD_STALE_MS) {
                // 看门狗：接管后超过 Q_HOLD_STALE_MS 没有收到任何进度/保活（守护每 2 秒推一次），
                // 说明识别侧已无法汇报进度（脚本服务不可用、守护卡死等），立刻取消而不是无限等待。
                qCancelReq = false; qAbortReq = '';
                try { CancelTransFn(transDlg); } catch (eStale) {}
                releaseTakeover(false, 'stale');
              } else if (Date.now() - qwenTake.holdStart > 1800000) {
                // 绝对上限（30 分钟）：只中止，不再交回官方转录
                qCancelReq = false; qAbortReq = '';
                try { CancelTransFn(transDlg); } catch (eAbs) {}
                releaseTakeover(false, 'timeout');
              }
            }
            if (qwenTake.active && !qwenTake.released) {
              applyQwenLabel();
              if (qwenPct >= 0) { applyQwenBar(); return; }
            }
            var now = Date.now();
            if (now - qbarStat.lastChk < 1000) return;
            qbarStat.lastChk = now;
          } catch (e) {}
        }
      });
      qtFlushInstalled = true;
      send({t: 'qready', fn: fn.toString()});
    } catch (e) { send({t: 'err', m: 'qt flush hook ' + e}); }
  }
  // 官方 UpdateProgress → 0xff8b30(bar, value)：目标对话框进度条时替换成 Qwen 进度
  Interceptor.attach(base.add(0xff8b30), {
    onEnter: function(args) {
      try {
        qbarStat.calls++;
        if (!qwenTake.active || qwenTake.released) return;
        if (qwenPct < 0 || !transDlg || transDlg.isNull()) return;
        if (!transBar || transBar.isNull()) resolveTransBar();
        if (!transBar || transBar.isNull() || !args[0].equals(transBar)) return;
        var st = transStatus();
        if (st !== 0 && st !== 1 && st !== 2) return;
        if (args[1].toInt32() !== qwenPct) {
          qbarStat.over++;
          args[1] = ptr(qwenPct);
        }
      } catch (e) {}
    }
  });
  // Run(0x4d9cfc0)：捕获对话框与 QProgressBar，结束后清理
  Interceptor.attach(base.add(0x4d9cfc0), {
    onEnter: function(args) {
      try {
        this._dlg = args[0];
        this._t0 = Date.now();
        transDlg = args[0];
        transTid = Process.getCurrentThreadId();
        if (!guiTid) guiTid = transTid;
        transBar = null;
        qbarApplied = -1; qbarKeys = ''; qbarStat.lastChk = 0;
        if (qwenPct >= 0 && Date.now() - qwenPctTs > 600000) qwenPct = -1;
        resolveTransBar();
        ensureQtFlushHook();
        var qbTarget = qwenTargetKeyFromRun(args);
        send({t: 'qrunvec', dlg: String(args[0]), hit: qbTarget || '', ts: Date.now()});
        var qbFresh = qwenKeepBlock && qwenKeepBlock.key && (Date.now() - (qwenKeepBlock.ts || 0) < 20000);
        if (qbTarget || qbFresh) {
          if (qbTarget && !qbFresh) qwenKeepBlock = {key: qbTarget, ts: Date.now()};
          startQwenBlock(args[0]);
          qwenKeepBlock = null;
        } else {
          if (qwenKeepBlock && Date.now() - (qwenKeepBlock.ts || 0) >= 20000) qwenKeepBlock = null;
          startTakeover(args[0]);
        }
        send({t: 'qdialog', dlg: String(args[0]), bar: transBar ? transBar.toString() : '',
              qwen: qwenPct, tid: transTid, qhold: qwenTake.active, qblock: qwenBlock.active});
      } catch (e) { send({t: 'err', m: 'qdialog ' + e}); }
    },
    onLeave: function(retval) {
      try {
        var d = this._dlg;
        if (d && transDlg && d.equals(transDlg)) {
          var st = transStatus();
          var ms = Date.now() - (this._t0 || Date.now());
          var ret = 0;
          try { ret = retval ? retval.toInt32() : 0; } catch (e) {}
          qbarStat.lastRun = {dlg: d.toString(), ret: ret, st: st, ms: ms, ts: Date.now()};
          send({t: 'qrunend', dlg: d.toString(), ret: ret, st: st, ms: ms});
          if (st === 4 || st === 6 || st === 7) dropTransDlg('run-end-terminal', st);
        }
      } catch (e) {}
    }
  });

  // ── 官方转录状态标签（0x4d9d350，dialog rcx, QString* rdx）：Qwen 接管时改文案 ──
  Interceptor.attach(base.add(0x4d9d350), {
    onEnter: function(args) {
      this._qs = null;
      try {
        if (qLabelInternal) return;
        if (!qwenBlock.active && (!qwenTake.active || qwenTake.released)) return;
        var txt = qwenStageText();
        if (!txt) return;
        var qs = makeQString(txt);
        this._qs = qs;
        args[1] = qs.obj;
        qwenText = txt; qLabelApplied = transDlg ? transDlg.toString() : '';
        qLabelStat.sets++;
        var ev = {text: txt, src: 'hook', ts: Date.now()};
        qLabelStat.last = ev;
        if (qLabelStat.log.length < 20) qLabelStat.log.push(ev);
        send({t: 'qlabel', mode: 'hook', text: txt});
      } catch (e) {}
    },
    onLeave: function() {
      try { if (this._qs) freeQString(this._qs); } catch (e) {}
    }
  });
  // ── 诊断/区分「清除转录」菜单与「转录」动作（只上报调用序，不改行为） ──
  try {
    Interceptor.attach(base.add(0x1dd0760), {
      onEnter: function(){
        clearUiDepth++;
        try { send({t:'ctprobe', fn:'clear_one', phase:'enter', ret: ptr(this.context.rsp).readPointer().sub(base).toString(16)}); } catch (e) {}
      },
      onLeave: function(){ if (clearUiDepth > 0) clearUiDepth--; }
    });
  } catch (eProbe1) { send({t:'err', m:'probe clear_one ' + eProbe1}); }
  try {
    Interceptor.attach(base.add(0x1dd1500), {
      onEnter: function(){
        clearUiDepth++;
        try { send({t:'ctprobe', fn:'clear_many', phase:'enter', ret: ptr(this.context.rsp).readPointer().sub(base).toString(16)}); } catch (e) {}
      },
      onLeave: function(){ if (clearUiDepth > 0) clearUiDepth--; }
    });
  } catch (eProbe2) { send({t:'err', m:'probe clear_many ' + eProbe2}); }
  try {
    Interceptor.attach(base.add(0x1dd6c30), {
      onEnter: function(){
        transcribeUiTs = Date.now();
        try { send({t:'ctprobe', fn:'transcribe_ui', phase:'enter', ret: ptr(this.context.rsp).readPointer().sub(base).toString(16), clearDepth: clearUiDepth}); } catch (e) {}
      },
      onLeave: function(){
        try { send({t:'ctprobe', fn:'transcribe_ui', phase:'leave', clearDepth: clearUiDepth}); } catch (e) {}
      }
    });
  } catch (eProbe3) { send({t:'err', m:'probe transcribe_ui ' + eProbe3}); }
  try {
    Interceptor.attach(base.add(0x1f72cf0), {
      onEnter: function(){
        try { send({t:'ctprobe', fn:'change_transcript_do', phase:'enter', ret: ptr(this.context.rsp).readPointer().sub(base).toString(16), clearDepth: clearUiDepth}); } catch (e) {}
      }
    });
  } catch (eProbe4) { send({t:'err', m:'probe change_transcript_do ' + eProbe4}); }
  // ── 诊断（只读，Bug1/A1）：转录文本对话框数据构建探针 ──────────────────────
  // 0x4d8b980：清空窗口内读到占位 "(...)"(1478 段) 的调用方（ret 4d8bace 在其内部）；
  // 0x4d8a040：读段列表（ret 4d8a147 在其内部）。只记录返回地址/参数/调用栈，不改行为。
  try {
    var dlgProbeStat = {n: 0, max: 200};
    var dlgProbe = function(fnName) {
      return function(args) {
        try {
          if (dlgProbeStat.n >= dlgProbeStat.max) return;
          dlgProbeStat.n++;
          var bt = [];
          try {
            var frames = Thread.backtrace(this.context, Backtracer.ACCURATE);
            for (var i = 0; i < frames.length && i < 8; i++) {
              var rv = frames[i].sub(base).toString(16);
              if (rv.length > 8) rv = rv.slice(-8);
              bt.push(rv);
            }
          } catch (eBt) {}
          send({t:'dlgprobe', fn: fnName, ret: ptr(this.context.rsp).readPointer().sub(base).toString(16),
                a0: args[0].toString(), a1: args[1].toString(), a2: args[2].toInt32() & 0xff,
                tid: Process.getCurrentThreadId(), bt: bt, ts: Date.now()});
        } catch (eP) {}
      };
    };
    Interceptor.attach(base.add(0x4d8b980), { onEnter: dlgProbe('4d8b980') });
    Interceptor.attach(base.add(0x4d8a040), { onEnter: dlgProbe('4d8a040') });
    // 第二轮（Bug1 仍未定位）：文本对话框 xref 候选 0x4d8a3a0 / 0x4d8c5f0 / 0x4d8ed50 / 0x4d911b0
    Interceptor.attach(base.add(0x4d8a3a0), { onEnter: dlgProbe('4d8a3a0') });
    Interceptor.attach(base.add(0x4d8c5f0), { onEnter: dlgProbe('4d8c5f0') });
    Interceptor.attach(base.add(0x4d8ed50), { onEnter: dlgProbe('4d8ed50') });
    Interceptor.attach(base.add(0x4d911b0), { onEnter: dlgProbe('4d911b0') });
  } catch (eDlgProbe) { send({t:'err', m:'probe dlg ' + eDlgProbe}); }
  // ── 诊断（只读，问题1）：转录编辑窗自动关闭路径探针 ─────────────────────────
  // 现象：点「从音频创建字幕」后官方原版会自动关闭已打开的转录编辑窗，现在不关。
  // 在 Qt5Widgets 导出的 QWidget::close / QWidget/QDialog::closeEvent / QWidget::hideEvent
  // 上挂钩，只上报被关闭/隐藏的窗口对象（this、vptr）、返回地址与调用栈，不改行为。
  // 用 Module.findGlobalExportByName 精确解析（与 processEvents 同法）。
  // 问题1（自动关编辑窗）已于 2026-12-30 16:05 复测通过；探针保留代码但默认关闭，
  // 需要再查窗口关闭链路时把 CLOSEPROBE_ON 改回 true 即可（成本：9 个 Qt 导出挂点 + 每次调用回溯）。
  // 2026-12-30 17:23：用户复测「从音频创建字幕」后编辑窗不再自动关闭，临时改回 true 取证。
  // 2026-12-30 17:34 取证完成并修复（vptr 0x88ba388 认窗 + 0x4d8dee0 后经 processEvents 安全点 hide），
  // 用户复测通过；17:44 改回 false 关闭探针（selftest 断言已同步）。
  var CLOSEPROBE_ON = false;
  var closeProbeStat = {n: 0, max: 2000, ready: false, seen: {}, dropped: 0};
  if (CLOSEPROBE_ON) {
  try {
    var closeSyms = [
      ['?close@QWidget@@QEAA_NXZ', 'qwidget_close'],
      ['?closeEvent@QWidget@@MEAAXPEAVQCloseEvent@@@Z', 'qwidget_closeEvent'],
      ['?closeEvent@QDialog@@MEAAXPEAVQCloseEvent@@@Z', 'qdialog_closeEvent'],
      ['?hide@QWidget@@QEAAXXZ', 'qwidget_hide'],
      ['?setVisible@QWidget@@UEAAX_N@Z', 'qwidget_setVisible'],
      ['?show@QWidget@@QEAAXXZ', 'qwidget_show'],
      ['?done@QDialog@@UEAAXH@Z', 'qdialog_done'],
      ['?accept@QDialog@@UEAAXXZ', 'qdialog_accept'],
      ['?reject@QDialog@@UEAAXXZ', 'qdialog_reject']
    ];
    var closeSymsOk = [], closeSymsBad = [];
    // 顶层窗口判断（QWidget::isWindow，非虚只读）：过滤控件树批量 setVisible/show 噪声。
    var isWinFn = null;
    try {
      var iwExport = Module.findGlobalExportByName('?isWindow@QWidget@@QEBA_NXZ');
      if (iwExport && !iwExport.isNull()) isWinFn = new NativeFunction(iwExport, 'uint8', ['pointer']);
    } catch (eIw) { isWinFn = null; }
    for (var csi = 0; csi < closeSyms.length; csi++) {
      (function(sym, label) {
        try {
          var fn = null;
          try { fn = Module.findGlobalExportByName(sym); } catch (eSym) { fn = null; }
          if (!fn || fn.isNull()) { closeSymsBad.push(label + ':missing'); return; }
          Interceptor.attach(fn, {
            onEnter: function(args) {
              try {
                if (closeProbeStat.n >= closeProbeStat.max) return;
                var retRva = ptr(this.context.rsp).readPointer().sub(base).toString(16);
                var a1n = args[1].toInt32();
                // 2026-12-30 17:26：界面刷新会对成百上千个子控件调 setVisible/show/hide，
                // 17:23 复现时 400 条配额几秒就被这些噪声耗尽，关窗事件全被丢弃。
                // 现在：close/closeEvent/done/accept/reject 全报；setVisible/show/hide 只在
                // 顶层窗口（QWidget::isWindow()==true）时上报，拿不到 isWindow 则丢弃这类调用。
                if (label === 'qwidget_setVisible' || label === 'qwidget_hide' || label === 'qwidget_show') {
                  var topWin = false;
                  if (isWinFn) { try { topWin = (isWinFn(args[0]) !== 0); } catch (eIw2) { topWin = false; } }
                  if (!topWin) { closeProbeStat.dropped++; return; }
                }
                // 同一窗口/同一调用点/同一参数的周期性调用（如 setVisible(false) 每 2 秒一次）
                // 15 秒内只报一次，避免占满事件配额、刷爆日志；不同对象或不同调用点照常上报。
                var sigKey = label + '|' + args[0].toString() + '|' + a1n + '|' + retRva;
                var nowC = Date.now();
                if (closeProbeStat.seen[sigKey] && nowC - closeProbeStat.seen[sigKey] < 15000) return;
                closeProbeStat.seen[sigKey] = nowC;
                closeProbeStat.n++;
                var bt = [];
                try {
                  var frames = Thread.backtrace(this.context, Backtracer.ACCURATE);
                  for (var i = 0; i < frames.length && i < 8; i++) {
                    var f = frames[i];
                    if (f.compare(base) >= 0 && (modSize <= 0 || f.compare(base.add(modSize)) < 0)) bt.push(f.sub(base).toString(16));
                    else bt.push('m:' + f.toString());
                  }
                } catch (eBt) {}
                var vptr = '';
                try { vptr = args[0].readPointer().sub(base).toString(16); } catch (eVp) {}
                var isDlg = false;
                try { isDlg = !!(transDlg && !transDlg.isNull() && args[0].equals(transDlg)); } catch (eEq) {}
                send({t:'closeprobe', fn: label, ret: retRva,
                      a0: args[0].toString(), a1: a1n, vptr: vptr, isTransDlg: isDlg,
                      tid: Process.getCurrentThreadId(), bt: bt, ts: nowC});
              } catch (eP) {}
            }
          });
          closeSymsOk.push(label);
        } catch (eAtt) {
          closeSymsBad.push(label + ':attach');
        }
      })(closeSyms[csi][0], closeSyms[csi][1]);
    }
    closeProbeStat.ready = true;
    send({t:'closeprobe_ready', n: closeSymsOk.length, ok: closeSymsOk, bad: closeSymsBad});
  } catch (eCloseProbe) { send({t:'err', m:'closeprobe install ' + eCloseProbe}); }
  }
  // ── 官方转录接管入口补丁 + 「从音频创建字幕」设置对话框「保留标点符号」复选框 ──
  initQCheckFns();
  ensureQtFlushHook();
  installCoreTakeover();
  // UiTiSpeechAnalyzerSettingsDialog::setupUi（「从音频创建字幕」页面）：helper=rcx, dialog=rdx
  Interceptor.attach(base.add(0x22adbc0), {
    onEnter: function(args) {
      if (!guiTid) guiTid = Process.getCurrentThreadId();
      this._sHelper = args[0];
      this._sDlg = args[1];
    },
    onLeave: function(retval) {
      try { ensureSettingsPunctCheckbox(this._sHelper, this._sDlg); } catch (e) {}
    }
  });

  // ── 转录→字幕「每行字符最大值」修复：WrapSegments(0x2802350) ────────────────
  // Resolve 21.2.2 从转录词表生成字幕（0x4d8dee0 → 0x4d98c40 → 0x2802280/0x2802350）时，
  // segment 的每词长度表 vec64(seg+64) 写入的是词文本 UTF-8 字节数（0x4d992b4 取
  // std::string 字节长度；中文 3/字），WrapSegments 却拿它与「每行字符最大值」比较，
  // 于是中文被按 3 倍计算（填 27 实际 9 字/行，填 11 实际 3 字/行）。
  // 原生 ASR 路径 vec64 是逐词字符数，不受影响。
  // 修复：仅当 vec64 与词表(seg+40)各词串字节长度逐项一致、且总字节数 > 总码点数 时
  // （确认是转录路径的“字节计数”），进入 WrapSegments 前把 vec64 改为逐词 UTF-8
  // 码点数，onLeave 恢复原值；不改 Resolve 数据、不改原生 ASR 路径。
  var wrapStat = {calls: 0, fixed: 0, skip: 0, nat: 0, natLog: 0, log: []};
  function wrapCpCount(u8) {
    var n = 0;
    for (var i = 0; i < u8.length; i++) { if ((u8[i] & 0xC0) !== 0x80) n++; }
    return n;
  }
  // ── 自然断句（2026-12-30，方案 B）────────────────────────────────────────────
  // 官方 WrapSegments 只按「累计长度超过上限」贪心切行，不看标点（REA 静态分析
  // 结论）：一行能塞就塞，
  // 塞不下才在词边界退一格。这里先按「句末标点成句 > 分句标点 > 词边界」规划自然行界，
  // 再把长度表编码成等价序列：非首行的首词写成 lim-prev+1（刚好把上一行断在边界处），
  // 该行第二个词减同一个 delta 一次性抵消，使行内累计回到真实字数。
  // 函数返回前 onLeave 会把长度表恢复原值；词文本、词时间一律不动。
  function wrapEndKind(str) {
    var s = String(str || '');
    var i = s.length - 1;
    while (i >= 0 && /[\s\u3000"'\u201d\u2019)）\]】」』》]/.test(s.charAt(i))) i--;
    if (i < 0) return 0;
    var ch = s.charAt(i);
    if ('。！？!?…．.'.indexOf(ch) >= 0) return 2;
    if ('，、；：,;:—～~'.indexOf(ch) >= 0) return 1;
    return 0;
  }
  function wrapNaturalPlan(chars, kinds, lim) {
    var n = chars.length, plan = [], s = 0;
    while (s < n) {
      var cur = 0, i = s, sent = -1, clause = -1, clauseCur = 0;
      while (i < n && cur + chars[i] <= lim) {
        cur += chars[i];
        if (kinds[i] === 2) { sent = i; break; }
        if (kinds[i] === 1) { clause = i; clauseCur = cur; }
        i++;
      }
      var cut;
      if (sent >= 0) cut = sent;
      else if (i >= n) cut = n - 1;
      else if (i === s) cut = s;
      else {
        var minClause = Math.max(2, Math.floor(lim * 0.4));
        if (clause >= s && clause < i && clauseCur >= minClause) cut = clause;
        else cut = i - 1;
      }
      plan.push([s, cut]);
      s = cut + 1;
    }
    return plan;
  }
  function wrapNaturalEncode(chars, plan, lim) {
    var n = chars.length, mods = new Array(n), prevEnd = 0, p, i;
    for (p = 0; p < plan.length; p++) {
      var s = plan[p][0], e = plan[p][1], sum = 0;
      for (i = s; i <= e; i++) sum += chars[i];
      if (sum > lim) return null;
      if (p === 0) {
        for (i = s; i <= e; i++) mods[i] = chars[i];
        prevEnd = sum;
      } else {
        var w0 = lim - prevEnd + 1;
        if (!(w0 >= 1 && w0 <= lim)) return null;
        var delta = w0 - chars[s];
        mods[s] = w0;
        // 只有紧接着的第二个词承担一次 delta 抵消（让行内累计回到真实字数），其余词保持原字数
        for (i = s + 1; i <= e; i++) mods[i] = (i === s + 1) ? (chars[i] - delta) : chars[i];
        prevEnd = (e === s) ? w0 : sum;
      }
    }
    return {mods: mods, plan: plan};
  }
  function wrapNaturalVerify(mods, lim) {
    var n = mods.length, out = [], s = 0, i = 0, R = 0, guard = 0;
    while (i < n && guard <= n * 4) {
      guard++;
      var v = mods[i];
      if (lim < R + v) {
        if (R === 0) { R = v; i++; }
        else { out.push([s, i - 1]); s = i; R = 0; }
      } else { R += v; i++; }
    }
    if (s < n) out.push([s, n - 1]);
    return out;
  }
  // ── 标点等级索引（2026-12-30，方案 B）─────────────────────────────────────
  // 字幕文本开启「去除标点」时，传进 WrapSegments 的词已没有标点，光看词尾只能全判 0。
  // prepared 里每份词表带着 Qwen 原始标点等级（WVS2 的 p 字段）；这里把词表有效词拼成
  // 字符串并逐字符记等级，WrapSegments 的段文本在其中定位后逐词取等级，与 wrapEndKind
  // 取较大值，从而「字幕不带标点」也能按句读断行。找不到匹配（别的素材/旧词表）就退回
  // wrapEndKind 的原行为。
  function punctIdxOf(rec) {
    if (!rec || !rec.words || !rec.words.length) return null;
    if (rec._pidx) return rec._pidx;
    var full = '', punct = [], i, j;
    for (i = 0; i < rec.words.length; i++) {
      var w = rec.words[i], t = String(w.t || '');
      if (!t || t === '\n' || t === '\r' || t === '(...)') continue;
      var pv = (w.p | 0);
      if (pv < 0) pv = 0;
      if (pv > 2) pv = 2;
      full += t;
      for (j = 0; j < t.length; j++) punct.push(pv);
    }
    if (!full) return null;
    rec._pidx = {full: full, punct: punct};
    return rec._pidx;
  }
  function wrapPunctKinds(txts) {
    var n = txts.length, kinds = new Array(n), i;
    for (i = 0; i < n; i++) kinds[i] = 0;
    var seg = '', ends = [];
    for (i = 0; i < n; i++) {
      var t = String(txts[i] || '');
      if (!t || t === '\n' || t === '\r' || t === '(...)') { ends.push(-1); continue; }
      seg += t;
      ends.push(seg.length - 1);
    }
    if (!seg) return kinds;
    var hit = null, ks = Object.keys(prepared);
    for (var k = 0; k < ks.length; k++) {
      var idx = punctIdxOf(prepared[ks[k]]);
      if (!idx) continue;
      var pos = idx.full.indexOf(seg);
      if (pos >= 0) { hit = {idx: idx, pos: pos}; break; }
    }
    if (!hit) return kinds;
    for (i = 0; i < n; i++) {
      if (ends[i] < 0) continue;
      var cp = hit.pos + ends[i];
      if (cp >= 0 && cp < hit.idx.punct.length) kinds[i] = hit.idx.punct[cp];
    }
    return kinds;
  }
  function wrapNatural(chars, txts, lim) {
    var n = chars.length;
    if (n <= 0 || n > 20000 || lim <= 0) return null;
    for (var i = 0; i < n; i++) if (chars[i] > lim) return null;
    var pk = null;
    try { pk = wrapPunctKinds(txts); } catch (ePk) { pk = null; }
    var kinds = new Array(n);
    for (i = 0; i < n; i++) kinds[i] = Math.max(wrapEndKind(txts[i]), pk ? pk[i] : 0);
    var plan = wrapNaturalPlan(chars, kinds, lim);
    var enc = wrapNaturalEncode(chars, plan, lim);
    if (!enc) return null;
    var got = wrapNaturalVerify(enc.mods, lim);
    if (got.length !== plan.length) return null;
    for (i = 0; i < plan.length; i++) {
      if (got[i][0] !== plan[i][0] || got[i][1] !== plan[i][1]) return null;
    }
    return enc;
  }
  var wrapDepth = 0;   // 正处于 WrapSegments 内（字幕行生成）：标点去除只在此范围生效
  Interceptor.attach(base.add(0x2802350), {
    onEnter: function(args) {
      this._wrapEntered = true;
      wrapDepth++;
      try {
        this._wrapFix = null;
        wrapStat.calls++;
        var seg = args[0];
        var lim = args[1].toInt32();
        if (lim <= 0) return;
        var a64 = seg.add(64).readPointer(), b64 = seg.add(72).readPointer();
        var n = b64.sub(a64).toInt32() >>> 2;
        if (n <= 0 || n > 200000) return;   // 长转录段可达上千词，不能截断跳过
        var wa = seg.add(40).readPointer(), wb = seg.add(48).readPointer();
        var nw = wb.sub(wa).toInt32() >>> 5;
        if (nw !== n) return;
        var vals = [], wbytes = [], sumVec = 0, sumWords = 0, i;
        for (i = 0; i < n; i++) {
          var w = wa.add(i * 0x20);
          var wsz = w.add(16).readU64().toNumber();
          if (!(wsz >= 0 && wsz <= 1024)) return;
          wbytes.push(wsz);
          sumWords += wsz;
          var v = a64.add(i * 4).readS32();
          vals.push(v);
          sumVec += v;
        }
        if (sumWords <= 0 || sumVec !== sumWords) { wrapStat.skip++; return; }
        var chars = [], txts = [], totalChars = 0;
        for (i = 0; i < n; i++) {
          if (vals[i] !== wbytes[i]) { wrapStat.skip++; return; }
          var sz = wbytes[i];
          if (sz === 0) { chars.push(0); txts.push(''); continue; }
          var w2 = wa.add(i * 0x20);
          var cap = w2.add(24).readU64().toNumber();
          var ptr = cap > 15 ? w2.readPointer() : w2;
          var c = wrapCpCount(new Uint8Array(ptr.readByteArray(sz)));
          chars.push(c);
          totalChars += c;
          var tx = '';
          try { tx = ptr.readUtf8String(sz); } catch (eTx) { tx = ''; }
          txts.push(tx);
        }
        if (!(sumWords > totalChars)) { wrapStat.skip++; return; }
        var outLens = chars, natInfo = null;
        try {
          var nat = wrapNatural(chars, txts, lim);
          if (nat) { outLens = nat.mods; natInfo = nat; }
        } catch (eNat) { natInfo = null; }
        for (i = 0; i < n; i++) a64.add(i * 4).writeS32(outLens[i]);
        this._wrapFix = {a64: a64, n: n, orig: vals};
        wrapStat.fixed++;
        if (natInfo) wrapStat.nat++;
        if (wrapStat.log.length < 8) {
          var ev = {lim: lim, n: n, sumWords: sumWords, totalChars: totalChars,
                    nat: natInfo ? natInfo.plan.length : 0,
                    breaks: natInfo ? natInfo.plan.slice(0, 8) : null,
                    orig: vals.slice(0, 24), fixed: chars.slice(0, 24), ts: Date.now()};
          wrapStat.log.push(ev);
          send({t: 'wrapfix', m: ev});
        }
        if (natInfo && wrapStat.natLog < 6) {
          wrapStat.natLog++;
          var npk = 0;
          try { var tk = wrapPunctKinds(txts); for (var ik = 0; ik < tk.length; ik++) if (tk[ik] > 0) npk++; } catch (eNpk) {}
          send({t: 'wrapnat', m: {lim: lim, n: n, lines: natInfo.plan.length,
                                  punctWords: npk,
                                  plan: natInfo.plan.slice(0, 12), ts: Date.now()}});
        }
      } catch (e) {
        try { wrapStat.skip++; } catch (e2) {}
      }
    },
    onLeave: function(retval) {
      try {
        if (this._wrapEntered) { this._wrapEntered = false; if (wrapDepth > 0) wrapDepth--; }
        var m = this._wrapFix;
        if (!m) return;
        this._wrapFix = null;
        for (var i = 0; i < m.n; i++) m.a64.add(i * 4).writeS32(m.orig[i]);
      } catch (e) {}
    }
  });

  // ── v1.0.4：整段换行结果兜底去标点（0x2802280 输出 vector<line>，元素 0x90 字节）──
  // 0x2802350 内部有三处调 0x27f3240 造行，但「单行短句直接沿用」的整句不会经过
  // 0x27f3240（探针实测：16 条字幕里 2 条整句「大家现在好。」「员工以及。」从未进入该
  // 函数，行对象直接带着原始标点进入结果向量）。因此在 0x2802280 返回时对输出向量里
  // 每个行对象统一去标点：行文本 @+8、词表 vector<std::string> @+0x28（步长 0x20）。
  var wrapOutStat = {calls: 0, lines: 0, stripped: 0, words: 0, err: ''};
  Interceptor.attach(base.add(0x2802280), {
    onEnter: function(args) { this._ov = args[0]; },
    onLeave: function() {
      try {
        if (qcheckKeep) return;
        var ov = this._ov;
        if (!ov || ov.isNull() || !fastRange(ov)) return;
        var b = ov.readPointer(), e = ov.add(8).readPointer();
        if (!b || !e || b.isNull() || e.isNull()) return;
        var span = e.sub(b).toInt32();
        if (!(span > 0) || (span % 0x90) !== 0) return;
        var n = span / 0x90;
        if (n > 20000) return;
        wrapOutStat.calls++;
        for (var i = 0; i < n; i++) {
          var ln = b.add(i * 0x90);
          wrapOutStat.lines++;
          var r = stripStringInPlace(ln.add(8), 4096, false);
          if (r && !r.skipped) wrapOutStat.stripped++;
          var wb = ln.add(0x28).readPointer(), we = ln.add(0x30).readPointer();
          if (!wb || !we || wb.isNull() || we.isNull() || !fastRange(wb) || !fastRange(we)) continue;
          var wspan = we.sub(wb).toInt32();
          if (!(wspan > 0) || (wspan % 0x20) !== 0) continue;
          var wn = wspan / 0x20;
          if (wn > 20000) continue;
          for (var k = 0; k < wn; k++) {
            var wr = stripStringInPlace(wb.add(k * 0x20), 512, true);
            if (wr) wrapOutStat.words++;
          }
        }
      } catch (e) { try { wrapOutStat.err = String(e && e.message || e); } catch (e2) {} }
    }
  });

  // ── 落轨字幕去标点（2026-12-30 16:40）：转录编辑页/blob 恒保留标点；「保留标点符号」
  //    开关只控制落轨字幕。WrapSegments 内部调 0x27f3240 逐行把词文本拼进行对象的
  //    std::string（行对象+8 起：MSVC std::string，buf[16]@+0、size@+16、cap@+24）。
  //    在该函数返回时，若 keep=false 且处于 WrapSegments 调用内，则把行文本中的标点
  //    原地删除（只缩短、不扩容，无分配/释放），并同步 size。纯标点行保留原文不为空行。
  var PUNCT_CHAR_SET = (function(){
    var src = '。！？!?…，,、；;：:（）()《》【】〈〉“”‘’"\'…—·,.!?';
    var o = {};
    for (var i = 0; i < src.length; i++) o[src.charAt(i)] = 1;
    return o;
  })();
  function stripPunctText(s) {
    var out = '';
    for (var i = 0; i < s.length; i++) {
      var ch = s.charAt(i);
      if (!PUNCT_CHAR_SET[ch]) out += ch;
    }
    return out;
  }
  function utf8ToU8(str) {
    var out = [];
    for (var i = 0; i < str.length; i++) {
      var c = str.charCodeAt(i);
      if (c < 0x80) out.push(c);
      else if (c < 0x800) out.push(0xc0 | (c >> 6), 0x80 | (c & 63));
      else if (c >= 0xd800 && c <= 0xdbff && i + 1 < str.length) {
        var c2 = str.charCodeAt(++i);
        var cp = 0x10000 + ((c - 0xd800) << 10) + (c2 - 0xdc00);
        out.push(0xf0 | (cp >> 18), 0x80 | ((cp >> 12) & 63), 0x80 | ((cp >> 6) & 63), 0x80 | (cp & 63));
      } else out.push(0xe0 | (c >> 12), 0x80 | ((c >> 6) & 63), 0x80 | (c & 63));
    }
    var u8 = new Uint8Array(out.length);
    for (var j = 0; j < out.length; j++) u8[j] = out[j];
    return u8;
  }
  // ── 落轨文本的真正来源（2026-12-30 17:00 定位）────────────────────────────────
  // 0x27f3240 输出的行对象（0x90 字节）有两个文本载体：
  //   ① 行文本 std::string @ +8：WrapSegments/0x27fdb20 合并时拼接，仅用于日志与展示；
  //   ② 词表 vector<std::string> @ +0x28（begin +0x28 / end +0x30，元素步长 0x20，
  //      即每词一个 MSVC std::string）：0x4d97720 把它拷进字幕条目（条目 +0x40），
  //      0x4d8dee0 再由词表逐词拼出条目文本（并在断行处给词串与条目文本插 '\n'）。
  // 所以「落轨字幕去标点」必须同时改 ②，否则最终条目文本仍是带标点的原始词。
  function stripStringInPlace(S, maxLen, allowEmpty) {
    try {
      var size = S.add(16).readU64().toNumber();
      var cap = S.add(24).readU64().toNumber();
      if (!(size > 0 && size <= maxLen)) return null;
      var data = (cap >= 16) ? S.readPointer() : S;
      if (!data || data.isNull() || !fastRange(data)) return null;
      var txt = data.readUtf8String(size);
      if (!txt) return null;
      var nt = stripPunctText(txt);
      if (nt === txt) return null;
      if (!nt) {
        if (!allowEmpty) { punctLineStat.emptySkipped++; return {before: txt, after: '', skipped: true}; }
        // 纯标点词（如单独成词的「。」）：清成空串，否则它会带着标点拼进字幕条目
        data.writeU8(0);
        S.add(16).writeU64(0);
        punctLineStat.emptyCleared++;
        return {before: txt, after: '', bytes: size};
      }
      var u8 = utf8ToU8(nt);
      if (u8.length > size) return null;
      data.writeByteArray(u8.buffer);
      data.add(u8.length).writeU8(0);
      S.add(16).writeU64(u8.length);
      return {before: txt, after: nt, bytes: size - u8.length};
    } catch (e) { return null; }
  }
  // v1.0.4：行对象的词表 vector（out+0x28）是 WrapSegments 为每行生成的私有副本
  // （探针实测：步长 0x20、MSVC std::string、UTF-8、本例 cap=15 SSO），不是转录 blob 的共享词表。
  // 「从音频创建字幕」最终条目的文本取自这里（行文本 +8 已去标点，但落轨仍带标点，
  // 唯一未处理的源就是这个词表），因此在同一点按「保留标点符号」开关原地去标点。
  var WORDSTRIP_ON = true;
  var punctLineStat = {calls: 0, stripped: 0, charsRemoved: 0, emptySkipped: 0, emptyCleared: 0,
                       words: 0, wordChars: 0, wordLog: [], log: [], err: ''};
  Interceptor.attach(base.add(0x27f3240), {
    onEnter: function(args) {
      this._lineOut = args[1];
      this._lineOn = (wrapDepth > 0 && !qcheckKeep);
    },
    onLeave: function(retval) {
      try {
        if (!this._lineOn) return;
        var out = this._lineOut;
        if (!out || out.isNull() || !fastRange(out)) return;
        punctLineStat.calls++;
        // ① 行文本（保留；合并/日志使用）
        var r1 = stripStringInPlace(out.add(8), 4096);
        if (r1 && !r1.skipped) {
          punctLineStat.stripped++;
          punctLineStat.charsRemoved += (r1.before.length - r1.after.length);
          if (punctLineStat.log.length < 6) {
            var evp = {before: r1.before, after: r1.after, ts: Date.now()};
            punctLineStat.log.push(evp);
            send({t: 'punctstrip', m: evp});
          }
        }
        // ② 词表 vector<std::string>（「从音频创建字幕」条目文本的来源）——v1.0.4 起
        //    默认打开（WORDSTRIP_ON=true）；探针已确认布局：步长 0x20、std::string、UTF-8。
        if (!WORDSTRIP_ON) return;
        var wb = out.add(0x28).readPointer(), we = out.add(0x30).readPointer();
        if (!wb || wb.isNull() || !we || we.isNull() || !fastRange(wb) || !fastRange(we)) return;
        var span = we.sub(wb).toInt32();
        if (!(span > 0 && (span % 0x20) === 0)) return;
        var wn = span / 0x20;
        if (wn > 20000) return;
        var changed = 0;
        for (var wi = 0; wi < wn; wi++) {
          var wr = stripStringInPlace(wb.add(wi * 0x20), 512, true);
          if (!wr) continue;
          changed++;
          punctLineStat.words++;
          punctLineStat.wordChars += (wr.before.length - wr.after.length);
          if (punctLineStat.wordLog.length < 6) {
            var evw = {i: wi, before: wr.before, after: wr.after, ts: Date.now()};
            punctLineStat.wordLog.push(evw);
            send({t: 'punctstrip', m: evw, kind: 'word'});
          }
        }
        if (punctLineStat.err && changed === 0) punctLineStat.err = '';
      } catch (e) { punctLineStat.err = String(e && e.message || e); }
    }
  });

  // ── 落轨字幕去标点（2026-12-30 17:15，安全落点）：0x4d8dee0 生成字幕条目完后，
  //    直接对「条目自己的文本 std::string」(item+0) 与「条目自己的词表」(item+0x40，
  //    元素步长 0x20，来自 0x4d97720 的拷贝) 原地删除标点。两者都是条目私有副本，
  //    不改共享的原始词数据；entry 大小 0x90，向量布局 begin@+0 / end@+8。
  //    条目文本中的换行符 0x0a 不在标点集内，保持不变。
  var itemStripStat = {calls: 0, items: 0, stripped: 0, words: 0, log: [], err: ''};
  Interceptor.attach(base.add(0x4d8dee0), {
    onEnter: function(args) {
      this._out = args[0];
      this._on = !qcheckKeep;
      // 落轨开始时转录编辑窗若还开着，结束时请事件泵把它关掉（与标点开关无关）
      try { this._hideTxt = txtDlgVisibleNow(); } catch (eHt) { this._hideTxt = false; }
    },
    onLeave: function(retval) {
      if (this._hideTxt) pendingTxtHide = true;
      try {
        if (!this._on) return;
        var out = this._out;
        if (!out || out.isNull()) return;
        var begin = out.readPointer();
        var end = out.add(8).readPointer();
        if (!begin || begin.isNull() || !end || end.isNull()) return;
        if (!fastRange(begin)) return;
        var span = end.sub(begin).toInt32();
        if (!(span > 0 && (span % 0x90) === 0)) return;
        var n = span / 0x90;
        if (n > 5000) return;
        itemStripStat.calls++;
        for (var i = 0; i < n; i++) {
          var it = begin.add(i * 0x90);
          itemStripStat.items++;
          var r = stripStringInPlace(it, 4096);
          if (r && !r.skipped) {
            itemStripStat.stripped++;
            if (itemStripStat.log.length < 8) {
              var ev = {i: i, before: r.before, after: r.after, ts: Date.now()};
              itemStripStat.log.push(ev);
              send({t: 'punctstrip', m: ev, kind: 'item'});
            }
          }
          // 条目自己的词表（item+0x40）
          var wb = it.add(0x40).readPointer(), we = it.add(0x48).readPointer();
          if (!wb || wb.isNull() || !we || we.isNull() || !fastRange(wb)) continue;
          var wspan = we.sub(wb).toInt32();
          if (!(wspan > 0 && (wspan % 0x20) === 0)) continue;
          var wn = wspan / 0x20;
          if (wn > 2000) continue;
          for (var wi = 0; wi < wn; wi++) {
            var wr = stripStringInPlace(wb.add(wi * 0x20), 512, true);
            if (wr && !wr.skipped) itemStripStat.words++;
          }
        }
      } catch (e) { itemStripStat.err = String(e && e.message || e); }
    }
  });

  send({t:'hook_ready', base: base.toString(), vt: base.add(VT_RVA).toString()});
  }
}
